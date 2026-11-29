"""Jarvis orchestrator: a small, explicit state graph.

    text ──► understand (rules → optional local LLM) ──► route ──► agent ──► reply
                                                           │
                                           prepare_order ──┴──► guardrail.prepare ──► PENDING (stored in DB)
                                           confirm/cancel ─────► guardrail.confirm/cancel

The human-in-the-loop "interrupt" is durable: the pending order lives in SQLite, so
a confirmation still works after a page reload or server restart, and expires on
its own. No agent other than the guardrail can reach the execution bridge.
"""
from __future__ import annotations

import logging

from terminal import db

from . import briefing, guardrail
from .nlu import SymbolResolver, parse
from .schemas import AgentReply, Intent

log = logging.getLogger("agents.jarvis")

HELP = ("Try: any opportunities? Explain the TECHM bonus. Give me my morning briefing. Check Coal India's board meeting and delivery. "
        "Any bulk deals in my watchlist today? Or: prepare a GTT buy order for ITC at 452, stop 438.")


def _numbers_were_spoken(intent: Intent, text: str) -> bool:
    import re

    if intent.kind != "prepare_order":
        return True
    said = {float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
    return all(v is None or v in said for v in (intent.price, intent.stop, intent.target))


class Jarvis:
    def __init__(self, settings, conn):
        self.s, self.conn = settings, conn

    def known_symbols(self) -> set[str]:
        syms = {r[0] for r in self.conn.execute("SELECT DISTINCT symbol FROM dividend_calendar")}
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='ipos'").fetchone():
            syms |= {r[0] for r in self.conn.execute("SELECT symbol FROM ipos")}
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='index_snapshot'").fetchone():
            syms |= {r[0] for r in self.conn.execute("SELECT DISTINCT symbol FROM index_snapshot WHERE is_index=0")}
        return syms

    def understand(self, text: str) -> Intent:
        intent = parse(text, SymbolResolver(db.watchlist(self.conn), self.known_symbols()))
        if intent.kind == "unknown" and self.s.jarvis_llm == "ollama":
            try:
                from .llm import parse_intent

                llm_intent = parse_intent(self.s, text)
                # confirmation codes are never LLM-parsed, and an LLM-built order must use numbers the user actually said
                if llm_intent and llm_intent.kind != "confirm" and _numbers_were_spoken(llm_intent, text):
                    intent = llm_intent
            except Exception as e:  # noqa: BLE001 - Ollama not running etc.
                log.info("LLM fallback unavailable: %s", e)
        return intent

    def handle(self, text: str, session_id: str = "default", channel: str = "text") -> AgentReply:
        intent = self.understand(text)
        try:
            reply = self.route(intent, session_id, channel)
        except Exception as e:  # noqa: BLE001 - never crash the voice loop
            log.exception("agent failed")
            reply = AgentReply(agent="jarvis", ok=False, title="Error", speech=f"Sorry, that failed: {e}")
        reply.intent = intent
        pend = guardrail.pending_for(self.conn, session_id)
        if pend and reply.pending is None and intent.kind not in ("confirm", "cancel"):
            reply.speech += " You still have an order waiting for confirmation."
            reply.pending = guardrail._view(pend)
        db.insert(self.conn, "agent_log", dict(session_id=session_id, channel=channel, agent=reply.agent, text_in=text[:500],
                                               intent=intent.model_dump_json()[:1000], speech_out=reply.speech[:1000]))
        return reply

    def route(self, intent: Intent, session_id: str, channel: str) -> AgentReply:
        k = intent.kind
        if k == "briefing":
            return briefing.morning_briefing(self.conn)
        if k == "symbol_check":
            return briefing.symbol_check(self.conn, intent)
        if k == "bulk_deals":
            return briefing.bulk_deals(self.conn, intent)
        if k == "dividends":
            return briefing.dividends(self.conn, intent)
        if k == "market":
            return briefing.market(self.conn)
        if k == "alerts":
            return briefing.opportunities(self.conn, intent)
        if k == "explain_action":
            from .explain import explain, explain_ipo

            if intent.event_type == "IPO" and intent.symbol:
                return explain_ipo(self.conn, intent.symbol)
            if not intent.symbol and intent.event_type:
                today = __import__("datetime").date.today().isoformat()
                ups = (db.rows(self.conn, "SELECT symbol FROM ipos WHERE close_date >= ? AND listing_date IS NULL", (today,))
                       if intent.event_type == "IPO" else
                       db.rows(self.conn, "SELECT DISTINCT symbol FROM dividend_calendar WHERE event_type=? "
                                          "AND COALESCE(ex_date, meeting_date) >= ?", (intent.event_type, today)))
                if len(ups) == 1:  # only one upcoming bonus/split/...: that must be the one
                    intent.symbol = ups[0]["symbol"]
                    if intent.event_type == "IPO":
                        return explain_ipo(self.conn, intent.symbol)
            if not intent.symbol:
                return AgentReply(agent="explain", ok=False, title="Which stock?",
                                  speech="Which company's corporate action should I explain? For example: explain the TECHM bonus.")
            return explain(self.conn, intent.symbol, intent.event_type)
        if k == "prepare_order":
            return guardrail.prepare(self.conn, self.s, intent, session_id)
        if k == "confirm":
            return guardrail.confirm(self.conn, self.s, session_id, intent.code, channel)
        if k == "cancel":
            return guardrail.cancel(self.conn, session_id)
        if k == "help":
            return AgentReply(agent="jarvis", title="What I can do", speech=HELP)
        return AgentReply(agent="jarvis", ok=False, title="Not understood", speech="Sorry, I didn't get that. " + HELP)
