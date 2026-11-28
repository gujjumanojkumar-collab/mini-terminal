"""Broker adapters. PaperBroker simulates fills; KiteBroker talks to Zerodha Kite Connect.

Both expose the same methods, so the bridge does not care which one it holds.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Callable

import requests

from .risk import RiskError, round_tick

IST = timezone(timedelta(hours=5, minutes=30))


@dataclass
class OrderResult:
    order_id: str
    status: str  # FILLED / PLACED / OPEN
    fill_price: float | None = None


class PaperBroker:
    """Fills a LIMIT order at LTP +/- slippage if marketable; otherwise leaves it OPEN."""

    def __init__(self, ltp_fn: Callable[[str], float], slippage_bps: float = 10.0):
        self.ltp_fn, self.slip = ltp_fn, slippage_bps / 10_000
        self._gtt = 0

    def ltp(self, symbol: str, exchange: str = "NSE") -> float:
        return float(self.ltp_fn(symbol))

    def place_order(self, symbol, exchange, side, qty, limit_price, product, tag) -> OrderResult:
        ltp = self.ltp(symbol, exchange)
        fill = round(ltp * (1 + self.slip) if side == "BUY" else ltp * (1 - self.slip), 2)
        oid = f"PAPER-{time.time_ns()}"
        marketable = fill <= limit_price if side == "BUY" else fill >= limit_price
        return OrderResult(oid, "FILLED", fill) if marketable else OrderResult(oid, "OPEN", None)

    def place_gtt_oco(self, symbol, exchange, qty, last_price, stop, target, product) -> int:
        self._gtt += 1
        return int(time.time()) * 1000 + self._gtt  # simulated; bridge.monitor_paper() triggers it

    def place_gtt_single(self, symbol, exchange, qty, last_price, stop, product) -> int:
        return self.place_gtt_oco(symbol, exchange, qty, last_price, stop, None, product)

    def modify_gtt(self, gtt_id, symbol, exchange, qty, last_price, stop, target, product) -> int:
        return gtt_id

    def cancel_gtt(self, gtt_id) -> None:
        return None

    def place_gtt_buy(self, symbol, exchange, qty, last_price, trigger, limit_price, product) -> int:
        self._gtt += 1
        return int(time.time()) * 1000 + self._gtt  # simulated; bridge.monitor_paper() fires it


class KiteBroker:
    """Zerodha Kite Connect. Needs KITE_API_KEY and a fresh access token (scripts/kite_login.py)."""

    def __init__(self, settings, ltp_fallback=None):
        from kiteconnect import KiteConnect

        if not settings.kite_api_key:
            raise RiskError("KITE_API_KEY is not set")
        self.s = settings
        # Kite Personal (free) has no quote API: prices come from free EOD data instead.
        self.ltp_fallback = ltp_fallback
        self.kite = KiteConnect(api_key=settings.kite_api_key)
        self.kite.set_access_token(self.load_token(settings.kite_token_file))
        self._ip_checked_at = 0.0

    # ---------------- daily session (SEBI: 2FA login every trading day) ----------------
    @staticmethod
    def last_expiry(now: datetime | None = None) -> datetime:
        """Kite access tokens expire at 06:00 IST every day."""
        now = now or datetime.now(IST)
        six = datetime.combine(now.date(), dtime(6, 0), IST)
        return six if now >= six else six - timedelta(days=1)

    @classmethod
    def load_token(cls, path: str) -> str:
        p = Path(path)
        if not p.exists():
            raise RiskError("No Kite session today. Run: python scripts/kite_login.py")
        data = json.loads(p.read_text())
        created = datetime.fromisoformat(data["created_at"])
        if created < cls.last_expiry():
            raise RiskError("Kite session expired (tokens reset at 06:00 IST). Run scripts/kite_login.py")
        return data["access_token"]

    @staticmethod
    def save_token(path: str, access_token: str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"access_token": access_token, "created_at": datetime.now(IST).isoformat()}))
        p.chmod(0o600)

    # ---------------- SEBI: orders only from the registered static IP ----------------
    def assert_static_ip(self) -> None:
        if time.time() - self._ip_checked_at < 300:
            return
        if not self.s.kite_static_ip:
            raise RiskError("KITE_STATIC_IP is not set; register a static IP in the Kite developer console")
        ip = requests.get("https://api.ipify.org", timeout=5).text.strip()
        if ip != self.s.kite_static_ip:
            raise RiskError(f"Public IP {ip} is not the registered static IP {self.s.kite_static_ip}")
        self._ip_checked_at = time.time()

    # ---------------- market data ----------------
    def ltp(self, symbol: str, exchange: str = "NSE") -> float:
        if self.s.kite_tier != "connect":
            if self.ltp_fallback is None:
                raise RiskError("Kite Personal tier has no quotes; pass an explicit price")
            px = self.ltp_fallback(symbol)
            if not px:
                raise RiskError(f"No free price for {symbol}; load EOD data first")
            return float(px)
        key = f"{exchange}:{symbol}"
        return float(self.kite.ltp([key])[key]["last_price"])

    # ---------------- orders ----------------
    def place_order(self, symbol, exchange, side, qty, limit_price, product, tag) -> OrderResult:
        self.assert_static_ip()
        k = self.kite
        extra = {"algo_id": self.s.kite_algo_id} if self.s.kite_algo_id else {}
        oid = k.place_order(
            variety=k.VARIETY_REGULAR,
            exchange=exchange,
            tradingsymbol=symbol,
            transaction_type=side,
            quantity=qty,
            product=product,
            order_type=k.ORDER_TYPE_LIMIT,  # LIMIT with a buffer instead of a naked MARKET order
            price=limit_price,
            validity=k.VALIDITY_DAY,
            tag=tag,
            **extra,
        )
        return OrderResult(str(oid), "PLACED", None)

    def _sell_leg(self, symbol, exchange, qty, product, price):
        return {
            "exchange": exchange,
            "tradingsymbol": symbol,
            "transaction_type": "SELL",
            "quantity": qty,
            "order_type": "LIMIT",
            "product": product,
            "price": price,
        }

    def place_gtt_oco(self, symbol, exchange, qty, last_price, stop, target, product) -> int:
        """Stop-loss and target live on Zerodha's servers: they still work if this machine dies."""
        self.assert_static_ip()
        k = self.kite
        stop_limit = round_tick(stop * 0.995)  # limit slightly below trigger so it fills in a fall
        r = k.place_gtt(
            trigger_type=k.GTT_TYPE_OCO,
            tradingsymbol=symbol,
            exchange=exchange,
            trigger_values=[stop, target],
            last_price=last_price,
            orders=[self._sell_leg(symbol, exchange, qty, product, stop_limit), self._sell_leg(symbol, exchange, qty, product, target)],
        )
        return int(r["trigger_id"])

    def place_gtt_single(self, symbol, exchange, qty, last_price, stop, product) -> int:
        self.assert_static_ip()
        k = self.kite
        r = k.place_gtt(
            trigger_type=k.GTT_TYPE_SINGLE,
            tradingsymbol=symbol,
            exchange=exchange,
            trigger_values=[stop],
            last_price=last_price,
            orders=[self._sell_leg(symbol, exchange, qty, product, round_tick(stop * 0.995))],
        )
        return int(r["trigger_id"])

    def modify_gtt(self, gtt_id, symbol, exchange, qty, last_price, stop, target, product) -> int:
        self.assert_static_ip()
        k = self.kite
        legs = [self._sell_leg(symbol, exchange, qty, product, round_tick(stop * 0.995))]
        if target:
            legs.append(self._sell_leg(symbol, exchange, qty, product, target))
        k.modify_gtt(
            trigger_id=gtt_id,
            trigger_type=k.GTT_TYPE_OCO if target else k.GTT_TYPE_SINGLE,
            tradingsymbol=symbol,
            exchange=exchange,
            trigger_values=[stop, target] if target else [stop],
            last_price=last_price,
            orders=legs,
        )
        return gtt_id

    def place_gtt_buy(self, symbol, exchange, qty, last_price, trigger, limit_price, product) -> int:
        """Phase 2: GTT single-trigger BUY. Fires when LTP crosses `trigger`; sends a LIMIT buy."""
        self.assert_static_ip()
        k = self.kite
        r = k.place_gtt(
            trigger_type=k.GTT_TYPE_SINGLE,
            tradingsymbol=symbol,
            exchange=exchange,
            trigger_values=[trigger],
            last_price=last_price,
            orders=[{"exchange": exchange, "tradingsymbol": symbol, "transaction_type": "BUY", "quantity": qty,
                     "order_type": "LIMIT", "product": product, "price": limit_price}],
        )
        return int(r["trigger_id"])

    def cancel_gtt(self, gtt_id) -> None:
        self.kite.delete_gtt(gtt_id)
