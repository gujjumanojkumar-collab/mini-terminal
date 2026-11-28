# Free data sources: what each one gives, and how it breaks

Phase 1 and Phase 2 use **only free, no-subscription sources**. Each source is one adapter in `data_adapters/`. The dashboard and jobs ask the `Registry` for a *capability*, never a website. So a paid feed can replace or back up any source later by adding one class and one env var.

```
data_adapters/
  base.py             HostRateLimiter (2–3 s random gap per host), HttpClient (browser headers,
                      retries with backoff), Cache (raw files on disk + fetch_log table in SQLite)
  nse_session.py      NSE cookie session: warm-up, refresh every 4 min and on 401/403,
                      nsepython (curl_cffi) fallback transport
  nse_archives.py     EOD OHLCV + Delivery % (sec_bhavdata_full) → UDiFF → jugaad-data
  yfinance_adapter.py split/dividend-adjusted daily candles (.NS → .BO fallback)
  adjust.py           local split/bonus adjustment (fallback when yfinance fails)
  nse_corporate.py    corporate actions, board meetings, announcements (JSON → RSS); BSE announcements
  xbrl.py             exact quarterly financials from NSE XBRL (Revenue, EBITDA/OPM, PAT, EPS)
  institutional.py    bulk/block deals, FII/DII flows, insider (PIT) + SAST disclosures
  macro.py            repo rate, CPI, IIP (manual CSV → RBI site → MoSPI, experimental)
  paid_stub.py        example paid adapter (Kite historical): skipped unless ALLOW_PAID_FEEDS=1
  registry.py         capability → ordered adapter chain, fallback, paid-feed guard
```

## Capability chains (defaults)

| Capability | Chain (tried in order) | Stored in |
|---|---|---|
| `eod_prices` | nse_archives (full bhavdata → jugaad-data → UDiFF) | `price_bars` (+ `deliv_qty`, `deliv_pct`) |
| `adjusted_prices` | yfinance (.NS → .BO) → *local split/bonus adjust* → (kite_historical, paid, off) | `adj_bars` |
| `corporate_actions`, `board_meetings` | nse_corporate | `dividend_calendar` |
| `announcements` | nse_corporate (JSON → RSS) → bse | `filings` (PDF parse) |
| `financials` | nse_xbrl | `filings` (`parse_method='xbrl'`) |
| `bulk_block_deals` | nse_institutional (archive CSV → JSON API) | `deals` |
| `fii_dii` | nse_institutional | `fii_dii` |
| `insider_trades` | nse_institutional (PIT + SAST Reg 29) | `insider_trades` |
| `macro` | macro (manual CSV → RBI → MoSPI) | `macro` |

To change a chain, set an env var, e.g. `DATA_CHAIN_ADJUSTED_PRICES=yfinance`. `python -m terminal.jobs sources` prints the active chains.

## Reliability limits and how the code handles them

| Source | Known limits | Handling in code |
|---|---|---|
| **NSE JSON API** (`www.nseindia.com/api/*`) | Akamai bot protection. Needs cookies from an HTML page first. Cookies expire in minutes. Many cloud/datacenter IPs (incl. Vercel, most US clouds) are blocked outright. Undocumented; paths and fields change. | Cookie warm-up, refresh every 240 s and on any 401/403. 2–3 s random gap. 3 attempts with backoff. Then `nsepython.nsefetch` (browser TLS fingerprint). Then RSS for announcements. Parsers use `.get()` with several field names. |
| **NSE archives** (`nsearchives.nseindia.com`) | Files appear ~18:00–20:00 IST. Holidays give 404, or sometimes a stale copy of the previous day. | 404 → "not available" (no retry storm). **`DATE1` column must equal the requested date**, else the file is rejected and *not* cached, and the day is logged as `missing`. Past days are cached forever, so re-runs never re-download. Second run at 20:35. |
| **sec_bhavdata_full** | Delivery data missing ("-") for some series. Pre-2020 files slow or missing. | `-` → NULL, not a crash. Falls back to UDiFF for OHLCV only. |
| **yfinance** | Unofficial and rate-limited (HTTP 429 / `YFRateLimitError`). Intraday caps: **1m = last ~30 days** (7 days per request); 2m–30m/90m = 60 days; 60m = 730 days. Gaps for small caps/SME. | Backoff retries. `.NS` → `.BO` fallback. Local split/bonus adjustment when Yahoo fails. `check_interval()` refuses impossible intraday ranges up front. 6 h cache. |
| **NSE XBRL** | Banks, NBFCs and insurers use other tags. Older filings (< ~2019) vary. | Several tag names per field. `parse_confidence=0.3` when revenue/PAT missing; PDF parser still runs on board outcomes. |
| **Bulk/block CSV** | Overwritten daily. Running before ~18:00 can return the previous day. | Rows keyed on (date, kind, symbol, client, side, qty), so re-ingesting is harmless. JSON history API as fallback. |
| **FII/DII** | Provisional. **Only the latest day is served**, so a missed day is lost from this source. | Scheduled every weekday at 18:35 and 20:35. Stored permanently in `fii_dii`. |
| **Insider (PIT) / SAST** | Large and slow. Field names drift. | 3-day rolling window, raw JSON kept in `raw` column, de-duplicated by unique index. |
| **RBI / MoSPI** | RBI DBIE has no stable API (interactive downloads). The homepage scrape breaks if the layout changes. MoSPI API paths are **experimental here**. | `data/macro_manual.csv` always wins: type the official figure monthly. Columns: `indicator,value,unit,as_of,note` with `REPO`, `CPI_YOY`, `IIP_YOY`. |
| **jugaad-data / nsepython** | Community libraries; they break when NSE changes things, like everything else here. | Optional. Imported only as fallbacks, so the app works without them. |

## Be a good citizen

- **Request spacing:** keep the 2–3 s gap per host (`HostRateLimiter`). Don't parallelise against NSE.
- **Personal use:** use these feeds for personal research. Redistributing exchange data needs a licence from the exchange.
- **The hosted Vercel site:** it never scrapes. It shows a snapshot you export (`scripts/export_snapshot.py`) or demo data.

## Kite Connect: Personal (free) tier

The execution bridge is set up for **Kite Connect Personal**, which covers orders and GTT only. It has **no quotes and no historical data**. With `KITE_TIER=personal` (the default), the broker takes prices from the free EOD data (`price_bars`), never from Kite's quote API. The bridge stays in **PAPER** mode until you set `TRADING_MODE=LIVE` *and* `ENABLE_LIVE_TRADING=I_ACCEPT_THE_RISK` *and* have at least 30 paper-trading days recorded.
