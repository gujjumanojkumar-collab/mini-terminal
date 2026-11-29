"""Jarvis: intent parsing, briefing answers, the confirmation guardrail, voice endpoints (mocked engines)."""
import importlib
import io
import json
import wave
from datetime import datetime, timedelta

import numpy as np
import pytest
from fastapi.testclient import TestClient

from agents import guardrail, scanner
from agents.nlu import SymbolResolver, parse
from agents.orchestrator import Jarvis
from terminal import db


@pytest.fixture
def demo(settings, conn):
    import scripts.demo_data as d

    d.main(days=300, db_path=settings.db_path)
    with db.tx(conn):
        conn.execute("UPDATE watchlist SET name='Demo Alpha Industries Ltd' WHERE symbol='DEMOA'")
    return conn


def last(conn, sym):
    return db.last_close(conn, sym)


# ------------------------------------------------------------------ understanding
def test_spoken_company_names_resolve(demo):
    r = SymbolResolver(db.watchlist(demo))
    assert parse("check demo alpha industries delivery percentage", r).symbol == "DEMOA"
    assert parse("Check DEMO B's latest board meeting", r).symbol == "DEMOB"


# ------------------------------------------------------------------ briefing agent
def test_morning_briefing_is_short_and_detailed(settings, demo):
    rep = Jarvis(settings, demo).handle("Hey Jarvis, give me my morning briefing", "s1")
    assert rep.agent == "briefing" and rep.ok
    sentences = [x for x in rep.speech.split(". ") if x.strip()]
    assert 1 <= len(sentences) <= 4
    assert any(t.title.startswith("Delivery") for t in rep.tables)


def test_symbol_check_and_deals(settings, demo):
    j = Jarvis(settings, demo)
    rep = j.handle("Check DEMOC's latest board meeting and delivery percentage", "s1")
    assert rep.intent.symbol == "DEMOC" and "Delivery was" in rep.speech
    deals = j.handle("Are there any bulk deals in my watchlist today?", "s1")
    assert deals.agent == "briefing" and deals.tables


# ------------------------------------------------------------------ guardrail: the safety contract
def prep(settings, conn, text=None, session="s1"):
    px = last(conn, "DEMOA")
    text = text or f"Prepare a GTT buy order for DEMOA at {px:.2f} stop {px * 0.95:.2f}"
    return Jarvis(settings, conn).handle(text, session, "voice")


def test_voice_prepare_never_executes(settings, demo):
    rep = prep(settings, demo)
    assert rep.pending and rep.pending.qty > 0
    assert f"type confirm {rep.pending.code}" in rep.speech  # typing-only Jarvis
    assert db.rows(demo, "SELECT COUNT(*) n FROM trade_log")[0]["n"] == 0  # nothing placed yet
    assert db.rows(demo, "SELECT COUNT(*) n FROM gtt_entries")[0]["n"] == 0


def test_bare_confirm_and_wrong_code_do_nothing(settings, demo):
    rep = prep(settings, demo)
    j = Jarvis(settings, demo)
    assert "code" in j.handle("yes confirm", "s1", "voice").speech.lower()
    wrong = "1234" if rep.pending.code != "1234" else "5678"
    assert "doesn't match" in j.handle(f"confirm {wrong}", "s1", "voice").speech
    assert db.rows(demo, "SELECT COUNT(*) n FROM gtt_entries")[0]["n"] == 0
    for _ in range(2):
        j.handle(f"confirm {wrong}", "s1", "voice")
    assert guardrail.pending_for(demo, "s1") is None  # cancelled after 3 wrong codes


def test_spoken_code_confirms_once(settings, demo):
    rep = prep(settings, demo)
    words = " ".join(["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"][int(c)] for c in rep.pending.code)
    done = Jarvis(settings, demo).handle(f"confirm {words}", "s1", "voice")
    assert done.ok and "Done" in done.speech
    g = db.rows(demo, "SELECT * FROM gtt_entries")
    assert len(g) == 1 and g[0]["status"] == "ACTIVE" and g[0]["qty"] == rep.pending.qty
    again = guardrail.confirm(demo, settings, "s1", rep.pending.code, "ui_click", rep.pending.id)
    assert not again.ok and len(db.rows(demo, "SELECT * FROM gtt_entries")) == 1  # no double placement


def test_other_session_cannot_confirm(settings, demo):
    rep = prep(settings, demo, session="me")
    other = guardrail.confirm(demo, settings, "intruder", rep.pending.code, "ui_click", rep.pending.id)
    assert not other.ok and guardrail.pending_for(demo, "me") is not None


def test_expiry(settings, demo):
    rep = prep(settings, demo)
    with db.tx(demo):
        demo.execute("UPDATE pending_orders SET expires_at=? WHERE id=?",
                     ((datetime.now() - timedelta(seconds=1)).isoformat(), rep.pending.id))
    out = Jarvis(settings, demo).handle(f"confirm {rep.pending.code}", "s1", "voice")
    assert not out.ok and db.rows(demo, "SELECT status FROM pending_orders")[0]["status"] == "EXPIRED"


def test_misheard_price_and_bad_stops_refused(settings, demo):
    px = last(demo, "DEMOA")
    j = Jarvis(settings, demo)
    assert "away from" in j.handle(f"prepare a gtt buy order for DEMOA at {px * 10:.0f}", "s1").speech
    assert "below the buy price" in j.handle(f"prepare a gtt buy order for DEMOA at {px:.2f} stop {px * 1.01:.2f}", "s1").speech
    assert "limit" in j.handle(f"prepare a gtt buy order for DEMOA at {px:.2f} stop {px * 0.7:.2f}", "s1").speech
    assert guardrail.pending_for(demo, "s1") is None


def test_atr_stop_proposed_when_not_spoken(settings, demo):
    px = last(demo, "DEMOA")
    rep = Jarvis(settings, demo).handle(f"prepare a GTT buy order for DEMOA at {px:.2f}", "s1")
    assert rep.pending and rep.pending.stop < px and "ATR" in rep.speech


def test_kill_switch_blocks_at_confirm_time(settings, demo):
    rep = prep(settings, demo)
    from terminal.execution.risk import KillSwitch

    KillSwitch(settings.kill_file).engage("test")
    out = guardrail.confirm(demo, settings, "s1", rep.pending.code, "ui_click", rep.pending.id)
    assert not out.ok and "Kill switch" in out.speech
    assert db.rows(demo, "SELECT status FROM pending_orders")[0]["status"] == "FAILED"


def test_readonly_site_refuses(settings, demo):
    settings.public_readonly = True
    assert "disabled" in prep(settings, demo).speech


def test_paper_gtt_fires_then_protects(settings, demo):
    from terminal.execution.bridge import ExecutionBridge

    px = last(demo, "DEMOA")
    b = ExecutionBridge(settings, demo, ltp_fn=lambda s: px)
    r = b.place_gtt_entry("t", "DEMOA", round(px * 1.02, 2), round(px * 0.97, 2))
    assert r["ok"] and r["direction"] == "UP"
    assert b.monitor_paper({"DEMOA": px * 1.01}) == []  # not yet
    b.broker.ltp_fn = lambda s: px * 1.025
    fired = b.monitor_paper({"DEMOA": px * 1.025})
    assert fired and fired[0]["ok"] and b.status()["open_positions"] == 1


# ------------------------------------------------------------------ scanner agent
def test_scanner_writes_three_bullets(settings, demo):
    n = scanner.run(settings, demo, fetch=False)["summarised"]
    assert n > 0
    b = json.loads(db.rows(demo, "SELECT bullets FROM filings WHERE bullets IS NOT NULL LIMIT 1")[0]["bullets"])
    assert len(b) == 3 and b[0].startswith("Results:")


# ------------------------------------------------------------------ optional local LLM (typed output)
def test_llm_intent_is_typed_and_cannot_invent_prices(settings, demo):
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel

    from agents import llm, orchestrator

    fake = Agent(TestModel(custom_output_args={"kind": "prepare_order", "symbol": "DEMOA", "price": 999.0}),
                 output_type=llm.Intent)
    it = llm.parse_intent(settings, "grab some demo alpha for me", agent=fake)
    assert it.kind == "prepare_order" and it.parsed_by == "llm"
    assert not orchestrator._numbers_were_spoken(it, "grab some demo alpha for me")  # 999 never said -> rejected
    assert orchestrator._numbers_were_spoken(it, "buy demo alpha at 999")


# ------------------------------------------------------------------ voice endpoints (engines mocked)
def _wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000), w.writeframes(b"\0\0" * 240)
    return buf.getvalue()


@pytest.fixture
def client(settings, demo, monkeypatch):
    from voice import stt, tts, wakeword

    monkeypatch.setenv("VOICE_ENABLED", "1")  # these tests exercise the (currently switched-off) voice pipeline
    monkeypatch.setattr(stt, "available", lambda: True)
    monkeypatch.setattr(tts, "available", lambda: True)
    monkeypatch.setattr(wakeword, "available", lambda: True)
    monkeypatch.setattr(tts, "synthesize", lambda s, text: _wav())
    import terminal.api as api

    api = importlib.reload(api)
    return TestClient(api.app), stt


def test_voice_http_audio_to_reply_and_wav(client, monkeypatch):
    c, stt = client
    monkeypatch.setattr(stt, "transcribe", lambda s, audio, symbols=None: "give me my morning briefing")
    r = c.post("/voice/ask", files={"audio": ("a.webm", b"\x1a\x45\xdf\xa3fake", "audio/webm")}, data={"session_id": "v1"}).json()
    assert r["transcript"] == "give me my morning briefing" and r["reply"]["agent"] == "briefing"
    assert r["audio_b64"]


def test_voice_websocket_order_needs_click_or_code(client, demo, monkeypatch):
    c, stt = client
    px = last(demo, "DEMOA")
    monkeypatch.setattr(stt, "transcribe", lambda s, a, symbols=None: f"prepare a gtt buy order for DEMOA at {px:.2f} stop {px * 0.95:.2f}")
    with c.websocket_connect("/voice/ws") as ws:
        assert ws.receive_json()["type"] == "ready"
        ws.send_text(json.dumps({"type": "hello", "session_id": "w1"}))
        ws.send_bytes(b"fake-webm-recording")
        assert ws.receive_json()["type"] == "transcript"
        m = ws.receive_json()
        assert m["type"] == "reply" and m["reply"]["pending"] and m["audio"]
        assert ws.receive_bytes()[:4] == b"RIFF"
        p = m["reply"]["pending"]
        assert db.rows(demo, "SELECT COUNT(*) n FROM gtt_entries")[0]["n"] == 0
        ws.send_text(json.dumps({"type": "confirm", "pending_id": p["id"], "code": p["code"]}))
        done = ws.receive_json()
        assert done["reply"]["ok"] and "Done" in done["reply"]["speech"]
        ws.receive_bytes()
    assert db.rows(demo, "SELECT COUNT(*) n FROM gtt_entries")[0]["n"] == 1


def test_agent_http_confirm_validates_code_format(client):
    c, _ = client
    assert c.post("/agent/confirm", json={"session_id": "x", "pending_id": "y", "code": "12"}).status_code == 422


# ------------------------------------------------------------------ wake word state machine
class FakeWake:
    def __init__(self):
        self.n = 0

    def predict(self, frame):
        self.n += 1
        return {"hey_jarvis_v0.1": 0.9 if self.n == 3 else 0.01}

    def reset(self):
        pass


def test_handsfree_wake_then_utterance_then_listening_again():
    from voice.wakeword import FRAME, HandsFree, WakeWord

    hf = HandsFree(WakeWord(model=FakeWake()))
    quiet = np.zeros(FRAME, dtype=np.int16).tobytes()
    loud = (np.sin(np.arange(FRAME) / 3) * 8000).astype(np.int16).tobytes()
    events = []
    for chunk in [quiet] * 3 + [loud] * 10 + [quiet] * 15:
        events += hf.feed(chunk)
    kinds = [k for k, _ in events]
    assert kinds == ["wake", "utterance"] and hf.state == "LISTENING"
    assert len(events[1][1]) >= FRAME * 2 * 10


def test_voice_is_off_by_default(settings, demo):
    import terminal.api as api

    api = importlib.reload(api)
    c = TestClient(api.app)
    assert c.get("/voice/status").json()["enabled"] is False
    r = c.post("/voice/ask", files={"audio": ("a.webm", b"x", "audio/webm")})
    assert r.status_code == 403
    assert c.post("/agent/ask", json={"text": "give me my morning briefing"}).status_code == 200  # typing still works


def test_spoken_style_code_when_voice_on(settings, demo):
    settings.voice_enabled = True
    rep = prep(settings, demo)
    assert f"say confirm {' '.join(rep.pending.code)}" in rep.speech
