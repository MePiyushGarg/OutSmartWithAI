"""Agent 7: Next-day scheduler. Upload (private + publishAt), native .srt tracks, auto-dub language signals, first comment."""
from __future__ import annotations

import logging
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import llm_client, state_manager  # noqa: E402
from utils.youtube_auth import build_youtube  # noqa: E402

log = logging.getLogger("scheduler")
RETRIABLE = {500, 502, 503, 504}


class QuotaError(RuntimeError):
    pass


def next_publish_at(cfg: dict, now: datetime | None = None) -> datetime:
    """Tomorrow (UTC calendar day) at the configured peak Tier-1 slot."""
    now = now or datetime.now(timezone.utc)
    day = (now + timedelta(days=1)).date()
    p = cfg["publishing"]
    slot = p["alt_slot_utc"] if (p.get("rotate_slots") and day.toordinal() % 2) else p["primary_slot_utc"]
    hh, mm = (int(x) for x in slot.split(":"))
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=timezone.utc)


def _fit_title(title: str) -> str:
    base = re.sub(r"#\w+", "", title).strip(" -|:")
    if len(base) > 47:
        base = base[:47].rsplit(" ", 1)[0] if " " in base[:47] else base[:47]
    return f"{base.rstrip(' ,.:;-')} #Shorts"


def _clean_tags(tags: list, brief: dict) -> list[str]:
    out, total = [], 0
    for t in list(tags or []) + list(brief.get("target_keywords") or []) + [brief.get("tool_name", ""), "AI tools", "AI workflow"]:
        t = re.sub(r"[<>#]", "", str(t)).strip()[:30]
        if t and t.lower() not in {x.lower() for x in out} and total + len(t) + 1 <= 450:
            out.append(t)
            total += len(t) + 1
        if len(out) >= 10:
            break
    return out


def generate_metadata(brief: dict, script: dict, cfg: dict) -> dict:
    langs = cfg["languages"]["localization_languages"]
    prompt = (f"BRIEF: {brief.get('tool_name')} - {brief.get('topic_title')}\nPROBLEM: {brief.get('problem_solved')}\n"
              f"TOOL URL: {brief.get('tool_url') or '(none)'}\nSTEPS: {brief.get('workflow_steps')}\n"
              f"NARRATION: {script['full_narration']}\nLANGUAGES: {langs}")
    d = llm_client.generate_json(prompt, system=state_manager.load_prompts()["youtube_scheduler"],
                                 temperature=0.6, max_tokens=8192)
    title = _fit_title(d.get("title") or brief["topic_title"])
    desc = (d.get("description") or brief["problem_solved"]).strip()
    if "#shorts" not in desc.lower():
        desc += "\n\n#Shorts #AI #AITools"
    loc = {}
    for lg in langs:
        item = (d.get("localizations") or {}).get(lg)
        if isinstance(item, dict) and item.get("title") and item.get("description"):
            t = str(item["title"]).strip()[:100]
            loc[lg] = {"title": t, "description": str(item["description"]).strip()[:4900]}
    return {"title": title, "description": desc[:4900], "tags": _clean_tags(d.get("tags"), brief),
            "localizations": loc, "first_comment": str(d.get("first_comment") or "")[:500]}


def _raise_if_quota(e: HttpError) -> None:
    txt = str(e)
    if "quotaExceeded" in txt or "uploadLimitExceeded" in txt or "dailyLimitExceeded" in txt:
        raise QuotaError(f"YouTube quota/limit reached: {txt[:200]}") from e


def upload_video(yt, video_path: str, meta: dict, publish_at: datetime, cfg: dict) -> str:
    lang = cfg["languages"]
    status = {"privacyStatus": "private", "publishAt": publish_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
              "selfDeclaredMadeForKids": bool(cfg["publishing"]["made_for_kids"])}
    if cfg["publishing"].get("declare_synthetic_media"):
        status["containsSyntheticMedia"] = True
    body = {"snippet": {"title": meta["title"], "description": meta["description"], "tags": meta["tags"],
                        "categoryId": cfg["publishing"]["category_id"],
                        "defaultLanguage": lang["default_language"],
                        "defaultAudioLanguage": lang["default_audio_language"]},
            "status": status, "localizations": meta["localizations"]}
    media = MediaFileUpload(video_path, mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status,localizations", body=body, media_body=media)
    resp, retries = None, 0
    while resp is None:
        try:
            _, resp = req.next_chunk()
        except HttpError as e:
            _raise_if_quota(e)
            if e.resp.status in RETRIABLE and retries < 6:
                retries += 1
                time.sleep(2 ** retries)
                continue
            raise
        except (ConnectionError, TimeoutError, OSError) as e:
            if retries >= 6:
                raise
            retries += 1
            log.warning("Upload connection hiccup (%s); retrying", e)
            time.sleep(2 ** retries)
    log.info("Uploaded video %s (private, publishAt %s)", resp["id"], status["publishAt"])
    return resp["id"]


def upload_captions(yt, video_id: str, srt_paths: dict, cfg: dict) -> tuple[list[str], list[str]]:
    """captions().insert for English + priority translations (up to max_caption_tracks)."""
    names = cfg["languages"]["language_names"]
    order = ["en"] + [lg for lg in cfg["languages"]["caption_languages"] if lg in srt_paths]
    order = order[: cfg["languages"]["max_caption_tracks"]]
    done, failed = [], []
    for lg in order:
        for attempt in range(5):
            try:
                yt.captions().insert(
                    part="snippet",
                    body={"snippet": {"videoId": video_id, "language": lg, "name": names.get(lg, lg), "isDraft": False}},
                    media_body=MediaFileUpload(srt_paths[lg], mimetype="application/octet-stream")).execute()
                done.append(lg)
                break
            except HttpError as e:
                _raise_if_quota(e)
                if attempt < 4 and (e.resp.status in RETRIABLE or e.resp.status in (400, 404, 409)):
                    time.sleep(15 * (attempt + 1))  # video may still be processing
                    continue
                log.warning("Caption upload %s failed: %s", lg, str(e)[:160])
                failed.append(lg)
                break
    return done, failed


def post_first_comment(yt, video_id: str, text: str) -> bool:
    if not text:
        return False
    try:
        yt.commentThreads().insert(part="snippet", body={"snippet": {
            "videoId": video_id, "topLevelComment": {"snippet": {"textOriginal": text}}}}).execute()
        return True
    except HttpError as e:
        log.info("First comment not posted yet (%s); queued for the comment agent", str(e)[:100])
        return False


def schedule(brief: dict, script: dict, verdict: dict, captions: dict, video_path: str, cfg: dict) -> dict:
    yt = build_youtube()
    publish_at = next_publish_at(cfg)
    meta = generate_metadata(brief, script, cfg)
    try:
        video_id = upload_video(yt, video_path, meta, publish_at, cfg)
    except QuotaError:
        raise
    done, failed = upload_captions(yt, video_id, captions, cfg)
    commented = post_first_comment(yt, video_id, meta["first_comment"])
    if not commented and meta["first_comment"]:
        replied = state_manager.load_replied()
        replied["pending_first_comments"].append({"video_id": video_id, "text": meta["first_comment"]})
        state_manager.save_replied(replied)
    now = state_manager.now_iso()
    state_manager.add_topic({
        "topic_title": brief["topic_title"], "tool_name": brief["tool_name"], "tool_url": brief.get("tool_url", ""),
        "problem_solved": brief["problem_solved"], "workflow_steps": brief["workflow_steps"],
        "target_keywords": brief.get("target_keywords", []), "demand_score": brief.get("demand_score"),
        "video_id": video_id, "publish_at": publish_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "created_at": now})
    entry = {"status": "scheduled", "video_id": video_id, "title": meta["title"], "tool_name": brief["tool_name"],
             "publish_at": publish_at.strftime("%Y-%m-%dT%H:%M:%SZ"), "quality_score": verdict["total_score"],
             "pillars": {k: v["score"] for k, v in verdict["pillars"].items()},
             "caption_languages_uploaded": done, "caption_languages_failed": failed,
             "localizations": list(meta["localizations"]), "first_comment_posted": commented}
    state_manager.log_run(entry)
    state_manager.commit_state(f"chore(state): scheduled {video_id} for {entry['publish_at']}")
    log.info("Scheduled %s | captions %s | failed %s", video_id, done, failed)
    return entry
