-- PostgreSQL version of the schema (terminal/db.py holds the SQLite one used by default).
CREATE TABLE IF NOT EXISTS watchlist (
    id          SERIAL PRIMARY KEY,
    symbol      TEXT NOT NULL,
    exchange    TEXT NOT NULL DEFAULT 'NSE',
    bse_code    TEXT,
    isin        TEXT,
    sector      TEXT,
    notes       TEXT,
    alert_days  INT NOT NULL DEFAULT 5,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    added_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (symbol, exchange)
);

CREATE TABLE IF NOT EXISTS filings (
    id               SERIAL PRIMARY KEY,
    symbol           TEXT NOT NULL,
    source           TEXT NOT NULL CHECK (source IN ('NSE','BSE','MANUAL')),
    category         TEXT NOT NULL,
    subject          TEXT,
    filed_at         TIMESTAMPTZ NOT NULL,
    pdf_url          TEXT NOT NULL UNIQUE,
    pdf_sha256       TEXT,
    period_end       DATE,
    consolidated     BOOLEAN,
    unit             TEXT,
    revenue_cr       NUMERIC(14,2),
    ebitda_cr        NUMERIC(14,2),
    opm_pct          NUMERIC(6,2),
    pat_cr           NUMERIC(14,2),
    eps              NUMERIC(10,2),
    revenue_qoq_pct  NUMERIC(7,2),
    revenue_yoy_pct  NUMERIC(7,2),
    pat_qoq_pct      NUMERIC(7,2),
    pat_yoy_pct      NUMERIC(7,2),
    guidance         TEXT,
    red_flags        JSONB NOT NULL DEFAULT '[]',
    summary          TEXT,
    parse_method     TEXT,
    parse_confidence NUMERIC(3,2),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_filings_symbol ON filings (symbol, filed_at DESC);

CREATE TABLE IF NOT EXISTS dividend_calendar (
    id               SERIAL PRIMARY KEY,
    symbol           TEXT NOT NULL,
    exchange         TEXT NOT NULL,
    event_type       TEXT NOT NULL,
    purpose          TEXT NOT NULL DEFAULT '',
    dividend_type    TEXT,
    amount_per_share NUMERIC(10,2),
    face_value       NUMERIC(10,2),
    meeting_date     DATE,
    ex_date          DATE,
    record_date      DATE,
    yield_at_ex_pct  NUMERIC(6,3),
    alerted_at       TIMESTAMPTZ,
    fetched_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_divcal ON dividend_calendar
    (symbol, exchange, event_type, COALESCE(ex_date,'1900-01-01'), COALESCE(meeting_date,'1900-01-01'), purpose);

CREATE TABLE IF NOT EXISTS price_bars (
    symbol TEXT NOT NULL, date DATE NOT NULL,
    open NUMERIC(12,2) NOT NULL, high NUMERIC(12,2) NOT NULL, low NUMERIC(12,2) NOT NULL,
    close NUMERIC(12,2) NOT NULL, volume BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS positions (
    id            SERIAL PRIMARY KEY,
    mode          TEXT NOT NULL CHECK (mode IN ('PAPER','LIVE')),
    strategy_id   TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    exchange      TEXT NOT NULL,
    product       TEXT NOT NULL,
    qty           INT NOT NULL,
    avg_price     NUMERIC(12,2) NOT NULL,
    stop_loss     NUMERIC(12,2) NOT NULL,
    target        NUMERIC(12,2),
    highest_close NUMERIC(12,2),
    gtt_id        BIGINT,
    opened_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at     TIMESTAMPTZ,
    exit_price    NUMERIC(12,2),
    realized_pnl  NUMERIC(12,2)
);

CREATE TABLE IF NOT EXISTS trade_log (
    id              BIGSERIAL PRIMARY KEY,
    ts              TIMESTAMPTZ NOT NULL DEFAULT now(),
    mode            TEXT NOT NULL CHECK (mode IN ('BACKTEST','PAPER','LIVE')),
    strategy_id     TEXT NOT NULL,
    symbol          TEXT NOT NULL,
    exchange        TEXT NOT NULL,
    side            TEXT NOT NULL CHECK (side IN ('BUY','SELL')),
    qty             INT NOT NULL,
    order_type      TEXT NOT NULL,
    product         TEXT NOT NULL,
    limit_price     NUMERIC(12,2),
    fill_price      NUMERIC(12,2),
    stop_loss       NUMERIC(12,2),
    target          NUMERIC(12,2),
    charges         NUMERIC(10,2),
    broker_order_id TEXT,
    gtt_id          BIGINT,
    status          TEXT NOT NULL,
    reason          TEXT,
    realized_pnl    NUMERIC(12,2)
);
CREATE INDEX IF NOT EXISTS ix_trade_log_ts ON trade_log (ts DESC, mode);

-- ---------------------------------------------------------------- free data layer
ALTER TABLE price_bars ADD COLUMN IF NOT EXISTS deliv_qty BIGINT;
ALTER TABLE price_bars ADD COLUMN IF NOT EXISTS deliv_pct NUMERIC(6,2);
ALTER TABLE price_bars ADD COLUMN IF NOT EXISTS source TEXT;

CREATE TABLE IF NOT EXISTS adj_bars (
    symbol TEXT NOT NULL, date DATE NOT NULL,
    open NUMERIC(12,2) NOT NULL, high NUMERIC(12,2) NOT NULL, low NUMERIC(12,2) NOT NULL,
    close NUMERIC(12,2) NOT NULL, volume BIGINT NOT NULL DEFAULT 0, source TEXT,
    PRIMARY KEY (symbol, date)
);

CREATE TABLE IF NOT EXISTS deals (
    deal_date DATE NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('BULK','BLOCK')), symbol TEXT NOT NULL,
    security_name TEXT, client_name TEXT NOT NULL DEFAULT '', side TEXT NOT NULL DEFAULT '',
    qty NUMERIC(16,0) NOT NULL DEFAULT 0, price NUMERIC(12,2), remarks TEXT, source TEXT,
    PRIMARY KEY (deal_date, kind, symbol, client_name, side, qty)
);

CREATE TABLE IF NOT EXISTS fii_dii (
    trade_date DATE NOT NULL, category TEXT NOT NULL CHECK (category IN ('FII','DII')),
    buy_cr NUMERIC(14,2), sell_cr NUMERIC(14,2), net_cr NUMERIC(14,2), source TEXT,
    PRIMARY KEY (trade_date, category)
);

CREATE TABLE IF NOT EXISTS insider_trades (
    id BIGSERIAL PRIMARY KEY, symbol TEXT NOT NULL, person TEXT, category TEXT, txn_type TEXT,
    security_type TEXT, qty NUMERIC(16,0), value NUMERIC(16,2), mode TEXT, txn_from DATE, txn_to DATE,
    disclosed_at TEXT, regulation TEXT, raw JSONB
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_insider ON insider_trades
    (symbol, COALESCE(person,''), COALESCE(txn_type,''), COALESCE(qty,0), COALESCE(disclosed_at,''), regulation);

CREATE TABLE IF NOT EXISTS macro (
    indicator TEXT NOT NULL, as_of TEXT NOT NULL, value NUMERIC(10,3) NOT NULL,
    unit TEXT, source TEXT, note TEXT, PRIMARY KEY (indicator, as_of)
);

CREATE TABLE IF NOT EXISTS fetch_log (
    source TEXT NOT NULL, key TEXT NOT NULL, url TEXT, path TEXT, status TEXT NOT NULL,
    rows INT, error TEXT, fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (source, key)
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- ---------------------------------------------------------------- Jarvis
ALTER TABLE filings ADD COLUMN IF NOT EXISTS bullets JSONB;
ALTER TABLE watchlist ADD COLUMN IF NOT EXISTS name TEXT;

CREATE TABLE IF NOT EXISTS pending_orders (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL, expires_at TIMESTAMPTZ NOT NULL,
    code TEXT NOT NULL, status TEXT NOT NULL CHECK (status IN ('PENDING','CONFIRMED','CANCELLED','EXPIRED','REJECTED','FAILED')),
    mode TEXT NOT NULL, symbol TEXT NOT NULL, exchange TEXT NOT NULL DEFAULT 'NSE', side TEXT NOT NULL, order_type TEXT NOT NULL,
    qty INT NOT NULL, price NUMERIC(12,2) NOT NULL, stop NUMERIC(12,2) NOT NULL, target NUMERIC(12,2), risk_rupees NUMERIC(12,2),
    readback TEXT NOT NULL, source_text TEXT, attempts INT NOT NULL DEFAULT 0, confirmed_via TEXT, decided_at TIMESTAMPTZ, result TEXT
);

CREATE TABLE IF NOT EXISTS gtt_entries (
    id SERIAL PRIMARY KEY, mode TEXT NOT NULL, strategy_id TEXT NOT NULL, symbol TEXT NOT NULL, exchange TEXT NOT NULL,
    product TEXT NOT NULL, trigger NUMERIC(12,2) NOT NULL, direction TEXT NOT NULL DEFAULT 'UP', qty INT NOT NULL DEFAULT 0,
    stop NUMERIC(12,2) NOT NULL, target NUMERIC(12,2), status TEXT NOT NULL DEFAULT 'ACTIVE', broker_gtt_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(), triggered_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS agent_log (
    id BIGSERIAL PRIMARY KEY, ts TIMESTAMPTZ NOT NULL DEFAULT now(), session_id TEXT, channel TEXT, agent TEXT,
    text_in TEXT, intent JSONB, speech_out TEXT
);
