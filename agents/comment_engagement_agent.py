"""Agent 8: Autonomous comment engagement. Replies once to every genuine new top-level comment."""
from __future__ import annotations

import json
import logging
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from googleapiclient.errors import HttpError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import llm_client, state_manager  # noqa: E402
from utils.youtube_auth import build_youtube, my_channel_id  # noqa: E402

log = logging.getLogger("comments")
SPAM_RE = re.compile(r"(https?://|www\.|t\.me/|wa\.me/|telegram|whatsapp|crypto|bitcoin|forex|giveaway|airdrop|"
                     r"\bdm me\b|investment|casino|onlyfans|promo\s?sm|click my profile)", re.I)


class QuotaStop(Exception):
    pass


def _is_quota(e: HttpError) -> bool:
    return any(k in str(e) for k in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"))


def public_video_ids(yt, max_videos: int) -> list[str]:
    uploads = yt.channels().list(part="contentDetails", mine=True).execute()["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    ids, token = [], None
    while len(ids) < max_videos:
        r = yt.playlistItems().list(part="contentDetails", playlistId=uploads, maxResults=50, pageToken=token).execute()
        ids += [i["contentDetails"]["videoId"] for i in r.get("items", [])]
        token = r.get("nextPageToken")
        if not token:
            break
    ids = ids[:max_videos]
    public = []
    for i in range(0, len(ids), 50):
        for v in yt.videos().list(part="status", id=",".join(ids[i:i + 50])).execute().get("items", []):
            if v["status"].get("privacyStatus") == "public":
                public.append(v["id"])
    return public


def flush_pending_first_comments(yt, public_ids: set[str], replied: dict) -> None:
    """Post first comments that could not be posted while the video was still private/scheduled."""
    keep = []
    for p in replied["pending_first_comments"]:
        if p["video_id"] not in public_ids:
            keep.append(p)
            continue
        try:
            yt.commentThreads().insert(part="snippet", body={"snippet": {
                "videoId": p["video_id"], "topLevelComment": {"snippet": {"textOriginal": p["text"]}}}}).execute()
            log.info("Posted queued first comment on %s", p["video_id"])
        except HttpError as e:
            if _is_quota(e):
                keep.append(p)
                break
            log.warning("Queued first comment failed on %s: %s", p["video_id"], str(e)[:100])
    replied["pending_first_comments"] = keep


def fetch_new_threads(yt, video_id: str, my_id: str, replied: dict, lookback_days: int) -> list[dict]:
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    out, token, pages = [], None, 0
    while pages < 3:
        try:
            r = yt.commentThreads().list(part="snippet,replies", videoId=video_id, maxResults=100, order="time",
                                         textFormat="plainText", pageToken=token).execute()
        except HttpError as e:
            if _is_quota(e):
                raise QuotaStop() from e
            log.info("Skipping %s comments (%s)", video_id, str(e)[:80])
            return out
        for th in r.get("items", []):
            top = th["snippet"]["topLevelComment"]
            cid, sn = top["id"], top["snippet"]
            if cid in replied["replied"]:
                continue
            published = datetime.fromisoformat(sn["publishedAt"].replace("Z", "+00:00"))
            if published < cutoff:
                return out
            if (sn.get("authorChannelId") or {}).get("value") == my_id:
                continue
            if not th["snippet"].get("canReply", True):
                continue
            existing = (th.get("replies") or {}).get("comments", [])
            if any((c["snippet"].get("authorChannelId") or {}).get("value") == my_id for c in existing):
                replied["replied"][cid] = {"video_id": video_id, "status": "already_replied", "at": state_manager.now_iso()}
                continue
            out.append({"id": cid, "video_id": video_id, "text": (sn.get("textDisplay") or "")[:1000],
                        "author": sn.get("authorDisplayName", "")})
        token = r.get("nextPageToken")
        pages += 1
        if not token:
            break
    return out


def _sanitize_reply(text: str, max_chars: int, allowed_host: str) -> str:
    text = re.sub(r"[*_`#]", "", (text or "")).strip()
    for url in re.findall(r"https?://\S+|www\.\S+", text):
        host = urlparse(url if url.startswith("http") else "https://" + url).netloc.lower().removeprefix("www.")
        if not (allowed_host and host == allowed_host):
            text = text.replace(url, "").strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        cut = text[:max_chars]
        m = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
        text = cut[: m + 1] if m > max_chars * 0.5 else cut.rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return text


def draft_replies(batch: list[dict], cfg: dict) -> dict[str, dict]:
    system = state_manager.load_prompts()["comment_engagement"].replace("MAX_CHARS", str(cfg["comments"]["max_reply_chars"]))
    payload = []
    for c in batch:
        t = state_manager.topic_for_video(c["video_id"]) or {}
        ctx = {"tool": t.get("tool_name"), "topic": t.get("topic_title"), "problem_solved": t.get("problem_solved"),
               "steps": t.get("workflow_steps"), "official_url": t.get("tool_url")}
        payload.append({"id": c["id"], "comment": c["text"], "video_context": ctx})
    data = llm_client.generate_json(json.dumps(payload, ensure_ascii=False), system=system, temperature=0.7, max_tokens=4096)
    results = data.get("results", []) if isinstance(data, dict) else []
    return {str(r.get("id")): r for r in results if isinstance(r, dict)}


def run(cfg: dict | None = None) -> int:
    cfg = cfg or state_manager.load_config()
    cc = cfg["comments"]
    yt = build_youtube()
    my_id = my_channel_id(yt)
    replied = state_manager.load_replied()
    posted = 0
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sent_today = sum(1 for r in replied["replied"].values() if r.get("status") == "replied" and str(r.get("at", "")).startswith(today))
    budget = max(0, min(cc["max_replies_per_run"], cc["max_replies_per_day"] - sent_today))  # protects the daily upload quota
    try:
        videos = public_video_ids(yt, cc["max_videos"])
        flush_pending_first_comments(yt, set(videos), replied)
        pending: list[dict] = []
        for vid in (videos if budget > 0 else []):
            pending += fetch_new_threads(yt, vid, my_id, replied, cc["lookback_days"])
        log.info("%d public videos checked, %d new comments, reply budget %d", len(videos), len(pending), budget)
        pending = pending[: budget * 2]
        for i in range(0, len(pending), cc["batch_size"]):
            batch = pending[i:i + cc["batch_size"]]
            try:
                drafts = draft_replies(batch, cfg)
            except Exception as e:  # noqa: BLE001
                log.warning("LLM drafting failed, will retry next run: %s", str(e)[:120])
                continue
            for c in batch:
                if posted >= budget:
                    break
                d = drafts.get(c["id"])
                if d is None:
                    continue  # not drafted: leave unmarked so the next run retries
                if SPAM_RE.search(c["text"]) or d.get("skip") or d.get("intent") == "spam":
                    replied["replied"][c["id"]] = {"video_id": c["video_id"], "status": "skipped", "at": state_manager.now_iso()}
                    continue
                allowed = urlparse((state_manager.topic_for_video(c["video_id"]) or {}).get("tool_url", "")).netloc.lower().removeprefix("www.")
                reply = _sanitize_reply(d.get("reply", ""), cc["max_reply_chars"], allowed)
                if len(reply) < 2:
                    replied["replied"][c["id"]] = {"video_id": c["video_id"], "status": "skipped", "at": state_manager.now_iso()}
                    continue
                try:
                    yt.comments().insert(part="snippet", body={"snippet": {"parentId": c["id"], "textOriginal": reply}}).execute()
                except HttpError as e:
                    if _is_quota(e):
                        raise QuotaStop() from e
                    log.warning("Reply to %s failed: %s", c["id"], str(e)[:100])
                    replied["replied"][c["id"]] = {"video_id": c["video_id"], "status": "failed", "at": state_manager.now_iso()}
                    continue
                replied["replied"][c["id"]] = {"video_id": c["video_id"], "status": "replied", "language": d.get("language"),
                                               "reply": reply, "at": state_manager.now_iso()}
                posted += 1
                state_manager.save_replied(replied)  # persist after every reply: never answer twice
                time.sleep(random.uniform(*cc["pause_seconds"]))
    except QuotaStop:
        log.warning("YouTube quota reached; stopping early (state is saved)")
    finally:
        state_manager.save_replied(replied)
        state_manager.commit_state(f"chore(state): comment replies ({posted} posted)")
    log.info("Done: %d replies posted", posted)
    return posted


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    run()
