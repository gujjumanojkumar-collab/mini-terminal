"""Market Briefing Agent: answers spoken questions about the watchlist.

Speech is kept to 2-4 short sentences; the full tables and PDF/XBRL citations go
to the screen in the same reply.
"""
from __future__ import annotations

from terminal import db

from . import tools
from .schemas import AgentReply, Citation, Intent, Table

NAME = "briefing"


def _cite(f: dict) -> Citation | None:
    url = f.get("pdf_url") or ""
    if url.startswith("http"):
        kind = "XBRL" if f.get("parse_method") == "xbrl" else "PDF"
        return Citation(label=f"{f['symbol']} {f['category'].replace('_', ' ').lower()} {f['filed_at'][:10]} ({kind})", url=url)
    return None


def morning_briefing(conn) -> AgentReply:
    w = db.watch_symbols(conn)
    divs = tools.upcoming_dividends(conn, 7, w)
    spikes = tools.delivery_spikes(conn, w, min_pct=40, top=5)
    fils = tools.recent_filings(conn, 2, w)
    dls = tools.deals(conn, 1, w)

    s = []
    mk = market_line(conn)
    if mk:
        s.append(mk)
    if divs:
        d = divs[0]
        more = f", and {len(divs) - 1} more this week" if len(divs) > 1 else ""
        amt = f" of {tools.fmt_inr(d['amount_per_share'], 2)} a share" if d.get("amount_per_share") else ""
        s.append(f"{d['symbol']} goes ex-dividend{amt} on {_spoken_date(d['ex_date'])}{more}.")
    else:
        s.append("No ex-dividend dates in your watchlist this week.")
    big = [x for x in spikes if x["ratio"] >= 1.3]
    if big:
        x = big[0]
        s.append(f"Biggest delivery spike yesterday: {x['symbol']} at {x['deliv_pct']:.0f} percent, against a "
                 f"{x['avg20']:.0f} percent average.")
    if fils:
        names = ", ".join(sorted({f["symbol"] for f in fils})[:3])
        s.append(f"New filings from {names}; details are on screen.")
    if dls:
        s.append(f"{len(dls)} bulk or block deal{'s' if len(dls) > 1 else ''} hit your watchlist.")
    if len(s) == 1 and not big:
        s.append("Nothing unusual in delivery data or filings.")

    tables = [
        Table(title="Ex-dividend in the next 7 days", columns=["Symbol", "₹/share", "Yield %", "Ex-date", "Record"],
              rows=[[d["symbol"], d["amount_per_share"], d["yield_at_ex_pct"], d["ex_date"], d["record_date"]] for d in divs]),
        Table(title="Delivery % vs 20-day average", columns=["Symbol", "Date", "Delivery %", "20d avg %", "× avg", "Close"],
              rows=[[x["symbol"], x["date"], x["deliv_pct"], x["avg20"], x["ratio"], x["close"]] for x in spikes]),
        Table(title="New filings (48 h)", columns=["Symbol", "Filed", "Type", "Summary"],
              rows=[[f["symbol"], f["filed_at"][:16], f["category"], " • ".join(f["bullets"]) or f["summary"]] for f in fils]),
        Table(title="Bulk / block deals", columns=["Date", "Type", "Symbol", "Client", "Side", "Qty", "Price"],
              rows=[[r["deal_date"], r["kind"], r["symbol"], r["client_name"], r["side"], r["qty"], r["price"]] for r in dls]),
    ]
    if len(s) > 4:  # keep it short: market + the 3 most useful lines
        s = s[:4]
    return AgentReply(agent=NAME, title="Morning briefing", speech=" ".join(s[:4]),
                      tables=[t for t in tables if t.rows], citations=[c for c in map(_cite, fils) if c])


def opportunities(conn, intent: Intent) -> AgentReply:
    from terminal import alert_rules

    items = alert_rules.build(conn, watch_only="watchlist" in (intent.raw or "").lower())
    if intent.symbol:
        items = [a for a in items if a["symbol"] == intent.symbol]
    if not items:
        return AgentReply(agent=NAME, title="Opportunities", speech="No open dividend, bonus, split, rights or buyback "
                          "deadlines right now. New announcements are collected three times a day.")
    top = items[:3]
    parts = [f"{a['symbol']} {a['type_label'].lower()}, buy by {_spoken_date(a['buy_by'])}" for a in top]
    more = f", plus {len(items) - 3} more on the Alerts tab" if len(items) > 3 else ""
    return AgentReply(agent=NAME, title="Opportunities you can act on",
                      speech=f"{len(items)} open: " + "; ".join(parts) + more + ".",
                      tables=[Table(title="Open deadlines", columns=["Buy by", "Stock", "Type", "What you get"],
                                    rows=[[a["buy_by"], a["symbol"], a["type_label"], a["what_you_get"]] for a in items[:10]])])


def market_line(conn, index_name: str = "NIFTY 500") -> str | None:
    try:
        from terminal.api import market_overview

        m = market_overview(conn, index_name, top=1)
    except Exception:  # noqa: BLE001 - no snapshot table yet
        return None
    if not m or not m["breadth"]["total"]:
        return None
    i, b, g = m.get("index") or {}, m["breadth"], (m["gainers"] or [{}])[0]
    top = f"; top gainer {g['symbol']} {g['pct_change']:+.1f} percent" if g.get("symbol") else ""
    if i.get("pct_change") is None:  # index level unavailable: breadth only
        return (f"On {_spoken_date(m['trade_date'])}, {b['advances']} {index_name.title()} stocks rose and "
                f"{b['declines']} fell{top}.")
    move = "rose" if i["pct_change"] >= 0 else "fell"
    return (f"On {_spoken_date(m['trade_date'])} the {index_name.title()} {move} "
            f"{abs(i['pct_change']):.2f} percent, with {b['advances']} stocks up and {b['declines']} down{top}.")


def market(conn) -> AgentReply:
    from terminal.api import market_overview

    m = market_overview(conn, "NIFTY 500", top=5)
    if not m:
        return AgentReply(agent=NAME, ok=False, title="Market", speech="I don't have a market snapshot yet.")
    t = lambda title, rows: Table(title=title, columns=["Symbol", "LTP", "% change"],  # noqa: E731
                                  rows=[[r["symbol"], r["ltp"], r["pct_change"]] for r in rows])
    return AgentReply(agent=NAME, title=f"NIFTY 500 · {m['trade_date']}", speech=market_line(conn) or "Here is the latest market snapshot.",
                      tables=[t("Top gainers", m["gainers"]), t("Top losers", m["losers"]), t("Most traded", m["most_traded"])])


def symbol_check(conn, intent: Intent) -> AgentReply:
    sym = intent.symbol
    px, dv = tools.price_for(conn, sym), tools.delivery_for(conn, sym)
    if not px and not dv and not db.filings(conn, sym, 1):
        return AgentReply(agent=NAME, ok=False, title=sym,
                          speech=f"I have no data for {sym}. Add it to the watchlist and run the data jobs first.")
    s, tables, cites = [], [], []
    if px and ("price" in intent.topics or len(intent.topics) > 2):
        ch = f", {'up' if (px['chg_pct'] or 0) >= 0 else 'down'} {abs(px['chg_pct'] or 0):.1f} percent" if px["chg_pct"] is not None else ""
        s.append(f"{sym} closed at {tools.fmt_inr(px['close'], 2)}{ch}.")
    if "delivery" in intent.topics and dv:
        vs = f", versus a {dv['avg20']:.0f} percent 20-day average" if dv["avg20"] else ""
        s.append(f"Delivery was {dv['deliv_pct']:.0f} percent on {_spoken_date(dv['date'])}{vs}.")
        d = db.delivery(conn, sym, 10)
        tables.append(Table(title=f"{sym} delivery (10 days)", columns=["Date", "Close", "Volume", "Delivery %"],
                            rows=[[str(r.date)[:10], r.close, r.volume, r.deliv_pct] for r in d.itertuples()]))
    if "board_meeting" in intent.topics or "filings" in intent.topics:
        f = tools.latest_filing(conn, sym)
        nxt = tools.upcoming_meetings(conn, 45, {sym})
        if f:
            lead = f["bullets"][0] if f["bullets"] else f["summary"]
            s.append(f"Latest {('board outcome' if f['category'] == 'BOARD_OUTCOME' else 'results')}, "
                     f"{_spoken_date(f['filed_at'][:10])}: {lead.rstrip('.')}.")
            tables.append(Table(title=f"{sym} latest filing", columns=["Filed", "Type", "Point"],
                                rows=[[f["filed_at"][:10], f["category"], b] for b in (f["bullets"] or [f["summary"]])]))
            c = _cite(f)
            if c:
                cites.append(c)
        if nxt:
            s.append(f"Next board meeting: {_spoken_date(nxt[0]['meeting_date'])}, for {nxt[0]['purpose'].lower()}.")
    if "deals" in intent.topics:
        dl = tools.deals(conn, 30, {sym})
        s.append(f"{len(dl)} bulk or block deals in the last 30 days." if dl else "No bulk or block deals in 30 days.")
    if not s:
        s.append(f"Here is what I have on {sym}.")
    return AgentReply(agent=NAME, title=sym, speech=" ".join(s[:4]), tables=tables, citations=cites)


def bulk_deals(conn, intent: Intent) -> AgentReply:
    syms = {intent.symbol} if intent.symbol else db.watch_symbols(conn)
    rows = tools.deals(conn, 1, syms)
    if not rows:
        rows_week = tools.deals(conn, 7, syms)
        speech = "No bulk or block deals in your watchlist today." + (
            f" There were {len(rows_week)} in the past week; they're on screen." if rows_week else "")
        rows = rows_week
    else:
        buys = sum(r["side"] == "BUY" for r in rows)
        top = rows[0]
        speech = (f"Yes, {len(rows)} deal{'s' if len(rows) > 1 else ''}: {buys} buy and {len(rows) - buys} sell. "
                  f"The largest is a {top['kind'].lower()} {top['side'].lower()} of {top['qty']:,.0f} {top['symbol']} shares "
                  f"by {top['client_name'].title()}.")
    return AgentReply(agent=NAME, title="Bulk & block deals", speech=speech, tables=[
        Table(title="Deals", columns=["Date", "Type", "Symbol", "Client", "Side", "Qty", "Price"],
              rows=[[r["deal_date"], r["kind"], r["symbol"], r["client_name"], r["side"], r["qty"], r["price"]] for r in rows])])


def dividends(conn, intent: Intent) -> AgentReply:
    syms = {intent.symbol} if intent.symbol else db.watch_symbols(conn)
    divs = tools.upcoming_dividends(conn, 30, syms)
    if not divs:
        return AgentReply(agent=NAME, title="Dividends", speech="No ex-dividend dates in the next 30 days.")
    first = divs[0]
    speech = (f"{len(divs)} ex-dividend date{'s' if len(divs) > 1 else ''} in the next 30 days. First is {first['symbol']} "
              f"on {_spoken_date(first['ex_date'])}. Hold the shares by the close the trading day before to qualify.")
    return AgentReply(agent=NAME, title="Upcoming dividends", speech=speech, tables=[
        Table(title="Ex-dividend calendar", columns=["Symbol", "₹/share", "Yield %", "Ex-date", "Record", "Purpose"],
              rows=[[d["symbol"], d["amount_per_share"], d["yield_at_ex_pct"], d["ex_date"], d["record_date"], d["purpose"]] for d in divs])])


def _spoken_date(iso: str | None) -> str:
    if not iso:
        return "an unknown date"
    from datetime import date

    d = date.fromisoformat(iso[:10])
    return f"{d.strftime('%A')} the {d.day}{'th' if 11 <= d.day <= 13 else {1: 'st', 2: 'nd', 3: 'rd'}.get(d.day % 10, 'th')}"
