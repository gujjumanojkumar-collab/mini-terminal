"""REST API. Local: `uvicorn terminal.api:app --reload` (docs at /docs).
On Vercel it is mounted under /api by api/index.py and runs read-only (PUBLIC_READONLY=1):
no orders, no kill-switch changes, no scraping jobs - only reads and backtests.
"""
from __future__ import annotations

import asyncio
import json
import math
import threading

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import db
from .config import get_settings
from .execution.bridge import ExecutionBridge
from .execution.risk import RiskError
from .strategy.backtest import BacktestConfig, run_backtest
from .strategy.rules import STRATEGIES

app = FastAPI(title="Mini Terminal (NSE/BSE)", version="0.2.0")
_settings = get_settings()
_conn = db.connect(_settings.db_path)
_db_lock = threading.Lock()  # a thread lock works across event loops (unlike asyncio.Lock)


@app.middleware("http")
async def one_request_at_a_time(request, call_next):
    """All requests share one SQLite connection, which must not be used by two threads at once
    (parallel page loads otherwise fail with 'bad parameter or other API misuse'). Requests take
    milliseconds, so serialising them is invisible to a personal dashboard."""
    await asyncio.to_thread(_db_lock.acquire)  # wait without blocking the event loop
    try:
        return await call_next(request)
    finally:
        _db_lock.release()


def writable() -> None:
    if _settings.public_readonly:
        raise HTTPException(403, "Read-only hosted demo. Run the terminal locally to change data or place orders.")


def bridge() -> ExecutionBridge:
    try:
        return ExecutionBridge(_settings, _conn)
    except RiskError as e:
        raise HTTPException(409, str(e))


def _clean(v):
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def _records(df: pd.DataFrame) -> list[dict]:
    return json.loads(df.to_json(orient="records", date_format="iso")) if len(df) else []


class WatchItem(BaseModel):
    symbol: str
    exchange: str = "NSE"
    bse_code: str | None = None
    sector: str | None = None
    alert_days: int = 5


class EntryRequest(BaseModel):
    strategy_id: str = "manual"
    symbol: str
    entry: float = Field(gt=0)
    stop: float = Field(gt=0)
    target: float | None = None
    exchange: str = "NSE"
    product: str = "CNC"


class BacktestRequest(BaseModel):
    strategy: str = "tech_breakout_v1"
    symbols: list[str] | None = None
    start: str | None = None
    end: str | None = None
    config: dict = {}


# ------------------------------------------------------------------ meta
@app.get("/health")
def health():
    meta = {r["key"]: r["value"] for r in db.rows(_conn, "SELECT key, value FROM meta")} if _has("meta") else {}
    return {"ok": True, "mode": _settings.mode, "readonly": _settings.public_readonly, "dataset": meta.get("dataset", "local"),
            "generated_at": meta.get("generated_at"), "collected_at": meta.get("collected_at"),
            "collector": meta.get("collector")}


@app.get("/collect-report")
def collect_report():
    """What the last data collection run fetched, per source (written by scripts/collect.py)."""
    if not _has("meta"):
        return None
    r = _conn.execute("SELECT value FROM meta WHERE key='collect_report'").fetchone()
    return json.loads(r[0]) if r else None


def _has(table: str) -> bool:
    return bool(_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


@app.get("/sources")
def sources():
    from .jobs import registry

    return {"chains": registry(_settings).describe(),
            "fetch_log": db.rows(_conn, "SELECT * FROM fetch_log ORDER BY fetched_at DESC LIMIT 50") if _has("fetch_log") else []}


# ------------------------------------------------------------------ watchlist & prices
def _chg_1m(symbol: str, raw_close: pd.Series):
    """1-month change: from raw NSE closes if we have 22+ days, else from the adjusted (yfinance) history."""
    c = raw_close if len(raw_close) > 22 else db.get_bars(_conn, symbol, adjusted=True)["close"]
    return _clean(round(100 * (c.iloc[-1] / c.iloc[-22] - 1), 2)) if len(c) > 22 else None


@app.get("/watchlist")
def get_watchlist():
    out = []
    for w in db.watchlist(_conn):
        bars = db.get_bars(_conn, w["symbol"], adjusted=False)
        c = bars["close"] if len(bars) else pd.Series(dtype=float)
        d = db.delivery(_conn, w["symbol"], 21)
        out.append({**w,
                    "last_close": _clean(float(c.iloc[-1])) if len(c) else None,
                    "chg_1d_pct": _clean(round(100 * (c.iloc[-1] / c.iloc[-2] - 1), 2)) if len(c) > 1 else None,
                    "chg_1m_pct": _chg_1m(w["symbol"], c),
                    "deliv_pct": _clean(float(d["deliv_pct"].iloc[-1])) if len(d) else None,
                    "deliv_pct_20d": _clean(round(float(d["deliv_pct"].iloc[:-1].mean()), 1)) if len(d) > 1 else None})
    return out


@app.post("/watchlist", dependencies=[Depends(writable)])
def add_watch(item: WatchItem):
    db.add_to_watchlist(_conn, item.symbol, item.exchange, bse_code=item.bse_code, sector=item.sector, alert_days=item.alert_days)
    return {"ok": True}


@app.delete("/watchlist/{symbol}", dependencies=[Depends(writable)])
def del_watch(symbol: str, exchange: str = "NSE"):
    db.remove_from_watchlist(_conn, symbol, exchange)
    return {"ok": True}


@app.get("/prices/{symbol}")
def prices(symbol: str, days: int = 400, adjusted: bool = True):
    df = db.get_bars(_conn, symbol, adjusted=adjusted).tail(days).reset_index()
    return _records(df)


@app.get("/delivery/{symbol}")
def delivery(symbol: str, days: int = 60):
    return _records(db.delivery(_conn, symbol, days))


# ------------------------------------------------------------------ events, filings, flows
@app.get("/calendar")
def calendar(days: int = 30, watch_only: bool = False):
    return db.upcoming_events(_conn, days, db.watch_symbols(_conn) if watch_only else None)


@app.get("/filings")
def get_filings(symbol: str | None = None, limit: int = 100):
    return db.filings(_conn, symbol, limit)


@app.get("/deals")
def deals(days: int = 30, watch_only: bool = False, limit: int = 300):
    out = db.rows(_conn, "SELECT * FROM deals WHERE deal_date >= date('now', ?) ORDER BY deal_date DESC, qty DESC LIMIT ?",
                  (f"-{days} day", limit))
    w = db.watch_symbols(_conn)
    return [r for r in out if not watch_only or r["symbol"] in w]


@app.get("/fii-dii")
def fii_dii(days: int = 60):
    return db.rows(_conn, "SELECT * FROM fii_dii ORDER BY trade_date DESC, category LIMIT ?", (days * 2,))


@app.get("/insider")
def insider(days: int = 30, watch_only: bool = False, limit: int = 300):
    out = db.rows(_conn, "SELECT id, symbol, person, category, txn_type, qty, value, mode, txn_from, txn_to, disclosed_at, "
                         "regulation FROM insider_trades ORDER BY COALESCE(txn_to, disclosed_at) DESC LIMIT ?", (limit,))
    w = db.watch_symbols(_conn)
    return [r for r in out if not watch_only or r["symbol"] in w]


def market_overview(conn, index_name: str = "NIFTY 500", top: int = 10) -> dict | None:
    """Latest Market Watch snapshot for an index: index move, breadth, movers, most traded, 52-week extremes."""
    r = conn.execute("SELECT MAX(trade_date) FROM index_snapshot WHERE index_name=?", (index_name,)).fetchone()
    if not r or not r[0]:
        return None
    d = r[0]
    rows = db.rows(conn, "SELECT * FROM index_snapshot WHERE index_name=? AND trade_date=?", (index_name, d))
    idx = next((x for x in rows if x["is_index"]), None)
    st = [x for x in rows if not x["is_index"] and x["pct_change"] is not None]
    for x in st:
        x["from_high_pct"] = round(100 * (x["ltp"] / x["high_52w"] - 1), 2) if x["high_52w"] and x["ltp"] else None
        x["from_low_pct"] = round(100 * (x["ltp"] / x["low_52w"] - 1), 2) if x["low_52w"] and x["ltp"] else None
    watch = db.watch_symbols(conn)
    pick = lambda xs: [{k: x.get(k) for k in ("symbol", "ltp", "high", "pct_change", "volume", "value", "high_52w", "low_52w",  # noqa: E731
                                               "from_high_pct", "from_low_pct", "chg_30d", "chg_365d")} for x in xs]
    return {
        "index_name": index_name, "trade_date": d, "source": rows[0]["source"] if rows else None,
        "index": idx and {k: idx[k] for k in ("ltp", "change", "pct_change", "high", "low", "high_52w", "low_52w", "chg_30d", "chg_365d", "value")},
        "breadth": {"advances": sum(x["pct_change"] > 0 for x in st), "declines": sum(x["pct_change"] < 0 for x in st),
                    "unchanged": sum(x["pct_change"] == 0 for x in st), "total": len(st),
                    "near_52w_high": sum(x["from_high_pct"] is not None and x["from_high_pct"] >= -2 for x in st),
                    "near_52w_low": sum(x["from_low_pct"] is not None and x["from_low_pct"] <= 2 for x in st)},
        "gainers": pick(sorted(st, key=lambda x: -x["pct_change"])[:top]),
        "losers": pick(sorted(st, key=lambda x: x["pct_change"])[:top]),
        "most_traded": pick(sorted(st, key=lambda x: -(x["value"] or 0))[:top]),
        "near_high": pick(sorted([x for x in st if x["from_high_pct"] is not None], key=lambda x: -x["from_high_pct"])[:top]),
        "near_low": pick(sorted([x for x in st if x["from_low_pct"] is not None], key=lambda x: x["from_low_pct"])[:top]),
        # breakout = the day's HIGH reached the 52-week high (a new 52-week high was made today)
        "breakouts": pick(sorted([x for x in st if x.get("high") and x.get("high_52w") and x["high"] >= 0.999 * x["high_52w"]],
                                 key=lambda x: -(x["pct_change"] or 0))[:max(top, 25)]),
        "watchlist": pick([x for x in st if x["symbol"] in watch]),
    }


import re as _re

BROAD = ["NIFTY 50", "NIFTY NEXT 50", "NIFTY 100", "NIFTY 200", "NIFTY 500", "NIFTY MIDCAP 100", "NIFTY MIDCAP 150",
         "NIFTY SMALLCAP 100", "NIFTY SMALLCAP 250", "NIFTY MICROCAP 250", "NIFTY TOTAL MARKET"]
SECTOR_RE = _re.compile(r"\b(AUTO|BANK|FINANCIAL SERVICES|FMCG|IT|MEDIA|METAL|PHARMA|REALTY|HEALTHCARE|CONSUMER DURABLES|"
                        r"OIL ?& ?GAS|ENERGY|INFRASTRUCTURE|PSE|CPSE|COMMODITIES|CHEMICALS|DEFENCE|CAPITAL MARKETS|"
                        r"PSU BANK|PRIVATE BANK|MNC|SERVICES SECTOR|CONSUMPTION|HOUSING|INDIA TOURISM|EV|RAILWAYS)\b")
NOT_SECTOR_RE = _re.compile(r"ALPHA|QUALITY|LOW VOL|MOMENTUM|VALUE|EQUAL|LIQUID|DIVIDEND|GROWTH|\d+:\d+|\d+/\d+|SHARIAH|"
                            r"GOVT|G-SEC|BOND|SDL|RATE|LEVERAGE|INVERSE|TOP \d|SELECT|ENHANCED|EXCL|ESG|\bTR\b|\bPR\b")


def _bucket(name: str) -> str | None:
    if name in BROAD:
        return "broad"
    if name == "INDIA VIX":
        return "vix"
    if name.startswith("NIFTY") and SECTOR_RE.search(name) and not NOT_SECTOR_RE.search(name):
        return "sector"
    return None


@app.get("/sectors")
def sectors():
    """Every NSE sector + broad index for the latest day, with 1-week and 1-month change and valuation."""
    if not _has("index_daily"):
        return None
    days = [r[0] for r in _conn.execute("SELECT DISTINCT trade_date FROM index_daily ORDER BY trade_date DESC LIMIT 30")]
    if not days:
        return None
    hist: dict[str, dict[str, float]] = {}
    for n, d, c in _conn.execute(f"SELECT index_name, trade_date, close FROM index_daily WHERE trade_date IN ({','.join('?' * len(days))})", days):
        hist.setdefault(n, {})[d] = c
    back = lambda k: days[k] if len(days) > k else None  # noqa: E731
    out = {"trade_date": days[0], "broad": [], "sector": [], "vix": None, "history_days": len(days)}
    for r in db.rows(_conn, "SELECT * FROM index_daily WHERE trade_date=?", (days[0],)):
        b = _bucket(r["index_name"])
        if not b:
            continue
        h = hist.get(r["index_name"], {})
        chg = lambda d: round(100 * (r["close"] / h[d] - 1), 2) if d and h.get(d) and r["close"] else None  # noqa: E731
        item = {"name": r["index_name"], "close": r["close"], "pct_change": r["pct_change"], "chg_1w": chg(back(5)),
                "chg_1m": chg(back(21)), "pe": r["pe"], "pb": r["pb"], "div_yield": r["div_yield"], "turnover_cr": r["turnover_cr"]}
        if b == "vix":
            out["vix"] = item
        else:
            out[b].append(item)
    out["sector"].sort(key=lambda x: -(x["pct_change"] or 0))
    out["broad"].sort(key=lambda x: BROAD.index(x["name"]))
    return out


@app.get("/market")
def market(index: str = "NIFTY 500", top: int = 10):
    if not _has("index_snapshot"):
        return None
    return market_overview(_conn, index, min(max(top, 1), 50))


@app.get("/alerts")
def alerts(watch_only: bool = False, nifty500_only: bool = False, min_yield: float = 0.0, days_ahead: int = 45,
           include_passed: bool = False):
    """Retail opportunities: dividends, bonus, splits, rights, buybacks - by last day to buy. No AI, no tokens."""
    from . import alert_rules

    items = alert_rules.build(_conn, min(max(days_ahead, 1), 120), watch_only, nifty500_only, min_yield, include_passed)
    return {"summary": alert_rules.summary(items), "items": items}


@app.get("/macro")
def macro():
    return db.rows(_conn, """SELECT m.* FROM macro m JOIN (SELECT indicator, MAX(as_of) a FROM macro GROUP BY indicator) x
                             ON m.indicator = x.indicator AND m.as_of = x.a ORDER BY m.indicator""")


@app.post("/jobs/{name}", dependencies=[Depends(writable)])
def run_job(name: str):
    from . import jobs

    fn = {"actions": jobs.refresh_corporate_actions, "filings": jobs.refresh_filings, "eod": jobs.load_eod,
          "adjusted": jobs.load_adjusted, "postmarket": jobs.post_market, "macro": jobs.refresh_macro,
          "alerts": jobs.daily_alerts}.get(name)
    if not fn:
        raise HTTPException(404, "unknown job")
    try:
        return {"ok": True, "result": fn(_settings, _conn)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"{name} failed: {e}")


# ------------------------------------------------------------------ backtest
@app.get("/strategies")
def strategies():
    return list(STRATEGIES)


@app.post("/backtest")
def backtest(req: BacktestRequest):
    if req.strategy not in STRATEGIES:
        raise HTTPException(404, f"strategies: {list(STRATEGIES)}")
    symbols = (req.symbols or sorted(db.watch_symbols(_conn)))[:20]
    px = {s: db.get_bars(_conn, s) for s in symbols}
    px = {s: p for s, p in px.items() if len(p)}
    if not px:
        raise HTTPException(400, "no price data; run the eod/adjusted jobs or scripts/demo_data.py")
    allowed = set(BacktestConfig.__dataclass_fields__)
    cfg = BacktestConfig(**{k: v for k, v in req.config.items() if k in allowed})
    filings = pd.DataFrame(db.filings(_conn, limit=100000))
    res = run_backtest(px, STRATEGIES[req.strategy](), cfg, filings, req.start, req.end)
    return {
        "metrics": {k: _clean(v) for k, v in res.metrics.items()},
        "equity": [{"date": str(d.date()), "equity": round(v, 2)} for d, v in res.equity.items()],
        "trades": _records(res.trades),
    }


# ------------------------------------------------------------------ execution
@app.get("/execution/status")
def exec_status():
    return bridge().status() | {"kite_tier": _settings.kite_tier, "readonly": _settings.public_readonly}


@app.get("/positions")
def positions():
    return bridge().open_positions()


@app.get("/trades")
def trades(limit: int = 200):
    return db.rows(_conn, "SELECT * FROM trade_log ORDER BY id DESC LIMIT ?", (limit,))


@app.post("/orders/enter", dependencies=[Depends(writable)])
def enter(req: EntryRequest):
    return bridge().enter_long(req.strategy_id, req.symbol, req.entry, req.stop, req.target, req.exchange, req.product)


@app.post("/positions/{pid}/exit", dependencies=[Depends(writable)])
def exit_pos(pid: int, price: float | None = None):
    return bridge().exit_position(pid, "manual", price)


@app.post("/killswitch", dependencies=[Depends(writable)])
def killswitch(on: bool = True, reason: str = "manual (API)"):
    b = bridge()
    b.engage_kill_switch(reason) if on else b.release_kill_switch()
    return b.status()


# ------------------------------------------------------------------ Jarvis (agents + voice)
def _ctx():
    return _settings, _conn


from agents.router import build as _agent_router  # noqa: E402
from voice.router import build as _voice_router  # noqa: E402

app.include_router(_agent_router(_ctx))
app.include_router(_voice_router(_ctx))
