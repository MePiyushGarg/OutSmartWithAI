"""Agent 4: Voiceover, sound design and multi-language .srt generation."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import llm_client, sfx_generator, state_manager  # noqa: E402

log = logging.getLogger("voice")
SR = sfx_generator.SR
FPS = 60
CJK = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")
LINE_CHARS = {"ja": 20, "zh": 20, "ko": 20}


def quantize(seconds: float, fps: int = FPS) -> float:
    return round(seconds * fps) / fps


def _run(cmd: list[str]) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {r.stderr[-400:]}")


# ------------------------------------------------------------------ TTS
async def _edge(text: str, voice: str, rate: str, pitch: str, out: Path) -> None:
    import edge_tts
    await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(str(out))


def tts_scene(text: str, out_mp3: Path, voice: str, rate: str, pitch: str) -> str:
    """Neural TTS via edge-tts with retries; gTTS as a last resort. Returns the engine used."""
    for i in range(3):
        try:
            asyncio.run(_edge(text, voice, rate, pitch, out_mp3))
            if out_mp3.exists() and out_mp3.stat().st_size > 1000:
                return "edge-tts"
        except Exception as e:  # noqa: BLE001
            log.warning("edge-tts attempt %d failed: %s", i + 1, str(e)[:100])
            time.sleep(2 * (i + 1))
    from gtts import gTTS
    gTTS(text, lang="en", tld="com").save(str(out_mp3))
    return "gtts"


def trim_to_wav(src: Path, dst: Path) -> None:
    """Strip leading/trailing silence only (never mid-sentence pauses); output 48 kHz mono 16-bit."""
    af = ("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.02,areverse,"
          "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05,areverse")
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-af", af,
          "-ar", str(SR), "-ac", "1", "-c:a", "pcm_s16le", str(dst)])


def loudnorm(src: Path, dst: Path, target: float) -> None:
    """Two-pass EBU R128 normalization to `target` LUFS."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src), "-af",
                        f"loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
                       capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr, re.S)
    try:
        j = json.loads(m.group(0))
        float(j["input_i"])
        af = (f"loudnorm=I={target}:TP=-1.5:LRA=11:measured_I={j['input_i']}:measured_TP={j['input_tp']}:"
              f"measured_LRA={j['input_lra']}:measured_thresh={j['input_thresh']}:offset={j['target_offset']}:linear=true")
    except (AttributeError, ValueError, KeyError, TypeError):
        af = f"loudnorm=I={target}:TP=-1.5:LRA=11"
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-af", af,
          "-ar", str(SR), "-ac", "1", "-c:a", "pcm_s16le", str(dst)])


def synthesize(script: dict, out_dir: Path, cfg: dict, variant: int = 0) -> dict:
    """Per-scene TTS -> exact scene durations -> normalized voice -> voice+SFX mix.
    `variant` rotates voice/rate when the Quality Gate asks for an audio fix."""
    a, v = cfg["audio"], cfg["video"]
    voice = a["voices"][variant % len(a["voices"])]
    rate = a["rate"] if variant < 2 else "+0%"
    lead = a["scene_lead_in_seconds"]
    out_dir = Path(out_dir)
    tts_dir = out_dir / "tts"
    tts_dir.mkdir(parents=True, exist_ok=True)
    scenes = script["scenes"]
    clips, engine = [], "edge-tts"
    for s in scenes:
        mp3, wav = tts_dir / f"s{s['id']:02d}.mp3", tts_dir / f"s{s['id']:02d}.wav"
        engine = tts_scene(s["narration"], mp3, voice, rate, a["pitch"])
        trim_to_wav(mp3, wav)
        clips.append(sfx_generator.read_wav(wav))
    raw = [len(x) / SR for x in clips]

    durations, issues = [], []
    for s, r in zip(scenes, raw):
        d = quantize(max(v["min_scene_seconds"], lead + r + 0.12))
        durations.append(d)
        if d > v["max_scene_seconds"] + 1e-6:
            issues.append(f"Scene {s['id']} narration needs {r:.1f}s of speech (max about 3.3s). Shorten it to 6-8 words: \"{s['narration']}\"")
    total = quantize(sum(durations))
    if total < v["min_seconds"]:
        issues.append(f"Total runtime is {total:.1f}s but must be at least {v['min_seconds']}s. Use 12 scenes and 8-9 words per scene.")
    if total > v["max_seconds"]:
        issues.append(f"Total runtime is {total:.1f}s but must be at most {v['max_seconds']}s. Cut words or scenes.")
    hard_ok = max(durations) <= 4.0 and (v["min_seconds"] - 2) <= total <= (v["max_seconds"] + 1)

    track = np.zeros(int(round(total * SR)), dtype=np.float32)
    starts, t = [], 0.0
    for x, d in zip(clips, durations):
        s0 = int(round(t * SR)) + int(lead * SR)
        e = min(len(track), s0 + len(x))
        track[s0:e] = x[: e - s0]
        starts.append(round(t, 4))
        t += d
    raw_wav, voice_wav, mixed_wav = out_dir / "voice_raw.wav", out_dir / "voice.wav", out_dir / "voice_sfx_mix.wav"
    sfx_generator.write_wav(raw_wav, track)
    loudnorm(raw_wav, voice_wav, a["target_lufs"])
    voice_arr = sfx_generator.read_wav(voice_wav)

    events = [(0.0, "bass")]
    for s, st in zip(scenes, starts):
        if st > 0:
            events.append((max(0.0, st - 0.06), "whoosh"))
        if s.get("badge"):
            events.append((st + 0.12, "click"))
        elif st > 0:
            events.append((st + 0.1, "pop"))
    sfx = sfx_generator.render_track(events, total, a["sfx_db"])
    n = min(len(voice_arr), len(sfx))
    mix = voice_arr.copy()
    mix[:n] += sfx[:n]
    sfx_generator.write_wav(mixed_wav, np.clip(mix, -1.0, 1.0))

    return {"voice": voice, "rate": rate, "engine": engine, "voice_path": str(voice_wav),
            "audio_path": str(mixed_wav), "scene_durations": durations, "scene_starts": starts,
            "raw_speech": [round(r, 3) for r in raw], "total_duration": total,
            "speech_end": round(starts[-1] + lead + raw[-1], 3), "timing_issues": issues,
            "hard_ok": hard_ok, "sfx_events": len(events)}


# ------------------------------------------------------------------ SRT
def fmt_ts(sec: float) -> str:
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_ts(ts: str) -> float:
    h, m, rest = ts.strip().split(":")
    s, ms = rest.replace(".", ",").split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def wrap_lines(text: str, max_chars: int = 42, max_lines: int = 2) -> str:
    text = " ".join(text.split())
    if len(text) <= max_chars:
        return text
    if " " not in text or CJK.search(text):
        n = min(max_lines, math.ceil(len(text) / max_chars))
        size = math.ceil(len(text) / n)
        return "\n".join(text[i:i + size] for i in range(0, len(text), size))
    words, best = text.split(" "), None
    for k in range(1, len(words)):
        a, b = " ".join(words[:k]), " ".join(words[k:])
        score = max(len(a), len(b))
        if best is None or score < best[0]:
            best = (score, a, b)
    return f"{best[1]}\n{best[2]}"


def words_to_cues(words: list[dict], max_chars: int = 42, max_lines: int = 2,
                  min_dur: float = 1.5, max_dur: float = 3.5) -> list[dict]:
    """Group word timestamps into broadcast-style cues (<=2 lines, <=42 chars/line, 1.5-3.5 s)."""
    limit = max_chars * max_lines
    txt = lambda g: " ".join(w["word"] for w in g)  # noqa: E731
    groups, cur = [], []
    for w in words:
        if not w["word"]:
            continue
        if cur:
            dur, prev = cur[-1]["end"] - cur[0]["start"], cur[-1]["word"]
            gap = w["start"] - cur[-1]["end"]
            if (len(txt(cur)) + 1 + len(w["word"]) > limit or w["end"] - cur[0]["start"] > max_dur
                    or (prev[-1:] in ".!?" and dur >= 1.0) or (gap > 0.6 and dur >= 1.0)
                    or (prev[-1:] in ",;:" and dur >= 2.0 and len(txt(cur)) >= 28)):
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    cues = [{"start": g[0]["start"], "end": g[-1]["end"], "text": txt(g)} for g in groups]

    merged: list[dict] = []  # fold very short cues into a neighbour
    for c in cues:
        tiny = (c["end"] - c["start"]) < 0.9 or len(c["text"].split()) <= 2  # avoid orphan one/two-word cues
        if merged and tiny and len(merged[-1]["text"]) + 1 + len(c["text"]) <= limit \
                and c["end"] - merged[-1]["start"] <= max_dur + 0.7:
            merged[-1]["end"], merged[-1]["text"] = c["end"], merged[-1]["text"] + " " + c["text"]
        else:
            merged.append(c)
    cues = merged
    for i, c in enumerate(cues):  # stretch short cues into the silence that follows them
        nxt = cues[i + 1]["start"] - 0.03 if i + 1 < len(cues) else c["end"] + min_dur
        c["end"] = max(c["end"], min(c["start"] + min_dur, nxt, c["start"] + max_dur))
    for i in range(len(cues) - 1):
        if cues[i]["end"] > cues[i + 1]["start"] - 0.02:
            cues[i]["end"] = max(cues[i]["start"] + 0.3, cues[i + 1]["start"] - 0.02)
    for c in cues:
        c["text"] = wrap_lines(c["text"], max_chars, max_lines)
    return cues


def cues_to_srt(cues: list[dict]) -> str:
    return "\n".join(f"{i}\n{fmt_ts(c['start'])} --> {fmt_ts(c['end'])}\n{c['text']}\n" for i, c in enumerate(cues, 1))


def parse_srt(text: str) -> list[dict]:
    cues = []
    for block in re.split(r"\n\s*\n", text.strip().replace("\r\n", "\n")):
        lines = block.split("\n")
        if len(lines) < 2:
            continue
        m = re.match(r"(\d+:\d+:\d+[,.]\d+)\s*-->\s*(\d+:\d+:\d+[,.]\d+)", lines[1] if lines[0].strip().isdigit() else lines[0])
        if not m:
            continue
        body = lines[2:] if lines[0].strip().isdigit() else lines[1:]
        cues.append({"start": parse_ts(m.group(1)), "end": parse_ts(m.group(2)), "text": "\n".join(body).strip()})
    return cues


# ------------------------------------------------------------------ word timestamps
def whisper_words(voice_path: str, script_text: str, cfg: dict) -> list[dict] | None:
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel(cfg["audio"]["whisper_model"], device="cpu", compute_type="int8")
        segs, _ = model.transcribe(voice_path, language="en", word_timestamps=True, beam_size=5,
                                   initial_prompt=script_text[:800], condition_on_previous_text=False)
        words = [{"word": w.word.strip(), "start": float(w.start), "end": float(w.end)}
                 for s in segs for w in (s.words or [])]
        return words if len(words) >= 20 else None
    except Exception as e:  # noqa: BLE001
        log.warning("faster-whisper unavailable (%s); using script-based timings", str(e)[:120])
        return None


def script_words(script: dict, voice: dict, lead: float) -> list[dict]:
    """Fallback word timings: spread each scene's words across its measured speech window."""
    out = []
    for s, st, r in zip(script["scenes"], voice["scene_starts"], voice["raw_speech"]):
        toks = s["narration"].split()
        step = r / max(len(toks), 1)
        for i, tk in enumerate(toks):
            out.append({"word": tk, "start": st + lead + i * step, "end": st + lead + (i + 1) * step})
    return out


# ------------------------------------------------------------------ translation
def translate_cues(cues: list[dict], langs: list[str]) -> dict[str, list[str]]:
    system = state_manager.load_prompts()["voice_audio"]
    texts = [c["text"].replace("\n", " ") for c in cues]
    out: dict[str, list[str]] = {}

    def ask(targets: list[str]) -> None:
        data = llm_client.generate_json(
            f"LANGUAGES: {targets}\nENGLISH CUES ({len(texts)}):\n{json.dumps(texts, ensure_ascii=False)}",
            system=system, temperature=0.2, max_tokens=8192)
        for lg in targets:
            arr = data.get(lg) if isinstance(data, dict) else None
            if isinstance(arr, list) and len(arr) == len(texts):
                out[lg] = [str(x) for x in arr]

    try:
        ask(langs)
    except Exception as e:  # noqa: BLE001
        log.warning("Batch translation failed: %s", str(e)[:120])
    for lg in [x for x in langs if x not in out]:
        try:
            ask([lg])
        except Exception as e:  # noqa: BLE001
            log.warning("Translation to %s failed: %s", lg, str(e)[:100])
    return out


def build_captions(script: dict, voice: dict, out_dir: Path, cfg: dict) -> dict:
    """Write output/captions_en.srt (+ translated tracks). Returns {lang: path}."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    lead = cfg["audio"]["scene_lead_in_seconds"]
    words = whisper_words(voice["voice_path"], script["full_narration"], cfg) or script_words(script, voice, lead)
    cues = words_to_cues(words)
    total = voice["total_duration"]
    for c in cues:
        c["start"], c["end"] = min(c["start"], total - 0.1), min(c["end"], total)
    if cues:  # keep captions within +/-0.5 s of the end of speech
        cues[-1]["end"] = max(cues[-1]["start"] + 0.3, min(cues[-1]["end"], voice["speech_end"] + 0.4))
    paths = {"en": out_dir / "captions_en.srt"}
    paths["en"].write_text(cues_to_srt(cues), encoding="utf-8")
    langs = cfg["languages"]["caption_languages"]
    for lg, arr in translate_cues(cues, langs).items():
        lc = [{**c, "text": wrap_lines(t, LINE_CHARS.get(lg, 42))} for c, t in zip(cues, arr)]
        paths[lg] = out_dir / f"captions_{lg}.srt"
        paths[lg].write_text(cues_to_srt(lc), encoding="utf-8")
    log.info("Captions written for: %s (%d cues)", list(paths), len(cues))
    return {k: str(p) for k, p in paths.items()}
