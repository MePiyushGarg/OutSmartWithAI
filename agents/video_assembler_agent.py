"""Agent 5: Clean FFmpeg 9:16 assembly. No burned-in subtitles; only a 4px top progress bar."""
from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import state_manager  # noqa: E402

log = logging.getLogger("assembler")


def probe(path: str | Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {r.stderr[-200:]}")
    j = json.loads(r.stdout)
    v = next((s for s in j["streams"] if s["codec_type"] == "video"), {})
    a = next((s for s in j["streams"] if s["codec_type"] == "audio"), {})
    num, den = (v.get("avg_frame_rate") or "0/1").split("/")
    return {"width": v.get("width"), "height": v.get("height"), "fps": float(num) / float(den or 1),
            "duration": float(j["format"].get("duration", 0)), "vcodec": v.get("codec_name"),
            "acodec": a.get("codec_name"), "pix_fmt": v.get("pix_fmt"), "size_mb": float(j["format"].get("size", 0)) / 1e6,
            "audio_bitrate": int(a.get("bit_rate", 0) or 0)}


def assemble(clips: list[str], audio_path: str, total_seconds: float, out_path: str | Path, cfg: dict) -> dict:
    v = cfg["video"]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    list_file = out_path.parent / "concat_list.txt"
    list_file.write_text("".join(f"file '{Path(c).resolve()}'\n" for c in clips), encoding="utf-8")
    bar = (f"color=c={v['accent_color']}:s={v['width']}x4:r={v['fps']}:d={total_seconds:.3f}[bar];"
           f"[0:v]format=yuv420p[base];[base][bar]overlay=x='-w+w*t/{total_seconds:.3f}':y=0:shortest=1[v]")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(list_file),
           "-i", str(audio_path), "-filter_complex", bar, "-map", "[v]", "-map", "1:a",
           "-c:v", "libx264", "-preset", "medium", "-crf", str(v["crf"]), "-pix_fmt", "yuv420p", "-profile:v", "high",
           "-r", str(v["fps"]), "-c:a", "aac", "-b:a", v["audio_bitrate"], "-ar", "48000", "-ac", "2",
           "-movflags", "+faststart", "-t", f"{total_seconds:.3f}", str(out_path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"FFmpeg assembly failed: {r.stderr[-600:]}")
    info = probe(out_path)
    if (info["width"], info["height"]) != (v["width"], v["height"]) or abs(info["fps"] - v["fps"]) > 0.5:
        raise RuntimeError(f"Render spec mismatch: {info}")
    log.info("Rendered %s: %.1fs, %dx%d @ %.0ffps, %.1f MB", out_path.name, info["duration"],
             info["width"], info["height"], info["fps"], info["size_mb"])
    return info
