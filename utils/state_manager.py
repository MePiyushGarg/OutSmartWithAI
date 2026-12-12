"""JSON ledgers (read/write) and committing state back to the GitHub repo."""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("state")

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
OUTPUT = ROOT / "output"
LEDGER = DATA / "topic_ledger.json"
LOGS = DATA / "production_logs.json"
REPLIED = DATA / "replied_comments.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "niche_config.yaml").read_text(encoding="utf-8"))


def load_prompts() -> dict:
    return yaml.safe_load((ROOT / "config" / "prompts.yaml").read_text(encoding="utf-8"))


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json(path: Path, obj: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------- topic ledger
def load_ledger() -> dict:
    d = read_json(LEDGER, {})
    d.setdefault("topics", [])
    return d


def add_topic(entry: dict) -> None:
    d = load_ledger()
    d["topics"].append(entry)
    write_json(LEDGER, d)


def topic_for_video(video_id: str) -> dict | None:
    for t in load_ledger()["topics"]:
        if t.get("video_id") == video_id:
            return t
    return None


# ------------------------------------------------------------ production logs
def load_logs() -> dict:
    d = read_json(LOGS, {})
    d.setdefault("runs", [])
    d.setdefault("vidiq_credits", {})
    return d


def log_run(entry: dict) -> None:
    d = load_logs()
    entry.setdefault("logged_at", now_iso())
    d["runs"].append(entry)
    d["runs"] = d["runs"][-400:]
    write_json(LOGS, d)


def scheduled_publish_dates() -> set[str]:
    """UTC dates (YYYY-MM-DD) that already have a scheduled Short."""
    out = set()
    for r in load_logs()["runs"]:
        if r.get("status") == "scheduled" and r.get("publish_at"):
            out.add(r["publish_at"][:10])
    return out


def vidiq_used(month: str | None = None) -> int:
    month = month or datetime.now(timezone.utc).strftime("%Y-%m")
    return int(load_logs()["vidiq_credits"].get(month, 0))


def vidiq_add(credits: int) -> None:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    d = load_logs()
    d["vidiq_credits"][month] = int(d["vidiq_credits"].get(month, 0)) + credits
    write_json(LOGS, d)


# ------------------------------------------------------------ replied comments
def load_replied() -> dict:
    d = read_json(REPLIED, {})
    d.setdefault("replied", {})
    d.setdefault("pending_first_comments", [])
    return d


def save_replied(d: dict) -> None:
    write_json(REPLIED, d)


# ------------------------------------------------------------------ git commit
def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def commit_state(message: str, paths: tuple[str, ...] = ("data",)) -> bool:
    """Commit + push ledger changes. Only active inside GitHub Actions."""
    if os.getenv("GITHUB_ACTIONS") != "true":
        return False
    _git("config", "user.name", "github-actions[bot]")
    _git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    _git("add", *paths)
    if _git("diff", "--cached", "--quiet").returncode == 0:
        return False
    c = _git("commit", "-m", message)
    if c.returncode != 0:
        log.warning("git commit failed: %s", c.stderr[:200])
        return False
    branch = os.getenv("GITHUB_REF_NAME", "main")
    for _ in range(4):
        _git("pull", "--rebase", "--autostash", "origin", branch)
        p = _git("push", "origin", f"HEAD:{branch}")
        if p.returncode == 0:
            log.info("State committed: %s", message)
            return True
    log.warning("git push failed: %s", p.stderr[:200])
    return False
