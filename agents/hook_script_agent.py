"""Agent 2: Viral Hook & Script Architect. Writes a scene-by-scene, loop-ready Short script."""
from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import llm_client, state_manager  # noqa: E402

log = logging.getLogger("script")
VISUAL_TYPES = {"title", "stat", "terminal", "split", "nodes", "compare", "web"}
MOTIONS = ["in", "out", "pan_left", "pan_right"]
BADGES = {"", "STEP 1", "STEP 2", "STEP 3"}


def word_count(s: str) -> int:
    return len(re.findall(r"\S+", s))


def validate_script(script: dict, cfg: dict) -> list[str]:
    v = cfg["video"]
    problems = []
    scenes = script.get("scenes") or []
    if not (v["min_scenes"] <= len(scenes) <= v["max_scenes"]):
        problems.append(f"Scene count is {len(scenes)}; it must be {v['min_scenes']}-{v['max_scenes']} (12 is ideal).")
    total = 0
    for s in scenes:
        n = word_count(s.get("narration", ""))
        total += n
        if n < 4 or n > 10 or len(s.get("narration", "")) > 66:
            problems.append(f"Scene {s.get('id')}: narration has {n} words / {len(s.get('narration', ''))} chars; keep 6-9 words, max 60 chars.")
        if s.get("visual_type") not in VISUAL_TYPES:
            problems.append(f"Scene {s.get('id')}: invalid visual_type {s.get('visual_type')!r}.")
    if scenes and not (92 <= total <= 125):
        problems.append(f"Total narration is {total} words; it must be 100-120.")
    return problems[:8]


def normalize(script: dict, brief: dict, cfg: dict) -> dict:
    scenes = (script.get("scenes") or [])[: cfg["video"]["max_scenes"]]
    for i, s in enumerate(scenes, 1):
        s["id"] = i
        s["narration"] = re.sub(r"\s+", " ", str(s.get("narration", ""))).strip()
        if s.get("visual_type") not in VISUAL_TYPES:
            s["visual_type"] = "title"
        s["badge"] = s.get("badge") if s.get("badge") in BADGES else ""
        s["motion"] = s.get("motion") if s.get("motion") in MOTIONS else MOTIONS[i % 4]
        s["card"] = s.get("card") if isinstance(s.get("card"), dict) else {}
        if s["visual_type"] == "web" and not s["card"].get("url"):
            s["card"]["url"] = brief.get("tool_url", "")
        s.setdefault("phase", "")
        s.setdefault("highlight", None)
    script["scenes"] = scenes
    script["full_narration"] = " ".join(s["narration"] for s in scenes)
    script["word_count"] = word_count(script["full_narration"])
    script["hook_line"] = scenes[0]["narration"] if scenes else ""
    return script


def write_script(brief: dict, cfg: dict | None = None, critique: str | None = None,
                 previous: dict | None = None) -> dict:
    cfg = cfg or state_manager.load_config()
    system = state_manager.load_prompts()["hook_script"]
    brief_view = {k: v for k, v in brief.items() if k != "grounding"}
    prompt = (f"BRIEF:\n{json.dumps(brief_view, ensure_ascii=False)}\n\n"
              f"GROUNDING TEXT FROM THE OFFICIAL SITE (facts you may rely on):\n{brief.get('grounding') or '(none available)'}\n")
    if previous and critique:
        prompt += f"\nPREVIOUS SCRIPT:\n{json.dumps({'scenes': previous['scenes']}, ensure_ascii=False)}\n"
    if critique:
        prompt += f"\nCRITIQUE TO FIX (apply exactly):\n{critique}\n"
    feedback = ""
    last: dict | None = None
    for attempt in range(3):
        data = llm_client.generate_json(prompt + feedback, system=system, temperature=0.8, max_tokens=8192)
        if not isinstance(data, dict) or not data.get("scenes"):
            feedback = "\nYour reply did not contain a scenes array. Follow the JSON format exactly."
            continue
        last = normalize(data, brief, cfg)
        problems = validate_script(last, cfg)
        if not problems:
            log.info("Script OK: %d scenes, %d words", len(last["scenes"]), last["word_count"])
            return last
        log.info("Script problems (attempt %d): %s", attempt + 1, problems)
        feedback = "\nFIX THESE PROBLEMS FROM YOUR LAST ATTEMPT:\n- " + "\n- ".join(problems)
    if last and len(last["scenes"]) >= cfg["video"]["min_scenes"]:
        log.warning("Accepting script with minor validation problems")
        return last
    raise RuntimeError("Script agent could not produce a valid script")
