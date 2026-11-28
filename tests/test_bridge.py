from datetime import datetime, timedelta

import pytest

from terminal import db
from terminal.execution.bridge import ExecutionBridge
from terminal.execution.brokers import IST, KiteBroker
from terminal.execution.risk import RiskError


def make(settings, conn, price=452.0):
    prices = {"DEMOX": price}
    b = ExecutionBridge(settings, conn, ltp_fn=lambda s: prices[s])
    return b, prices


def test_paper_entry_creates_position_and_gtt(settings, conn):
    b, _ = make(settings, conn)
    r = b.enter_long("t", "DEMOX", 452.0, 438.0, 490.0)
    assert r["ok"] and r["qty"] == 221 and r["gtt_id"]
    assert b.status()["open_positions"] == 1
    log = db.rows(conn, "SELECT * FROM trade_log")
    assert log[0]["status"] == "FILLED" and log[0]["charges"] > 0


def test_duplicate_and_max_positions_blocked(settings, conn):
    b, _ = make(settings, conn)
    b.enter_long("t", "DEMOX", 452.0, 438.0)
    r = b.enter_long("t", "DEMOX", 452.0, 438.0)
    assert not r["ok"] and "Already holding" in r["reason"]
    assert db.rows(conn, "SELECT status FROM trade_log ORDER BY id DESC LIMIT 1")[0]["status"] == "BLOCKED_BY_RISK"


def test_paper_stop_and_daily_loss_kill_switch(settings, conn):
    b, prices = make(settings, conn)
    b.enter_long("t", "DEMOX", 452.0, 438.0, 490.0)
    prices["DEMOX"] = 300.0  # crash through the stop
    out = b.monitor_paper(prices)
    assert out[0]["reason"] == "stop" and out[0]["pnl"] < 0
    # loss of ~221*(452.45-300)... > 2% of 5L -> next entry trips the kill switch
    r = b.enter_long("t", "DEMOX", 300.0, 290.0)
    assert not r["ok"] and "daily loss" in r["reason"].lower()
    assert b.status()["kill_switch"]
    b.release_kill_switch()
    assert not b.status()["kill_switch"]


def test_trailing_stop_ratchets(settings, conn):
    b, _ = make(settings, conn)
    b.enter_long("t", "DEMOX", 452.0, 438.0)
    ch = b.update_trailing_stops({"DEMOX": 480.0}, {"DEMOX": 6.0})
    assert ch and ch[0]["new_stop"] == 462.0
    assert b.update_trailing_stops({"DEMOX": 470.0}, {"DEMOX": 6.0}) == []  # never moves down


def test_manual_exit(settings, conn):
    b, prices = make(settings, conn)
    pid = b.enter_long("t", "DEMOX", 452.0, 438.0)["position_id"]
    prices["DEMOX"] = 470.0
    r = b.exit_position(pid, "manual")
    assert r["ok"] and r["pnl"] > 0 and b.status()["open_positions"] == 0


def test_live_mode_is_gated(settings, conn, monkeypatch):
    settings.mode = "LIVE"
    with pytest.raises(RiskError, match="ENABLE_LIVE_TRADING"):
        ExecutionBridge(settings, conn)
    monkeypatch.setenv("ENABLE_LIVE_TRADING", "I_ACCEPT_THE_RISK")
    with pytest.raises(RiskError, match="paper-trading days"):
        ExecutionBridge(settings, conn)


def test_kite_token_expiry(tmp_path):
    p = tmp_path / "tok.json"
    KiteBroker.save_token(str(p), "abc")
    assert KiteBroker.load_token(str(p)) == "abc"
    now = datetime.now(IST)
    assert KiteBroker.last_expiry(now) <= now < KiteBroker.last_expiry(now) + timedelta(days=1)
    stale = (KiteBroker.last_expiry() - timedelta(minutes=1)).isoformat()
    p.write_text('{"access_token": "abc", "created_at": "%s"}' % stale)
    with pytest.raises(RiskError, match="expired"):
        KiteBroker.load_token(str(p))
