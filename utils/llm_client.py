"""Unified LLM wrapper: Gemini 2.5 Flash (primary) with Groq free-tier fallback."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("llm")

# Tried in order; the first model that works for your API key is used for the whole run.
# Set the GEMINI_MODEL environment variable to force a specific model.
GEMINI_MODELS = [m for m in (os.getenv("GEMINI_MODEL"), "gemini-3.5-flash-lite", "gemini-3.5-flash",
                             "gemini-3.1-flash-lite", "gemini-2.5-flash") if m]
_working_model: str | None = None
GEMINI_EMBED_MODEL = os.getenv("GEMINI_EMBED_MODEL", "gemini-embedding-001")
GROQ_TEXT_MODEL = os.getenv("GROQ_TEXT_MODEL", "llama-3.3-70b-versatile")
GROQ_VISION_MODEL = os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct")
MIN_INTERVAL = float(os.getenv("LLM_MIN_INTERVAL_SEC", "4.5"))  # keeps us under the free-tier RPM

_lock = threading.Lock()
_last_call = 0.0


class LLMError(RuntimeError):
    pass


def _throttle() -> None:
    global _last_call
    with _lock:
        wait = MIN_INTERVAL - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()


def extract_json(text: str) -> Any:
    """Parse JSON from model output, tolerating code fences and stray prose."""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.I).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(t):
        if ch in "{[":
            try:
                obj, _ = dec.raw_decode(t[i:])
                return obj
            except json.JSONDecodeError:
                continue
    raise LLMError("No valid JSON found in model output")


def _mime(path: str | Path) -> str:
    return "image/png" if str(path).lower().endswith(".png") else "image/jpeg"


def _retry(fn, attempts: int = 4):
    delay = 6.0
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            transient = any(k in msg for k in (
                "429", "rate", "quota", "503", "500", "502", "504", "unavailable",
                "overloaded", "deadline", "timeout", "timed out", "resource_exhausted", "temporarily"))
            if i == attempts - 1 or not transient:
                raise
            log.warning("LLM transient error (%s). Retrying in %.0fs", str(e)[:120], delay)
            time.sleep(delay)
            delay = min(delay * 2, 60)


# ------------------------------------------------------------------ Gemini
def _thinking_cfg(model: str, thinking: bool, types):
    """Gemini 2.5 uses thinking_budget; Gemini 3.x uses thinking_level (thinking_budget is no longer supported)."""
    try:
        if model.startswith("gemini-2.5"):
            return None if thinking else types.ThinkingConfig(thinking_budget=0)
        return types.ThinkingConfig(thinking_level="HIGH") if thinking else None  # 3.x default level is fine for JSON tasks
    except Exception:  # noqa: BLE001  (older SDKs without thinking_level)
        return None


def _gemini_call(model, prompt, system, images, json_mode, temperature, max_tokens, thinking):
    from google import genai
    from google.genai import types

    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise LLMError("GEMINI_API_KEY is not set")
    client = genai.Client(api_key=key)
    parts = [types.Part.from_bytes(data=Path(p).read_bytes(), mime_type=_mime(p)) for p in (images or [])]
    parts.append(types.Part.from_text(text=prompt))
    cfg: dict[str, Any] = dict(system_instruction=system, temperature=temperature, max_output_tokens=max_tokens)
    if json_mode:
        cfg["response_mime_type"] = "application/json"
    tc = _thinking_cfg(model, thinking, types)
    for use_thinking_cfg in ((True, False) if tc is not None else (False,)):
        c = dict(cfg)
        if use_thinking_cfg:
            c["thinking_config"] = tc
        _throttle()
        try:
            resp = client.models.generate_content(model=model, contents=parts,
                                                  config=types.GenerateContentConfig(**c))
            break
        except Exception as e:  # noqa: BLE001
            if use_thinking_cfg and "thinking" in str(e).lower():
                log.warning("Model %s rejected the thinking config; retrying without it", model)
                continue
            raise
    text = resp.text
    if not text:
        raise LLMError("Gemini returned an empty response")
    return text


def _gemini_generate(prompt, system, images, json_mode, temperature, max_tokens, thinking):
    """Try each candidate model until one works for this API key (Google retires models for new keys)."""
    global _working_model
    candidates = [_working_model] if _working_model else GEMINI_MODELS
    last: Exception | None = None
    for i, model in enumerate(candidates):
        try:
            text = _gemini_call(model, prompt, system, images, json_mode, temperature, max_tokens, thinking)
            _working_model = model
            return text
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            unavailable = any(k in msg for k in ("404", "not_found", "not found", "no longer available", "limit: 0"))
            if unavailable and i < len(candidates) - 1:
                log.warning("Gemini model %s is not available for this key; trying the next one", model)
                last = e
                continue
            raise
    raise last or LLMError("No Gemini model available")


# ------------------------------------------------------------------ Groq
def _groq_generate(prompt, system, images, json_mode, temperature, max_tokens):
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise LLMError("GROQ_API_KEY is not set")
    content: Any = prompt
    model = GROQ_TEXT_MODEL
    if images:
        model = GROQ_VISION_MODEL
        content = [{"type": "text", "text": prompt}]
        for p in list(images)[:5]:  # Groq vision accepts a handful of images per request
            b64 = base64.b64encode(Path(p).read_bytes()).decode()
            content.append({"type": "image_url", "image_url": {"url": f"data:{_mime(p)};base64,{b64}"}})
    sys_msg = (system or "") + ("\nRespond with a single valid JSON object only." if json_mode else "")
    body: dict[str, Any] = {
        "model": model, "temperature": temperature, "max_tokens": min(max_tokens, 8000),
        "messages": [{"role": "system", "content": sys_msg}, {"role": "user", "content": content}],
    }
    if json_mode and not images:
        body["response_format"] = {"type": "json_object"}
    r = requests.post("https://api.groq.com/openai/v1/chat/completions",
                      headers={"Authorization": f"Bearer {key}"}, json=body, timeout=120)
    if r.status_code >= 400:
        raise LLMError(f"Groq HTTP {r.status_code}: {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"]


# ------------------------------------------------------------------ public API
def generate_text(prompt: str, system: str | None = None, temperature: float = 0.7,
                  max_tokens: int = 4096, thinking: bool = False, images=None,
                  json_mode: bool = False) -> str:
    max_tokens = max(max_tokens, 16384) if thinking else max_tokens
    errors = []
    if os.getenv("GEMINI_API_KEY"):
        try:
            return _retry(lambda: _gemini_generate(prompt, system, images, json_mode,
                                                   temperature, max_tokens, thinking))
        except Exception as e:  # noqa: BLE001
            errors.append(f"gemini: {e}")
            log.warning("Gemini failed (%s); trying Groq fallback", str(e)[:150])
    if os.getenv("GROQ_API_KEY"):
        try:
            return _retry(lambda: _groq_generate(prompt, system, images, json_mode,
                                                 temperature, max_tokens), attempts=3)
        except Exception as e:  # noqa: BLE001
            errors.append(f"groq: {e}")
    raise LLMError("All LLM providers failed or no API key set. " + " | ".join(errors))


def generate_json(prompt: str, system: str | None = None, temperature: float = 0.6,
                  max_tokens: int = 8192, thinking: bool = False, images=None, retries: int = 2) -> Any:
    last: Exception | None = None
    p = prompt
    for _ in range(retries + 1):
        text = generate_text(p, system, temperature, max_tokens, thinking, images, json_mode=True)
        try:
            return extract_json(text)
        except LLMError as e:
            last = e
            p = prompt + "\n\nYour previous reply was not valid JSON. Reply again with ONLY valid JSON."
    raise LLMError(f"Could not get valid JSON: {last}")


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """Gemini embeddings for semantic de-duplication. Returns None if unavailable."""
    key = os.getenv("GEMINI_API_KEY")
    if not key or not texts:
        return None
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=key)
        out: list[list[float]] = []
        for i in range(0, len(texts), 90):
            _throttle()
            res = client.models.embed_content(
                model=GEMINI_EMBED_MODEL, contents=texts[i:i + 90],
                config=types.EmbedContentConfig(task_type="SEMANTIC_SIMILARITY"))
            out.extend([list(e.values) for e in res.embeddings])
        return out if len(out) == len(texts) else None
    except Exception as e:  # noqa: BLE001
        log.warning("Embeddings unavailable (%s); using lexical similarity", str(e)[:120])
        return None
