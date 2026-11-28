"""REST API for a future Next.js front end:  uvicorn terminal.api:app --reload"""
from __future__ import annotations

import json
import math

import pandas as pd
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import db, jobs
from .config import get_settings
from .execution.bridge import ExecutionBridge
from .execution.risk import RiskError
from .strategy.backtest import BacktestConfig, run_backtest
from .strategy.rules import STRATEGIES

app = FastAPI(title="Mini-Bloomberg Terminal (NSE/BSE)", version="0.1.0")
_settings = get_settings()
_conn = db.connect(_settings.db_path)


def bridge() -> ExecutionBridge:
    try:
        return ExecutionBridge(_settings, _conn)
    except RiskError as e:
        raise HTTPException(409, str(e))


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


@app.get("/health")
def health():
    return {"ok": True, "mode": _settings.mode}


@app.get("/watchlist")
def get_watchlist():
    return [{**w, "last_close": db.last_close(_conn, w["symbol"])} for w in db.watchlist(_conn)]


@app.post("/watchlist")
def add_watch(item: WatchItem):
    db.add_to_watchlist(_conn, item.symbol, item.exchange, bse_code=item.bse_code, sector=item.sector, alert_days=item.alert_days)
    return {"ok": True}


@app.delete("/watchlist/{symbol}")
def del_watch(symbol: str, exchange: str = "NSE"):
    db.remove_from_watchlist(_conn, symbol, exchange)
    return {"ok": True}


@app.get("/calendar")
def calendar(days: int = 30, watch_only: bool = False):
    return db.upcoming_events(_conn, days, db.watch_symbols(_conn) if watch_only else None)


@app.get("/filings")
def get_filings(symbol: str | None = None, limit: int = 100):
    return db.filings(_conn, symbol, limit)


@app.post("/jobs/{name}")
def run_job(name: str):
    fn = {"actions": jobs.refresh_corporate_actions, "filings": jobs.refresh_filings,
          "alerts": jobs.daily_alerts, "prices": jobs.load_prices}.get(name)
    if not fn:
        raise HTTPException(404, "unknown job")
    try:
        return {"ok": True, "result": fn(_settings, _conn)}
    except Exception as e:
        raise HTTPException(502, f"{name} failed: {e}")


@app.post("/backtest")
def backtest(req: BacktestRequest):
    if req.strategy not in STRATEGIES:
        raise HTTPException(404, f"strategies: {list(STRATEGIES)}")
    symbols = req.symbols or sorted(db.watch_symbols(_conn))
    prices = {s: db.get_bars(_conn, s) for s in symbols}
    prices = {s: p for s, p in prices.items() if len(p)}
    if not prices:
        raise HTTPException(400, "no price data; run /jobs/prices or scripts/demo_data.py")
    filings = pd.DataFrame(db.filings(_conn, limit=100000))
    res = run_backtest(prices, STRATEGIES[req.strategy](), BacktestConfig(**req.config), filings, req.start, req.end)
    finite = lambda v: v if not isinstance(v, float) or math.isfinite(v) else None  # noqa: E731
    return {
        "metrics": {k: finite(v) for k, v in res.metrics.items()},
        "equity": [{"date": str(d.date()), "equity": round(v, 2)} for d, v in res.equity.items()],
        # to_json turns NaN into null and timestamps into ISO strings
        "trades": json.loads(res.trades.to_json(orient="records", date_format="iso")) if len(res.trades) else [],
    }


@app.get("/execution/status")
def exec_status():
    return bridge().status()


@app.get("/positions")
def positions():
    return bridge().open_positions()


@app.get("/trades")
def trades(limit: int = 200):
    return db.rows(_conn, "SELECT * FROM trade_log ORDER BY id DESC LIMIT ?", (limit,))


@app.post("/orders/enter")
def enter(req: EntryRequest):
    return bridge().enter_long(req.strategy_id, req.symbol, req.entry, req.stop, req.target, req.exchange, req.product)


@app.post("/positions/{pid}/exit")
def exit_pos(pid: int, price: float | None = None):
    return bridge().exit_position(pid, "manual", price)


@app.post("/killswitch")
def killswitch(on: bool = True, reason: str = "manual (API)"):
    b = bridge()
    b.engage_kill_switch(reason) if on else b.release_kill_switch()
    return b.status()
