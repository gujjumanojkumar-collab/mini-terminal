"""Capability -> ordered adapter chain, with fallback and a paid-feed guard.

    reg = Registry.from_env(cache_dir="data/raw", db_path="data/terminal.db")
    df  = reg.call("eod_prices", "eod", date(2026, 11, 27))
    adj = reg.call("adjusted_prices", "adjusted_daily", "ITC", date(2022, 1, 1))

Change the order (or add a paid feed later) with an env var, no code changes:
    DATA_CHAIN_ADJUSTED_PRICES=kite_historical,yfinance
    ALLOW_PAID_FEEDS=1           # Phase 1-2: leave unset -> paid adapters are skipped
"""
from __future__ import annotations

import logging
import os
from typing import Callable

from .base import AdapterError, BaseAdapter, Cache, NotAvailable
from .institutional import NSEInstitutionalAdapter
from .macro import MacroAdapter
from .nse_archives import NSEArchivesAdapter
from .nse_corporate import BSEAdapter, NSECorporateAdapter
from .nse_ipo import NSEIpoAdapter
from .nse_marketwatch import NSEMarketWatchAdapter
from .nse_session import NSESession
from .paid_stub import KiteHistoricalAdapter
from .xbrl import NSEXbrlAdapter
from .yfinance_adapter import YFinanceAdapter

log = logging.getLogger("data_adapters.registry")

DEFAULT_CHAINS: dict[str, list[str]] = {
    "eod_prices": ["nse_archives"],
    "adjusted_prices": ["yfinance", "kite_historical"],
    "corporate_actions": ["nse_corporate"],
    "board_meetings": ["nse_corporate"],
    "announcements": ["nse_corporate", "bse"],
    "financials": ["nse_xbrl"],
    "bulk_block_deals": ["nse_institutional"],
    "fii_dii": ["nse_institutional"],
    "insider_trades": ["nse_institutional"],
    "macro": ["macro"],
    "index_snapshot": ["nse_marketwatch"],
    "index_close": ["nse_archives"],
    "ipos": ["nse_ipo"],
}


class Registry:
    def __init__(self, cache: Cache, allow_paid: bool = False, chains: dict[str, list[str]] | None = None,
                 factories: dict[str, Callable[[], BaseAdapter]] | None = None, manual_macro_csv: str = "data/macro_manual.csv"):
        self.cache = cache
        self.allow_paid = allow_paid
        self.chains = {k: list(v) for k, v in DEFAULT_CHAINS.items()} | (chains or {})
        nse = NSESession()  # one cookie jar + one rate limiter for every NSE adapter
        self._factories: dict[str, Callable[[], BaseAdapter]] = {
            "nse_archives": lambda: NSEArchivesAdapter(cache),
            "yfinance": lambda: YFinanceAdapter(cache),
            "nse_corporate": lambda: NSECorporateAdapter(cache, nse),
            "bse": lambda: BSEAdapter(cache),
            "nse_xbrl": lambda: NSEXbrlAdapter(cache, nse),
            "nse_institutional": lambda: NSEInstitutionalAdapter(cache, nse),
            "macro": lambda: MacroAdapter(cache, manual_macro_csv),
            "nse_marketwatch": lambda: NSEMarketWatchAdapter(cache, nse),
            "nse_ipo": lambda: NSEIpoAdapter(cache, nse),
            "kite_historical": lambda: KiteHistoricalAdapter(cache),
        } | (factories or {})
        self._instances: dict[str, BaseAdapter] = {}

    @classmethod
    def from_env(cls, cache_dir: str, db_path: str | None = None, **kw) -> "Registry":
        chains = {}
        for cap in DEFAULT_CHAINS:
            v = os.getenv(f"DATA_CHAIN_{cap.upper()}")
            if v:
                chains[cap] = [x.strip() for x in v.split(",") if x.strip()]
        return cls(Cache(cache_dir, db_path), allow_paid=os.getenv("ALLOW_PAID_FEEDS") == "1", chains=chains, **kw)

    def get(self, name: str) -> BaseAdapter:
        if name not in self._instances:
            self._instances[name] = self._factories[name]()
        return self._instances[name]

    def chain(self, capability: str) -> list[BaseAdapter]:
        out = []
        for name in self.chains.get(capability, []):
            if name not in self._factories:
                log.warning("unknown adapter %s in chain %s", name, capability)
                continue
            a = self.get(name)
            if a.paid and not self.allow_paid:
                continue  # Phase 1-2: free sources only
            out.append(a)
        return out

    def call(self, capability: str, method: str, *args, **kwargs):
        """Try each adapter for `capability` in order. NotAvailable from every adapter ->
        NotAvailable (e.g. holiday). Any other failure -> next adapter, then AdapterError."""
        chain = self.chain(capability)
        if not chain:
            raise AdapterError(f"no enabled adapter for {capability}")
        errors, not_available = [], 0
        for a in chain:
            fn = getattr(a, method, None)
            if fn is None:
                continue
            try:
                return fn(*args, **kwargs)
            except NotAvailable as e:
                not_available += 1
                errors.append(f"{a.name}: {e}")
            except (AdapterError, OSError, ValueError) as e:
                errors.append(f"{a.name}: {e}")
                log.warning("%s.%s failed, trying next source: %s", a.name, method, e)
        if not_available == len(errors) and errors:
            raise NotAvailable("; ".join(errors))
        raise AdapterError(f"{capability}.{method} failed on all sources: {'; '.join(errors)}")

    def describe(self) -> list[dict]:
        return [{"capability": c, "chain": n, "active": [a.name for a in self.chain(c)]} for c, n in self.chains.items()]
