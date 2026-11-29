"""Text endpoints for Jarvis (work everywhere, including the read-only Vercel site).

POST /agent/ask      {"text": "...", "session_id": "..."}            -> AgentReply
POST /agent/confirm  {"session_id", "pending_id", "code"}             -> AgentReply  (UI "Confirm" click)
POST /agent/cancel   {"session_id"}                                   -> AgentReply
GET  /agent/pending?session_id=...                                    -> pending order or null
POST /agent/scan     run the Filing & Dividend Scanner now (local only)
"""
from __future__ import annotations

from typing import Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from . import guardrail, scanner
from .orchestrator import Jarvis
from .schemas import AgentReply


class AskIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    session_id: str = Field("default", max_length=64)
    channel: str = "text"


class ConfirmIn(BaseModel):
    session_id: str = Field("default", max_length=64)
    pending_id: str
    code: str = Field(pattern=r"^\d{4}$")


class SessionIn(BaseModel):
    session_id: str = Field("default", max_length=64)


def build(ctx: Callable[[], tuple]) -> APIRouter:
    """`ctx()` returns (settings, conn) from the host app."""
    r = APIRouter(prefix="/agent", tags=["jarvis"])

    @r.post("/ask", response_model=AgentReply)
    def ask(body: AskIn):
        s, conn = ctx()
        return Jarvis(s, conn).handle(body.text, body.session_id, body.channel if body.channel in ("text", "voice") else "text")

    @r.post("/confirm", response_model=AgentReply)
    def confirm(body: ConfirmIn):
        s, conn = ctx()
        return guardrail.confirm(conn, s, body.session_id, body.code, "ui_click", pending_id=body.pending_id)

    @r.post("/cancel", response_model=AgentReply)
    def cancel(body: SessionIn):
        s, conn = ctx()
        return guardrail.cancel(conn, body.session_id)

    @r.get("/pending")
    def pending(session_id: str = "default"):
        s, conn = ctx()
        p = guardrail.pending_for(conn, session_id)
        return guardrail._view(p).model_dump() if p else None

    @r.get("/explain/{event_id}", response_model=AgentReply)
    def explain_event(event_id: int):
        """Explain one calendar row (clicked in the dashboard)."""
        from .explain import explain

        s, conn = ctx()
        return explain(conn, event_id=event_id)

    @r.get("/explain-ipo/{symbol}", response_model=AgentReply)
    def explain_ipo_route(symbol: str):
        from .explain import explain_ipo

        s, conn = ctx()
        return explain_ipo(conn, symbol.upper()[:30])

    @r.post("/scan")
    def scan():
        s, conn = ctx()
        if s.public_readonly:
            raise HTTPException(403, "Read-only hosted site")
        return scanner.run(s, conn)

    return r
