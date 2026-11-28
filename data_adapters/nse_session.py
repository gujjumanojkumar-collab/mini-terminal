"""Cookie-aware session for www.nseindia.com/api/* JSON endpoints.

Reliability notes
* NSE sits behind Akamai. The API returns 401/403 (or an HTML page) unless the
  session first loads an HTML page to receive cookies (nsit, nseappid, bm_sv...).
* Those cookies expire after a few minutes. We refresh them every
  `cookie_max_age` seconds, and immediately after any 401/403.
* Some cloud/datacenter IPs are blocked outright, whatever the headers. Run the
  fetch jobs from a home connection or an Indian VPS, not from Vercel.
* Fallback transport: if `nsepython` is installed, its `nsefetch()` uses
  curl_cffi with a real-browser TLS fingerprint, which gets through more often.
"""
from __future__ import annotations

import json
import logging
import time

from .base import AdapterError, HttpClient, HostRateLimiter, NotAvailable, RetryPolicy

log = logging.getLogger("data_adapters.nse")

NSE = "https://www.nseindia.com"


class NSESession:
    def __init__(self, limiter: HostRateLimiter | None = None, cookie_max_age: float = 240, use_nsepython: bool = True):
        self.limiter = limiter or HostRateLimiter(2.0, 3.0)
        self.http = HttpClient(
            limiter=self.limiter,
            retry=RetryPolicy(attempts=3, backoff=3.0),
            headers={"Referer": NSE + "/", "Accept": "application/json, text/plain, */*"},
            on_auth_error=self.refresh,
        )
        self.cookie_max_age = cookie_max_age
        self.use_nsepython = use_nsepython
        self._cookies_at = 0.0

    def refresh(self) -> None:
        """Visit HTML pages to (re)collect Akamai cookies."""
        self.http.s.cookies.clear()
        for path in ("/", "/companies-listing/corporate-filings-actions"):
            self.limiter.wait(NSE + path)
            try:
                self.http.s.get(NSE + path, timeout=20)
            except Exception as e:  # noqa: BLE001 - warm-up is best effort
                log.debug("warm-up %s failed: %s", path, e)
        self._cookies_at = time.monotonic()

    def get_json(self, path: str, params: dict | None = None):
        if time.monotonic() - self._cookies_at > self.cookie_max_age:
            self.refresh()
        url = path if path.startswith("http") else NSE + path
        try:
            r = self.http.get(url, params=params)
            return r.json()
        except NotAvailable:
            raise
        except (AdapterError, ValueError) as e:  # ValueError: got HTML instead of JSON
            fallback = self._nsepython(url, params)
            if fallback is not None:
                return fallback
            raise AdapterError(f"NSE {path}: {e}") from e

    def _nsepython(self, url: str, params: dict | None):
        if not self.use_nsepython:
            return None
        try:
            from nsepython import nsefetch
        except ImportError:
            return None
        from urllib.parse import urlencode

        full = url + ("?" + urlencode(params) if params else "")
        log.info("falling back to nsepython for %s", full)
        self.limiter.wait(full)
        try:
            data = nsefetch(full)
        except Exception as e:  # noqa: BLE001
            log.warning("nsepython fallback failed: %s", e)
            return None
        if isinstance(data, (str, bytes)):
            try:
                data = json.loads(data)
            except ValueError:
                return None
        return data or None
