"""Typed messages passed between the voice layer, the orchestrator and the agents.

Every agent returns an AgentReply with two parts:
* speech  - 2-4 short sentences meant to be spoken aloud
* display - the full detail (tables, citations) for the screen
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

IntentKind = Literal[
    "briefing",        # "give me my morning briefing"
    "symbol_check",    # "check Coal India's latest board meeting and delivery percentage"
    "bulk_deals",      # "any bulk deals in my watchlist today?"
    "dividends",       # "upcoming dividends"
    "market",          # "how's the market?" / "top gainers today"
    "explain_action",  # "explain the TECHM bonus" / "what does the Tech Mahindra split mean?"
    "alerts",          # "any alerts?" / "what can I participate in?" / "upcoming bonus or splits"
    "prepare_order",   # "prepare a GTT buy order for ITC at 452"
    "confirm",         # "confirm 4 7 2 1"
    "cancel",          # "cancel" / "cancel the order"
    "help",
    "unknown",
]


class Intent(BaseModel):
    kind: IntentKind
    symbol: str | None = None
    side: Literal["BUY", "SELL"] = "BUY"
    order_type: Literal["GTT", "LIMIT"] = "GTT"
    price: float | None = Field(None, gt=0)
    stop: float | None = Field(None, gt=0)
    target: float | None = Field(None, gt=0)
    code: str | None = None  # confirmation code spoken by the user
    event_type: str | None = None  # BONUS / SPLIT / DIVIDEND / BUYBACK / RIGHTS / BOARD_MEETING (explain_action)
    topics: list[Literal["board_meeting", "delivery", "filings", "price", "deals"]] = []
    raw: str = ""
    parsed_by: Literal["rules", "llm"] = "rules"


class Table(BaseModel):
    title: str
    columns: list[str]
    rows: list[list]


class Citation(BaseModel):
    label: str
    url: str


class PendingOrderView(BaseModel):
    id: str
    code: str
    expires_at: str
    readback: str
    symbol: str
    side: str
    order_type: str
    qty: int
    price: float
    stop: float
    target: float | None
    risk_rupees: float
    mode: str


class AgentReply(BaseModel):
    agent: str
    speech: str
    title: str = ""
    tables: list[Table] = []
    citations: list[Citation] = []
    pending: PendingOrderView | None = None
    intent: Intent | None = None
    ok: bool = True
