"""Agent 6: Multimodal Viral Quality Gate. Scores 1-10; only >= 8.0 may be uploaded."""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agents.video_assembler_agent import probe  # noqa: E402
from agents.voice_audio_agent import parse_srt  # noqa: E402
from utils import llm_client, state_manager  # noqa: E402

log = logging.getLogger("gate")
PILLARS = ["hook", "visual", "actionability", "audio_captions", "loop_engagement"]


# ------------------------------------------------------------------ deterministic measurements
def extract_frames(video: str, out_dir: Path, duration: float) -> list[Path]:
    """3 opening frames (0.1s, 1.0s, 2.5s) + 8 evenly spaced frames, as 540x960 JPEGs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamps = [0.1, 1.0, 2.5] + [duration * (i + 0.5) / 8 for i in range(8)]
    paths = []
    for i, t in enumerate(stamps):
        p = out_dir / f"frame_{i:02d}.jpg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1",
                        "-vf", "scale=540:960", "-q:v", "4", str(p)], check=False)
        if p.exists():
            paths.append(p)
    return paths


def measure_lufs(path: str) -> float | None:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-vn", "-af",
                        "loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"\"input_i\"\s*:\s*\"(-?[\d.]+)\"", r.stderr)
    return float(m.group(1)) if m else None


def band_edge_fraction(frames: list[Path], y0: int, y1: int, full_h: int = 1920) -> float:
    """Highest fraction of strong-edge pixels in the clean caption band across frames (text/UI would raise it)."""
    worst = 0.0
    for p in frames:
        g = np.asarray(Image.open(p).convert("L"), dtype=np.int16)
        h = g.shape[0]
        band = g[int(y0 / full_h * h): int(y1 / full_h * h)]
        edges = np.abs(np.diff(band, axis=1)) > 40
        worst = max(worst, float(edges.mean()))
    return worst


def validate_srt(path: str, speech_end: float, total: float) -> dict:
    errors, warnings = [], []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        return {"valid": False, "errors": [f"cannot read .srt: {e}"], "warnings": [], "cues": 0}
    cues = parse_srt(text)
    if not cues:
        return {"valid": False, "errors": ["no cues parsed (invalid SRT syntax)"], "warnings": [], "cues": 0}
    n_blocks = len([b for b in re.split(r"\n\s*\n", text.strip()) if b.strip()])
    if n_blocks != len(cues):
        errors.append(f"{n_blocks - len(cues)} block(s) with invalid syntax")
    prev_end = -1.0
    for i, c in enumerate(cues, 1):
        if not c["text"].strip():
            errors.append(f"cue {i} is empty")
        if c["end"] <= c["start"]:
            errors.append(f"cue {i} has non-positive duration")
        if c["start"] < prev_end - 1e-3:
            errors.append(f"cue {i} overlaps the previous cue")
        prev_end = c["end"]
        lines = c["text"].split("\n")
        if len(lines) > 2 or any(len(x) > 42 for x in lines):
            warnings.append(f"cue {i} exceeds 2 lines / 42 chars")
        if not 1.0 <= c["end"] - c["start"] <= 3.8:
            warnings.append(f"cue {i} duration {c['end'] - c['start']:.1f}s outside 1.5-3.5s guideline")
    if abs(cues[-1]["end"] - speech_end) > 0.55:
        errors.append(f"last cue ends at {cues[-1]['end']:.1f}s but speech ends at {speech_end:.1f}s (sync > 0.5s)")
    if cues[-1]["end"] > total + 0.5:
        errors.append("captions run past the end of the video")
    return {"valid": not errors, "errors": errors[:6], "warnings": warnings[:6], "cues": len(cues),
            "last_end": cues[-1]["end"]}


# ------------------------------------------------------------------ main
def evaluate(video: str, srt_en: str, script: dict, voice: dict, cfg: dict, work_dir: Path) -> dict:
    q, v = cfg["quality"], cfg["video"]
    info = probe(video)
    frames = extract_frames(video, Path(work_dir) / "gate_frames", info["duration"])
    lufs = measure_lufs(video)
    srt = validate_srt(srt_en, voice["speech_end"], info["duration"])
    zone = band_edge_fraction(frames[3:] or frames, *v["clean_zone_y"])
    metrics = {"duration_s": round(info["duration"], 2), "resolution": f"{info['width']}x{info['height']}",
               "fps": round(info["fps"], 1), "integrated_lufs": lufs, "scene_count": len(script["scenes"]),
               "word_count": script["word_count"], "srt": srt, "clean_zone_edge_fraction": round(zone, 4),
               "tts_engine": voice.get("engine")}
    prompt = (f"METRICS: {json.dumps(metrics)}\n\nSCRIPT SCENES (narration + visual directive):\n"
              f"{json.dumps([{k: s.get(k) for k in ('id', 'narration', 'badge', 'visual_type', 'card')} for s in script['scenes']], ensure_ascii=False)}\n\n"
              f"ENGLISH .SRT:\n{Path(srt_en).read_text(encoding='utf-8')}\n\n"
              f"The first 3 attached frames are the opening seconds (0.1s, 1.0s, 2.5s); the next 8 are evenly spaced across the video.")
    data = llm_client.generate_json(prompt, system=state_manager.load_prompts()["viral_quality_gate"],
                                    temperature=0.2, max_tokens=8192, thinking=True, images=frames)
    pillars = {}
    for k in PILLARS:
        p = (data.get("pillars") or {}).get(k, {})
        try:
            score = max(0.0, min(2.0, float(p.get("score", 1.0))))
        except (TypeError, ValueError):
            score = 1.0
        pillars[k] = {"score": round(score, 2), "notes": str(p.get("notes", ""))[:300]}

    notes = list(data.get("critique_notes") or [])
    fix_target = data.get("fix_target") if data.get("fix_target") in ("script", "visuals", "audio") else "script"
    hard_fail = False
    # deterministic deductions (the LLM cannot talk its way past measurements)
    if (info["width"], info["height"]) != (v["width"], v["height"]) or abs(info["fps"] - v["fps"]) > 0.5:
        hard_fail, fix_target = True, "visuals"
        notes.append("Render spec mismatch (must be 1080x1920 @ 60fps).")
    if not (v["min_seconds"] <= info["duration"] <= v["max_seconds"]):
        pillars["visual"]["score"] = max(0.0, pillars["visual"]["score"] - 0.5)
        notes.append(f"Duration {info['duration']:.1f}s is outside {v['min_seconds']}-{v['max_seconds']}s.")
        fix_target = "script"
    if lufs is None or abs(lufs - cfg["audio"]["target_lufs"]) > 2.0:
        pillars["audio_captions"]["score"] = max(0.0, pillars["audio_captions"]["score"] - 0.4)
        notes.append(f"Loudness {lufs} LUFS is off target ({cfg['audio']['target_lufs']}).")
        fix_target = "audio"
    if not srt["valid"]:
        pillars["audio_captions"]["score"] = min(pillars["audio_captions"]["score"], 0.8)
        notes.append("Caption file problems: " + "; ".join(srt["errors"]))
        fix_target = "audio"
    if zone > 0.02:
        pillars["audio_captions"]["score"] = max(0.0, pillars["audio_captions"]["score"] - 0.4)
        notes.append("Visible content/text intrudes into the clean caption zone (y 1150-1550).")
        fix_target = "visuals"

    total = round(sum(p["score"] for p in pillars.values()), 2)
    approved = (total >= q["pass_threshold"]) and not hard_fail
    weakest = min(pillars, key=lambda k: pillars[k]["score"])
    verdict = {"approved": approved, "total_score": total, "pillars": pillars, "weakest_pillar": weakest,
               "fix_target": fix_target, "critique_notes": notes[:8], "metrics": metrics,
               "fix_instructions": (data.get("fix_instructions") or "") + " " + " ".join(notes[:4])}
    log.info("Quality gate: %.2f/10 -> %s (weakest: %s)", total, "APPROVED" if approved else "REJECTED", weakest)
    return verdict
