"""Capital-preservation rules shared by the backtester, paper trading and live trading."""
from __future__ import annotations

import math
import threading
import time
from datetime import date, datetime
from pathlib import Path


class RiskError(Exception):
    """Raised when an order must not be sent."""


def position_size(capital: float, entry: float, stop: float, risk_pct: float, max_position_pct: float) -> int:
    """Shares such that hitting the stop loses <= risk_pct of capital, and the position
    is <= max_position_pct of capital."""
    risk_per_share = entry - stop
    if entry <= 0 or risk_per_share <= 0:
        raise RiskError(f"Stop {stop} must be below entry {entry} for a long trade")
    by_risk = capital * risk_pct / 100 / risk_per_share
    by_cap = capital * max_position_pct / 100 / entry
    return max(0, math.floor(min(by_risk, by_cap)))


def trailing_stop(current_stop: float, highest_close: float, atr: float, mult: float = 3.0, tick: float = 0.05) -> float:
    """Chandelier-style trail. Only ever moves up. Rounded down to the tick size."""
    proposed = highest_close - mult * atr
    proposed = math.floor(proposed / tick) * tick
    return round(max(current_stop, proposed), 2)


def round_tick(price: float, tick: float = 0.05, up: bool = False) -> float:
    f = math.ceil if up else math.floor
    return round(f(round(price / tick, 6)) * tick, 2)


class RateLimiter:
    """Spaces calls evenly. Hard-capped at 8/sec so we stay under SEBI's 10 orders/sec retail threshold."""

    HARD_CAP = 8.0

    def __init__(self, per_sec: float):
        self.interval = 1.0 / min(max(per_sec, 0.1), self.HARD_CAP)
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            delay = self.interval - (time.monotonic() - self._last)
            if delay > 0:
                time.sleep(delay)
            self._last = time.monotonic()


class KillSwitch:
    """A file on disk, so it survives restarts and can be set from a shell: `touch data/KILL_SWITCH`."""

    def __init__(self, path: str):
        self.path = Path(path)

    @property
    def engaged(self) -> bool:
        return self.path.exists()

    def engage(self, reason: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(f"{datetime.now().isoformat(timespec='seconds')} {reason}\n")

    def release(self) -> None:
        if self.path.exists():
            self.path.unlink()

    def reason(self) -> str:
        return self.path.read_text().strip() if self.engaged else ""


class RiskManager:
    def __init__(self, settings, conn, mode: str):
        self.s, self.conn, self.mode = settings, conn, mode
        self.kill = KillSwitch(settings.kill_file)

    def realized_pnl_today(self) -> float:
        r = self.conn.execute(
            "SELECT COALESCE(SUM(realized_pnl),0) FROM positions WHERE mode=? AND date(closed_at)=?",
            (self.mode, date.today().isoformat()),
        ).fetchone()
        return float(r[0])

    def open_positions(self) -> int:
        r = self.conn.execute("SELECT COUNT(*) FROM positions WHERE mode=? AND closed_at IS NULL", (self.mode,)).fetchone()
        return int(r[0])

    def holds(self, symbol: str) -> bool:
        r = self.conn.execute(
            "SELECT 1 FROM positions WHERE mode=? AND symbol=? AND closed_at IS NULL", (self.mode, symbol)
        ).fetchone()
        return r is not None

    def check_daily_loss(self, unrealized: float = 0.0) -> None:
        limit = -self.s.capital * self.s.max_daily_loss_pct / 100
        pnl = self.realized_pnl_today() + unrealized
        if pnl <= limit:
            self.kill.engage(f"max daily loss hit: ₹{pnl:,.0f} <= ₹{limit:,.0f}")
            raise RiskError(f"Max daily loss hit (₹{pnl:,.0f}); kill switch engaged")

    def pre_trade_check(self, symbol: str, side: str = "BUY") -> None:
        if self.kill.engaged:
            raise RiskError(f"Kill switch engaged: {self.kill.reason()}")
        self.check_daily_loss()
        if side == "BUY":
            if self.open_positions() >= self.s.max_open_positions:
                raise RiskError(f"Max open positions ({self.s.max_open_positions}) reached")
            if self.holds(symbol):
                raise RiskError(f"Already holding {symbol}")

    def size(self, entry: float, stop: float) -> int:
        qty = position_size(self.s.capital, entry, stop, self.s.risk_per_trade_pct, self.s.max_position_pct)
        if qty < 1:
            raise RiskError("Position size < 1 share at this risk budget")
        return qty
