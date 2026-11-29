"""Probe free NSE/niftyindices endpoints and print what they return (shape only, no bulk data).
Run on GitHub Actions (workflow 'Probe data sources') because many hosts block other networks.

    python scripts/probe_nse.py [SYMBOL]
"""
from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from data_adapters.base import HttpClient, HostRateLimiter  # noqa: E402
from data_adapters.nse_session import NSESession  # noqa: E402

SYM = (next((a for a in sys.argv[1:] if not a.startswith("--")), "ITC")).upper()
nse = NSESession()
http = HttpClient(limiter=HostRateLimiter(2.0, 3.0))
today = date.today()
rng = {"from_date": (today - timedelta(days=460)).strftime("%d-%m-%Y"), "to_date": today.strftime("%d-%m-%Y")}


def shape(data, depth=0):
    if isinstance(data, dict):
        return {k: shape(v, depth + 1) if depth < 1 else type(v).__name__ for k, v in list(data.items())[:25]}
    if isinstance(data, list):
        return {"list_len": len(data), "first": shape(data[0], depth + 1) if data else None}
    return repr(data)[:80]


def show(label, fn):
    print(f"\n### {label}")
    try:
        out = fn()
        print(json.dumps(out, default=str, indent=1)[:2500])
    except Exception as e:  # noqa: BLE001
        print(f"FAILED: {type(e).__name__}: {str(e)[:300]}")


def results(params):
    d = nse.get_json("/api/corporates-financial-results", params)
    rows = d if isinstance(d, list) else (d or {}).get("data", [])
    ends = sorted({r.get("toDate") for r in rows if r.get("toDate")}, key=lambda s: (s[-4:], s[3:6]))
    return {"rows": len(rows), "toDate_values": ends[:3] + ["..."] + ends[-6:], "first_row_keys": list(rows[0].keys()) if rows else None,
            "sample_last": {k: rows[-1].get(k) for k in ("symbol", "toDate", "consolidated", "filingDate", "xbrl")} if rows else None,
            "sample_first": {k: rows[0].get(k) for k in ("symbol", "toDate", "consolidated", "filingDate", "xbrl")} if rows else None}


show(f"results {SYM} no dates", lambda: results({"index": "equities", "symbol": SYM, "period": "Quarterly"}))
show(f"results {SYM} with from/to", lambda: results({"index": "equities", "symbol": SYM, "period": "Quarterly", **rng}))
show("results ALL symbols last 15 days", lambda: results({"index": "equities", "period": "Quarterly",
                                                          "from_date": (today - timedelta(days=15)).strftime("%d-%m-%Y"),
                                                          "to_date": today.strftime("%d-%m-%Y")}))
show(f"results-comparision {SYM}", lambda: shape(nse.get_json("/api/results-comparision", {"symbol": SYM})))
show("ipo-current-issue", lambda: shape(nse.get_json("/api/ipo-current-issue")))
show("all-upcoming-issues ipo", lambda: shape(nse.get_json("/api/all-upcoming-issues", {"category": "ipo"})))
show("public-past-issues (recent)", lambda: shape(nse.get_json("/api/public-past-issues", {
    "from_date": (today - timedelta(days=30)).strftime("%d-%m-%Y"), "to_date": today.strftime("%d-%m-%Y"), "security_type": "all"})))
show("market-data-pre-open ALL", lambda: shape(nse.get_json("/api/market-data-pre-open", {"key": "ALL"})))


def ind_close():
    d = today
    for _ in range(7):
        url = f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"
        try:
            t = http.get(url).text
            lines = t.splitlines()
            return {"date": str(d), "lines": len(lines), "header": lines[0], "row1": lines[1], "nifty500": [x for x in lines if x.upper().startswith("NIFTY 500,")][:1]}
        except Exception:  # noqa: BLE001
            d -= timedelta(days=1)
    return "no file in 7 days"


show("ind_close_all (NSE archives)", ind_close)
show("niftyindices NIFTY 500 list", lambda: (lambda t: {"lines": len(t.splitlines()), "header": t.splitlines()[0], "row1": t.splitlines()[1]})(
    http.get("https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv").text))


if "--detail" in sys.argv:
    def full(path, params=None, pick=lambda d: d):
        d = pick(nse.get_json(path, params))
        return d
    show(f"results-comparision {SYM} FULL first record", lambda: full("/api/results-comparision", {"symbol": SYM}, lambda d: d["resCmpData"][0]))
    show(f"results-comparision {SYM} periods", lambda: full("/api/results-comparision", {"symbol": SYM},
         lambda d: [{k: r.get(k) for k in r if any(x in k for x in ("dt", "date", "period", "qtr", "type", "audit", "con"))} for r in d["resCmpData"]]))
    show("ipo-current-issue FULL", lambda: full("/api/ipo-current-issue"))
    show("all-upcoming-issues FULL", lambda: full("/api/all-upcoming-issues", {"category": "ipo"}))
    show("public-past-issues first 2", lambda: full("/api/public-past-issues", {
        "from_date": (today - timedelta(days=30)).strftime("%d-%m-%Y"), "to_date": today.strftime("%d-%m-%Y"), "security_type": "all"}, lambda d: d[:2]))
    show("pre-open ALL first record", lambda: full("/api/market-data-pre-open", {"key": "ALL"}, lambda d: d["data"][0]))
