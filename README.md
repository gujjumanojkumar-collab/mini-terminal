# Mini Terminal: NSE / BSE

A personal, lightweight "mini-Bloomberg" for Indian equities:

1. **Filings intelligence**: fetches results and board-outcome PDFs from NSE and BSE, then pulls out Revenue, EBITDA, OPM, PAT, EPS and QoQ/YoY growth, and flags red items. Claude can optionally read the PDF as well.
2. **Corporate actions and dividend calendar**: tracks ex-dates, record dates, board meetings and dividend yield, and sends Telegram alerts N days ahead.
3. **Rule-based strategies and backtester**: combines fundamental triggers with technical filters. Every trade pays full Indian charges plus slippage.
4. **Kite execution bridge**: PAPER mode by default. LIVE mode is gated and built for SEBI's retail algo rules (static IP, daily 2FA login, fewer than 10 orders per second, kill switch).

> This is a personal research tool, not investment advice. Backtests flatter strategies, so trust only out-of-sample and paper results after costs.

## Quick start (no accounts needed)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python scripts/demo_data.py        # MADE-UP data for fake symbols DEMOA…DEMOE
streamlit run ui/app.py            # dark dashboard at http://localhost:8501
pytest                             # 28 tests
```

Start fresh with real data: delete `data/terminal.db`, add symbols in the **Data** tab, then:

```bash
python -m terminal.jobs prices 1500   # ~4 years of NSE bhavcopy for watchlist symbols (run overnight; 1 file/sec)
python -m terminal.jobs actions       # corporate actions + board meetings
python -m terminal.jobs filings       # new results PDFs, parsed
python -m terminal.scheduler          # keep everything updated on an IST schedule
uvicorn terminal.api:app --reload     # REST API for a future Next.js front end (/docs)
```

## Layout

```
terminal/
  config.py            settings from .env
  db.py                SQLite schema + helpers (Postgres version: sql/postgres_schema.sql)
  sources/nse_bse.py   NSE/BSE corporate actions, board meetings, announcements (rate-limited, cached)
  sources/bhavcopy.py  free official NSE daily prices
  parsing/filing_parser.py  PDF -> figures + red flags (regex, OCR fallback, optional Claude)
  strategy/costs.py    STT, stamp duty, exchange, SEBI, GST, DP charges
  strategy/indicators.py, rules.py, backtest.py
  execution/risk.py    sizing, trailing stop, rate limiter, kill switch
  execution/brokers.py PaperBroker, KiteBroker (LIMIT orders, GTT OCO, static-IP check, daily token)
  execution/bridge.py  every order: risk check -> rate limit -> broker -> journal
  jobs.py, scheduler.py, alerts.py, api.py
ui/app.py              Streamlit dashboard
scripts/demo_data.py, scripts/kite_login.py
```

## Going live (Sprint 4). Do these in order.

1. Run PAPER for at least `MIN_PAPER_DAYS` (default 30) trading days. Compare paper results with the backtest.
2. Rent a VPS with a **static IP** in an Indian region. Register that IP in the Kite developer console and set `KITE_STATIC_IP`.
3. Kite **Personal** (free) covers orders and GTT. **Connect** (₹500 a month) adds live quotes and historical data.
4. Log in every morning: `python scripts/kite_login.py`, then `python scripts/kite_login.py <request_token>`. Tokens expire at 06:00 IST.
5. Set `TRADING_MODE=LIVE` and `ENABLE_LIVE_TRADING=I_ACCEPT_THE_RISK`. Start with 10–20% of the planned capital.
6. In LIVE mode an order is only *placed*. Connect Kite postbacks or the order WebSocket to `ExecutionBridge.on_live_fill()`, which places the GTT stop once the fill is confirmed.

Safety rails built in:
- **Rate limit:** orders are spaced to ≤5 per second by default, with a hard cap of 8 per second. The SEBI retail threshold is 10.
- **Order type:** LIMIT orders with a small buffer, never naked MARKET orders.
- **Stops at the exchange:** stop-losses are GTTs on Zerodha's servers, so they still work if your machine dies.
- **Daily loss limit:** hitting the max daily loss turns on the kill switch. You can also turn it on with the dashboard button, `POST /killswitch`, or `touch data/KILL_SWITCH`. It blocks new entries and leaves existing stops in place.
- **Failed stop = halt:** if the GTT for a filled order fails, the kill switch turns on, because an unprotected position needs a human.

## Things to check before relying on this

- **Exchange endpoints:** the NSE/BSE JSON endpoints are unofficial, and their terms restrict automated use. If one breaks, find the new call in the browser's DevTools Network tab.
- **Charges:** charge rates in `strategy/costs.py` change. Check them against Zerodha's charges page.
- **Parser limits:** the regex parser assumes the standard SEBI results layout (current quarter, previous quarter, same quarter last year). Check `parse_confidence`. Below 0.67, enable `USE_LLM=1` or read the PDF yourself.
- **Backtest gaps:** dividends, splits and bonuses are not adjusted in bhavcopy prices. Add an adjustment step before running long backtests.
