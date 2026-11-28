from datetime import date

from terminal.sources.bhavcopy import parse_bhavcopy_csv
from terminal.sources.nse_bse import (
    CorpEvent,
    dividend_amount,
    parse_bse_announcement,
    parse_nse_action,
    parse_nse_announcement,
    parse_nse_board_meeting,
    upcoming_alerts,
)


def test_parse_nse_action_dividend():
    e = parse_nse_action({"symbol": "DEMOX", "subject": "Interim Dividend - Rs 6.50 Per Share",
                          "exDate": "05-Dec-2026", "recDate": "05-Dec-2026", "faceVal": "1"})
    assert (e.event_type, e.dividend_type, e.amount_per_share) == ("DIVIDEND", "INTERIM", 6.5)
    assert e.ex_date == date(2026, 12, 5)


def test_dividend_amount_variants():
    assert dividend_amount("Final Dividend - Re 1 Per Share") == 1.0
    assert dividend_amount("Dividend 150%", face_value=2) == 3.0
    assert dividend_amount("Final Dividend - Rs 5 Per Share And Special Dividend - Rs 3 Per Share") == 8.0
    assert dividend_amount("Bonus 1:1") is None


def test_parse_board_meeting():
    e = parse_nse_board_meeting({"bm_symbol": "DEMOX", "bm_purpose": "Financial Results", "bm_date": "10-Dec-2026"})
    assert e.event_type == "BOARD_MEETING" and e.meeting_date == date(2026, 12, 10)


def test_parse_announcements():
    f = parse_nse_announcement({"symbol": "DEMOX", "desc": "Outcome of Board Meeting",
                                "attchmntFile": "https://example.invalid/a.pdf", "an_dt": "28-Nov-2026 17:05:00"})
    assert f.category == "BOARD_OUTCOME" and f.filed_at.hour == 17
    assert parse_nse_announcement({"symbol": "X", "desc": "y", "attchmntFile": "a.xml"}) is None
    b = parse_bse_announcement({"SCRIP_CD": 999999, "SLONGNAME": "DEMO LTD", "HEADLINE": "Financial Results for Q2",
                                "ATTACHMENTNAME": "abc.pdf", "NEWS_DT": "2026-11-28T17:05:00.123"})
    assert b.pdf_url.endswith("/AttachLive/abc.pdf") and b.bse_code == "999999"


def test_upcoming_alerts_window():
    evs = [CorpEvent("A", "NSE", "DIVIDEND", "Div Rs 2", amount_per_share=2.0, ex_date=date(2026, 12, 2)),
           CorpEvent("B", "NSE", "DIVIDEND", "Div", ex_date=date(2026, 12, 2)),
           CorpEvent("A", "NSE", "BOARD_MEETING", "Results", meeting_date=date(2027, 1, 30))]
    msgs = upcoming_alerts(evs, {"A"}, days=5, today=date(2026, 11, 28))
    assert len(msgs) == 1 and "T-4" in msgs[0] and "₹2/sh" in msgs[0]


def test_bhavcopy_parse():
    csv = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,"
           "StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric,UndrlygPric,"
           "SttlmPric,OpnIntrst,ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,SsnId,NewBrdLotQty,Rmks\n"
           "2026-11-27,2026-11-27,CM,NSE,STK,1,INE000X01010,DEMOX,EQ,,,,,DEMO LTD,10,12,9,11,11,10,,11,,,1000,11000,50,F1,1,\n"
           "2026-11-27,2026-11-27,CM,NSE,STK,2,INE000X01011,DEMOY,GS,,,,,DEMO GSEC,10,12,9,11,11,10,,11,,,1000,11000,50,F1,1,\n")
    df = parse_bhavcopy_csv(csv)
    assert list(df.symbol) == ["DEMOX"] and df.iloc[0].close == 11
