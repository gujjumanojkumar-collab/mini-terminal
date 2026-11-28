"""Offline tests for the free data layer: parsers, DATE1 validation, caching, retries, fallback."""
from datetime import date, timedelta

import pandas as pd
import pytest
import requests

from data_adapters import AdapterError, Cache, HostRateLimiter, HttpClient, NotAvailable, Registry
from data_adapters.adjust import action_factor, adjust_prices
from data_adapters.base import BaseAdapter, RetryPolicy
from data_adapters.institutional import parse_deals_csv, parse_fii_dii, parse_insider
from data_adapters.macro import parse_rbi_repo, read_manual
from data_adapters.nse_archives import NSEArchivesAdapter, StaleFileError, parse_full_bhavdata
from data_adapters.nse_corporate import parse_rss
from data_adapters.xbrl import parse_results_list, parse_xbrl
from data_adapters.yfinance_adapter import YFinanceAdapter, check_interval, normalise, yahoo_ticker

FULL = """SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER
DEMOX, EQ, 27-Nov-2026, 100.00, 101.00, 105.00, 99.50, 104.00, 104.20, 102.10, 500000, 510.50, 4200, 310000, 62.00
DEMOY, EQ, 27-Nov-2026, 50.00, 50.00, 51.00, 49.00, 50.50, 50.40, 50.10, 1000, 0.50, 20, -, -
DEMOZ, GB, 27-Nov-2026, 1.00, 1.00, 1.00, 1.00, 1.00, 1.00, 1.00, 10, 0.01, 1, 10, 100.00
"""


class FakeResp:
    def __init__(self, status=200, content=b"", url="http://x"):
        self.status_code, self.content, self.url = status, content, url

    def json(self):
        import json

        return json.loads(self.content)


class FakeSession(requests.Session):
    def __init__(self, responses):
        super().__init__()
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, timeout=None, **kw):
        self.calls.append(url)
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def http(responses, attempts=3):
    return HttpClient(limiter=HostRateLimiter(0, 0), retry=RetryPolicy(attempts=attempts, backoff=0),
                      session=FakeSession(responses), sleep=lambda s: None)


@pytest.fixture
def cache(tmp_path):
    return Cache(tmp_path / "raw", tmp_path / "c.db")


# ------------------------------------------------------------------ NSE archives / delivery
def test_full_bhavdata_parses_delivery_and_filters_series():
    df = parse_full_bhavdata(FULL, expected=date(2026, 11, 27))
    assert list(df.symbol) == ["DEMOX", "DEMOY"]  # GB series dropped
    x = df.iloc[0]
    assert (x.close, x.volume, x.deliv_qty, x.deliv_pct) == (104.2, 500000, 310000, 62.0)
    assert pd.isna(df.iloc[1].deliv_pct)  # "-" -> missing, not a crash


def test_date1_validation_rejects_stale_holiday_file():
    with pytest.raises(StaleFileError):
        parse_full_bhavdata(FULL, expected=date(2026, 11, 28))


def test_archive_adapter_caches_and_never_refetches(cache):
    a = NSEArchivesAdapter(cache, http([FakeResp(200, FULL.encode())]))
    d = date(2026, 11, 27)
    assert len(a.eod(d)) == 2
    assert len(a.eod(d)) == 2  # second call served from disk (FakeSession has no more responses)
    assert cache.status("nse_archives", "20261127") == "ok"


def test_archive_adapter_stale_file_not_cached(cache):
    a = NSEArchivesAdapter(cache, http([FakeResp(200, FULL.encode())]))
    with pytest.raises(NotAvailable):
        a.eod(date(2026, 11, 26))  # NSE served the 27th's file for the 26th
    assert cache.get("nse_archives", "20261126", suffix=".csv") is None
    assert cache.status("nse_archives", "20261126") == "missing"


def test_weekend_skipped_without_network(cache):
    a = NSEArchivesAdapter(cache, http([]))
    with pytest.raises(NotAvailable):
        a.eod(date(2026, 11, 28))  # Saturday


# ------------------------------------------------------------------ HTTP retry
def test_http_retries_then_succeeds():
    calls = []
    c = http([FakeResp(503), requests.ConnectionError("reset"), FakeResp(200, b"ok")])
    c.on_auth_error = lambda: calls.append("refresh")
    assert c.get("https://x/y").content == b"ok"


def test_http_403_triggers_cookie_refresh_and_gives_up():
    calls = []
    c = http([FakeResp(403), FakeResp(403)], attempts=2)
    c.on_auth_error = lambda: calls.append("refresh")
    with pytest.raises(AdapterError):
        c.get("https://www.nseindia.com/api/x")
    assert calls == ["refresh", "refresh"]


def test_http_404_is_not_available_without_retry():
    c = http([FakeResp(404)])
    with pytest.raises(NotAvailable):
        c.get("https://x/holiday.csv")


def test_rate_limiter_spaces_requests_per_host():
    slept = []
    lim = HostRateLimiter(2.0, 3.0, sleep=slept.append)
    lim._last.clear()
    lim.wait("https://www.nseindia.com/a")
    lim.wait("https://www.nseindia.com/b")
    lim.wait("https://query1.finance.yahoo.com/c")  # different host: no wait
    assert len(slept) == 1 and 1.9 < slept[0] <= 3.0


# ------------------------------------------------------------------ registry fallback + paid guard
class Broken(BaseAdapter):
    name, capabilities = "broken", ("eod_prices",)

    def eod(self, d):
        raise AdapterError("site down")


class Works(BaseAdapter):
    name, capabilities = "works", ("eod_prices",)

    def eod(self, d):
        return "data"


class Paid(Works):
    name, paid = "paidfeed", True

    def eod(self, d):
        return "paid data"


def test_registry_falls_back_and_skips_paid(cache):
    reg = Registry(cache, chains={"eod_prices": ["paidfeed", "broken", "works"]},
                   factories={"broken": lambda: Broken(cache), "works": lambda: Works(cache), "paidfeed": lambda: Paid(cache)})
    assert reg.call("eod_prices", "eod", date.today()) == "data"
    assert [a.name for a in reg.chain("eod_prices")] == ["broken", "works"]
    reg.allow_paid = True
    assert reg.call("eod_prices", "eod", date.today()) == "paid data"


def test_registry_all_fail(cache):
    reg = Registry(cache, chains={"eod_prices": ["broken"]}, factories={"broken": lambda: Broken(cache)})
    with pytest.raises(AdapterError, match="all sources"):
        reg.call("eod_prices", "eod", date.today())


def test_default_registry_is_free_only(cache):
    reg = Registry(cache)
    assert all(not a.paid for cap in reg.chains for a in reg.chain(cap))
    assert "kite_historical" not in [a.name for a in reg.chain("adjusted_prices")]


# ------------------------------------------------------------------ yfinance
def test_yahoo_tickers_and_intraday_cap():
    assert yahoo_ticker("ITC") == "ITC.NS" and yahoo_ticker("500875", "BSE") == "500875.BO"
    with pytest.raises(ValueError, match="1m"):
        check_interval("1m", date.today() - timedelta(days=45))
    check_interval("1d", date(2000, 1, 1))


def test_yfinance_falls_back_to_bse_ticker_and_caches(cache, monkeypatch):
    calls = []
    frame = pd.DataFrame({"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [10]},
                         index=pd.DatetimeIndex(["2026-11-27"], name="Date"))

    def fake_download(ticker, **kw):
        calls.append((ticker, kw["auto_adjust"]))
        return pd.DataFrame() if ticker.endswith(".NS") else frame

    import yfinance

    monkeypatch.setattr(yfinance, "download", fake_download)
    a = YFinanceAdapter(cache, sleep=lambda s: None)
    df = a.adjusted_daily("DEMOX", date(2026, 11, 1), date(2026, 11, 27))
    assert calls == [("DEMOX.NS", True), ("DEMOX.BO", True)]
    assert df.iloc[0].close == 1.5 and df.iloc[0].source.endswith("DEMOX.BO")
    a.adjusted_daily("DEMOX", date(2026, 11, 1), date(2026, 11, 27))
    assert len(calls) == 2  # cached


def test_yfinance_rate_limit_retries_then_errors(cache, monkeypatch):
    import yfinance

    monkeypatch.setattr(yfinance, "download", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Too Many Requests")))
    with pytest.raises(AdapterError, match="Too Many Requests"):
        YFinanceAdapter(cache, attempts=2, sleep=lambda s: None).adjusted_daily("DEMOX", date(2026, 1, 1), date(2026, 2, 1))


# ------------------------------------------------------------------ split / bonus fallback
def test_action_factors():
    assert action_factor("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share") == 5.0
    assert action_factor("Bonus 1:1") == 2.0
    assert action_factor("Bonus 1:2") == 1.5
    assert action_factor("Interim Dividend - Rs 5 Per Share") is None


def test_adjust_prices_removes_bonus_gap():
    idx = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-05"])
    bars = pd.DataFrame({"open": [200, 202, 101], "high": [204, 204, 103], "low": [198, 200, 100],
                         "close": [202, 204, 102], "volume": [100, 100, 200]}, index=idx)
    adj = adjust_prices(bars, [(date(2026, 1, 5), 2.0)])
    assert list(adj.close) == [101, 102, 102] and adj.volume.iloc[0] == 200


# ------------------------------------------------------------------ XBRL
XBRL = b"""<?xml version="1.0"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:in-capmkt="http://www.sebi.gov.in/xbrl/capmkt"
  xmlns:xbrldi="http://xbrl.org/2006/xbrldi">
 <xbrli:context id="OneD"><xbrli:entity><xbrli:identifier scheme="x">DEMOX</xbrli:identifier></xbrli:entity>
   <xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
 <xbrli:context id="FourD"><xbrli:entity><xbrli:identifier scheme="x">DEMOX</xbrli:identifier></xbrli:entity>
   <xbrli:period><xbrli:startDate>2026-04-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
 <xbrli:context id="Seg"><xbrli:entity><xbrli:identifier scheme="x">DEMOX</xbrli:identifier>
   <xbrli:segment><xbrldi:explicitMember dimension="a">b</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
   <xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period></xbrli:context>
 <in-capmkt:Symbol contextRef="OneD">DEMOX</in-capmkt:Symbol>
 <in-capmkt:NatureOfReportStandaloneConsolidated contextRef="OneD">Consolidated</in-capmkt:NatureOfReportStandaloneConsolidated>
 <in-capmkt:DateOfStartOfReportingPeriod contextRef="OneD">2026-07-01</in-capmkt:DateOfStartOfReportingPeriod>
 <in-capmkt:DateOfEndOfReportingPeriod contextRef="OneD">2026-09-30</in-capmkt:DateOfEndOfReportingPeriod>
 <in-capmkt:RevenueFromOperations contextRef="OneD" unitRef="INR" decimals="-5">12000000000</in-capmkt:RevenueFromOperations>
 <in-capmkt:RevenueFromOperations contextRef="FourD" unitRef="INR" decimals="-5">23000000000</in-capmkt:RevenueFromOperations>
 <in-capmkt:RevenueFromOperations contextRef="Seg" unitRef="INR" decimals="-5">1</in-capmkt:RevenueFromOperations>
 <in-capmkt:Expenses contextRef="OneD" unitRef="INR" decimals="-5">10000000000</in-capmkt:Expenses>
 <in-capmkt:DepreciationDepletionAndAmortisationExpense contextRef="OneD" unitRef="INR" decimals="-5">400000000</in-capmkt:DepreciationDepletionAndAmortisationExpense>
 <in-capmkt:FinanceCosts contextRef="OneD" unitRef="INR" decimals="-5">100000000</in-capmkt:FinanceCosts>
 <in-capmkt:ProfitLossForPeriod contextRef="OneD" unitRef="INR" decimals="-5">1650000000</in-capmkt:ProfitLossForPeriod>
 <in-capmkt:BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations contextRef="OneD" unitRef="INRPerShare" decimals="2">16.50</in-capmkt:BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations>
</xbrli:xbrl>"""


def test_xbrl_exact_figures():
    x = parse_xbrl(XBRL)
    assert x.symbol == "DEMOX" and x.consolidated is True
    assert (x.period_start, x.period_end) == (date(2026, 7, 1), date(2026, 9, 30))
    m = x.metrics_cr
    assert m["revenue"] == 1200.0 and m["pat"] == 165.0 and m["eps"] == 16.5
    assert m["ebitda"] == 250.0 and x.opm_pct == pytest.approx(20.83, abs=0.01)
    assert x.by_period[(date(2026, 4, 1), date(2026, 9, 30))]["revenue"] == 2300.0  # half-year kept separately
    assert x.ok


def test_results_list():
    out = parse_results_list([{"symbol": "DEMOX", "consolidated": "Consolidated", "toDate": "30-Sep-2026",
                               "filingDate": "05-Nov-2026 17:10", "xbrl": "https://nsearchives.nseindia.com/x/a.xml"},
                              {"symbol": "DEMOY", "xbrl": "-"}])
    assert len(out) == 1 and out[0].period_end == date(2026, 9, 30) and out[0].consolidated is True


# ------------------------------------------------------------------ institutional
def test_bulk_deals_csv():
    csv = ("Date,Symbol,Security Name,Client Name,Buy/Sell,Quantity Traded,Trade Price / Wght. Avg. Price,Remarks\n"
           "27-Nov-2026,DEMOX,Demo Ltd,DEMO FUND,BUY,\"1,50,000\",104.25,-\n")
    df = parse_deals_csv(csv, "BULK")
    r = df.iloc[0]
    assert (r.deal_date, r.symbol, r.side, r.qty, r.price) == (date(2026, 11, 27), "DEMOX", "BUY", 150000, 104.25)


def test_fii_dii():
    rows = parse_fii_dii([{"category": "DII **", "date": "27-Nov-2026", "buyValue": "12,000.5", "sellValue": "10000", "netValue": "2000.5"},
                          {"category": "FII/FPI *", "date": "27-Nov-2026", "buyValue": "9000", "sellValue": "11000", "netValue": "-2000"}])
    assert [(r["category"], r["net_cr"]) for r in rows] == [("DII", 2000.5), ("FII", -2000.0)]


def test_insider():
    rows = parse_insider({"data": [{"symbol": "DEMOX", "acqName": "A Promoter", "personCategory": "Promoters",
                                    "tdpTransactionType": "Buy", "secAcq": "10000", "secVal": "1042500",
                                    "acqfromDt": "20-Nov-2026", "intimDt": "22-Nov-2026 10:00"}]})
    assert rows[0]["txn_type"] == "Buy" and rows[0]["qty"] == 10000 and rows[0]["txn_from"] == date(2026, 11, 20)


# ------------------------------------------------------------------ RSS + macro
def test_rss_fallback_parser():
    xml = b"""<rss><channel><item><title>DEMOX - Financial Results</title>
      <link>https://nsearchives.nseindia.com/corporate/x.pdf</link><description>Financial Results for the quarter</description>
      <pubDate>Fri, 27 Nov 2026 17:05:00 +0530</pubDate></item></channel></rss>"""
    out = parse_rss(xml)
    assert out[0].symbol == "DEMOX" and out[0].category == "RESULTS" and out[0].filed_at.hour == 17


def test_macro_sources(tmp_path):
    assert parse_rbi_repo("<td>Policy Repo Rate</td><td>: 6.25%</td>") == 6.25
    p = tmp_path / "m.csv"
    p.write_text("indicator,value,unit,as_of,note\nCPI_YOY,4.1,%,2026-10,typed from MoSPI release\n")
    assert read_manual(p)[0].value == 4.1
