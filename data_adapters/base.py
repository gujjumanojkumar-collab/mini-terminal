"""Shared plumbing for every data adapter: rate limiting, retries, raw-file cache,
and a SQLite fetch log.

Every free source gets its own adapter class. The dashboard and jobs never call a
website directly; they ask the registry for a *capability* ("eod_prices",
"adjusted_prices", ...) and the registry tries adapters in order. To add a paid
feed later, write one class with the same methods, set `paid = True`, and list it
in the registry. Nothing else changes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import requests

log = logging.getLogger("data_adapters")

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/json,text/csv,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
}


class AdapterError(Exception):
    """A source failed in a way the next adapter in the chain might not."""


class NotAvailable(AdapterError):
    """The data does not exist (holiday, no filing, 404). Do not fall back, do not retry."""


# ----------------------------------------------------------------------------- rate limiting
class HostRateLimiter:
    """At most one request per host every `min_delay`–`max_delay` seconds (random jitter,
    so the pattern looks less robotic). Shared by every adapter in the process."""

    _lock = threading.Lock()
    _last: dict[str, float] = {}

    def __init__(self, min_delay: float = 2.0, max_delay: float = 3.0, sleep: Callable[[float], None] = time.sleep):
        self.min_delay, self.max_delay, self.sleep = min_delay, max_delay, sleep

    def wait(self, url: str) -> float:
        host = urlparse(url).netloc
        with self._lock:
            gap = random.uniform(self.min_delay, self.max_delay)
            delay = self._last.get(host, 0.0) + gap - time.monotonic()
            if delay > 0:
                self.sleep(delay)
            self._last[host] = time.monotonic()
            return max(delay, 0.0)


# ----------------------------------------------------------------------------- cache
class Cache:
    """Raw responses on disk + an index table `fetch_log` in SQLite.

    * Historical files (a past day's bhavcopy) are immutable: cached forever.
    * "Live" lists (today's bulk deals, announcements) use a TTL.
    """

    def __init__(self, root: str | Path, db_path: str | Path | None = None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = str(db_path) if db_path else None
        if self.db_path:
            with self._db() as c:
                c.execute(
                    """CREATE TABLE IF NOT EXISTS fetch_log (
                        source TEXT NOT NULL, key TEXT NOT NULL, url TEXT, path TEXT,
                        status TEXT NOT NULL, rows INTEGER, error TEXT,
                        fetched_at TEXT NOT NULL, PRIMARY KEY (source, key))"""
                )

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30)

    def path_for(self, source: str, key: str, suffix: str = "") -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in key)
        if len(safe) > 120:
            safe = safe[:80] + "_" + hashlib.sha1(key.encode()).hexdigest()[:16]
        p = self.root / source / (safe + suffix)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def get(self, source: str, key: str, ttl: float | None = None, suffix: str = "") -> bytes | None:
        p = self.path_for(source, key, suffix)
        if not p.exists():
            return None
        if ttl is not None and time.time() - p.stat().st_mtime > ttl:
            return None
        return p.read_bytes()

    def put(self, source: str, key: str, data: bytes, url: str = "", rows: int | None = None, suffix: str = "") -> Path:
        p = self.path_for(source, key, suffix)
        p.write_bytes(data)
        self.log(source, key, "ok", url=url, path=str(p), rows=rows)
        return p

    def log(self, source: str, key: str, status: str, url: str = "", path: str = "", rows=None, error: str = "") -> None:
        if not self.db_path:
            return
        with self._db() as c:
            c.execute(
                "INSERT OR REPLACE INTO fetch_log VALUES (?,?,?,?,?,?,?,?)",
                (source, key, url, path, status, rows, error[:500], datetime.now().isoformat(timespec="seconds")),
            )

    def status(self, source: str, key: str) -> str | None:
        """'ok', 'missing' (e.g. holiday), 'error', or None if never fetched."""
        if not self.db_path:
            return None
        with self._db() as c:
            r = c.execute("SELECT status FROM fetch_log WHERE source=? AND key=?", (source, key)).fetchone()
        return r[0] if r else None


# ----------------------------------------------------------------------------- HTTP
@dataclass
class RetryPolicy:
    attempts: int = 3
    backoff: float = 4.0  # seconds; doubles each attempt
    retry_on: tuple[int, ...] = (401, 403, 408, 429, 500, 502, 503, 504)


class HttpClient:
    """requests.Session with browser headers, host rate limiting, retries and backoff."""

    def __init__(
        self,
        limiter: HostRateLimiter | None = None,
        retry: RetryPolicy | None = None,
        headers: dict | None = None,
        on_auth_error: Callable[[], None] | None = None,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.s = session or requests.Session()
        self.s.headers.update(BROWSER_HEADERS | (headers or {}))
        self.limiter = limiter or HostRateLimiter()
        self.retry = retry or RetryPolicy()
        self.on_auth_error = on_auth_error
        self.sleep = sleep

    def get(self, url: str, params: dict | None = None, timeout: float = 30, not_found_ok: bool = True) -> requests.Response:
        err: Exception | None = None
        for attempt in range(self.retry.attempts):
            self.limiter.wait(url)
            try:
                r = self.s.get(url, params=params, timeout=timeout)
            except requests.RequestException as e:
                err = e
            else:
                if r.status_code == 200:
                    return r
                if r.status_code == 404 and not_found_ok:
                    raise NotAvailable(f"404 {r.url}")
                err = AdapterError(f"HTTP {r.status_code} {r.url}")
                if r.status_code not in self.retry.retry_on:
                    break
                if r.status_code in (401, 403) and self.on_auth_error:
                    self.on_auth_error()  # e.g. refresh NSE cookies
            wait = self.retry.backoff * (2**attempt)
            log.info("retry %s in %.0fs (%s)", url, wait, err)
            self.sleep(wait)
        raise AdapterError(f"giving up on {url}: {err}")


class BaseAdapter:
    name: str = "base"
    paid: bool = False
    capabilities: tuple[str, ...] = ()

    def __init__(self, cache: Cache, http: HttpClient | None = None):
        self.cache = cache
        self.http = http or HttpClient()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.name}{' (paid)' if self.paid else ''}>"


def json_bytes(obj) -> bytes:
    return json.dumps(obj, default=str).encode()
