"""IPOs (real NSE record shapes from the 29 Nov 2026 probe), sector heatmap API, breakouts."""
import importlib
from datetime import date, timedelta

from fastapi.testclient import TestClient

from data_adapters.nse_ipo import parse_issue
from terminal import alert_rules, db

D = lambda n: (date.today() + timedelta(days=n)).strftime("%d-%b-%Y")  # noqa: E731


def _store(conn, rows):
    from terminal import jobs

    class Reg:
        def call(self, *a):
            return rows

    import terminal.jobs as j
    orig = j.registry
    j.registry = lambda s=None: Reg()
    try:
        return jobs.refresh_ipos(None, conn)
    finally:
        j.registry = orig


def test_parse_real_shapes():
    cur = parse_issue({"companyName": "Foodlink F&B Holdings (India) Limited", "issueEndDate": "30-Nov-2026", "issuePrice": "Rs.181 to Rs.191",
                       "issueStartDate": "26-Nov-2026", "segment": "Equity", "series": "EQ", "status": "Active", "symbol": "FOODLINK",
                       "noOfTime": "1.1099868933195647", "noOfSharesOffered": "1.0474048E7"}, "Active")
    assert (cur["board"], cur["price_low"], cur["price_high"], round(cur["subscribed_times"], 2)) == ("Mainboard", 181, 191, 1.11)
    past = parse_issue({"company": "Mahanadi Coalfields Limited", "ipoEndDate": "23-NOV-2026", "issuePrice": "   136",
                        "listingDate": "27-NOV-2026", "priceRange": "Rs.129 to Rs.136", "securityType": "Equity", "symbol": "MAHACOAL"}, "Closed")
    assert (past["price_low"], past["issue_price"], past["listing_date"]) == (129, 136, "2026-11-27")
    assert parse_issue({"symbol": "AJPACK", "series": "SME", "issuePrice": "Rs.175 to Rs.180"}, "Forthcoming")["board"] == "SME"


def test_ipo_alerts_open_upcoming_listed(settings, conn):
    _store(conn, [
        parse_issue({"companyName": "Open Co", "issueStartDate": D(-2), "issueEndDate": D(1), "issuePrice": "Rs.181 to Rs.191",
                     "series": "EQ", "status": "Active", "symbol": "OPENCO", "noOfTime": "2.5"}, "Active"),
        parse_issue({"companyName": "Soon SME", "issueStartDate": D(3), "issueEndDate": D(5), "issuePrice": "Rs.99",
                     "series": "SME", "status": "Forthcoming", "symbol": "SOONSME"}, "Forthcoming"),
        parse_issue({"company": "Listed Co", "ipoEndDate": D(-6), "issuePrice": "100", "listingDate": D(-2),
                     "priceRange": "Rs.95 to Rs.100", "securityType": "Equity", "symbol": "LISTCO"}, "Closed"),
    ])
    with db.tx(conn):
        conn.execute("INSERT INTO latest_close VALUES ('LISTCO', ?, 112.5)", (date.today().isoformat(),))
    a = alert_rules.build(conn)
    by = {x["symbol"]: x for x in a}
    assert by["OPENCO"]["group"] == "Act by tomorrow" and "subscribed 2.50×" in by["OPENCO"]["what_you_get"]
    assert "Oversubscribed 2.5×" in by["OPENCO"]["tags"]
    assert by["SOONSME"]["type_label"] == "IPO (SME)" and "Opens" in by["SOONSME"]["what_you_get"]
    assert by["LISTCO"]["group"] == "Recently listed" and by["LISTCO"]["gain_pct"] == 12.5
    assert a[-1]["symbol"] == "LISTCO"  # info group last
    assert alert_rules.summary(a)["urgent"] == 1  # listed issues don't count as open deadlines


def test_jarvis_explains_ipo(settings, conn):
    _store(conn, [parse_issue({"companyName": "Open Co", "issueStartDate": D(-1), "issueEndDate": D(2), "issuePrice": "Rs.181 to Rs.191",
                               "series": "EQ", "status": "Active", "symbol": "OPENCO", "noOfTime": "0.4"}, "Active")])
    from agents.orchestrator import Jarvis

    r = Jarvis(settings, conn).handle("explain the OPENCO IPO", "i1")
    assert r.agent == "explain" and "price band of ₹181 to ₹191" in r.speech and "UPI mandate" in r.speech
    assert Jarvis(settings, conn).handle("explain the ipo", "i1").title.startswith("OPENCO")  # only one open


def test_sectors_api(settings, conn):
    rows = []
    days = [date.today() - timedelta(days=k) for k in range(40) if (date.today() - timedelta(days=k)).weekday() < 5][:25]
    for i, d in enumerate(reversed(days)):
        for name, base in (("NIFTY 50", 25000), ("NIFTY BANK", 59000), ("NIFTY IT", 40000), ("NIFTY ALPHA 50", 50000), ("INDIA VIX", 12)):
            rows.append((name, d.isoformat(), base * (1 + 0.002 * i), 0.2 if name != "NIFTY IT" else -1.0, 20.0, 3.0, 1.2))
    with db.tx(conn):
        conn.executemany("INSERT INTO index_daily(index_name, trade_date, close, pct_change, pe, pb, div_yield) VALUES (?,?,?,?,?,?,?)", rows)
    import terminal.api as api

    api = importlib.reload(api)
    x = TestClient(api.app).get("/sectors").json()
    assert [s["name"] for s in x["sector"]] == ["NIFTY BANK", "NIFTY IT"]  # sorted by today's move; ALPHA excluded
    assert x["broad"][0]["name"] == "NIFTY 50" and x["vix"]["close"]
    assert x["sector"][0]["chg_1w"] is not None and x["sector"][0]["chg_1m"] is not None


def test_breakouts_use_day_high(conn):
    with db.tx(conn):
        conn.executemany("INSERT INTO index_snapshot(index_name, trade_date, symbol, is_index, ltp, high, pct_change, high_52w, low_52w) "
                         "VALUES ('NIFTY 500', '2026-11-27', ?, 0, ?, ?, ?, ?, ?)",
                         [("BRK", 2319, 2383.3, 13.7, 2383.3, 1355), ("NEAR", 99, 99.5, 1.0, 120, 80)])
    from terminal.api import market_overview

    m = market_overview(conn, "NIFTY 500")
    assert [b["symbol"] for b in m["breakouts"]] == ["BRK"]
