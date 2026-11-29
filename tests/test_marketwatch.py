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
