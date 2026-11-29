"""NSE Market Watch (NIFTY 500): the user's real CSV export, the API format, the overview and Jarvis."""
from datetime import date
from pathlib import Path

import pytest

from data_adapters.nse_marketwatch import load_file, parse_api, parse_csv, parse_filename
from terminal import db, jobs

ROOT = Path(__file__).resolve().parent.parent
REAL = ROOT / "imports" / "marketwatch" / "MW-NIFTY-500-27-Nov-2026.csv"


def test_filename_gives_index_and_date():
    assert parse_filename("MW-NIFTY-500-27-Nov-2026.csv") == ("NIFTY 500", date(2026, 11, 27))
    assert parse_filename("d92f5928-MW-NIFTY-BANK-03-Dec-2026.csv") == ("NIFTY BANK", date(2026, 12, 3))
    assert parse_filename("prices.csv") == (None, None)


@pytest.mark.skipif(not REAL.exists(), reason="sample export not present")
def test_real_nse_export_parses():
    rows = load_file(REAL)
    assert len(rows) == 502
    idx = [r for r in rows if r["is_index"]]
    assert len(idx) == 1 and idx[0]["ltp"] == 23949.35 and idx[0]["pct_change"] == -0.57
    beml = next(r for r in rows if r["symbol"] == "BEML")
    assert (beml["ltp"], beml["high_52w"], beml["volume"]) == (2319.0, 2383.3, 10026284.0)


def test_csv_handles_bom_commas_and_dashes():
    raw = ("﻿SYMBOL,OPEN,HIGH,LOW,PREV. CLOSE,LTP,INDICATIVE CLOSE,CHANGE,% CHANGE,VOLUME,VALUE,52 WEEK HIGH,52 WEEK LOW,30 D %CHNG,365 D %CHNG\n"
           '"NIFTY 500","1,000.00","1,010.00","990.00","1,000.00","1,005.00","-","5","0.5","100","1000","1,100.00","900.00","1","2"\n'
           '"DEMOX","10","11","9","10","10.5","-","0.5","5","1,000","10,500","12","8","-","3"\n').encode("utf-8")
    rows = parse_csv(raw, "NIFTY 500", date(2026, 11, 27))
    assert rows[0]["is_index"] == 1 and rows[0]["ltp"] == 1005.0
    assert rows[1]["volume"] == 1000.0 and rows[1]["chg_30d"] is None


def test_not_a_market_watch_file():
    with pytest.raises(ValueError):
        parse_csv(b"a,b\n1,2\n", "NIFTY 500", date.today())


def test_api_format():
    data = {"timestamp": "27-Nov-2026 16:00:00", "data": [
        {"priority": 1, "symbol": "NIFTY 500", "lastPrice": 23949.35, "pChange": -0.57},
        {"priority": 0, "symbol": "DEMOX", "open": 10, "dayHigh": 11, "dayLow": 9, "previousClose": 10, "lastPrice": 10.5,
         "change": 0.5, "pChange": 5, "totalTradedVolume": 1000, "totalTradedValue": 10500, "yearHigh": 12, "yearLow": 8,
         "perChange30d": 1.2, "perChange365d": "-"}]}
    rows = parse_api(data, "NIFTY 500")
    assert rows[0]["is_index"] == 1 and rows[0]["trade_date"] == "2026-11-27"
    assert rows[1]["high_52w"] == 12 and rows[1]["chg_365d"] is None


def _demo_market(conn, tmp_path):
    f = tmp_path / "MW-NIFTY-500-27-Nov-2026.csv"
    f.write_text("SYMBOL,OPEN,HIGH,LOW,PREV. CLOSE,LTP,INDICATIVE CLOSE,CHANGE,% CHANGE,VOLUME,VALUE,52 WEEK HIGH,52 WEEK LOW,30 D %CHNG,365 D %CHNG\n"
                 '"NIFTY 500","1","1","1","1","1000","-","-5","-0.5","1","1","1100","900","1","2"\n'
                 '"UPA","1","1","1","1","110","-","10","10","1","5000000000","111","50","1","2"\n'
                 '"DNB","1","1","1","1","90","-","-10","-10","1","100","200","89","1","2"\n'
                 '"FLAT","1","1","1","1","50","-","0","0","1","200","60","40","1","2"\n')
    return jobs.import_marketwatch_files(None, conn, folder=tmp_path)


def test_overview_breadth_and_extremes(settings, conn, tmp_path):
    assert _demo_market(conn, tmp_path) == {"MW-NIFTY-500-27-Nov-2026.csv": 4}
    from terminal.api import market_overview

    m = market_overview(conn, "NIFTY 500")
    assert m["trade_date"] == "2026-11-27" and m["index"]["ltp"] == 1000
    assert m["breadth"] == {"advances": 1, "declines": 1, "unchanged": 1, "total": 3, "near_52w_high": 1, "near_52w_low": 1}
    assert m["gainers"][0]["symbol"] == "UPA" and m["losers"][0]["symbol"] == "DNB"
    assert m["most_traded"][0]["symbol"] == "UPA" and m["near_low"][0]["symbol"] == "DNB"


def test_jarvis_market_answer_and_briefing(settings, conn, tmp_path):
    from agents.orchestrator import Jarvis

    _demo_market(conn, tmp_path)
    rep = Jarvis(settings, conn).handle("how's the market today?", "m1")
    assert rep.agent == "briefing" and "fell 0.50 percent" in rep.speech and "1 stocks up" in rep.speech
    assert "UPA" in rep.speech
    brief = Jarvis(settings, conn).handle("give me my morning briefing", "m1")
    assert brief.speech.startswith("On ") and len([x for x in brief.speech.split(". ") if x]) <= 4


# ------------------------------------------------------------- fallback: rebuild from bhavcopy (API retired)
from data_adapters.nse_marketwatch import build_from_bhavcopy, parse_constituents, parse_ind_close  # noqa: E402


def test_constituents_and_index_close_parsers():
    assert parse_constituents("Company Name,Industry,Symbol,Series,ISIN Code\nTech Mahindra Ltd.,IT,TECHM,EQ,INE669C01036\n") == ["TECHM"]
    raw = ("Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Points Change,"
           "Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield\n"
           "Nifty 500,30-11-2026,23949.35,24100.00,23900.00,24049.35,100.00,0.42,1000,85000.5,22,3.5,1.2\n")
    r = parse_ind_close(raw, "NIFTY 500", date(2026, 11, 30))
    assert r["ltp"] == 24049.35 and r["prev_close"] == 23949.35 and r["pct_change"] == 0.42 and r["value"] == 85000.5e7


def test_rebuild_carries_52w_and_changes_forward():
    prev = {"AAA": [{"trade_date": "2026-11-27", "ltp": 100.0, "high_52w": 120.0, "low_52w": 80.0, "chg_30d": 10.0, "chg_365d": 20.0},
                    {"trade_date": "2026-10-20", "ltp": 90.0, "high_52w": 120.0, "low_52w": 80.0, "chg_30d": None, "chg_365d": None}],
            "NIFTY 500": [{"trade_date": "2026-11-27", "ltp": 23949.35, "high_52w": 24241.9, "low_52w": 20385.65}]}
    eod = [{"symbol": "AAA", "series": "EQ", "open": 101, "high": 125.0, "low": 99, "close": 110.0, "prev_close": 100.0, "volume": 10, "value": 1100.0},
           {"symbol": "ZZZ", "series": "EQ", "open": 1, "high": 1, "low": 1, "close": 1, "prev_close": 1, "volume": 1, "value": 1}]
    idx = {"index_name": "NIFTY 500", "trade_date": "2026-11-30", "symbol": "NIFTY 500", "is_index": 1, "high": 24300.0, "low": 23900.0, "ltp": 24049.35}
    rows = build_from_bhavcopy(eod, ["AAA", "MISSING"], "NIFTY 500", date(2026, 11, 30), prev, idx)
    assert [r["symbol"] for r in rows] == ["NIFTY 500", "AAA"]  # ZZZ not a member, MISSING not traded
    a = rows[1]
    assert a["pct_change"] == 10.0 and a["high_52w"] == 125.0 and a["low_52w"] == 80.0  # new 52-week high taken
    assert a["chg_30d"] == round(100 * (110 / 90 - 1), 2)  # stored price from >= 30 days ago
    assert a["chg_365d"] == round(100 * (1.2 * 110 / 100 - 1), 2)  # rolled forward from the last known figure
    assert rows[0]["high_52w"] == 24300.0 and rows[0]["low_52w"] == 20385.65


def test_job_rebuilds_when_api_is_gone(settings, conn, tmp_path, monkeypatch):
    import pandas as pd

    from data_adapters import AdapterError, NotAvailable

    _demo_market(conn, tmp_path)  # 27 Nov snapshot: UPA, DNB, FLAT

    class Http:
        def get(self, url):
            raise NotAvailable("offline")

    class Reg:
        def call(self, cap, method, *a):
            if cap == "index_snapshot":
                raise NotAvailable("404 https://www.nseindia.com/api/equity-stockIndices")
            d = a[0]
            if d.weekday() >= 5 or d > date(2026, 11, 30):
                raise NotAvailable("no file")
            return pd.DataFrame([{"symbol": s, "series": "EQ", "open": 1, "high": h, "low": 1, "close": c, "prev_close": p,
                                  "volume": 5, "value": 50.0} for s, h, c, p in (("UPA", 130, 120, 110), ("DNB", 95, 92, 90))])

        def get(self, name):
            return type("A", (), {"http": Http()})()

    monkeypatch.setattr(jobs, "registry", lambda s=None: Reg())
    monkeypatch.setattr(jobs, "date", type("D", (date,), {"today": staticmethod(lambda: date(2026, 11, 30))}))
    out = jobs.refresh_index_snapshot(settings, conn, indices=("NIFTY 500",))
    assert out["NIFTY 500"] == 2  # FLAT didn't trade in this fake bhavcopy
    from terminal.api import market_overview

    m = market_overview(conn, "NIFTY 500")
    assert m["trade_date"] == "2026-11-30" and m["source"] == "nse_bhavcopy"
    assert {g["symbol"] for g in m["gainers"]} == {"UPA", "DNB"} and m["gainers"][0]["high_52w"] == 130


def test_jarvis_market_without_index_row(settings, conn):
    db.insert(conn, "index_snapshot", dict(index_name="NIFTY 500", trade_date="2026-11-30", symbol="UPA", is_index=0,
                                            ltp=120.0, pct_change=9.1, value=1.0))
    from agents.orchestrator import Jarvis

    r = Jarvis(settings, conn).handle("how's the market?", "m2")
    assert r.ok and "1 Nifty 500 stocks rose" in r.speech
