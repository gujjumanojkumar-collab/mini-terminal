"""OPTIONAL local LLM (free): Pydantic AI + Ollama.

Used only for (a) turning free-form speech the rule parser didn't understand into a
typed `Intent`, and (b) one commentary bullet for board-outcome PDFs. Output is a
strict Pydantic model, so a confused model cannot invent a tool call. It can never
place an order: a `prepare_order` intent still goes through the guardrail and its
spoken confirmation code.

Setup (once):   install Ollama from ollama.com, then `ollama pull qwen2.5:3b`
Enable:         JARVIS_LLM=ollama   (OLLAMA_URL, OLLAMA_MODEL to override)
"""
from __future__ import annotations

from functools import lru_cache

from .schemas import Intent

INTENT_INSTRUCTIONS = """You convert a trader's spoken request about Indian stocks into a JSON Intent.
kind: briefing | symbol_check | bulk_deals | dividends | prepare_order | confirm | cancel | help | unknown.
symbol: the NSE trading symbol in capitals (e.g. "Coal India" -> COALINDIA, "State Bank" -> SBIN), or null.
For prepare_order fill side, order_type (GTT unless the user says limit), price, stop and target only if spoken.
Never guess prices. If unsure, use kind "unknown"."""


@lru_cache(maxsize=2)
def _agent(url: str, model: str, kind: str):
    from pydantic_ai import Agent
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.ollama import OllamaProvider

    m = OpenAIChatModel(model, provider=OllamaProvider(base_url=url))
    if kind == "intent":
        return Agent(m, output_type=Intent, instructions=INTENT_INSTRUCTIONS, retries=1)
    return Agent(m, output_type=str, instructions="Summarise management commentary in ONE sentence under 25 words. "
                                                  "No numbers unless they appear verbatim in the text.")


def parse_intent(settings, text: str, agent=None) -> Intent | None:
    a = agent or _agent(settings.ollama_url, settings.ollama_model, "intent")
    res = a.run_sync(text)
    intent: Intent = res.output
    intent.raw, intent.parsed_by = text, "llm"
    return intent


def commentary_bullet(settings, filing: dict, agent=None) -> str | None:
    from pathlib import Path

    from terminal.parsing.filing_parser import pdf_text

    pdfs = sorted(Path(settings.pdf_dir).glob(f"*_{filing['symbol']}_*.pdf"))
    if not pdfs:
        return None
    text = pdf_text(pdfs[-1].read_bytes(), max_pages=4)[:6000]
    a = agent or _agent(settings.ollama_url, settings.ollama_model, "commentary")
    out = a.run_sync(text).output.strip()
    return ("Commentary: " + out)[:200] if out else None
