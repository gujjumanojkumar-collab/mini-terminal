"""Optional macro panel: Repo rate, CPI inflation, IIP growth (free public sources).

Order of sources for each indicator:
1. data/macro_manual.csv  - you type the latest official figure (always wins; 100% reliable)
2. RBI website            - repo rate scraped from the "Current Rates" panel on rbi.org.in
3. MoSPI eSankhyiki API   - CPI / IIP (EXPERIMENTAL: endpoint paths change; verify at
                            https://esankhyiki.mospi.gov.in and edit MOSPI_ENDPOINTS)

Reliability notes
* RBI DBIE (dbie.rbi.org.in) has no stable public API; downloads are interactive.
  The homepage scrape is simple but breaks if the page layout changes.
* MoSPI releases CPI on the 12th and IIP around the 28th of each month at 16:00 IST.
* Macro numbers change monthly, so a daily fetch with a 12 h cache is plenty.
"""
from __future__ import annotations

import csv
import json
import re
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from .base import AdapterError, BaseAdapter, HostRateLimiter, HttpClient, NotAvailable

RBI_HOME = "https://www.rbi.org.in/"
REPO_RE = re.compile(r"Policy\s+Repo\s+Rate\s*(?:</[^>]+>\s*|<[^>]+>\s*|:|\s)*([\d.]+)\s*%", re.I)
MOSPI_ENDPOINTS = {  # EXPERIMENTAL - verify before relying on them
    "CPI": "https://api.mospi.gov.in/api/cpi/getCPIIndex",
    "IIP": "https://api.mospi.gov.in/api/iip/getIIPAnnual",
}


@dataclass
class MacroPoint:
    indicator: str  # REPO / CPI_YOY / IIP_YOY
    value: float
    unit: str  # '%'
    as_of: str  # period the figure refers to, e.g. '2026-10'
    source: str
    note: str = ""

    def row(self) -> dict:
        return asdict(self)


def parse_rbi_repo(html: str) -> float | None:
    m = REPO_RE.search(html)
    return float(m.group(1)) if m else None


def read_manual(path: str | Path) -> list[MacroPoint]:
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with p.open() as f:
        for r in csv.DictReader(f):
            try:
                out.append(MacroPoint(r["indicator"].strip().upper(), float(r["value"]), r.get("unit", "%"),
                                      r["as_of"].strip(), "manual", r.get("note", "")))
            except (KeyError, ValueError):
                continue
    return out


class MacroAdapter(BaseAdapter):
    name = "macro"
    capabilities = ("macro",)

    def __init__(self, cache, manual_csv: str | Path = "data/macro_manual.csv", http=None):
        super().__init__(cache, http or HttpClient(limiter=HostRateLimiter(2.0, 3.0)))
        self.manual_csv = manual_csv

    def latest(self) -> list[MacroPoint]:
        points = {p.indicator: p for p in read_manual(self.manual_csv)}
        if "REPO" not in points:
            try:
                r = self.repo_rate()
                if r:
                    points["REPO"] = r
            except AdapterError:
                pass
        for ind in ("CPI_YOY", "IIP_YOY"):
            if ind not in points:
                try:
                    p = self.mospi(ind)
                    if p:
                        points[ind] = p
                except (AdapterError, NotAvailable):
                    pass
        return list(points.values())

    def repo_rate(self) -> MacroPoint | None:
        raw = self.cache.get(self.name, "rbi_home", ttl=12 * 3600, suffix=".html")
        if raw is None:
            raw = self.http.get(RBI_HOME).content
            self.cache.put(self.name, "rbi_home", raw, url=RBI_HOME, suffix=".html")
        v = parse_rbi_repo(raw.decode("utf-8", "replace"))
        return MacroPoint("REPO", v, "%", date.today().isoformat(), "rbi.org.in") if v is not None else None

    def mospi(self, indicator: str) -> MacroPoint | None:
        """EXPERIMENTAL. Returns None unless the response has a recognisable latest YoY value."""
        url = MOSPI_ENDPOINTS["CPI" if indicator.startswith("CPI") else "IIP"]
        raw = self.cache.get(self.name, f"mospi_{indicator}", ttl=12 * 3600, suffix=".json")
        if raw is None:
            raw = self.http.get(url, params={"Format": "JSON", "limit": 50}).content
            self.cache.put(self.name, f"mospi_{indicator}", raw, url=url, suffix=".json")
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        rows = data.get("data", data) if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return None
        for r in rows:  # look for an "inflation"/"growth" style field
            for k, v in (r or {}).items():
                if any(t in k.lower() for t in ("inflation", "growth")) and v not in (None, ""):
                    try:
                        return MacroPoint(indicator, float(v), "%", str(r.get("year", "")) + "-" + str(r.get("month", "")),
                                          "mospi", "experimental parser")
                    except ValueError:
                        continue
        return None
