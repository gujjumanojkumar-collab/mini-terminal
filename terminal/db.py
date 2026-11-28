"""SQLite storage. The same tables in PostgreSQL form are in sql/postgres_schema.sql."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from typing import Iterable, Iterator

import pandas as pd

SCHEMA = """
CREATE TABLE IF NOT EXISTS watchlist (
    id          INTEGER PRIMARY KEY,
    symbol      TEXT NOT NULL,
    exchange    TEXT NOT NULL DEFAULT 'NSE',
    bse_code    TEXT,
    isin        TEXT,
    sector      TEXT,
    notes       TEXT,
    alert_days  INTEGER NOT NULL DEFAULT 5,
    active      INTEGER NOT NULL DEFAULT 1,
    added_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (symbol, exchange)
);

CREATE TABLE IF NOT EXISTS filings (
    id               INTEGER PRIMARY KEY,
    symbol           TEXT NOT NULL,
    source           TEXT NOT NULL CHECK (source IN ('NSE','BSE','MANUAL')),
    category         TEXT NOT NULL,
    subject          TEXT,
    filed_at         TEXT NOT NULL,
    pdf_url          TEXT NOT NULL,
    pdf_sha256       TEXT,
    period_end       TEXT,
    consolidated     INTEGER,
    unit             TEXT,
    revenue_cr       REAL,
    ebitda_cr        REAL,
    opm_pct          REAL,
    pat_cr           REAL,
    eps              REAL,
    revenue_qoq_pct  REAL,
    revenue_yoy_pct  REAL,
    pat_qoq_pct      REAL,
    pat_yoy_pct      REAL,
    guidance         TEXT,
    red_flags        TEXT NOT NULL DEFAULT '[]',
    summary          TEXT,
    parse_method     TEXT,
    parse_confidence REAL,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (pdf_url)
);
CREATE INDEX IF NOT EXISTS ix_filings_symbol ON filings (symbol, filed_at DESC);

CREATE TABLE IF NOT EXISTS dividend_calendar (
    id               INTEGER PRIMARY KEY,
    symbol           TEXT NOT NULL,
    exchange         TEXT NOT NULL,
    event_type       TEXT NOT NULL,
    purpose          TEXT NOT NULL DEFAULT '',
    dividend_type    TEXT,
    amount_per_share REAL,
    face_value       REAL,
    meeting_date     TEXT,
    ex_date          TEXT,
    record_date      TEXT,
    yield_at_ex_pct  REAL,
    alerted_at       TEXT,
    fetched_at       TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_divcal ON dividend_calendar
    (symbol, exchange, event_type, COALESCE(ex_date,''), COALESCE(meeting_date,''), purpose);
CREATE INDEX IF NOT EXISTS ix_divcal_dates ON dividend_calendar (ex_date, meeting_date);

CREATE TABLE IF NOT EXISTS price_bars (
    symbol  TEXT NOT NULL,
    date    TEXT NOT NULL,
    open    REAL NOT NULL,
    high    REAL NOT NULL,
    low     REAL NOT NULL,
    close   REAL NOT NULL,
    volume  REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS positions (
    id            INTEGER PRIMARY KEY,
    mode          TEXT NOT NULL CHECK (mode IN ('PAPER','LIVE')),
    strategy_id   TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    exchange      TEXT NOT NULL,
    product       TEXT NOT NULL,
    qty           INTEGER NOT NULL,
    avg_price     REAL NOT NULL,
    stop_loss     REAL NOT NULL,
    target        REAL,
    highest_close REAL,
    gtt_id        INTEGER,
    opened_at     TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at     TEXT,
    exit_price    REAL,
    realized_pnl  REAL
);

CREATE TABLE IF NOT EXISTS trade_log (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL DEFAULT (datetime('now')),
    mode            TEXT NOT NULL CHECK (mode IN ('BACKTEST','PAPER','LIVE')),
    strategy_id     TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    exchange        TEXT NOT NULL,
    side            TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    qty             INTEGER NOT NULL,
    order_type      TEXT NOT NULL,
    product         TEXT NOT NULL,
    limit_price     REAL,
    fill_price      REAL,
    stop_loss       REAL,
    target          REAL,
    charges         REAL,
    broker_order_id TEXT,
    gtt_id          INTEGER,
    status          TEXT NOT NULL,
    reason          TEXT,
    realized_pnl    REAL
);
CREATE INDEX IF NOT EXISTS ix_trade_log_ts ON trade_log (ts DESC, mode);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False, detect_types=0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _iso(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def rows(conn: sqlite3.Connection, sql: str, params: Iterable = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]


def insert(conn: sqlite3.Connection, table: str, row: dict, or_ignore: bool = False) -> int:
    row = {k: (json.dumps(v) if isinstance(v, (list, dict)) else _iso(v)) for k, v in row.items()}
    cols = ",".join(row)
    qs = ",".join("?" * len(row))
    verb = "INSERT OR IGNORE" if or_ignore else "INSERT"
    with tx(conn):
        cur = conn.execute(f"{verb} INTO {table}({cols}) VALUES({qs})", tuple(row.values()))
    return cur.lastrowid if cur.rowcount else 0


# ---------------- watchlist ----------------
def add_to_watchlist(conn, symbol: str, exchange: str = "NSE", **extra) -> None:
    insert(conn, "watchlist", {"symbol": symbol.upper().strip(), "exchange": exchange, **extra}, or_ignore=True)


def remove_from_watchlist(conn, symbol: str, exchange: str = "NSE") -> None:
    with tx(conn):
        conn.execute("UPDATE watchlist SET active=0 WHERE symbol=? AND exchange=?", (symbol.upper(), exchange))


def watchlist(conn) -> list[dict]:
    return rows(conn, "SELECT * FROM watchlist WHERE active=1 ORDER BY symbol")


def watch_symbols(conn) -> set[str]:
    return {r["symbol"] for r in watchlist(conn)}


# ---------------- prices ----------------
def upsert_bars(conn, df: pd.DataFrame) -> int:
    """df columns: symbol, date, open, high, low, close, volume"""
    if df.empty:
        return 0
    recs = [
        (r.symbol, _iso(r.date)[:10], float(r.open), float(r.high), float(r.low), float(r.close), float(r.volume))
        for r in df.itertuples(index=False)
    ]
    with tx(conn):
        conn.executemany("INSERT OR REPLACE INTO price_bars VALUES (?,?,?,?,?,?,?)", recs)
    return len(recs)


def get_bars(conn, symbol: str, start: str | None = None, end: str | None = None) -> pd.DataFrame:
    sql, p = "SELECT date, open, high, low, close, volume FROM price_bars WHERE symbol=?", [symbol]
    if start:
        sql += " AND date>=?"
        p.append(start)
    if end:
        sql += " AND date<=?"
        p.append(end)
    df = pd.read_sql_query(sql + " ORDER BY date", conn, params=p)
    if not df.empty:
        df["date"] = pd.to_datetime(df["date"])
        df = df.set_index("date")
    return df


def last_close(conn, symbol: str) -> float | None:
    r = conn.execute("SELECT close FROM price_bars WHERE symbol=? ORDER BY date DESC LIMIT 1", (symbol,)).fetchone()
    return r[0] if r else None


def close_before(conn, symbol: str, day: str) -> float | None:
    r = conn.execute(
        "SELECT close FROM price_bars WHERE symbol=? AND date<? ORDER BY date DESC LIMIT 1", (symbol, day)
    ).fetchone()
    return r[0] if r else None


# ---------------- events / filings ----------------
def upcoming_events(conn, days: int = 30, symbols: set[str] | None = None) -> list[dict]:
    today = date.today().isoformat()
    horizon = (pd.Timestamp(today) + pd.Timedelta(days=days)).date().isoformat()
    out = rows(
        conn,
        """SELECT * FROM dividend_calendar
           WHERE COALESCE(ex_date, meeting_date) BETWEEN ? AND ?
           ORDER BY COALESCE(ex_date, meeting_date)""",
        (today, horizon),
    )
    return [r for r in out if symbols is None or r["symbol"] in symbols]


def filings(conn, symbol: str | None = None, limit: int = 100) -> list[dict]:
    if symbol:
        out = rows(conn, "SELECT * FROM filings WHERE symbol=? ORDER BY filed_at DESC LIMIT ?", (symbol, limit))
    else:
        out = rows(conn, "SELECT * FROM filings ORDER BY filed_at DESC LIMIT ?", (limit,))
    for r in out:
        r["red_flags"] = json.loads(r["red_flags"] or "[]")
    return out
