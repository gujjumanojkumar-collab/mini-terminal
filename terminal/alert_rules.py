"""Retail opportunity alerts: corporate actions an individual investor can take part in.

Dividends, bonus issues, stock splits, rights issues and buybacks, ranked by the last day
you can buy and still qualify, with what you'd actually get in rupees.
Pure rules over the local database: no AI model, no tokens, no network.
(Bulk/block deals and promoter disclosures live on the Smart Money tab.)
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from . import db

RETAIL_TYPES = ("DIVIDEND", "BONUS", "SPLIT", "RIGHTS", "BUYBACK")
GOOD_YIELD = 2.0   # % dividend yield that gets a "high yield" tag
INVEST = 100_000   # ₹ used for "per ₹1 lakh invested" figures

BONUS_RE = re.compile(r"bonus\s*(\d+)\s*:\s*(\d+)", re.I)
RIGHTS_RE = re.compile(r"rights\s*(\d+)\s*:\s*(\d+)(?:.*?premium\s*(?:rs\.?|₹)?\s*([\d.]+))?", re.I)
SPLIT_RE = re.compile(r"(?:rs\.?|re\.?|₹)\s*(\d+(?:\.\d+)?)\D+?(?:to|into)\s*(?:rs\.?|re\.?|₹)\s*(\d+(?:\.\d+)?)", re.I)
TYPE_LABEL = {"DIVIDEND": "Dividend", "BONUS": "Bonus issue", "SPLIT": "Stock split", "RIGHTS": "Rights issue", "BUYBACK": "Buyback",
              "IPO": "IPO", "LISTED": "Newly listed"}


def _quote(sym: str) -> str:
    return f"https://www.nseindia.com/get-quotes/equity?symbol={sym}"


def _prev_trading_day(conn, d: date) -> date:
    """Trading day before d (skips weekends; uses real NSE trading dates when we have them)."""
    p = d - timedelta(days=1)
    while p.weekday() >= 5:
        p -= timedelta(days=1)
    return p


def _latest_prices(conn) -> tuple[dict[str, float], set[str]]:
    px, n500 = {}, set()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='index_snapshot'").fetchone():
        last = conn.execute("SELECT MAX(trade_date) FROM index_snapshot WHERE index_name='NIFTY 500'").fetchone()[0]
        for s, p, d in conn.execute("SELECT symbol, ltp, trade_date FROM index_snapshot WHERE is_index=0 AND ltp IS NOT NULL "
                                    "ORDER BY trade_date"):
            px[s] = p
            if d == last:
                n500.add(s)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='latest_close'").fetchone():
        for s, p in conn.execute("SELECT symbol, close FROM latest_close ORDER BY date"):
            px[s] = p
    for s, p in conn.execute("SELECT symbol, close FROM price_bars ORDER BY date"):
        px[s] = p
    return px, n500


def _what_you_get(et: str, purpose: str, amt: float | None, price: float | None) -> tuple[str, dict]:
    if et == "DIVIDEND":
        if not amt:
            return "Amount not stated yet", {}
        if price:
            y = 100 * amt / price
            shares = int(INVEST // price)
            return (f"₹{amt:g}/share · {y:.2f}% yield at ₹{price:,.2f} · ≈₹{shares * amt:,.0f} on ₹1 lakh invested "
                    f"({shares} shares), before tax", {"yield_pct": round(y, 2)})
        return f"₹{amt:g} per share", {}
    if et == "BONUS":
        m = BONUS_RE.search(purpose)
        new, held = (int(m.group(1)), int(m.group(2))) if m else (1, 1)
        after = 100 + 100 * new // held
        return (f"{new} free share{'s' if new > 1 else ''} for every {held}: 100 shares become {after}; "
                f"price adjusts so value stays the same", {"ratio": f"{new}:{held}"})
    if et == "SPLIT":
        m = SPLIT_RE.search(purpose)
        if m and float(m.group(2)):
            f = float(m.group(1)) / float(m.group(2))
            px = f" at ~₹{price / f:,.2f}" if price else ""
            return f"Each share becomes {f:g}: 100 shares become {int(100 * f)}{px}; value unchanged", {"factor": f}
        return "Shares are split into smaller units; value unchanged", {}
    if et == "RIGHTS":
        m = RIGHTS_RE.search(purpose)
        if m:
            prem = f" at a premium of ₹{float(m.group(3)):g} over face value" if m.group(3) else ""
            return (f"Right to BUY {m.group(1)} new share for every {m.group(2)} held{prem}; you pay for these, "
                    f"or sell the entitlement", {})
        return "Right to buy new shares at a set price (you pay); entitlement can be sold", {}
    if et == "BUYBACK":
        return ("Company buys back shares, usually above market price; tender through your broker in the offer window. "
                "Small shareholders get a reserved portion", {})
    return purpose, {}


def build(conn, days_ahead: int = 45, watch_only: bool = False, nifty500_only: bool = False,
          min_yield: float = 0.0, include_passed: bool = False) -> list[dict]:
    today = date.today()
    watch = db.watch_symbols(conn)
    px, n500 = _latest_prices(conn)
    out = []
    rows = db.rows(conn, f"SELECT * FROM dividend_calendar WHERE event_type IN ({','.join('?' * len(RETAIL_TYPES))}) "
                         "AND ex_date IS NOT NULL AND ex_date BETWEEN ? AND ? ORDER BY ex_date",
                   (*RETAIL_TYPES, (today - timedelta(days=7)).isoformat(), (today + timedelta(days=days_ahead)).isoformat()))
    seen = set()
    for e in rows:
        sym, et, ex = e["symbol"], e["event_type"], date.fromisoformat(e["ex_date"])
        key = (sym, et, e["ex_date"], e["purpose"])
        if key in seen:  # NSE sometimes lists the same action twice
            continue
        seen.add(key)
        if watch_only and sym not in watch:
            continue
        if nifty500_only and sym not in n500:
            continue
        buy_by = _prev_trading_day(conn, ex)
        left = (buy_by - today).days
        if left < 0 and not include_passed:
            continue
        price = px.get(sym)
        get, ev = _what_you_get(et, e["purpose"] or "", e["amount_per_share"], price)
        if et == "DIVIDEND" and min_yield and (ev.get("yield_pct") or 0) < min_yield:
            continue
        tags = []
        if sym in watch:
            tags.append("Your watchlist")
        if sym in n500:
            tags.append("NIFTY 500")
        if (ev.get("yield_pct") or 0) >= GOOD_YIELD:
            tags.append(f"High yield ({ev['yield_pct']:.1f}%)")
        if e["dividend_type"]:
            tags.append(e["dividend_type"].title())
        group = ("Deadline passed" if left < 0 else "Act today" if left == 0 else "Act by tomorrow" if left == 1
                 else "This week" if left <= 7 else "Later")
        out.append({
            "id": e["id"], "symbol": sym, "type": et, "type_label": TYPE_LABEL[et], "purpose": e["purpose"],
            "buy_by": buy_by.isoformat(), "days_left": left, "group": group,
            "ex_date": e["ex_date"], "record_date": e["record_date"], "price": price,
            "what_you_get": get, "tags": tags, "in_watchlist": sym in watch, "in_nifty500": sym in n500,
            "link": _quote(sym), **ev,
        })
    if not watch_only:
        out += _ipos(conn, today, px, include_passed)
    out.sort(key=lambda a: (a["group"] == "Recently listed", a["days_left"] < 0,
                            a["days_left"] if a["days_left"] >= 0 else -a["days_left"],
                            not a["in_watchlist"], -(a.get("yield_pct") or 0)))
    return out


def _ipos(conn, today: date, px: dict, include_passed: bool) -> list[dict]:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='ipos'").fetchone():
        return []
    out = []
    for r in db.rows(conn, "SELECT * FROM ipos"):
        band = (f"₹{r['price_low']:g}" if r["price_low"] == r["price_high"] else f"₹{r['price_low']:g}–{r['price_high']:g}") \
            if r["price_low"] else "price n/a"
        sme = r["board"] == "SME"
        if r["listing_date"]:
            ld = date.fromisoformat(r["listing_date"])
            if (today - ld).days > 14:
                continue
            now, issue = px.get(r["symbol"]), r["issue_price"]
            perf = f" → latest close ₹{now:,.2f} ({100 * (now / issue - 1):+.1f}% vs issue price)" if now and issue else ""
            out.append({"id": None, "symbol": r["symbol"], "type": "LISTED", "type_label": TYPE_LABEL["LISTED"],
                        "purpose": r["company"], "buy_by": r["listing_date"], "days_left": (ld - today).days,
                        "group": "Recently listed", "ex_date": None, "record_date": None, "price": now,
                        "what_you_get": f"{r['company']}: listed {ld.strftime('%d %b')} at issue price ₹{issue:g}{perf}" if issue else r["company"],
                        "tags": ["SME"] if sme else ["Mainboard"], "in_watchlist": False, "in_nifty500": False,
                        "link": f"https://www.nseindia.com/get-quotes/equity?symbol={r['symbol']}",
                        "gain_pct": round(100 * (now / issue - 1), 2) if now and issue else None})
            continue
        if not r["close_date"]:
            continue
        close = date.fromisoformat(r["close_date"])
        left = (close - today).days
        if left < 0 and not include_passed:
            continue
        opens = date.fromisoformat(r["open_date"]) if r["open_date"] else None
        is_open = opens is None or opens <= today
        sub = f" · subscribed {r['subscribed_times']:.2f}× so far" if r["subscribed_times"] is not None and is_open else ""
        when = f"Open now, apply by {close.strftime('%a %d %b')}" if is_open else \
            f"Opens {opens.strftime('%a %d %b')}, closes {close.strftime('%a %d %b')}"
        tags = ["SME · higher risk, large minimum lot" if sme else "Mainboard"]
        if r["subscribed_times"] is not None and r["subscribed_times"] >= 1 and is_open:
            tags.append(f"Oversubscribed {r['subscribed_times']:.1f}×")
        group = ("Deadline passed" if left < 0 else "Act today" if left == 0 else "Act by tomorrow" if left == 1
                 else "This week" if left <= 7 else "Later")
        out.append({"id": None, "symbol": r["symbol"], "type": "IPO", "type_label": "IPO" + (" (SME)" if sme else ""),
                    "purpose": r["company"], "buy_by": r["close_date"], "days_left": left, "group": group,
                    "ex_date": None, "record_date": None, "price": None,
                    "what_you_get": f"{r['company']}: price band {band}{sub}. {when}; apply via your broker app (UPI mandate) "
                                    f"before the cut-off on the closing day",
                    "tags": tags, "in_watchlist": False, "in_nifty500": False,
                    "link": "https://www.nseindia.com/market-data/all-upcoming-issues-ipo",
                    "subscribed_times": r["subscribed_times"], "is_open": is_open})
    return out


def summary(alerts: list[dict]) -> dict:
    act = [a for a in alerts if a["type"] != "LISTED"]
    return {"urgent": sum(a["days_left"] in (0, 1) for a in act), "this_week": sum(2 <= a["days_left"] <= 7 for a in act),
            "total": sum(a["days_left"] >= 0 for a in act),
            "by_type": {t: sum(a["type"] == t for a in alerts) for t in (*RETAIL_TYPES, "IPO", "LISTED")}}
