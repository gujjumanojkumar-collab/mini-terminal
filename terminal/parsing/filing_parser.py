"""Extract key numbers and red flags from an Indian quarterly-results PDF.

Layer 1 (free, fast): pdfplumber text + regex tuned to the SEBI (LODR) results
format, where each row lists: current quarter, previous quarter, same quarter last
year, ... So the first three numbers on a row give current, QoQ and YoY.

Layer 2 (optional): Claude reads the PDF and returns validated JSON. Use it when
regex confidence is low, or to capture management guidance.
"""
from __future__ import annotations

import base64
import hashlib
import io
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
from pydantic import BaseModel

NUM_RE = re.compile(r"\(\s*-?[\d,]+(?:\.\d+)?\s*\)|-?[\d,]*\d(?:\.\d+)?")
# drop parentheses that contain letters, e.g. "(of ₹ 10/- each)", "(not annualised)"
PAREN_TEXT_RE = re.compile(r"\([^)]*[A-Za-z₹/][^)]*\)")

LABELS: dict[str, list[str]] = {
    "revenue": [r"revenue\s+from\s+operations", r"income\s+from\s+operations", r"net\s+sales"],
    "other_income": [r"other\s+income"],
    "total_exp": [r"total\s+expenses", r"total\s+expenditure"],
    "depreciation": [r"depreciation(?:\s+and\s+amorti[sz]ation)?(?:\s+expenses?)?"],
    "finance_cost": [r"finance\s+costs?"],
    "pbt": [r"profit\s*(?:/\s*\(loss\)\s*)?before\s+tax"],
    "pat": [
        r"net\s+profit\s*(?:/\s*\(loss\)\s*)?(?:after\s+tax\s+)?for\s+the\s+(?:period|quarter)",
        r"profit\s*(?:/\s*\(loss\)\s*)?for\s+the\s+(?:period|quarter)",
        r"profit\s*(?:/\s*\(loss\)\s*)?after\s+tax",
    ],
    "eps": [r"basic(?:\s+eps)?", r"earnings\s+per\s+share.*basic"],
}
EXCLUDE: dict[str, list[str]] = {
    "pat": [r"before\s+tax", r"comprehensive", r"attributable\s+to\s+non", r"discontinued"],
    "revenue": [r"total\s+income"],
    "total_exp": [r"other\s+expenses"],
}

RED_FLAGS: dict[str, str] = {
    r"qualified\s+opinion": "Auditor: qualified opinion",
    r"adverse\s+opinion": "Auditor: adverse opinion",
    r"disclaimer\s+of\s+opinion": "Auditor: disclaimer of opinion",
    r"emphasis\s+of\s+matter": "Auditor: emphasis of matter",
    r"material\s+uncertainty": "Material uncertainty (going concern)",
    r"going\s+concern": "Going-concern language",
    r"exceptional\s+items?": "Exceptional items in P&L",
    r"resignation\s+of\s+(?:the\s+)?(?:statutory\s+)?auditor": "Auditor resignation",
    r"resign(?:ed|ation).{0,40}(?:chief\s+financial|cfo|managing\s+director|ceo)": "Key management resignation",
    r"invocation\s+of\s+pledge|pledge\s+invoked": "Pledge invocation",
    r"default\s+(?:in|on)\s+(?:repayment|payment)": "Debt repayment default",
    r"show\s+cause\s+notice": "Show-cause notice",
    r"(?:penalty|fine)\s+(?:of|imposed)": "Regulatory penalty",
    r"forensic\s+audit": "Forensic audit",
    r"restated": "Restated figures",
}


@dataclass
class FilingHighlights:
    unit: str = "unknown"
    consolidated: bool | None = None
    metrics_cr: dict = field(default_factory=dict)  # current quarter, ₹ crore
    prev_qtr_cr: dict = field(default_factory=dict)
    prev_year_cr: dict = field(default_factory=dict)
    eps: float | None = None
    opm_pct: float | None = None
    revenue_qoq_pct: float | None = None
    revenue_yoy_pct: float | None = None
    pat_qoq_pct: float | None = None
    pat_yoy_pct: float | None = None
    red_flags: list[dict] = field(default_factory=list)
    method: str = "regex"
    confidence: float = 0.0

    def summary_line(self) -> str:
        m = self.metrics_cr
        bits = []
        if "revenue" in m:
            bits.append(f"Rev ₹{m['revenue']:,.0f} cr" + (f" ({self.revenue_yoy_pct:+.1f}% YoY)" if self.revenue_yoy_pct is not None else ""))
        if self.opm_pct is not None:
            bits.append(f"OPM {self.opm_pct:.1f}%")
        if "pat" in m:
            bits.append(f"PAT ₹{m['pat']:,.0f} cr" + (f" ({self.pat_yoy_pct:+.1f}% YoY)" if self.pat_yoy_pct is not None else ""))
        if self.red_flags:
            bits.append(f"⚠ {len(self.red_flags)} flag(s)")
        return " · ".join(bits) or "No figures extracted"


# ------------------------------------------------------------------ text
def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def pdf_text(pdf_bytes: bytes, max_pages: int = 20) -> str:
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages[:max_pages])


def is_scanned(text: str) -> bool:
    return len(re.sub(r"\s", "", text)) < 300


def ocr_pdf(pdf_bytes: bytes) -> bytes:
    """Add a text layer with ocrmypdf (apt install ocrmypdf tesseract-ocr)."""
    if not shutil.which("ocrmypdf"):
        raise RuntimeError("Scanned PDF and ocrmypdf is not installed")
    with tempfile.TemporaryDirectory() as d:
        src, dst = Path(d, "in.pdf"), Path(d, "out.pdf")
        src.write_bytes(pdf_bytes)
        subprocess.run(["ocrmypdf", "--skip-text", "-q", str(src), str(dst)], check=True, timeout=600)
        return dst.read_bytes()


def load_text(pdf_bytes: bytes) -> tuple[str, str]:
    """Returns (text, method)."""
    text = pdf_text(pdf_bytes)
    if is_scanned(text):
        return pdf_text(ocr_pdf(pdf_bytes)), "ocr+regex"
    return text, "regex"


# ------------------------------------------------------------------ regex extraction
def _to_float(tok: str) -> float:
    t = tok.replace(",", "").replace(" ", "")
    neg = t.startswith("(") or t.startswith("-")
    return -float(t.strip("()-")) if neg else float(t.strip("()"))


def _numbers_after(line: str, match_end: int) -> list[float]:
    tail = PAREN_TEXT_RE.sub(" ", line[match_end:])
    out = []
    for tok in NUM_RE.findall(tail):
        try:
            out.append(_to_float(tok))
        except ValueError:
            continue
    return out


def detect_unit(text: str) -> str:
    low = text.lower()
    m = re.search(r"(?:₹|rs\.?|inr)?\s*(?:in\s+)?(crores?|lakhs?|lacs?|millions?)\b", low)
    if not m:
        return "unknown"
    u = m.group(1)
    return "crore" if u.startswith("crore") else "lakh" if u.startswith(("lakh", "lac")) else "million"


UNIT_TO_CRORE = {"crore": 1.0, "lakh": 0.01, "million": 0.1, "unknown": 1.0}


def pick_section(text: str) -> tuple[str, bool | None]:
    """Prefer the consolidated statement when the PDF has both."""
    low = text.lower()
    m = re.search(r"(?:statement\s+of\s+)?(?:un)?audited\s+consolidated\s+(?:financial\s+)?results", low)
    if m:
        return text[m.start():], True
    if re.search(r"standalone", low):
        return text, False
    return text, None


def extract_highlights(text: str) -> FilingHighlights:
    h = FilingHighlights()
    section, h.consolidated = pick_section(text)
    h.unit = detect_unit(section) if detect_unit(section) != "unknown" else detect_unit(text)
    scale = UNIT_TO_CRORE[h.unit]

    found: dict[str, list[float]] = {}
    for line in section.splitlines():
        low = line.lower()
        for key, pats in LABELS.items():
            if key in found:
                continue
            if any(re.search(x, low) for x in EXCLUDE.get(key, [])):
                continue
            for p in pats:
                m = re.search(p, low)
                if m:
                    nums = _numbers_after(line, m.end())
                    if nums:
                        found[key] = nums
                    break

    def col(i: int) -> dict:
        return {k: round(v[i] * scale, 2) for k, v in found.items() if k != "eps" and len(v) > i}

    h.metrics_cr, h.prev_qtr_cr, h.prev_year_cr = col(0), col(1), col(2)
    if "eps" in found:
        h.eps = found["eps"][0]

    m = h.metrics_cr
    if {"revenue", "total_exp"} <= m.keys() and m["revenue"]:
        ebitda = m["revenue"] - (m["total_exp"] - m.get("depreciation", 0) - m.get("finance_cost", 0))
        m["ebitda"] = round(ebitda, 2)
        h.opm_pct = round(100 * ebitda / m["revenue"], 2)

    h.revenue_qoq_pct = _growth(m.get("revenue"), h.prev_qtr_cr.get("revenue"))
    h.revenue_yoy_pct = _growth(m.get("revenue"), h.prev_year_cr.get("revenue"))
    h.pat_qoq_pct = _growth(m.get("pat"), h.prev_qtr_cr.get("pat"))
    h.pat_yoy_pct = _growth(m.get("pat"), h.prev_year_cr.get("pat"))

    h.red_flags = scan_red_flags(text)
    h.confidence = round(len({"revenue", "total_exp", "pat"} & m.keys()) / 3, 2)
    return h


def _growth(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev in (None, 0):
        return None
    return round(100 * (cur - prev) / abs(prev), 2)


def scan_red_flags(text: str) -> list[dict]:
    flat = re.sub(r"\s+", " ", text)
    out, seen = [], set()
    for pat, label in RED_FLAGS.items():
        m = re.search(pat, flat, re.I)
        if m and label not in seen:
            seen.add(label)
            s = max(0, m.start() - 80)
            out.append({"flag": label, "snippet": flat[s : m.end() + 80].strip()})
    return out


# ------------------------------------------------------------------ optional LLM layer
class LLMSummary(BaseModel):
    period: str
    consolidated: bool
    revenue_cr: float | None
    ebitda_cr: float | None
    opm_pct: float | None
    pat_cr: float | None
    eps: float | None
    revenue_yoy_pct: float | None
    pat_yoy_pct: float | None
    guidance: str
    red_flags: list[str]
    one_line_verdict: str


LLM_PROMPT = (
    "This is a filing by a company listed on NSE/BSE in India. Extract the CURRENT quarter figures in "
    "₹ crore (convert from lakhs or millions). Prefer consolidated figures if both are present. "
    "Compute YoY growth against the same quarter of the previous year. Quote any management guidance "
    "or outlook verbatim (empty string if none). List red flags: auditor qualifications or emphasis of "
    "matter, exceptional items, going-concern doubts, pledges, related-party issues, defaults, key "
    "resignations. Use null for any figure that is not in the document. Do not guess."
)


def llm_summarize(pdf_bytes: bytes, model: str = "claude-opus-5-5") -> LLMSummary | None:
    """Needs ANTHROPIC_API_KEY. Returns None if the model declines."""
    import anthropic

    client = anthropic.Anthropic()
    resp = client.messages.parse(
        model=model,
        max_tokens=16000,
        output_config={"effort": "medium"},
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "document",
                        "source": {
                            "type": "base64",
                            "media_type": "application/pdf",
                            "data": base64.b64encode(pdf_bytes).decode(),
                        },
                    },
                    {"type": "text", "text": LLM_PROMPT},
                ],
            }
        ],
        output_format=LLMSummary,
    )
    if resp.stop_reason == "refusal":
        return None
    return resp.parsed_output


# ------------------------------------------------------------------ one-call entry point
def analyse_pdf(
    pdf_bytes: bytes, use_llm: bool = False, llm_model: str = "claude-opus-5-5", llm_only_if_unsure: bool = True
) -> dict:
    """Returns a dict shaped like a `filings` row (without symbol/source/url).
    With use_llm, Claude is called only when regex confidence < 0.67, unless llm_only_if_unsure=False."""
    text, method = load_text(pdf_bytes)
    h = extract_highlights(text)
    row = {
        "pdf_sha256": sha256(pdf_bytes),
        "consolidated": h.consolidated,
        "unit": h.unit,
        "revenue_cr": h.metrics_cr.get("revenue"),
        "ebitda_cr": h.metrics_cr.get("ebitda"),
        "opm_pct": h.opm_pct,
        "pat_cr": h.metrics_cr.get("pat"),
        "eps": h.eps,
        "revenue_qoq_pct": h.revenue_qoq_pct,
        "revenue_yoy_pct": h.revenue_yoy_pct,
        "pat_qoq_pct": h.pat_qoq_pct,
        "pat_yoy_pct": h.pat_yoy_pct,
        "red_flags": h.red_flags,
        "summary": h.summary_line(),
        "parse_method": method,
        "parse_confidence": h.confidence,
        "guidance": None,
    }
    if use_llm and (h.confidence < 0.67 or not llm_only_if_unsure):
        try:
            s = llm_summarize(pdf_bytes, llm_model)
        except Exception as e:  # never let the LLM layer break ingestion
            row["summary"] += f" · LLM error: {e}"
            return row
        if s:
            for k_row, v in {
                "revenue_cr": s.revenue_cr,
                "ebitda_cr": s.ebitda_cr,
                "opm_pct": s.opm_pct,
                "pat_cr": s.pat_cr,
                "eps": s.eps,
                "revenue_yoy_pct": s.revenue_yoy_pct,
                "pat_yoy_pct": s.pat_yoy_pct,
            }.items():
                if row.get(k_row) is None and v is not None:
                    row[k_row] = v
            row["consolidated"] = s.consolidated
            row["guidance"] = s.guidance or None
            row["red_flags"] = row["red_flags"] + [
                {"flag": f, "snippet": "(LLM)"} for f in s.red_flags if f not in {x["flag"] for x in row["red_flags"]}
            ]
            row["summary"] = s.one_line_verdict
            row["parse_method"] = method + "+llm"
            row["parse_confidence"] = max(row["parse_confidence"], 0.9)
    return row
