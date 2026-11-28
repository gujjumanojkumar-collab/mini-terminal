"""Filing & Dividend Scanner Agent. Runs every weekday at 18:45 IST (after the post-market job).

1. Pulls new XBRL results, board-outcome PDFs and corporate actions for the watchlist
   (through the free data adapters, via terminal.jobs).
2. Writes a concise 3-bullet summary for every filing that doesn't have one yet:
   numbers first (exact, from XBRL/PDF figures), then red flags, then dividend/board news.
   With JARVIS_LLM=ollama, a local model may rewrite bullet 3 from the PDF text
   (management commentary); the numeric bullets are never written by the LLM.
3. Speaks nothing; the Briefing agent reads these bullets back the next morning.
"""
from __future__ import annotations

import json
import logging

from terminal import db

from . import tools

log = logging.getLogger("agents.scanner")


def bullets_for(f: dict, divs: list[dict], meetings: list[dict]) -> list[str]:
    b = []
    num = []
    if f.get("revenue_cr") is not None:
        num.append(f"revenue {tools.fmt_inr(f['revenue_cr'])} cr" +
                   (f" ({f['revenue_yoy_pct']:+.1f}% YoY)" if f.get("revenue_yoy_pct") is not None else ""))
    if f.get("opm_pct") is not None:
        num.append(f"OPM {f['opm_pct']:.1f}%")
    if f.get("pat_cr") is not None:
        num.append(f"PAT {tools.fmt_inr(f['pat_cr'])} cr" +
                   (f" ({f['pat_yoy_pct']:+.1f}% YoY)" if f.get("pat_yoy_pct") is not None else ""))
    b.append(("Results: " + ", ".join(num)) if num else f"{f['category'].replace('_', ' ').title()}: {(f.get('subject') or '')[:120]}")
    flags = f.get("red_flags") or []
    if isinstance(flags, str):
        flags = json.loads(flags or "[]")
    b.append("Red flags: " + ", ".join(x["flag"] if isinstance(x, dict) else str(x) for x in flags) if flags else "No red flags detected")
    sym_divs = [d for d in divs if d["symbol"] == f["symbol"]]
    sym_meet = [m for m in meetings if m["symbol"] == f["symbol"]]
    if sym_divs:
        d = sym_divs[0]
        amt = f"{tools.fmt_inr(d['amount_per_share'], 2)}/share " if d.get("amount_per_share") else ""
        b.append(f"Dividend {amt}— ex-date {d['ex_date']}, record {d['record_date'] or 'n/a'}")
    elif f.get("guidance"):
        b.append(f"Guidance: {f['guidance'][:160]}")
    elif sym_meet:
        b.append(f"Next board meeting {sym_meet[0]['meeting_date']}: {sym_meet[0]['purpose'][:100]}")
    else:
        b.append("No dividend or board meeting scheduled")
    return b


def summarise_pending(settings, conn, limit: int = 50) -> int:
    divs = tools.upcoming_dividends(conn, 60)
    meetings = tools.upcoming_meetings(conn, 60)
    todo = db.rows(conn, "SELECT * FROM filings WHERE bullets IS NULL ORDER BY filed_at DESC LIMIT ?", (limit,))
    for f in todo:
        f["red_flags"] = json.loads(f["red_flags"] or "[]")
        b = bullets_for(f, divs, meetings)
        if settings.jarvis_llm == "ollama" and f["category"] == "BOARD_OUTCOME":
            try:
                from .llm import commentary_bullet

                extra = commentary_bullet(settings, f)
                if extra:
                    b[2] = extra
            except Exception as e:  # noqa: BLE001 - LLM is optional
                log.info("LLM commentary skipped: %s", e)
        with db.tx(conn):
            conn.execute("UPDATE filings SET bullets=? WHERE id=?", (json.dumps(b), f["id"]))
    return len(todo)


def run(settings=None, conn=None, fetch: bool = True) -> dict:
    from terminal import jobs
    from terminal.config import get_settings

    s = settings or get_settings()
    conn = conn or db.connect(s.db_path)
    out = {}
    if fetch:
        for name, fn in (("actions", jobs.refresh_corporate_actions), ("filings", jobs.refresh_filings)):
            try:
                out[name] = fn(s, conn)
            except Exception as e:  # noqa: BLE001 - keep going; summarise what we have
                out[name] = f"failed: {e}"
    out["summarised"] = summarise_pending(s, conn)
    log.info("scanner: %s", out)
    return out
