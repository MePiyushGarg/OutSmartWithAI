"""Agent 1: Demand & Trend Research. YouTube outlier scan + HN + GitHub Trending + Google Trends + vidIQ."""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import llm_client, state_manager  # noqa: E402
from utils.youtube_auth import build_youtube_public  # noqa: E402

log = logging.getLogger("research")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
AI_RE = re.compile(
    r"\b(ai|a\.i\.|gpt|chatgpt|openai|claude|gemini|llm|llms|copilot|agent|agents|automation|automate|workflow|"
    r"n8n|zapier|cursor|notion|obsidian|ollama|whisper|midjourney|perplexity|mcp|rag|open[- ]source|no[- ]code|"
    r"extension|transcri\w+|summariz\w+)\b", re.I)


# ------------------------------------------------------------------ sources
def youtube_outlier_scan(cfg: dict) -> list[dict]:
    c = cfg["research"]["youtube"]
    yt = build_youtube_public()
    if not c.get("enabled") or yt is None:
        log.info("YouTube outlier scan skipped (disabled or no YOUTUBE_API_KEY)")
        return []
    after = (datetime.now(timezone.utc) - timedelta(days=c["lookback_days"])).strftime("%Y-%m-%dT%H:%M:%SZ")
    ids: list[str] = []
    for q in c["queries"][: c["max_queries"]]:
        try:
            r = yt.search().list(part="snippet", q=q, type="video", order="viewCount", publishedAfter=after,
                                 regionCode=cfg["niche"]["region_code"],
                                 relevanceLanguage=cfg["niche"]["relevance_language"],
                                 videoDuration="short", maxResults=15).execute()
            ids += [i["id"]["videoId"] for i in r.get("items", [])]
        except Exception as e:  # noqa: BLE001
            log.warning("search.list failed for %r: %s", q, str(e)[:120])
    ids = list(dict.fromkeys(ids))[:50]
    if not ids:
        return []
    try:
        vids = yt.videos().list(part="snippet,statistics", id=",".join(ids)).execute().get("items", [])
        ch_ids = list({v["snippet"]["channelId"] for v in vids})[:50]
        subs = {}
        for ch in yt.channels().list(part="statistics", id=",".join(ch_ids)).execute().get("items", []):
            subs[ch["id"]] = int(ch["statistics"].get("subscriberCount", 0) or 0)
    except Exception as e:  # noqa: BLE001
        log.warning("YouTube stats failed: %s", str(e)[:120])
        return []
    out = []
    for v in vids:
        views = int(v["statistics"].get("viewCount", 0) or 0)
        mult = views / max(subs.get(v["snippet"]["channelId"], 0), 1000)
        if mult >= c["outlier_threshold"]:
            out.append({"source": "youtube_outlier", "title": v["snippet"]["title"],
                        "channel": v["snippet"]["channelTitle"], "views": views,
                        "outlier_multiplier": round(mult, 1), "video_id": v["id"]})
    out.sort(key=lambda x: -x["outlier_multiplier"])
    return out[:15]


def hacker_news_pulse(cfg: dict) -> list[dict]:
    c = cfg["research"]["hacker_news"]
    if not c.get("enabled"):
        return []
    since = int(time.time()) - c["lookback_days"] * 86400
    out, seen = [], set()
    for q in ("AI", "LLM", "automation"):
        try:
            r = requests.get("https://hn.algolia.com/api/v1/search_by_date", timeout=20, params={
                "tags": "show_hn", "query": q, "hitsPerPage": 40, "numericFilters": f"created_at_i>{since}"})
            for h in r.json().get("hits", []):
                title = h.get("title") or ""
                if h["objectID"] in seen or (h.get("points") or 0) < c["min_points"] or not AI_RE.search(title):
                    continue
                seen.add(h["objectID"])
                out.append({"source": "hacker_news", "title": title, "points": h.get("points"),
                            "url": h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"})
        except Exception as e:  # noqa: BLE001
            log.warning("HN query %r failed: %s", q, str(e)[:100])
    out.sort(key=lambda x: -(x["points"] or 0))
    return out[:15]


def github_trending(cfg: dict) -> list[dict]:
    if not cfg["research"]["github_trending"].get("enabled"):
        return []
    try:
        r = requests.get("https://github.com/trending?since=daily", headers=UA, timeout=25)
        soup = BeautifulSoup(r.text, "html.parser")
        out = []
        for art in soup.select("article.Box-row"):
            a = art.select_one("h2 a")
            if not a:
                continue
            repo = re.sub(r"\s+", "", a.get_text())
            desc = (art.select_one("p").get_text(" ", strip=True) if art.select_one("p") else "")
            if not AI_RE.search(f"{repo} {desc}"):
                continue
            stars = art.select_one("span.d-inline-block.float-sm-right")
            out.append({"source": "github_trending", "repo": repo, "description": desc[:200],
                        "stars_today": stars.get_text(" ", strip=True) if stars else "",
                        "url": "https://github.com" + a["href"]})
        return out[:15]
    except Exception as e:  # noqa: BLE001
        log.warning("GitHub Trending failed: %s", str(e)[:100])
        return []


def google_trends(cfg: dict) -> list[dict]:
    if not cfg["research"]["google_trends"].get("enabled"):
        return []
    try:
        r = requests.get(f"https://trends.google.com/trending/rss?geo={cfg['niche']['region_code']}",
                         headers=UA, timeout=20)
        root = ET.fromstring(r.content)
        out = []
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            traffic = next((c.text for c in item if c.tag.endswith("approx_traffic")), "")
            if AI_RE.search(title):
                out.append({"source": "google_trends", "title": title, "traffic": traffic})
        return out[:8]
    except Exception as e:  # noqa: BLE001
        log.warning("Google Trends failed: %s", str(e)[:100])
        return []


# ------------------------------------------------------------------ vidIQ
def _first_num(obj, keys):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, (int, float)):
                return float(v)
        for v in obj.values():
            r = _first_num(v, keys)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _first_num(v, keys)
            if r is not None:
                return r
    return None


def vidiq_validate(keywords: list[str], cfg: dict) -> dict[str, dict]:
    """Credit-saving vidIQ lookups. Never raises; returns {} when unavailable/exhausted."""
    c = cfg["research"]["vidiq"]
    key = os.getenv("VIDIQ_API_KEY")
    if not (c.get("enabled") and key):
        return {}
    budget = min(c["max_credits_per_run"], c["monthly_credit_limit"] - c["safety_reserve"] - state_manager.vidiq_used())
    calls = budget // c["credits_per_call"]
    if calls <= 0:
        log.info("vidIQ credit budget exhausted for this month; using YouTube outlier score only")
        return {}
    results = {}
    for kw in keywords[:calls]:
        try:
            r = requests.get(c["base_url"].rstrip("/") + c["keyword_path"],
                             params={c["keyword_param"]: kw, "country": "US", "language": "en"},
                             headers={"Authorization": f"Bearer {key}"}, timeout=20)
            if r.status_code in (401, 402, 403, 404, 429):
                log.warning("vidIQ returned HTTP %s; falling back to YouTube outlier score", r.status_code)
                break
            r.raise_for_status()
            data = r.json()
            state_manager.vidiq_add(c["credits_per_call"])
            results[kw] = {"volume": _first_num(data, ("search_volume", "volume", "searchVolume", "monthly_searches")),
                           "competition": _first_num(data, ("competition", "competition_score", "competitionScore"))}
        except Exception as e:  # noqa: BLE001
            log.warning("vidIQ call failed (%s); falling back", str(e)[:100])
            break
    return results


def _vidiq_score(v: dict) -> float | None:
    vol, comp = v.get("volume"), v.get("competition")
    if vol is None and comp is None:
        return None
    vol_s = min(100.0, math.log10((vol or 0) + 1) * 20)
    if comp is None:
        return vol_s
    comp = comp * 100 if comp <= 1 else comp
    return vol_s * (1 - min(comp, 100) / 200)  # high competition halves the score at most


# ------------------------------------------------------------------ dedupe
def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _tokens(s: str) -> set[str]:
    stop = {"the", "a", "an", "to", "for", "with", "and", "of", "in", "your", "how", "ai", "tool", "free", "using", "use"}
    return {t for t in _norm(s).split() if t not in stop and len(t) > 2}


def _cos(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _text(b: dict) -> str:
    return f"{b.get('tool_name', '')}: {b.get('topic_title', '')}. {b.get('problem_solved', '')}"


def filter_duplicates(briefs: list[dict], cfg: dict) -> list[dict]:
    d = cfg["research"]["dedupe"]
    ledger = state_manager.load_ledger()["topics"]
    if not ledger:
        return briefs
    cutoff = datetime.now(timezone.utc) - timedelta(days=d["tool_cooldown_days"])
    recent_tools = set()
    for t in ledger:
        try:
            created = datetime.strptime(t.get("created_at", "2000-01-01T00:00:00Z"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            created = cutoff
        if created >= cutoff:
            recent_tools.add(_norm(t.get("tool_name", "")))
    emb = llm_client.embed_texts([_text(b) for b in briefs] + [_text(t) for t in ledger[-150:]])
    keep = []
    for i, b in enumerate(briefs):
        if _norm(b["tool_name"]) in recent_tools:
            log.info("Dropping %s: tool covered recently", b["tool_name"])
            continue
        dup = False
        for j, t in enumerate(ledger[-150:]):
            if emb:
                sim, thr = _cos(emb[i], emb[len(briefs) + j]), d["semantic_threshold"]
            else:
                a, c = _tokens(_text(b)), _tokens(_text(t))
                sim, thr = (len(a & c) / len(a | c) if a | c else 0.0), d["lexical_threshold"]
            if sim >= thr:
                log.info("Dropping %s: %.2f similar to %s", b["tool_name"], sim, t.get("tool_name"))
                dup = True
                break
        if not dup:
            keep.append(b)
    return keep


# ------------------------------------------------------------------ grounding
def ground(url: str) -> tuple[str, str]:
    """Return (final_url, text snippet) for an official tool page; ("", "") if unreachable."""
    if not url.startswith("https://"):
        return "", ""
    try:
        r = requests.get(url, headers=UA, timeout=15, allow_redirects=True)
        if r.status_code >= 400:
            return "", ""
        soup = BeautifulSoup(r.text, "html.parser")
        for t in soup(["script", "style", "noscript", "svg"]):
            t.decompose()
        title = soup.title.get_text(" ", strip=True) if soup.title else ""
        meta = soup.find("meta", attrs={"name": "description"})
        desc = meta.get("content", "") if meta else ""
        body = " ".join(soup.get_text(" ", strip=True).split())[:3000]
        if re.search(r"just a moment|access denied|attention required", title, re.I):
            return r.url, ""
        return r.url, f"{title}. {desc}. {body}"[:3500]
    except Exception as e:  # noqa: BLE001
        log.info("Could not ground %s: %s", url, str(e)[:80])
        return "", ""


# ------------------------------------------------------------------ main entry
def run(cfg: dict | None = None) -> list[dict]:
    """Return ranked, de-duplicated, grounded topic briefs (best first)."""
    cfg = cfg or state_manager.load_config()
    prompts = state_manager.load_prompts()
    signals = {
        "youtube_outliers": youtube_outlier_scan(cfg),
        "hacker_news": hacker_news_pulse(cfg),
        "github_trending": github_trending(cfg),
        "google_trends": google_trends(cfg),
    }
    log.info("Signals: %s", {k: len(v) for k, v in signals.items()})
    ledger = state_manager.load_ledger()["topics"]
    avoid = [t.get("tool_name") for t in ledger[-cfg["research"]["ledger_avoid_list_size"]:]]
    n = cfg["research"]["candidates_to_return"] + 3
    prompt = (
        f"TODAY: {datetime.now(timezone.utc).date()}\nAVOID (already covered): {avoid}\n"
        f"SIGNALS (JSON):\n{json.dumps(signals)[:14000]}\n\n"
        f"Return JSON {{\"candidates\": [...]}} with {n} candidates, best first. Each candidate: "
        '{"topic_title": str, "tool_name": str, "tool_url": str, "problem_solved": str, '
        '"pain_point": "the manual cost in $ or hours", "workflow_steps": [{"step": 1, "action": str, "ui_hint": str}, ...3], '
        '"target_keywords": [5 strings], "demand_score": 0-100, "why_now": str, "source_signals": [str]}. '
        "If the signals are empty or weak, use your own knowledge of widely used, genuinely useful AI tools.")
    data = llm_client.generate_json(prompt, system=prompts["demand_research"], temperature=0.7, max_tokens=8192)
    cands = data.get("candidates", data) if isinstance(data, dict) else data
    briefs = []
    for c in cands:
        try:
            steps = c["workflow_steps"][:3]
            if not (c.get("tool_name") and c.get("topic_title") and len(steps) == 3):
                continue
            c["workflow_steps"] = steps
            c["demand_score"] = float(c.get("demand_score", 50))
            briefs.append(c)
        except (KeyError, TypeError, ValueError):
            continue
    briefs = filter_duplicates(briefs, cfg)
    briefs.sort(key=lambda b: -b["demand_score"])

    # vidIQ validation of the top candidates (credit-saving)
    top = briefs[: cfg["research"]["vidiq"]["validate_top_n"]]
    kws = [(b["target_keywords"][0] if b.get("target_keywords") else b["tool_name"]) for b in top]
    vq = vidiq_validate(kws, cfg)
    for b, kw in zip(top, kws):
        if kw in vq:
            b["vidiq"] = vq[kw]
            s = _vidiq_score(vq[kw])
            if s is not None:
                b["demand_score"] = round(0.6 * b["demand_score"] + 0.4 * s, 1)
    briefs.sort(key=lambda b: -b["demand_score"])
    briefs = briefs[: cfg["research"]["candidates_to_return"]]

    for b in briefs:  # verify the official URL and fetch grounding text
        b["tool_url"], b["grounding"] = ground(b.get("tool_url", ""))
    if not briefs:
        raise RuntimeError("Research produced no usable, non-duplicate topics")
    log.info("Top topics: %s", [(b["tool_name"], b["demand_score"]) for b in briefs])
    return briefs


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    print(json.dumps(run(), indent=2)[:4000])
