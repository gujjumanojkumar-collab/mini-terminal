"""Dark-mode terminal dashboard:  streamlit run ui/app.py"""
from __future__ import annotations

import sys
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from terminal import db, jobs  # noqa: E402
from terminal.config import get_settings  # noqa: E402
from terminal.execution.bridge import ExecutionBridge  # noqa: E402
from terminal.execution.risk import RiskError  # noqa: E402
from terminal.strategy import indicators as ind  # noqa: E402
from terminal.strategy.backtest import BacktestConfig, run_backtest  # noqa: E402
from terminal.strategy.costs import charges, round_trip_cost_pct  # noqa: E402
from terminal.strategy.rules import STRATEGIES  # noqa: E402

ACCENT = "#F5A623"
GRID = "#2A323C"
MUTED = "#9AA4AF"

st.set_page_config(page_title="Mini Terminal · NSE/BSE", page_icon="📈", layout="wide")
st.markdown(
    """<style>
    .block-container {padding-top: 1.2rem;}
    [data-testid="stMetricValue"] {font-size: 1.4rem;}
    .flag {color:#FF6B6B; font-weight:600}
    </style>""",
    unsafe_allow_html=True,
)

S = get_settings()


@st.cache_resource
def conn():
    return db.connect(S.db_path)


C = conn()


def line_chart(df: pd.DataFrame, x: str, y: str, title: str, fmt: str = ",.0f", height: int = 260):
    base = alt.Chart(df).encode(
        x=alt.X(f"{x}:T", title=None, axis=alt.Axis(grid=False, labelColor=MUTED, domainColor=GRID, tickColor=GRID)),
        y=alt.Y(f"{y}:Q", title=None, scale=alt.Scale(zero=False),
                axis=alt.Axis(gridColor=GRID, labelColor=MUTED, domain=False, ticks=False, format=fmt)),
    )
    line = base.mark_line(color=ACCENT, strokeWidth=2)
    hover = alt.selection_point(fields=[x], nearest=True, on="pointerover", empty=False)
    pts = base.mark_point(color=ACCENT, size=70, filled=True).encode(
        opacity=alt.condition(hover, alt.value(1), alt.value(0)),
        tooltip=[alt.Tooltip(f"{x}:T", title="Date"), alt.Tooltip(f"{y}:Q", title=title, format=fmt)],
    ).add_params(hover)
    rule = base.mark_rule(color=MUTED, strokeWidth=1).encode(opacity=alt.condition(hover, alt.value(0.6), alt.value(0)))
    chart = (line + pts + rule).properties(height=height, title=alt.TitleParams(title, color="#E6E8EB", anchor="start"))
    st.altair_chart(chart.configure_view(strokeWidth=0).configure(background="transparent"), width="stretch")


def fmt_flags(flags) -> str:
    return ", ".join(f["flag"] if isinstance(f, dict) else str(f) for f in (flags or [])) or "—"


# ------------------------------------------------------------------ header
mode_badge = "🟢 PAPER" if S.mode != "LIVE" else "🔴 LIVE"
st.title("Mini Terminal · NSE / BSE")
st.caption(f"{mode_badge} · DB {Path(S.db_path).name} · personal research tool, not investment advice")

wl = db.watchlist(C)
if not wl:
    st.info("Empty database. Run `python scripts/demo_data.py` for made-up demo data, "
            "or add symbols in the **Data** tab and load prices.")

tab_over, tab_fil, tab_cal, tab_smart, tab_bt, tab_ex, tab_data = st.tabs(
    ["Overview", "Filings", "Dividend calendar", "Smart money", "Backtest", "Execution", "Data"]
)

# ------------------------------------------------------------------ overview
with tab_over:
    rows = []
    for w in wl:
        bars = db.get_bars(C, w["symbol"])
        if bars.empty:
            rows.append({"Symbol": w["symbol"], "Close": None})
            continue
        c = bars["close"]
        rows.append({
            "Symbol": w["symbol"],
            "Close": round(c.iloc[-1], 2),
            "1D %": round(100 * (c.iloc[-1] / c.iloc[-2] - 1), 2) if len(c) > 1 else None,
            "1M %": round(100 * (c.iloc[-1] / c.iloc[-22] - 1), 2) if len(c) > 22 else None,
            "vs 200DMA %": round(100 * (c.iloc[-1] / ind.sma(c, 200).iloc[-1] - 1), 2) if len(c) >= 200 else None,
            "Sector": w["sector"],
        })
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Watchlist")
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        if wl:
            sym = st.selectbox("Chart", [w["symbol"] for w in wl])
            bars = db.get_bars(C, sym)
            if len(bars):
                line_chart(bars.reset_index()[["date", "close"]], "date", "close", f"{sym} close (₹)", ",.2f")
    with right:
        st.subheader("Next 14 days")
        ev = db.upcoming_events(C, 14, db.watch_symbols(C))
        if ev:
            st.dataframe(
                pd.DataFrame(ev)[["symbol", "event_type", "amount_per_share", "ex_date", "meeting_date", "purpose"]],
                hide_index=True, width="stretch",
            )
        else:
            st.write("Nothing scheduled for watchlist symbols.")
        st.subheader("Latest filings")
        for f in db.filings(C, limit=6):
            flag = f" <span class='flag'>⚠ {fmt_flags(f['red_flags'])}</span>" if f["red_flags"] else ""
            st.markdown(f"**{f['symbol']}** · {f['filed_at'][:10]} · {f['summary']}{flag}", unsafe_allow_html=True)

# ------------------------------------------------------------------ filings
with tab_fil:
    sym = st.selectbox("Symbol", ["All"] + [w["symbol"] for w in wl], key="fil_sym")
    fl = db.filings(C, None if sym == "All" else sym, limit=300)
    if fl:
        df = pd.DataFrame(fl)
        df["red_flags"] = df["red_flags"].map(fmt_flags)
        st.dataframe(
            df[["symbol", "filed_at", "category", "revenue_cr", "opm_pct", "pat_cr", "revenue_yoy_pct",
                "pat_yoy_pct", "red_flags", "summary", "parse_method", "parse_confidence", "pdf_url"]],
            hide_index=True, width="stretch",
            column_config={"pdf_url": st.column_config.LinkColumn("PDF")},
        )
    else:
        st.write("No filings yet. Use **Data → Fetch new filings**, or parse a PDF below.")

    st.subheader("Parse a PDF")
    up = st.file_uploader("Results / board-outcome PDF", type="pdf")
    use_llm = st.checkbox("Also ask Claude (needs ANTHROPIC_API_KEY)", value=False)
    if up:
        from terminal.parsing.filing_parser import analyse_pdf

        try:
            res = analyse_pdf(up.read(), use_llm=use_llm, llm_model=S.llm_model, llm_only_if_unsure=False)
            st.success(res["summary"])
            st.json(res)
        except Exception as e:
            st.error(f"Could not parse: {e}")

# ------------------------------------------------------------------ calendar
with tab_cal:
    days = st.slider("Days ahead", 7, 90, 30)
    only_watch = st.toggle("Watchlist only", value=True)
    ev = db.upcoming_events(C, days, db.watch_symbols(C) if only_watch else None)
    if ev:
        df = pd.DataFrame(ev)
        st.dataframe(
            df[["symbol", "exchange", "event_type", "dividend_type", "amount_per_share", "yield_at_ex_pct",
                "ex_date", "record_date", "meeting_date", "purpose"]],
            hide_index=True, width="stretch",
        )
        divs = df[df.event_type == "DIVIDEND"]
        if len(divs):
            st.caption(
                "Reminder: to get a dividend you must hold the shares at the close of the trading day "
                "BEFORE the ex-date (T+1 settlement). The price usually drops by about the dividend on the ex-date."
            )
    else:
        st.write("No events in range. Use **Data → Refresh corporate actions**.")

# ------------------------------------------------------------------ smart money
with tab_smart:
    flows = pd.DataFrame(db.rows(C, "SELECT * FROM fii_dii ORDER BY trade_date DESC LIMIT 60"))
    if len(flows):
        st.subheader("FII / DII net (₹ cr)")
        piv = flows.pivot_table(index="trade_date", columns="category", values="net_cr").reset_index()
        long = piv.melt("trade_date", var_name="who", value_name="net_cr").dropna()
        long["day"] = long["trade_date"].str[5:]  # one slot per trading day, no weekend gaps
        bars = alt.Chart(long).mark_bar(cornerRadiusEnd=4).encode(
            x=alt.X("day:O", title=None, sort=None, axis=alt.Axis(labelAngle=0, labelOverlap=True)),
            xOffset=alt.XOffset("who:N", sort=["FII", "DII"]), y=alt.Y("net_cr:Q", title=None),
            color=alt.Color("who:N", scale=alt.Scale(domain=["FII", "DII"], range=["#4F8FE8", "#D48A10"]),
                            legend=alt.Legend(orient="top", title=None)),
            tooltip=[alt.Tooltip("trade_date:N", title="Date"), "who:N", alt.Tooltip("net_cr:Q", format=",.0f", title="Net ₹ cr")],
        ).properties(height=260)
        st.altair_chart(bars.configure(background="transparent"), width="stretch")
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Bulk & block deals")
        st.dataframe(pd.DataFrame(db.rows(C, "SELECT deal_date, kind, symbol, client_name, side, qty, price FROM deals "
                                             "ORDER BY deal_date DESC LIMIT 300")), hide_index=True, width="stretch")
    with c2:
        st.subheader("Insider / SAST")
        st.dataframe(pd.DataFrame(db.rows(C, "SELECT disclosed_at, symbol, person, category, txn_type, qty, regulation "
                                             "FROM insider_trades ORDER BY disclosed_at DESC LIMIT 300")), hide_index=True, width="stretch")
    st.subheader("Delivery % (watchlist, latest vs 20-day average)")
    drows = []
    for w in wl:
        d = db.delivery(C, w["symbol"], 21)
        if len(d) > 1:
            drows.append({"Symbol": w["symbol"], "Delivery %": d["deliv_pct"].iloc[-1],
                          "20d avg %": round(d["deliv_pct"].iloc[:-1].mean(), 1)})
    st.dataframe(pd.DataFrame(drows), hide_index=True, width="stretch")
    mac = db.rows(C, "SELECT * FROM macro ORDER BY as_of DESC")
    if mac:
        st.subheader("Macro")
        cols = st.columns(len({m['indicator'] for m in mac}))
        for col, ind in zip(cols, sorted({m["indicator"] for m in mac})):
            m = next(x for x in mac if x["indicator"] == ind)
            col.metric(ind, f"{m['value']}{m['unit']}", help=f"{m['as_of']} · {m['source']} {m['note'] or ''}")

# ------------------------------------------------------------------ backtest
with tab_bt:
    c1, c2, c3, c4 = st.columns(4)
    strat_id = c1.selectbox("Strategy", list(STRATEGIES))
    capital = c2.number_input("Capital ₹", 50_000, 50_000_000, int(S.capital), step=50_000)
    risk = c3.number_input("Risk per trade %", 0.25, 3.0, S.risk_per_trade_pct, step=0.25)
    maxpos = c4.number_input("Max positions", 1, 20, S.max_open_positions)
    c5, c6, c7, c8 = st.columns(4)
    stop_mult = c5.number_input("Initial stop × ATR", 1.0, 5.0, 2.0, step=0.5)
    trail_mult = c6.number_input("Trailing stop × ATR", 1.0, 6.0, 3.0, step=0.5)
    slip = c7.number_input("Slippage (bps)", 0.0, 100.0, S.slippage_bps, step=5.0)
    split = c8.text_input("Out-of-sample from (YYYY-MM-DD, optional)", "")
    syms = st.multiselect("Symbols", [w["symbol"] for w in wl], default=[w["symbol"] for w in wl])
    st.caption(f"Round-trip delivery cost on ₹1,00,000: ₹{charges(100000, 100000).total:,.2f} "
               f"({round_trip_cost_pct(100000):.3f}%) + slippage")
    if st.button("Run backtest", type="primary") and syms:
        prices = {s: db.get_bars(C, s) for s in syms}
        prices = {s: p for s, p in prices.items() if len(p) > 220}
        if not prices:
            st.error("Need at least ~220 daily bars per symbol.")
        else:
            cfg = BacktestConfig(capital=capital, risk_per_trade_pct=risk, max_positions=maxpos,
                                 atr_stop_mult=stop_mult, atr_trail_mult=trail_mult, slippage_bps=slip)
            filings = pd.DataFrame(db.filings(C, limit=100000))
            strat = STRATEGIES[strat_id]()
            runs = [("Full period", run_backtest(prices, strat, cfg, filings))]
            if split:
                runs = [("In-sample", run_backtest(prices, strat, cfg, filings, end=split)),
                        ("Out-of-sample", run_backtest(prices, strat, cfg, filings, start=split))]
            for name, res in runs:
                st.subheader(name)
                m = res.metrics
                k = st.columns(6)
                k[0].metric("Total return", f"{m.get('total_return_pct', 0):.1f}%")
                k[1].metric("CAGR", f"{m.get('cagr_pct', 0):.1f}%")
                k[2].metric("Max drawdown", f"{m.get('max_drawdown_pct', 0):.1f}%")
                k[3].metric("Sharpe", f"{m.get('sharpe', 0):.2f}")
                k[4].metric("Trades", m.get("trades", 0))
                k[5].metric("Win rate", f"{m.get('win_rate_pct', 0):.0f}%")
                if len(res.equity):
                    eq = res.equity.rename_axis("date").reset_index()
                    line_chart(eq, "date", "equity", "Equity (₹)")
                    dd = (100 * (res.equity / res.equity.cummax() - 1)).rename("drawdown").rename_axis("date").reset_index()
                    line_chart(dd, "date", "drawdown", "Drawdown (%)", ".1f", height=160)
                if len(res.trades):
                    st.dataframe(res.trades[["symbol", "entry_date", "entry", "qty", "initial_stop", "exit_date",
                                             "exit", "exit_reason", "pnl", "r"]], hide_index=True, width="stretch")
                st.caption(f"Charges paid: ₹{m.get('total_charges', 0):,.0f} · avg R {m.get('avg_r', 0)} · "
                           f"profit factor {m.get('profit_factor', 0)}")

# ------------------------------------------------------------------ execution
with tab_ex:
    try:
        br = ExecutionBridge(S, C)
        status = br.status()
    except RiskError as e:
        st.error(f"Execution bridge unavailable: {e}")
        br, status = None, None
    if br:
        k = st.columns(5)
        k[0].metric("Mode", status["mode"])
        k[1].metric("Kill switch", "ON" if status["kill_switch"] else "off")
        k[2].metric("Open positions", status["open_positions"])
        k[3].metric("Realised P&L today", f"₹{status['realized_pnl_today']:,.0f}")
        k[4].metric("Paper days", f"{status['paper_days']}/{status['min_paper_days']}")
        if status["kill_switch"]:
            st.error(f"Kill switch: {status['kill_reason']}")
            if st.button("Release kill switch"):
                br.release_kill_switch()
                st.rerun()
        elif st.button("🛑 KILL SWITCH — block all new orders"):
            br.engage_kill_switch("manual (dashboard)")
            st.rerun()

        st.subheader("Manual entry (goes through the same risk checks)")
        e1, e2, e3, e4, e5 = st.columns(5)
        sym = e1.selectbox("Symbol", [w["symbol"] for w in wl] or [""], key="ex_sym")
        lc = db.last_close(C, sym) or 0.0
        entry = e2.number_input("Entry ₹", 0.0, value=float(lc), step=0.05)
        stop = e3.number_input("Stop ₹", 0.0, value=round(lc * 0.95, 2), step=0.05)
        target = e4.number_input("Target ₹ (0 = none)", 0.0, value=round(lc * 1.15, 2), step=0.05)
        if e5.button("Place (" + status["mode"] + ")", type="primary") and sym:
            st.write(br.enter_long("manual", sym, entry, stop, target or None))
            st.rerun()

        st.subheader("Open positions")
        st.dataframe(pd.DataFrame(br.open_positions()), hide_index=True, width="stretch")
        st.subheader("Trade log")
        st.dataframe(pd.DataFrame(db.rows(C, "SELECT * FROM trade_log ORDER BY id DESC LIMIT 200")),
                     hide_index=True, width="stretch")

# ------------------------------------------------------------------ data
with tab_data:
    st.subheader("Watchlist")
    a1, a2, a3, a4 = st.columns([2, 1, 1, 1])
    new = a1.text_input("NSE symbol, e.g. ITC")
    bse = a2.text_input("BSE code (optional)")
    adays = a3.number_input("Alert days before", 1, 30, 5)
    if a4.button("Add") and new:
        db.add_to_watchlist(C, new, "NSE", bse_code=bse or None, alert_days=adays)
        st.rerun()
    if wl:
        rm = st.selectbox("Remove", [""] + [w["symbol"] for w in wl])
        if rm and st.button(f"Remove {rm}"):
            db.remove_from_watchlist(C, rm)
            st.rerun()

    st.subheader("Fetch")
    b1, b2, b3, b4 = st.columns(4)
    b5, b6, b7, b8 = st.columns(4)
    for col, label, fn in [
        (b1, "Refresh corporate actions", jobs.refresh_corporate_actions),
        (b2, "Fetch filings (XBRL + PDF)", jobs.refresh_filings),
        (b3, "Load 10 days EOD + delivery", lambda s, c: jobs.load_eod(s, c, days=10)),
        (b4, "Adjusted history (yfinance, 5y)", lambda s, c: jobs.load_adjusted(s, c, years=5)),
        (b5, "Post-market (deals, FII/DII, insider)", jobs.post_market),
        (b6, "Macro panel", jobs.refresh_macro),
        (b7, "Send due alerts", jobs.daily_alerts),
        (b8, "Show source chains", lambda s, c: jobs.registry(s).describe()),
    ]:
        if col.button(label):
            with st.spinner(label + "…"):
                try:
                    st.success(f"{label}: {fn(S, C)}")
                except Exception as e:
                    st.error(f"{label} failed: {e}")
    st.caption("Free sources only, 2–3 s between requests per host, raw files cached in data/cache. "
               "See docs/DATA_SOURCES.md for each feed's limits. First run: `python -m terminal.jobs adjusted 5`.")
