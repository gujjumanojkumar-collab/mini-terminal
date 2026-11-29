"""Vercel serverless entry point (Python runtime, ASGI).

The hosted site is a READ-ONLY window onto published data. Where the data comes from,
in order:
1. LIVE: snapshot.db on the repo's `data` branch, written by scripts/collect.py
   (nightly GitHub Action and/or your laptop). Re-checked every SNAPSHOT_TTL_SEC
   (default 15 min) with an ETag, so new data appears without a redeploy.
2. web/snapshot.db bundled in the deployment (if you committed one).
3. MADE-UP demo data, generated on cold start.
No scraping and no orders run here: NSE blocks many cloud IPs, serverless has no
scheduler, and SEBI requires orders from your registered static IP.
"""
import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path("/tmp/mini-terminal")
TMP.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("TERMINAL_DB", str(TMP / "terminal.db"))
os.environ.setdefault("TERMINAL_CACHE", str(TMP / "cache"))
os.environ.setdefault("TERMINAL_PDFS", str(TMP / "pdfs"))
os.environ.setdefault("KILL_FILE", str(TMP / "KILL_SWITCH"))
os.environ.setdefault("MACRO_CSV", str(TMP / "macro_manual.csv"))
os.environ.setdefault("PUBLIC_READONLY", "1")
os.environ["TRADING_MODE"] = "PAPER"
os.environ["USE_LLM"] = "0"           # hosted site never calls an AI model: zero token cost
os.environ["JARVIS_LLM"] = "none"
os.environ["VOICE_ENABLED"] = "0"
sys.path.insert(0, str(ROOT))
log = logging.getLogger("vercel")

OWNER = os.getenv("VERCEL_GIT_REPO_OWNER") or "gujjumanojkumar-collab"
REPO = os.getenv("VERCEL_GIT_REPO_SLUG") or "mini-terminal"
SNAPSHOT_URL = os.getenv("SNAPSHOT_URL") or f"https://raw.githubusercontent.com/{OWNER}/{REPO}/data/snapshot.db"
TTL = int(os.getenv("SNAPSHOT_TTL_SEC", "900"))
_state = {"etag": None, "checked": 0.0, "source": None}
_lock = threading.Lock()


def _valid_sqlite(p: Path) -> bool:
    try:
        c = sqlite3.connect(p)
        ok = c.execute("SELECT COUNT(*) FROM watchlist").fetchone()[0] > 0
        c.close()
        return ok
    except sqlite3.Error:
        return False


def _download_live() -> Path | None:
    """Conditional GET of the published snapshot. Returns a new file path, or None if unchanged/unavailable."""
    req = urllib.request.Request(SNAPSHOT_URL, headers={"User-Agent": "mini-terminal"})
    if _state["etag"]:
        req.add_header("If-None-Match", _state["etag"])
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data, etag = r.read(), r.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code != 304:
            log.warning("snapshot download: HTTP %s", e.code)
        return None
    except Exception as e:  # noqa: BLE001 - network hiccup: keep serving what we have
        log.warning("snapshot download failed: %s", e)
        return None
    p = TMP / f"live-{int(time.time())}.db"
    p.write_bytes(data)
    if not _valid_sqlite(p):
        p.unlink(missing_ok=True)
        return None
    _state["etag"] = etag
    return p


def _initial_db() -> None:
    target = Path(os.environ["TERMINAL_DB"])
    if target.exists():
        return
    live = _download_live()
    if live:
        shutil.move(live, target)
        _state["source"] = "live"
    elif (ROOT / "web" / "snapshot.db").exists():
        shutil.copy(ROOT / "web" / "snapshot.db", target)
        _state["source"] = "bundled"
    else:
        from scripts.demo_data import main as make_demo

        make_demo(days=600, db_path=str(target))
        _state["source"] = "demo"
    _state["checked"] = time.time()


_initial_db()

from fastapi import FastAPI, Request  # noqa: E402

import terminal.api as terminal_api  # noqa: E402
from terminal import db  # noqa: E402


def _maybe_refresh() -> None:
    if time.time() - _state["checked"] < TTL or not _lock.acquire(blocking=False):
        return
    try:
        _state["checked"] = time.time()
        live = _download_live()
        if live:
            old = terminal_api._conn
            terminal_api._conn = db.connect(str(live))
            _state["source"] = "live"
            try:
                old.close()
            except Exception:  # noqa: BLE001
                pass
    finally:
        _lock.release()


app = FastAPI(docs_url=None, redoc_url=None)


@app.middleware("http")
async def refresh_snapshot(request: Request, call_next):
    _maybe_refresh()
    return await call_next(request)


app.mount("/api", terminal_api.app)
