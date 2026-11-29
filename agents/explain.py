"""Corporate-action explainer: what a bonus / split / dividend / buyback / rights issue means for YOU.

Used by Jarvis ("explain the TECHM bonus") and by clicking a row in the calendar.
Facts come from the exchange record (dates, ratio, amount); the explanation is
fixed, plain-English text per action type, with a worked example at the stock's
latest price. Not tax or investment advice; links point to the official notices.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from urllib.parse import quote

from data_adapters.adjust import action_factor
from terminal import db

from . import tools
from .schemas import AgentReply, Citation, Table

NAME = "explain"

BONUS_RE = re.compile(r"bonus\s*(\d+)\s*:\s*(\d+)", re.I)
RIGHTS_RE = re.compile(r"rights\s*(\d+)\s*:\s*(\d+)(?:.*?premium\s*(?:rs\.?|₹)?\s*([\d.]+))?", re.I)
SPLIT_RE = re.compile(r"(?:rs\.?|re\.?|₹)\s*(\d+(?:\.\d+)?)\D+?(?:to|into)\s*(?:rs\.?|re\.?|₹)\s*(\d+(?:\.\d+)?)", re.I)


def links(symbol: str, exchange: str = "NSE") -> list[Citation]:
    s = quote(symbol)
    return [
        Citation(label=f"NSE quote page for {symbol} (Corporate Actions / Announcements tabs)",
                 url=f"https://www.nseindia.com/get-quotes/equity?symbol={s}"),
        Citation(label="NSE corporate actions list (search the symbol)",
                 url="https://www.nseindia.com/companies-listing/corporate-filings-actions"),
        Citation(label="BSE corporate actions", url="https://www.bseindia.com/corporates/corporate_act.aspx"),
    ]


def last_price(conn, symbol: str) -> tuple[float | None, str | None]:
    """Latest close we know: NIFTY 500 snapshot first (covers 500 stocks), then watchlist EOD bars."""
    r = None
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='index_snapshot'").fetchone():
        r = conn.execute("SELECT ltp, trade_date FROM index_snapshot WHERE symbol=? AND ltp IS NOT NULL "
                         "ORDER BY trade_date DESC LIMIT 1", (symbol,)).fetchone()
    if not r:
        r = conn.execute("SELECT close, date FROM price_bars WHERE symbol=? ORDER BY date DESC LIMIT 1", (symbol,)).fetchone()
    return (float(r[0]), r[1]) if r else (None, None)


def previous_trading_day(conn, d: date) -> tuple[date, bool]:
    """Trading day before `d`. Uses dates NSE actually traded (from our data) when known; else skips weekends.
    Returns (day, confirmed) - confirmed=False means 'assuming no exchange holiday'."""
    known = {r[0] for r in conn.execute("SELECT DISTINCT date FROM price_bars WHERE date < ? ORDER BY date DESC LIMIT 15",
                                        (d.isoformat(),))}
    p = d - timedelta(days=1)
    while p.weekday() >= 5:
        p -= timedelta(days=1)
    if known:
        latest = max(known)
        if p.isoformat() <= latest:
            while p.isoformat() not in known and p.isoformat() > min(known):
                p -= timedelta(days=1)
            return p, p.isoformat() in known
    return p, False


def _when(d: date) -> str:
    days = (d - date.today()).days
    rel = "today" if days == 0 else "tomorrow" if days == 1 else "yesterday" if days == -1 else \
        f"in {days} days" if days > 0 else f"{-days} days ago"
    return f"{d.strftime('%A %d %b %Y')} ({rel})"


def find_event(conn, symbol: str, event_type: str | None = None, event_id: int | None = None) -> dict | None:
    if event_id is not None:
        r = db.rows(conn, "SELECT * FROM dividend_calendar WHERE id=?", (event_id,))
        return r[0] if r else None
    sql = "SELECT * FROM dividend_calendar WHERE symbol=?"
    p: list = [symbol]
    if event_type:
        sql += " AND event_type=?"
        p.append(event_type)
    # nearest upcoming first, else the most recent past one
    rows = db.rows(conn, sql + " ORDER BY COALESCE(ex_date, meeting_date)", p)
    today = date.today().isoformat()
    upcoming = [r for r in rows if (r["ex_date"] or r["meeting_date"] or "") >= today]
    return upcoming[0] if upcoming else (rows[-1] if rows else None)


def explain(conn, symbol: str | None = None, event_type: str | None = None, event_id: int | None = None) -> AgentReply:
    ev = find_event(conn, symbol or "", event_type, event_id)
    if not ev:
        what = f"{event_type.lower()} " if event_type else "corporate action "
        return AgentReply(agent=NAME, ok=False, title=symbol or "Corporate action",
                          speech=f"I have no {what}record for {symbol}. Check the NSE links on screen.",
                          citations=links(symbol or ""))
    sym, et, purpose = ev["symbol"], ev["event_type"], ev["purpose"] or ""
    px, px_date = last_price(conn, sym)
    ex = date.fromisoformat(ev["ex_date"]) if ev.get("ex_date") else None
    rec = date.fromisoformat(ev["record_date"]) if ev.get("record_date") else None
    rows: list[list] = [["Stock", sym], ["Action", purpose]]
    speech: list[str] = []
    detail: list[str] = []

    if ex:
        buy_by, confirmed = previous_trading_day(conn, ex)
        rows += [["Ex-date", _when(ex)], ["Record date", _when(rec) if rec else "—"],
                 ["Last day to buy and still qualify", buy_by.strftime("%A %d %b %Y") + ("" if confirmed else " (if no market holiday)")]]
        qualify = (f"To get it you must own the shares at the close of {buy_by.strftime('%A %d %B')}, the trading day before "
                   f"the ex-date; buying on or after {ex.strftime('%d %B')} doesn't qualify.")
    else:
        qualify = ""

    if et == "BONUS":
        m = BONUS_RE.search(purpose)
        new, held = (int(m.group(1)), int(m.group(2))) if m else (1, 1)
        f = (held + new) / held
        speech.append(f"{sym} is giving a {new} for {held} bonus: {new} free share{'s' if new > 1 else ''} for every "
                      f"{held} you hold, with no payment.")
        speech.append(f"On the ex-date the share price adjusts to about {_ratio_words(f)}, so the total value of "
                      f"your holding stays the same; you just own more shares.")
        if qualify:
            speech.append(qualify)
        if px:
            n = 100
            rows += [["Example (100 shares)", f"Before: {n} × {tools.fmt_inr(px, 2)} = {tools.fmt_inr(n * px)}"],
                     ["", f"After: {int(n * f)} × ~{tools.fmt_inr(px / f, 2)} = ~{tools.fmt_inr(n * px)}"]]
        detail = ["Bonus shares are usually credited to your demat account within about two weeks of the record date "
                  "and can be sold once credited.",
                  "In India the cost of bonus shares is taken as zero for capital-gains tax, and their holding period "
                  "starts on the allotment date; check with your tax adviser.",
                  "For your watchlist stocks, charts and backtests here use adjusted prices, so the price drop on the "
                  "ex-date isn't shown as a loss."]
    elif et == "SPLIT":
        m = SPLIT_RE.search(purpose)
        old_fv, new_fv = (float(m.group(1)), float(m.group(2))) if m else (None, None)
        f = action_factor(purpose) or ((old_fv / new_fv) if old_fv and new_fv else None)
        speech.append(f"{sym} is splitting each share" + (f" of face value ₹{old_fv:g} into {f:g} shares of ₹{new_fv:g}" if f else "")
                      + ". It doesn't pay you anything; it just cuts the share into smaller pieces.")
        if f:
            speech.append(f"You'll hold {f:g} times as many shares at about {_ratio_words(f)} the price, so your total value is unchanged.")
        if qualify:
            speech.append(qualify)
        if px and f:
            rows += [["Example (100 shares)", f"Before: 100 × {tools.fmt_inr(px, 2)}"],
                     ["", f"After: {int(100 * f)} × ~{tools.fmt_inr(px / f, 2)} (same total)"]]
        detail = ["Companies split shares to make each share cheaper to buy and to improve trading liquidity.",
                  "A split has no tax effect by itself; the original cost is spread across the new shares."]
    elif et == "DIVIDEND":
        amt = ev.get("amount_per_share")
        speech.append(f"{sym} is paying a {(ev.get('dividend_type') or '').lower()} dividend"
                      + (f" of {tools.fmt_inr(amt, 2)} per share" if amt else "") + ".")
        if amt and px:
            speech.append(f"At {tools.fmt_inr(px, 2)} that's a yield of about {100 * amt / px:.2f} percent, and the share "
                          f"price usually drops by roughly the dividend on the ex-date.")
        if qualify:
            speech.append(qualify)
        if amt:
            rows += [["Example (100 shares)", f"You receive {tools.fmt_inr(100 * amt, 2)} before tax"]]
        detail = ["The cash arrives in your bank account linked to your demat, usually within about 30 days.",
                  "Dividends are taxed at your income-tax slab rate; the company deducts TDS above the threshold."]
    elif et == "BUYBACK":
        speech += [f"{sym} has announced a share buyback: the company offers to buy back its own shares, usually above the market price.",
                   "If it's a tender offer, you can choose to tender your shares through your broker during the offer window; "
                   "taking part is optional and only some of your shares may be accepted."]
        if qualify:
            speech.append(qualify.replace("To get it", "To be eligible"))
        detail = ["Check the offer price, the record date and the acceptance ratio in the company's letter of offer (NSE link)."]
    elif et == "RIGHTS":
        m = RIGHTS_RE.search(purpose)
        new, held = (int(m.group(1)), int(m.group(2))) if m else (None, None)
        prem = float(m.group(3)) if m and m.group(3) else None
        speech.append(f"{sym} has a rights issue" + (f": you can buy {new} new share for every {held} you hold" if new else "")
                      + (f", at a premium of ₹{prem:g} over face value" if prem else "") + ". Unlike a bonus, you must pay for these.")
        speech.append("You can apply, sell your rights entitlement on the exchange, or let it lapse.")
        if qualify:
            speech.append(qualify.replace("To get it", "To receive the rights"))
        detail = ["Rights entitlements (REs) are credited to your demat and trade under a separate symbol for a limited period.",
                  "If you ignore them they lapse and your stake in the company is diluted."]
    elif et == "BOARD_MEETING":
        md = date.fromisoformat(ev["meeting_date"]) if ev.get("meeting_date") else None
        speech.append(f"{sym}'s board meets on {_when(md) if md else 'a date to be announced'} to consider: {purpose.rstrip('.')}.")
        speech.append("The outcome is filed with the exchange the same day; I'll summarise it in the next briefing.")
        detail = ["Results, dividends, bonuses or splits decided at the meeting get their own ex-dates later."]
    else:
        speech.append(f"{sym}: {purpose}.")
        if qualify:
            speech.append(qualify)

    if px:
        rows.append(["Latest price we have", f"{tools.fmt_inr(px, 2)} ({px_date})"])
    rows += [["Note", d] for d in detail]
    return AgentReply(agent=NAME, title=f"{sym} · {purpose}", speech=" ".join(speech[:4]),
                      tables=[Table(title="What it means for you", columns=["", ""], rows=rows)],
                      citations=links(sym, ev.get("exchange") or "NSE"))


def _ratio_words(f: float) -> str:
    if abs(f - 2) < 1e-9:
        return "half"
    if abs(f - 1.5) < 1e-9:
        return "two thirds"
    return f"1/{f:g} of"


def explain_ipo(conn, symbol: str) -> AgentReply:
    """Plain-English IPO explainer: dates, price band, how to apply, SME caveats, listing performance."""
    r = db.rows(conn, "SELECT * FROM ipos WHERE symbol=?", (symbol,)) if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='ipos'").fetchone() else []
    if not r:
        return AgentReply(agent=NAME, ok=False, title=f"{symbol} IPO", speech=f"I have no IPO record for {symbol}.",
                          citations=[Citation(label="NSE current and upcoming IPOs",
                                              url="https://www.nseindia.com/market-data/all-upcoming-issues-ipo")])
    r = r[0]
    sme = r["board"] == "SME"
    band = (f"₹{r['price_low']:g}" if r["price_low"] == r["price_high"] else f"₹{r['price_low']:g} to ₹{r['price_high']:g}") \
        if r["price_low"] else "not announced"
    rows: list[list] = [["Company", r["company"]], ["Board", "SME platform (NSE Emerge)" if sme else "Mainboard"],
                        ["Price band", band], ["Opens", r["open_date"] or "—"], ["Closes (last day to apply)", r["close_date"] or "—"]]
    speech = []
    if r["listing_date"]:
        px, _ = last_price(conn, symbol)
        issue = r["issue_price"]
        speech.append(f"{r['company']} listed on {date.fromisoformat(r['listing_date']).strftime('%A %d %B')} "
                      f"at an issue price of ₹{issue:g}." if issue else f"{r['company']} has listed.")
        if px and issue:
            g = 100 * (px / issue - 1)
            speech.append(f"Its latest close is {tools.fmt_inr(px, 2)}, {'up' if g >= 0 else 'down'} {abs(g):.1f} percent "
                          f"from the issue price.")
        rows += [["Listed on", r["listing_date"]], ["Issue price", f"₹{issue:g}" if issue else "—"],
                 ["Latest close", tools.fmt_inr(px, 2) if px else "—"]]
        speech.append("You can now buy or sell it like any other share on the exchange.")
    else:
        close = date.fromisoformat(r["close_date"]) if r["close_date"] else None
        opens = date.fromisoformat(r["open_date"]) if r["open_date"] else None
        speech.append(f"{r['company']} is raising money through an IPO at a price band of {band}"
                      + (f", open from {opens.strftime('%A %d %B')}" if opens else "")
                      + (f" until {close.strftime('%A %d %B')}" if close else "") + ".")
        speech.append("You apply through your broker app and approve a UPI mandate; the money is only blocked, "
                      "and debited only if you get shares in the allotment.")
        if r["subscribed_times"] is not None and (opens is None or opens <= date.today()):
            speech.append(f"So far it is subscribed {r['subscribed_times']:.2f} times; when demand is high, retail "
                          f"allotment is by lottery and many applicants get nothing.")
        rows += [["Subscribed so far", f"{r['subscribed_times']:.2f}×" if r["subscribed_times"] is not None else "—"],
                 ["How to apply", "Broker app → IPO section → bid at the cut-off price → approve the UPI mandate "
                                  "before the cut-off time on the closing day"],
                 ["Allotment & listing", "Allotment is usually finalised the next working day after closing, and the "
                                         "shares list about three working days after closing (T+3)"]]
    if sme:
        rows.append(["SME caution", "SME IPOs have a large minimum application (often ₹1–2 lakh or more), lower "
                                    "liquidity and lighter disclosure; prices can swing sharply after listing"])
    rows.append(["Note", "Read the red herring prospectus (RHP) on NSE before applying. Not investment advice."])
    return AgentReply(agent=NAME, title=f"{symbol} · IPO", speech=" ".join(speech[:4]),
                      tables=[Table(title="What it means for you", columns=["", ""], rows=rows)],
                      citations=[Citation(label="NSE current and upcoming IPOs (prospectus links)",
                                          url="https://www.nseindia.com/market-data/all-upcoming-issues-ipo"),
                                 Citation(label=f"NSE quote page for {symbol}",
                                          url=f"https://www.nseindia.com/get-quotes/equity?symbol={quote(symbol)}")])
