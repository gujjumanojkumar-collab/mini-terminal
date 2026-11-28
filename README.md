# Mini Terminal: NSE / BSE

A personal, lightweight "mini-Bloomberg" for Indian equities, built **only on free data sources** (Phase 1–2):

1. **Filings intelligence**: exact quarterly figures from **NSE XBRL** (Revenue, EBITDA/OPM, PAT, EPS, YoY/QoQ). PDF parsing covers board outcomes and red flags. Claude can optionally read PDFs too.
2. **Corporate actions and dividend calendar**: ex-dates, record dates, board meetings, yield, and Telegram alerts.
3. **Smart money**: daily **delivery %** (sec_bhavdata_full), **bulk/block deals**, **FII/DII flows**, **insider (PIT) and SAST** disclosures.
4. **Backtester**: runs on **split/dividend-adjusted** candles (yfinance), so bonus and split days don't trigger false stop-losses. Full Indian charges and slippage.
5. **Execution bridge**: built for **Kite Connect Personal (free)**, orders and GTT only. Stays in PAPER mode until you enable live trading. Ready for SEBI's retail algo rules (static IP, daily 2FA login, fewer than 10 orders per second, kill switch).
6. **Macro panel**: repo rate, CPI and IIP (optional).
7. **Jarvis voice co-pilot**: ask out loud for a morning briefing, a stock check or today's bulk deals. Jarvis can prepare paper GTT orders, but nothing is placed until you **say a 4-digit code or click Confirm**. Runs on free, local tools: faster-whisper, Kokoro-82M, openWakeWord, and optionally Ollama. See **[docs/JARVIS.md](docs/JARVIS.md)**.

> This is a personal research tool, not investment advice. Backtests flatter strategies, so trust only out-of-sample and paper results after costs.

## Two ways to run it

| | **Local / VPS terminal** (full) | **Vercel site** (read-only) |
|---|---|---|
| UI | Streamlit `ui/app.py` | `public/index.html` + FastAPI at `/api` |
| Data | Scrapes free sources on a schedule | Shows `web/snapshot.db` you export, else **made-up demo data** |
| Orders | Paper, or live via Kite (static IP) | Disabled (HTTP 403) |

NSE blocks most cloud and serverless IPs, and SEBI requires orders from a registered static IP. So **fetching and trading run on your PC or an Indian VPS**. Vercel only *displays* the data.

### Local quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-local.txt
cp .env.example .env
python scripts/demo_data.py        # MADE-UP data, fake symbols DEMOA…DEMOE
streamlit run ui/app.py            # dashboard at http://localhost:8501
uvicorn terminal.server:app        # web dashboard + Jarvis at http://localhost:8000
pytest                             # offline test suite
```

### Real data (all free)

Delete `data/terminal.db`, add your symbols in the **Data** tab, then:

```bash
python -m terminal.jobs adjusted 5     # 5 years of adjusted candles (yfinance) for backtests/charts
python -m terminal.jobs eod 30         # last 30 days of NSE EOD + delivery %
python -m terminal.jobs actions        # dividends, splits, bonuses, board meetings
python -m terminal.jobs filings        # XBRL financials + board-outcome PDFs
python -m terminal.jobs postmarket     # EOD + bulk/block + FII/DII + insider (after 18:00 IST)
python -m terminal.jobs macro          # needs data/macro_manual.csv (see docs/macro_manual.example.csv)
python -m terminal.jobs sources        # which adapter serves what
python -m terminal.scheduler           # run everything on an IST schedule (post-market job at 18:35)
```

See **[docs/DATA_SOURCES.md](docs/DATA_SOURCES.md)** for every source's limits, such as NSE cookie expiry, the DATE1 holiday check and yfinance's intraday caps, and for how retries and fallbacks handle them.

### Deploy the read-only site on Vercel

1. Push this repo to GitHub.
2. In Vercel, go to **Add New → Project** and import the repo. No settings are needed: `vercel.json`, `api/index.py` and the lean `requirements.txt` cover it.
3. To show *your* data instead of demo data:
   ```bash
   python scripts/export_snapshot.py --years 3
   git add web/snapshot.db && git commit -m "Refresh snapshot" && git push
   ```
   The snapshot skips trade logs and positions. Vercel redeploys automatically on each push.

## Layout

```
data_adapters/        free-source adapters + registry (swap in paid feeds later)
terminal/
  config.py db.py     settings, SQLite schema (Postgres: sql/postgres_schema.sql)
  parsing/            PDF parser (regex, OCR fallback, optional Claude)
  strategy/           costs, indicators, rules, backtester
  execution/          risk, brokers (Paper, Kite Personal), bridge
  jobs.py scheduler.py alerts.py api.py
agents/               Jarvis: nlu, briefing, guardrail (confirm-before-trade), scanner, orchestrator
voice/                faster-whisper STT, Kokoro TTS, openWakeWord, WebSocket/HTTP voice endpoints
api/index.py          Vercel entry (read-only API under /api)
public/index.html     Vercel dashboard
ui/app.py             Streamlit dashboard (local)
scripts/              demo_data.py, kite_login.py, export_snapshot.py
docs/                 DATA_SOURCES.md, JARVIS.md, macro_manual.example.csv
```

## Adding a paid feed later (no dashboard changes)

1. Write a class in `data_adapters/` with the same method as the free one, for example `adjusted_daily(symbol, start, end, exchange)` returning the same columns. Set `paid = True`. See `paid_stub.py`.
2. Register it in `Registry._factories`.
3. Set `ALLOW_PAID_FEEDS=1` and `DATA_CHAIN_ADJUSTED_PRICES=my_paid_feed,yfinance`.

## Going live (do these in order)

1. Run PAPER for at least `MIN_PAPER_DAYS` (default 30) trading days. Compare paper results with the backtest.
2. Get a **static IP** (Indian VPS), register it in the Kite developer console, and set `KITE_STATIC_IP`.
3. Log in each morning: `python scripts/kite_login.py`, then `python scripts/kite_login.py <request_token>`. Tokens expire at 06:00 IST.
4. Set `TRADING_MODE=LIVE` and `ENABLE_LIVE_TRADING=I_ACCEPT_THE_RISK`. Start with 10–20% of the planned capital.
5. On the free Personal tier, entry prices come from the latest free EOD close. Pass an explicit price for intraday entries.
6. Connect Kite order updates to `ExecutionBridge.on_live_fill()`. That places the GTT stop once a fill is confirmed.
