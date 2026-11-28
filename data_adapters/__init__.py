"""Free-only, swappable market-data layer. See docs/DATA_SOURCES.md.

Every source lives in its own module and exposes plain methods that return
DataFrames / dataclasses. Callers go through `Registry`, never a module directly.
"""
from .base import AdapterError, Cache, HostRateLimiter, HttpClient, NotAvailable
from .registry import DEFAULT_CHAINS, Registry

__all__ = ["AdapterError", "Cache", "DEFAULT_CHAINS", "HostRateLimiter", "HttpClient", "NotAvailable", "Registry"]
