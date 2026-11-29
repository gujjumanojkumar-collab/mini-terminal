"""Deterministic command parser (no LLM needed, works offline and on Vercel).

Handles the phrases Jarvis is built for, including typical speech-to-text output
("four fifty two", "₹452", "Coal India" -> COALINDIA). Anything it cannot parse
becomes `unknown`, which the optional local LLM (agents/llm.py) may try next.
Trading intents are only ever *prepared* here; nothing executes without the
guardrail's confirmation step.
"""
from __future__ import annotations

import difflib
import re

from .schemas import Intent

UNITS = {"zero": 0, "oh": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
         "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
         "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
DIGIT_WORDS = {k: str(v) for k, v in UNITS.items() if v < 10} | {"to": "2", "too": "2", "for": "4", "won": "1", "ate": "8"}
FILLER = {"rupees", "rupee", "rs", "inr", "₹", "and", "point"}

WAKE = re.compile(r"^\s*(?:hey|ok|okay)?\s*,?\s*jarvis\b[\s,.:!]*", re.I)


def strip_wake(text: str) -> str:
    return WAKE.sub("", text).strip()


def words_to_number(phrase: str) -> float | None:
    """'four fifty two' -> 452, 'one thousand two hundred' -> 1200, 'four five two point five' -> 452.5"""
    toks = [t for t in re.split(r"[\s-]+", phrase.lower()) if t and t not in FILLER - {"point"}]
    if not toks:
        return None
    if "point" in toks:
        i = toks.index("point")
        whole, frac = words_to_number(" ".join(toks[:i])), "".join(DIGIT_WORDS.get(t, "") for t in toks[i + 1:])
        return float(f"{int(whole or 0)}.{frac or 0}")
    if all(t in UNITS or t in TENS for t in toks) and "hundred" not in toks and "thousand" not in toks and len(toks) > 1:
        # spoken digit groups: "four fifty two" -> "4" "52"
        out, i = "", 0
        while i < len(toks):
            t = toks[i]
            if t in TENS:
                v = TENS[t] + (UNITS[toks[i + 1]] if i + 1 < len(toks) and toks[i + 1] in UNITS and UNITS[toks[i + 1]] < 10 else 0)
                i += 2 if v % 10 else 1
                out += str(v)
            else:
                out += str(UNITS[t])
                i += 1
        return float(out)
    total, cur = 0, 0
    for t in toks:
        if t in UNITS:
            cur += UNITS[t]
        elif t in TENS:
            cur += TENS[t]
        elif t == "hundred":
            cur = (cur or 1) * 100
        elif t in ("thousand", "lakh", "lakhs"):
            mult = 1000 if t == "thousand" else 100000
            total += (cur or 1) * mult
            cur = 0
        else:
            return None
    return float(total + cur)


NUM_RE = r"(?:₹|rs\.?|inr)?\s*(\d[\d,]*(?:\.\d+)?)"
WORDNUM_RE = r"((?:(?:zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|lakh|point|rupees?)[\s-]*)+)"


def _num_after(keyword: str, text: str) -> float | None:
    m = re.search(rf"\b{keyword}\b\s*(?:of|at|to|price)?\s*{NUM_RE}", text, re.I)
    if m:
        return float(m.group(1).replace(",", ""))
    m = re.search(rf"\b{keyword}\b\s*(?:of|at|to|price)?\s*{WORDNUM_RE}", text, re.I)
    return words_to_number(m.group(1)) if m else None


def confirm_code(text: str) -> str | None:
    """'confirm 4 7 2 1' / 'confirm four seven two one' / 'confirm 4721' -> '4721'"""
    m = re.search(r"\bconfirm(?:ed)?\b(.*)", text, re.I)
    if not m:
        return None
    digits = ""
    for tok in re.findall(r"\d+|[a-z]+", m.group(1).lower()):
        if tok.isdigit():
            digits += tok
        elif tok in DIGIT_WORDS:
            digits += DIGIT_WORDS[tok]
    return digits or None


def _norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9&]", "", s.upper())


class SymbolResolver:
    """Map spoken company names to NSE symbols: exact symbol, symbol with spaces removed
    ('Coal India' -> COALINDIA), watchlist names, aliases, then fuzzy matching."""

    ALIASES = {  # common spoken names whose symbol is not just the name squashed together
        "RELIANCE INDUSTRIES": "RELIANCE", "STATE BANK": "SBIN", "STATE BANK OF INDIA": "SBIN", "SBI": "SBIN",
        "HDFC BANK": "HDFCBANK", "ICICI BANK": "ICICIBANK", "INFOSYS": "INFY", "TATA CONSULTANCY": "TCS",
        "LARSEN": "LT", "L AND T": "LT", "MAHINDRA": "M&M", "M AND M": "M&M", "BAJAJ FINANCE": "BAJFINANCE",
        "HINDUSTAN UNILEVER": "HINDUNILVR", "MARUTI": "MARUTI", "SUN PHARMA": "SUNPHARMA", "NTPC": "NTPC",
        "ONGC": "ONGC", "POWER GRID": "POWERGRID", "BHARTI AIRTEL": "BHARTIARTL", "AIRTEL": "BHARTIARTL",
        "TECH MAHINDRA": "TECHM", "TECH M": "TECHM", "COAL INDIA": "COALINDIA", "TATA MOTORS": "TATAMOTORS",
        "TATA STEEL": "TATASTEEL", "ASIAN PAINTS": "ASIANPAINT", "AXIS BANK": "AXISBANK", "KOTAK BANK": "KOTAKBANK",
        "WIPRO": "WIPRO", "HCL TECH": "HCLTECH", "ADANI PORTS": "ADANIPORTS", "BAJAJ AUTO": "BAJAJ-AUTO",
    }

    def __init__(self, watch: list[dict], extra_symbols: set[str] | None = None):
        self.watch = watch
        self.symbols = {w["symbol"].upper() for w in watch} | {x.upper() for x in (extra_symbols or set())}
        self.by_norm = {_norm(x): x for x in (extra_symbols or set())}  # e.g. calendar + NIFTY 500 symbols
        self.by_norm |= {_norm(w["symbol"]): w["symbol"] for w in watch}
        for w in watch:
            if w.get("name"):
                self.by_norm[_norm(w["name"])] = w["symbol"]
                self.by_norm[_norm(re.sub(r"\b(LTD|LIMITED|INDIA LTD|CORPORATION)\b\.?", "", w["name"], flags=re.I))] = w["symbol"]

    def resolve(self, phrase: str) -> str | None:
        p = re.sub(r"'s\b", "", phrase).strip(" .?,")
        if not p:
            return None
        n = _norm(p)
        if n in self.by_norm:
            return self.by_norm[n]
        if p.upper() in self.ALIASES:
            return self.ALIASES[p.upper()]
        if n in {_norm(k) for k in self.ALIASES}:
            return next(v for k, v in self.ALIASES.items() if _norm(k) == n)
        close = difflib.get_close_matches(n, list(self.by_norm), n=1, cutoff=0.82)
        if close:
            return self.by_norm[close[0]]
        if re.fullmatch(r"[A-Z0-9&\-]{2,12}", p.upper().replace(" ", "")) and len(p.split()) <= 3:
            return n  # an unknown but plausible symbol, e.g. "COALINDIA" spoken as "coal india"
        return None

    def find_in(self, text: str) -> str | None:
        """Find a known symbol/name in the sentence, matching WHOLE words only (1-4 adjacent words joined),
        so 'opportunities' can never match a symbol hidden inside it. Longest match wins."""
        words = re.findall(r"[A-Za-z0-9&]+", re.sub(r"'s\b", "", text))
        best = None
        for n in (4, 3, 2, 1):
            for i in range(len(words) - n + 1):
                key = _norm("".join(words[i:i + n]))
                if len(key) >= 2 and key in self.by_norm and key not in STOPWORDS:
                    if best is None or len(key) > len(best[0]):
                        best = (key, self.by_norm[key])
        return best[1] if best else None


# common English words that are also NSE symbols; never treat them as a stock unless asked explicitly
STOPWORDS = {"ANY", "ALL", "ARE", "THE", "FOR", "AND", "ITS", "ONE", "TODAY", "MY", "ME", "IS", "IT", "ON", "OF", "TO",
             "IN", "AT", "BY", "NEW", "GOOD", "BEST", "BUY", "SELL", "SHOW", "TELL", "CHECK", "HELP", "OK", "YES", "NO",
             "DEALS", "DEAL", "BULK", "BLOCK", "STOCK", "STOCKS", "SHARE", "SHARES", "MARKET", "BONUS", "SPLIT", "RIGHTS",
             "WEEK", "NEXT", "LATEST", "INFO", "ALERT", "ALERTS"}


ORDER_RE = re.compile(
    r"\b(?:prepare|place|create|set(?:\s+up)?|make)\b.*?\b(gtt|limit)?\s*(buy|sell)\b.*?\b(?:order\s+)?(?:for|of|on)\s+(.+?)\s+"
    r"(?:at|@|trigger(?:ed)?\s+at|when\s+it\s+(?:hits|reaches))\s+(.+)$", re.I)


def parse(text: str, resolver: SymbolResolver) -> Intent:
    raw = text
    t = strip_wake(text)
    low = t.lower()

    code = confirm_code(t)
    if re.match(r"^\s*(yes\s+)?confirm", low):
        return Intent(kind="confirm", code=code, raw=raw)
    if re.match(r"^\s*(cancel|abort|stop|no\b|don'?t)", low):
        return Intent(kind="cancel", raw=raw)

    m = ORDER_RE.search(t)
    if m:
        otype = "GTT" if (m.group(1) or "gtt").lower() == "gtt" else "LIMIT"
        side = m.group(2).upper()
        who, rest = m.group(3), m.group(4)
        price_part = re.split(r"\b(?:stop|sl|target|with)\b", rest, maxsplit=1, flags=re.I)[0]
        price = None
        pm = re.search(NUM_RE, price_part)
        price = float(pm.group(1).replace(",", "")) if pm else words_to_number(price_part)
        return Intent(kind="prepare_order", symbol=resolver.resolve(who) or resolver.find_in(who), side=side,
                      order_type=otype, price=price, stop=_num_after(r"(?:stop(?:\s*-?\s*loss)?|sl)", rest),
                      target=_num_after("target", rest), raw=raw)

    if re.search(r"\b(brief|briefing|morning|what'?s new|summary of (?:my )?watchlist)\b", low):
        return Intent(kind="briefing", raw=raw)
    m = re.search(r"\b(bonus|split|sub-?division|dividend|buy ?back|rights(?: issue)?|board meeting|ipo)\b", low)
    if m and re.search(r"\b(explain|what (?:does|is|are)|what's|meaning|mean|tell me (?:about|more)|how does|details?|more about)\b", low):
        et = {"bonus": "BONUS", "split": "SPLIT", "dividend": "DIVIDEND", "buy back": "BUYBACK", "buyback": "BUYBACK",
              "board meeting": "BOARD_MEETING", "ipo": "IPO"}.get(m.group(1), "RIGHTS" if m.group(1).startswith("rights") else "SPLIT")
        who = re.sub(r"\b(explain|what|does|is|are|the|mean|meaning|of|tell|me|about|more|how|details?|on|for|this|that|"
                     r"bonus|split|sub-?division|dividend|buy ?back|rights|issue|board|meeting|share|shares|stock|announced|ipo|"
                     r"jarvis|hey|please|can|you|what's|whats)\b|'s|[?.,!]", " ", t, flags=re.I)
        who = re.sub(r"\s+", " ", who).strip()
        return Intent(kind="explain_action", symbol=resolver.resolve(who) if who else resolver.find_in(t), event_type=et, raw=raw)
    if re.search(r"\b(alerts?|opportunit\w*|participate|what can i (?:buy|get)|corporate actions?|deadlines?)\b", low) \
            or re.search(r"\b(upcoming|any)\b.*\b(bonus|splits?|rights|buy ?backs?)\b", low):
        return Intent(kind="alerts", symbol=resolver.find_in(t), raw=raw)
    if re.search(r"\b(how(?:'s| is| did) the market|market (?:today|update|breadth)|nifty|top (?:gainers|losers)|gainers|losers)\b", low):
        return Intent(kind="market", raw=raw)
    if re.search(r"\b(bulk|block)\s+deals?\b", low):
        return Intent(kind="bulk_deals", symbol=resolver.find_in(t), raw=raw)
    if re.search(r"\b(dividends?|ex-?dates?|record dates?)\b", low) and not re.search(r"\bcheck\b", low):
        return Intent(kind="dividends", symbol=resolver.find_in(t), raw=raw)

    sym = None
    m = re.search(r"\b(?:check|how is|how's|what about|tell me about|show(?: me)?|status of|look at)\s+(.+?)(?:'s|\s+latest|\s+board|\s+delivery|\s+and|\s+results?|\?|$)", t, re.I)
    if m:
        sym = resolver.resolve(m.group(1))
    sym = sym or resolver.find_in(t)
    if sym:
        topics = [k for k, pat in (("board_meeting", r"board|meeting|outcome"), ("delivery", r"deliver"),
                                   ("filings", r"filing|result|quarter"), ("deals", r"deal"), ("price", r"price|close|trad"))
                  if re.search(pat, low)]
        return Intent(kind="symbol_check", symbol=sym, topics=topics or ["price", "delivery", "board_meeting", "filings"], raw=raw)
    if re.search(r"\b(help|what can you do)\b", low):
        return Intent(kind="help", raw=raw)
    return Intent(kind="unknown", raw=raw)
