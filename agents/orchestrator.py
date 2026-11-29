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

HELP = ("Try: give me my morning briefing. Check Coal India's board meeting and delivery. "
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

    def understand(self, text: str) -> Intent:
        intent = parse(text, SymbolResolver(db.watchlist(self.conn)))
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
        if k == "prepare_order":
            return guardrail.prepare(self.conn, self.s, intent, session_id)
        if k == "confirm":
            return guardrail.confirm(self.conn, self.s, session_id, intent.code, channel)
        if k == "cancel":
            return guardrail.cancel(self.conn, session_id)
        if k == "help":
            return AgentReply(agent="jarvis", title="What I can do", speech=HELP)
        return AgentReply(agent="jarvis", ok=False, title="Not understood", speech="Sorry, I didn't get that. " + HELP)
