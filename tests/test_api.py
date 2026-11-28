import importlib

from fastapi.testclient import TestClient


def test_api_smoke(settings):
    import scripts.demo_data as demo
    import terminal.api as api

    demo.main(days=400)
    api = importlib.reload(api)
    c = TestClient(api.app)
    assert c.get("/health").json()["mode"] == "PAPER"
    wl = c.get("/watchlist").json()
    assert len(wl) == 5 and wl[0]["last_close"]
    assert c.get("/calendar?days=40").json()
    assert c.get("/filings").json()
    bt = c.post("/backtest", json={"strategy": "tech_breakout_v1"}).json()
    assert "metrics" in bt and bt["equity"]
    sym = wl[0]["symbol"]
    lc = wl[0]["last_close"]
    r = c.post("/orders/enter", json={"symbol": sym, "entry": lc, "stop": round(lc * 0.95, 2)}).json()
    assert r["ok"], r
    assert len(c.get("/positions").json()) == 1
    assert c.post("/killswitch?on=true").json()["kill_switch"] is True
    r = c.post("/orders/enter", json={"symbol": wl[1]["symbol"], "entry": 100, "stop": 95}).json()
    assert not r["ok"] and "Kill switch" in r["reason"]
