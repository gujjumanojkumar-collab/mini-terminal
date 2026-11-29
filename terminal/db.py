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

CREATE TABLE IF NOT EXISTS price_bars (          -- raw NSE bhavcopy (unadjusted) + delivery
    symbol    TEXT NOT NULL,
    date      TEXT NOT NULL,
    open      REAL NOT NULL,
    high      REAL NOT NULL,
    low       REAL NOT NULL,
    close     REAL NOT NULL,
    volume    REAL NOT NULL DEFAULT 0,
    deliv_qty REAL,
    deliv_pct REAL,
    source    TEXT,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS adj_bars (            -- split/dividend-adjusted (yfinance) for charts & backtests
    symbol  TEXT NOT NULL,
    date    TEXT NOT NULL,
    open    REAL NOT NULL,
    high    REAL NOT NULL,
    low     REAL NOT NULL,
    close   REAL NOT NULL,
    volume  REAL NOT NULL DEFAULT 0,
    source  TEXT,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS deals (               -- NSE bulk + block deals
    deal_date     TEXT NOT NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('BULK','BLOCK')),
    symbol        TEXT NOT NULL,
    security_name TEXT,
    client_name   TEXT NOT NULL DEFAULT '',
    side          TEXT NOT NULL DEFAULT '',
    qty           REAL NOT NULL DEFAULT 0,
    price         REAL,
    remarks       TEXT,
    source        TEXT,
    PRIMARY KEY (deal_date, kind, symbol, client_name, side, qty)
);

CREATE TABLE IF NOT EXISTS fii_dii (             -- provisional cash-market flows, ₹ crore
    trade_date TEXT NOT NULL,
    category   TEXT NOT NULL CHECK (category IN ('FII','DII')),
    buy_cr     REAL,
    sell_cr    REAL,
    net_cr     REAL,
    source     TEXT,
    PRIMARY KEY (trade_date, category)
);

CREATE TABLE IF NOT EXISTS insider_trades (      -- SEBI PIT + SAST Reg 29 disclosures
    id            INTEGER PRIMARY KEY,
    symbol        TEXT NOT NULL,
    person        TEXT,
    category      TEXT,
    txn_type      TEXT,
    security_type TEXT,
    qty           REAL,
    value         REAL,
    mode          TEXT,
    txn_from      TEXT,
    txn_to        TEXT,
    disclosed_at  TEXT,
    regulation    TEXT,
    raw           TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_insider ON insider_trades
    (symbol, COALESCE(person,''), COALESCE(txn_type,''), COALESCE(qty,0), COALESCE(disclosed_at,''), regulation);

CREATE TABLE IF NOT EXISTS macro (
    indicator TEXT NOT NULL,
    as_of     TEXT NOT NULL,
    value     REAL NOT NULL,
    unit      TEXT,
    source    TEXT,
    note      TEXT,
    PRIMARY KEY (indicator, as_of)
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS ipos (                 -- NSE IPOs: open, forthcoming, recently listed
    symbol TEXT PRIMARY KEY, company TEXT, board TEXT, status TEXT, open_date TEXT, close_date TEXT,
    price_low REAL, price_high REAL, issue_price REAL, shares_offered REAL, subscribed_times REAL,
    listing_date TEXT, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS index_daily (          -- every NSE index, daily close + valuation (ind_close_all)
    index_name  TEXT NOT NULL,
    trade_date  TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL, pts_change REAL, pct_change REAL,
    volume REAL, turnover_cr REAL, pe REAL, pb REAL, div_yield REAL,
    PRIMARY KEY (index_name, trade_date)
);

CREATE TABLE IF NOT EXISTS latest_close (        -- last close of EVERY listed equity (for yields etc.)
    symbol TEXT PRIMARY KEY,
    date   TEXT NOT NULL,
    close  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS index_snapshot (      -- NSE Market Watch: every constituent of an index for a day
    index_name TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    is_index   INTEGER NOT NULL DEFAULT 0,
    open REAL, high REAL, low REAL, prev_close REAL, ltp REAL, change REAL, pct_change REAL,
    volume REAL, value REAL, high_52w REAL, low_52w REAL, chg_30d REAL, chg_365d REAL,
    source     TEXT,
    PRIMARY KEY (index_name, trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS pending_orders (      -- Jarvis human-in-the-loop queue
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    code        TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('PENDING','CONFIRMED','CANCELLED','EXPIRED','REJECTED','FAILED')),
    mode        TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    exchange    TEXT NOT NULL DEFAULT 'NSE',
    side        TEXT NOT NULL,
    order_type  TEXT NOT NULL,
    qty         INTEGER NOT NULL,
    price       REAL NOT NULL,
    stop        REAL NOT NULL,
    target      REAL,
    risk_rupees REAL,
    readback    TEXT NOT NULL,
    source_text TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    confirmed_via TEXT,
    decided_at  TEXT,
    result      TEXT
);

CREATE TABLE IF NOT EXISTS gtt_entries (         -- paper GTT buy triggers waiting for price
    id          INTEGER PRIMARY KEY,
    mode        TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    symbol      TEXT NOT NULL,
    exchange    TEXT NOT NULL,
    product     TEXT NOT NULL,
    trigger     REAL NOT NULL,
    direction   TEXT NOT NULL DEFAULT 'UP',      -- fire when price goes UP through / DOWN through trigger
    qty         INTEGER NOT NULL DEFAULT 0,
    stop        REAL NOT NULL,
    target      REAL,
    status      TEXT NOT NULL DEFAULT 'ACTIVE',  -- ACTIVE / TRIGGERED / CANCELLED
    broker_gtt_id INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    triggered_at TEXT
);

CREATE TABLE IF NOT EXISTS agent_log (           -- every Jarvis exchange, for audit
    id         INTEGER PRIMARY KEY,
    ts         TEXT NOT NULL DEFAULT (datetime('now')),
    session_id TEXT,
    channel    TEXT,
    agent      TEXT,
    text_in    TEXT,
    intent     TEXT,
    speech_out TEXT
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
    _migrate(conn)
    return conn


MIGRATIONS = {  # table -> columns added after v0.1 (CREATE TABLE IF NOT EXISTS won't add them)
    "price_bars": {"deliv_qty": "REAL", "deliv_pct": "REAL", "source": "TEXT"},
    "filings": {"bullets": "TEXT"},            # Scanner agent's 3-bullet summary (JSON list)
    "watchlist": {"name": "TEXT"},             # company name, so Jarvis understands "Coal India"
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.commit()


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
def upsert_bars(conn, df: pd.DataFrame, table: str = "price_bars") -> int:
    """df columns: symbol, date, open, high, low, close, volume [, deliv_qty, deliv_pct, source]"""
    if df is None or df.empty:
        return 0
    cols = ["symbol", "date", "open", "high", "low", "close", "volume"]
    extra = [c for c in (["deliv_qty", "deliv_pct", "source"] if table == "price_bars" else ["source"]) if c in df]
    cols += extra
    d = df[cols].copy()
    d["date"] = d["date"].map(lambda v: _iso(v)[:10] if not isinstance(v, str) else v[:10])
    d["volume"] = d["volume"].fillna(0)
    d = d.dropna(subset=["open", "high", "low", "close"])
    recs = [tuple(None if (isinstance(x, float) and x != x) else x for x in r) for r in d.itertuples(index=False)]
    qs = ",".join("?" * len(cols))
    with tx(conn):
        conn.executemany(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES ({qs})", recs)
    return len(recs)


def get_bars(conn, symbol: str, start: str | None = None, end: str | None = None, adjusted: bool = True) -> pd.DataFrame:
    """Adjusted bars when available (backtests, charts), else raw bhavcopy bars."""
    tables = ("adj_bars", "price_bars") if adjusted else ("price_bars",)
    for table in tables:
        sql, p = f"SELECT date, open, high, low, close, volume FROM {table} WHERE symbol=?", [symbol]
        if start:
            sql += " AND date>=?"
            p.append(start)
        if end:
            sql += " AND date<=?"
            p.append(end)
        df = pd.read_sql_query(sql + " ORDER BY date", conn, params=p)
        if not df.empty:
            df["date"] = pd.to_datetime(df["date"])
            return df.set_index("date")
    return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])


def delivery(conn, symbol: str, days: int = 60) -> pd.DataFrame:
    return pd.read_sql_query(
        "SELECT date, close, volume, deliv_qty, deliv_pct FROM price_bars WHERE symbol=? AND deliv_pct IS NOT NULL "
        "ORDER BY date DESC LIMIT ?", conn, params=(symbol, days)).iloc[::-1]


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
