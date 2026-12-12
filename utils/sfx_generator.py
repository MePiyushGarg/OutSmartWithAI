"""Procedural, copyright-free UI sound effects (click, whoosh, pop, bass hit). No audio files needed."""
from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

SR = 48000
_rng = np.random.default_rng(7)


def _norm(x: np.ndarray) -> np.ndarray:
    peak = float(np.max(np.abs(x))) or 1.0
    return (x / peak).astype(np.float32)


def click() -> np.ndarray:
    t = np.arange(int(0.05 * SR)) / SR
    tone = np.sin(2 * np.pi * 1900 * t) * np.exp(-t * 85)
    noise = _rng.standard_normal(len(t)) * np.exp(-t * 170) * 0.4
    return _norm(tone * 0.75 + noise)


def pop() -> np.ndarray:
    t = np.arange(int(0.09 * SR)) / SR
    freq = 700 - 350 * (t / t[-1])
    return _norm(np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t * 38))


def whoosh(dur: float = 0.38) -> np.ndarray:
    n = int(dur * SR)
    noise = _rng.standard_normal(n)
    out = np.zeros(n)
    y = 0.0
    for i in range(n):  # one-pole low-pass whose cutoff sweeps upward
        fc = 350 + 4800 * (i / n)
        a = 1 - np.exp(-2 * np.pi * fc / SR)
        y += a * (noise[i] - y)
        out[i] = y
    env = np.sin(np.pi * np.linspace(0, 1, n)) ** 2
    return _norm(out * env)


def bass_hit(dur: float = 0.45) -> np.ndarray:
    t = np.arange(int(dur * SR)) / SR
    freq = 95 - 50 * (t / t[-1])
    return _norm(np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t * 7))


KINDS = {"click": click, "pop": pop, "whoosh": whoosh, "bass": bass_hit}


def render_track(events: list[tuple[float, str]], total_seconds: float, peak_db: float = -22.0) -> np.ndarray:
    """events = [(time_seconds, kind)]. Returns a float32 mono track peaking at peak_db dBFS."""
    n = int(total_seconds * SR)
    track = np.zeros(n, dtype=np.float32)
    cache: dict[str, np.ndarray] = {}
    for t, kind in events:
        snd = cache.setdefault(kind, KINDS[kind]())
        s = max(0, int(t * SR))
        e = min(n, s + len(snd))
        if e > s:
            track[s:e] += snd[: e - s]
    peak = float(np.max(np.abs(track))) or 1.0
    return (track / peak * (10 ** (peak_db / 20))).astype(np.float32)


def write_wav(path: str | Path, audio: np.ndarray) -> None:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def read_wav(path: str | Path) -> np.ndarray:
    """Read a 16-bit PCM wav (mono or stereo) as a mono float32 array at its native rate."""
    with wave.open(str(path), "rb") as w:
        ch, n = w.getnchannels(), w.getnframes()
        raw = np.frombuffer(w.readframes(n), dtype="<i2").astype(np.float32) / 32768.0
    return raw.reshape(-1, ch).mean(axis=1) if ch > 1 else raw
