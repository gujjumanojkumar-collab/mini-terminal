"""Settings, read from environment variables (or a .env file) at call time."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # optional
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: _env("TERMINAL_DB", str(ROOT / "data" / "terminal.db")))
    cache_dir: str = field(default_factory=lambda: _env("TERMINAL_CACHE", str(ROOT / "data" / "cache")))
    pdf_dir: str = field(default_factory=lambda: _env("TERMINAL_PDFS", str(ROOT / "data" / "pdfs")))
    macro_csv: str = field(default_factory=lambda: _env("MACRO_CSV", str(ROOT / "data" / "macro_manual.csv")))
    store_all_eod: bool = field(default_factory=lambda: _env("STORE_ALL_EOD", "0") == "1")
    # Hosted read-only demo (Vercel sets VERCEL=1): no orders, no scraping
    public_readonly: bool = field(default_factory=lambda: _env("PUBLIC_READONLY", "1" if os.getenv("VERCEL") else "0") == "1")

    # Execution
    mode: str = field(default_factory=lambda: _env("TRADING_MODE", "PAPER").upper())
    capital: float = field(default_factory=lambda: float(_env("CAPITAL", "500000")))
    risk_per_trade_pct: float = field(default_factory=lambda: float(_env("RISK_PER_TRADE_PCT", "1.0")))
    max_position_pct: float = field(default_factory=lambda: float(_env("MAX_POSITION_PCT", "20")))
    max_open_positions: int = field(default_factory=lambda: int(_env("MAX_OPEN_POSITIONS", "5")))
    max_daily_loss_pct: float = field(default_factory=lambda: float(_env("MAX_DAILY_LOSS_PCT", "2.0")))
    max_orders_per_sec: float = field(default_factory=lambda: float(_env("MAX_ORDERS_PER_SEC", "5")))
    min_paper_days: int = field(default_factory=lambda: int(_env("MIN_PAPER_DAYS", "30")))
    slippage_bps: float = field(default_factory=lambda: float(_env("SLIPPAGE_BPS", "10")))
    limit_buffer_pct: float = field(default_factory=lambda: float(_env("LIMIT_BUFFER_PCT", "0.3")))
    order_tag: str = field(default_factory=lambda: _env("ORDER_TAG", "minibbg")[:20])
    kill_file: str = field(default_factory=lambda: _env("KILL_FILE", str(ROOT / "data" / "KILL_SWITCH")))

    # Kite
    # Kite "personal" (free) = orders + GTT only, NO quotes/historical; "connect" (₹500/mo) adds market data
    kite_tier: str = field(default_factory=lambda: _env("KITE_TIER", "personal").lower())
    kite_api_key: str = field(default_factory=lambda: _env("KITE_API_KEY", ""))
    kite_api_secret: str = field(default_factory=lambda: _env("KITE_API_SECRET", ""))
    kite_static_ip: str = field(default_factory=lambda: _env("KITE_STATIC_IP", ""))
    kite_algo_id: str = field(default_factory=lambda: _env("KITE_ALGO_ID", ""))
    kite_token_file: str = field(default_factory=lambda: _env("KITE_TOKEN_FILE", str(ROOT / "data" / ".kite_token.json")))

    # Alerts / LLM
    telegram_bot_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: _env("TELEGRAM_CHAT_ID", ""))
    use_llm: bool = field(default_factory=lambda: _env("USE_LLM", "0") == "1")
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-opus-5-5"))
    alert_days_default: int = field(default_factory=lambda: int(_env("ALERT_DAYS", "5")))

    # Jarvis (voice agent) - everything free / local
    jarvis_llm: str = field(default_factory=lambda: _env("JARVIS_LLM", "none").lower())  # none | ollama
    # Jarvis is typing-only until voice is switched back on (VOICE_ENABLED=1); see docs/JARVIS.md
    voice_enabled: bool = field(default_factory=lambda: _env("VOICE_ENABLED", "0") == "1")
    ollama_url: str = field(default_factory=lambda: _env("OLLAMA_URL", "http://localhost:11434/v1"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "qwen2.5:3b"))
    confirm_ttl_sec: int = field(default_factory=lambda: int(_env("CONFIRM_TTL_SEC", "120")))
    max_price_deviation_pct: float = field(default_factory=lambda: float(_env("MAX_PRICE_DEVIATION_PCT", "15")))
    voice_atr_stop_mult: float = field(default_factory=lambda: float(_env("VOICE_ATR_STOP_MULT", "2")))
    max_stop_pct: float = field(default_factory=lambda: float(_env("MAX_STOP_PCT", "10")))
    min_stop_pct: float = field(default_factory=lambda: float(_env("MIN_STOP_PCT", "0.5")))
    stt_model: str = field(default_factory=lambda: _env("STT_MODEL", "small.en"))  # tiny.en/base.en/small.en/medium.en
    stt_device: str = field(default_factory=lambda: _env("STT_DEVICE", "cpu"))
    stt_compute: str = field(default_factory=lambda: _env("STT_COMPUTE", "int8"))
    tts_lang: str = field(default_factory=lambda: _env("TTS_LANG", "b"))  # Kokoro: a=US English, b=UK English, h=Hindi
    tts_voice: str = field(default_factory=lambda: _env("TTS_VOICE", "bm_george"))
    tts_speed: float = field(default_factory=lambda: float(_env("TTS_SPEED", "1.05")))
    wakeword_model: str = field(default_factory=lambda: _env("WAKEWORD_MODEL", "hey_jarvis"))
    wakeword_threshold: float = field(default_factory=lambda: float(_env("WAKEWORD_THRESHOLD", "0.5")))

    def ensure_dirs(self) -> None:
        for p in (Path(self.db_path).parent, Path(self.cache_dir), Path(self.pdf_dir)):
            p.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
