"""End-to-end state machine coordinating Agents 1-7 with the quality-gate retry loop.

Usage:
    python orchestrator.py              # research -> produce -> gate -> upload & schedule tomorrow's Short
    python orchestrator.py --dry-run    # everything except the YouTube upload (no YouTube secrets needed)
    python orchestrator.py --force      # schedule even if tomorrow already has a Short
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agents import demand_research_agent as research  # noqa: E402
from agents import hook_script_agent as script_agent  # noqa: E402
from agents import video_assembler_agent as assembler  # noqa: E402
from agents import viral_quality_gate_agent as gate  # noqa: E402
from agents import visual_demo_agent as visual  # noqa: E402
from agents import voice_audio_agent as voice_agent  # noqa: E402
from utils import state_manager as sm  # noqa: E402

log = logging.getLogger("orchestrator")
OUT = sm.OUTPUT
WORK = OUT / "work"
VIDEO = OUT / "next_day_short.mp4"


def reset_output() -> None:
    OUT.mkdir(exist_ok=True)
    for p in OUT.iterdir():
        if p.name == ".gitkeep":
            continue
        shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink()
    WORK.mkdir(parents=True, exist_ok=True)


def script_and_voice(brief: dict, cfg: dict, critique: str | None, previous: dict | None):
    """Write a script and TTS it; rewrite when scene/total timing does not fit 2.5-3.5s scenes and 35-48s."""
    feedback, acceptable = critique, []
    for _ in range(cfg["quality"]["max_script_timing_rewrites"]):
        script = script_agent.write_script(brief, cfg, critique=feedback, previous=previous)
        voice = voice_agent.synthesize(script, WORK, cfg)
        if not voice["timing_issues"]:
            return script, voice
        if voice["hard_ok"]:
            acceptable.append((script, voice))
        feedback = ((critique + "\n") if critique else "") + "TTS timing problems to fix:\n- " + "\n- ".join(voice["timing_issues"][:6])
        previous = script
    if acceptable:
        log.warning("Using script with minor timing overruns")
        return acceptable[-1]
    raise RuntimeError("Could not fit the narration into the required scene/total timing")


def render(script: dict, brief: dict, voice: dict, cfg: dict) -> dict:
    vis = visual.build(script, brief, voice["scene_durations"], WORK / "visual", cfg)
    return assembler.assemble(vis["clips"], voice["audio_path"], voice["total_duration"], VIDEO, cfg)


def produce_topic(brief: dict, cfg: dict) -> dict | None:
    """Produce -> score -> targeted regeneration. Returns the approved package or None."""
    q = cfg["quality"]
    reset_output()
    script = voice = captions = verdict = None
    critique, fix_target = None, "script"
    for attempt in range(1, q["max_regeneration_attempts"] + 2):
        log.info("=== %s | attempt %d (fix target: %s)", brief["tool_name"], attempt, fix_target)
        try:
            if script is None or fix_target == "script":
                script, voice = script_and_voice(brief, cfg, critique, script)
                captions = voice_agent.build_captions(script, voice, OUT, cfg)
            elif fix_target == "audio":
                voice = voice_agent.synthesize(script, WORK, cfg, variant=attempt - 1)
                captions = voice_agent.build_captions(script, voice, OUT, cfg)
            elif fix_target == "visuals":
                script = visual.revise_scenes(script, brief, critique or "", cfg)
            render(script, brief, voice, cfg)
            verdict = gate.evaluate(str(VIDEO), captions["en"], script, voice, cfg, WORK)
        except Exception as e:  # noqa: BLE001
            log.error("Attempt %d crashed: %s", attempt, e)
            log.debug(traceback.format_exc())
            sm.log_run({"status": "attempt_error", "tool_name": brief["tool_name"], "attempt": attempt, "error": str(e)[:300]})
            critique, fix_target, script = None, "script", None
            continue
        sm.log_run({"status": "attempt", "tool_name": brief["tool_name"], "attempt": attempt,
                    "quality_score": verdict["total_score"], "approved": verdict["approved"],
                    "pillars": {k: v["score"] for k, v in verdict["pillars"].items()},
                    "critique_notes": verdict["critique_notes"], "fix_target": verdict["fix_target"],
                    "voice": voice["voice"]})
        (OUT / "script.json").write_text(json.dumps(script, indent=2, ensure_ascii=False), encoding="utf-8")
        (OUT / "quality_report.json").write_text(json.dumps(verdict, indent=2, ensure_ascii=False), encoding="utf-8")
        if verdict["approved"]:
            return {"script": script, "voice": voice, "captions": captions, "verdict": verdict}
        critique, fix_target = verdict["fix_instructions"], verdict["fix_target"]
        log.info("Rejected (%.2f). Fix target: %s. Notes: %s", verdict["total_score"], fix_target, verdict["critique_notes"])
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="produce and score the video but do not upload")
    ap.add_argument("--force", action="store_true", help="schedule even if tomorrow already has a Short")
    args = ap.parse_args()
    dry = args.dry_run or os.getenv("DRY_RUN") == "1"
    force = args.force or os.getenv("FORCE", "").lower() in ("1", "true")
    cfg = sm.load_config()

    from agents import youtube_scheduler_agent as scheduler  # imported late so --dry-run needs no YouTube setup at import
    target = scheduler.next_publish_at(cfg)
    if not dry and not force and target.strftime("%Y-%m-%d") in sm.scheduled_publish_dates():
        log.info("A Short is already scheduled for %s. Nothing to do (use --force to override).", target.date())
        return 0

    briefs = research.run(cfg)
    for rank, brief in enumerate(briefs[: cfg["quality"]["max_topics_tried"]], 1):
        log.info("##### Topic #%d: %s (demand %.0f)", rank, brief["tool_name"], brief["demand_score"])
        result = produce_topic(brief, cfg)
        if not result:
            sm.log_run({"status": "topic_discarded", "tool_name": brief["tool_name"], "rank": rank})
            continue
        if dry:
            log.info("DRY RUN: approved with %.2f/10. Video: %s", result["verdict"]["total_score"], VIDEO)
            return 0
        try:
            scheduler.schedule(brief, result["script"], result["verdict"], result["captions"], str(VIDEO), cfg)
        except scheduler.QuotaError as e:
            sm.log_run({"status": "failed", "reason": f"quota: {e}"})
            sm.commit_state("chore(state): quota failure")
            log.error("%s", e)
            return 1
        return 0
    sm.log_run({"status": "failed", "reason": "no topic reached the quality threshold"})
    sm.commit_state("chore(state): factory run failed")
    log.error("No topic reached %.1f/10", cfg["quality"]["pass_threshold"])
    return 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sys.exit(main())
