"""Builds authenticated YouTube API clients from GitHub Secrets."""
from __future__ import annotations

import os

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]


def _env(*names: str) -> str | None:
    for n in names:
        v = os.getenv(n)
        if v:
            return v
    return None


def build_youtube():
    """OAuth client (uploads, captions, comments). Needs the youtube.force-ssl refresh token."""
    cid = _env("YOUTUBE_CLIENT_ID", "YOUTUBE_WEB_CLIENT_ID")
    secret = _env("YOUTUBE_CLIENT_SECRET", "YOUTUBE_WEB_CLIENT_SECRET")
    refresh = _env("YOUTUBE_REFRESH_TOKEN")
    if not (cid and secret and refresh):
        raise RuntimeError("Missing YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET / YOUTUBE_REFRESH_TOKEN secrets")
    creds = Credentials(None, refresh_token=refresh, token_uri="https://oauth2.googleapis.com/token",
                        client_id=cid, client_secret=secret)
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def build_youtube_public():
    """API-key client for read-only public data (search, stats)."""
    key = os.getenv("YOUTUBE_API_KEY")
    if not key:
        return None
    return build("youtube", "v3", developerKey=key, cache_discovery=False)


def my_channel_id(yt) -> str:
    env = os.getenv("MY_CHANNEL_ID")
    if env:
        return env
    res = yt.channels().list(part="id", mine=True).execute()
    return res["items"][0]["id"]
