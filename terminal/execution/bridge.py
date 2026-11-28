"""Execution bridge: every order passes the risk layer, the rate limiter and the journal.

PAPER is the default. LIVE needs all three:
  1. TRADING_MODE=LIVE
  2. ENABLE_LIVE_TRADING=I_ACCEPT_THE_RISK
  3. at least MIN_PAPER_DAYS distinct days of PAPER fills in the journal
"""
from __future__ import annotations

import os
from datetime import date, datetime
from typing import Callable

from .. import db
from ..strategy.costs import charges
from .brokers import KiteBroker, PaperBroker
from .risk import RateLimiter, RiskError, RiskManager, round_tick, trailing_stop

LIVE_ACK = "I_ACCEPT_THE_RISK"


class ExecutionBridge:
    def __init__(self, settings, conn, ltp_fn: Callable[[str], float] | None = None, broker=None):
        self.s, self.conn = settings, conn
        if getattr(settings, "public_readonly", False) and settings.mode == "LIVE":
            raise RiskError("LIVE trading is disabled on the hosted read-only site")
        self.mode = settings.mode if settings.mode in ("PAPER", "LIVE") else "PAPER"
        self.risk = RiskManager(settings, conn, self.mode)
        self.rl = RateLimiter(settings.max_orders_per_sec)
        if broker is not None:
            self.broker = broker
        elif self.mode == "LIVE":
            self._assert_live_allowed()
            self.broker = KiteBroker(settings, ltp_fallback=lambda sym: db.last_close(conn, sym))
        else:
            if ltp_fn is None:
                ltp_fn = lambda sym: db.last_close(conn, sym) or 0.0  # noqa: E731
            self.broker = PaperBroker(ltp_fn, settings.slippage_bps)

    # ------------------------------------------------------------------ gates
    def paper_days(self) -> int:
        r = self.conn.execute(
            "SELECT COUNT(DISTINCT date(ts)) FROM trade_log WHERE mode='PAPER' AND status='FILLED'"
        ).fetchone()
        return int(r[0])

    def _assert_live_allowed(self) -> None:
        if os.getenv("ENABLE_LIVE_TRADING") != LIVE_ACK:
            raise RiskError(f"LIVE mode needs ENABLE_LIVE_TRADING={LIVE_ACK}")
        days = self.paper_days()
        if days < self.s.min_paper_days:
            raise RiskError(f"LIVE blocked: {days} paper-trading days recorded, need {self.s.min_paper_days}")

    def status(self) -> dict:
        return {
            "mode": self.mode,
            "kill_switch": self.risk.kill.engaged,
            "kill_reason": self.risk.kill.reason(),
            "open_positions": self.risk.open_positions(),
            "realized_pnl_today": self.risk.realized_pnl_today(),
            "paper_days": self.paper_days(),
            "min_paper_days": self.s.min_paper_days,
        }

    # ------------------------------------------------------------------ journal
    def _log(self, **row) -> None:
        row.setdefault("mode", self.mode)
        db.insert(self.conn, "trade_log", row)

    def open_positions(self) -> list[dict]:
        return db.rows(
            self.conn, "SELECT * FROM positions WHERE mode=? AND closed_at IS NULL ORDER BY opened_at", (self.mode,)
        )

    # ------------------------------------------------------------------ entries
    def enter_long(
        self,
        strategy_id: str,
        symbol: str,
        entry: float,
        stop: float,
        target: float | None = None,
        exchange: str = "NSE",
        product: str = "CNC",
    ) -> dict:
        base = dict(
            strategy_id=strategy_id, symbol=symbol, exchange=exchange, side="BUY",
            order_type="LIMIT", product=product, stop_loss=stop, target=target,
        )
        try:
            self.risk.pre_trade_check(symbol, "BUY")
            qty = self.risk.size(entry, stop)
        except RiskError as e:
            self._log(**base, qty=0, status="BLOCKED_BY_RISK", reason=str(e))
            return {"ok": False, "reason": str(e)}

        limit = round_tick(entry * (1 + self.s.limit_buffer_pct / 100), up=True)
        try:
            self.rl.wait()
            o = self.broker.place_order(symbol, exchange, "BUY", qty, limit, product, self.s.order_tag)
        except Exception as e:  # never retry blindly: a retry can double the position
            self._log(**base, qty=qty, limit_price=limit, status="REJECTED", reason=repr(e))
            return {"ok": False, "reason": repr(e)}

        fill = o.fill_price
        self._log(
            **base, qty=qty, limit_price=limit, fill_price=fill, broker_order_id=o.order_id, status=o.status,
            charges=charges(qty * fill, 0, product).total if fill else None,
        )
        if o.status == "OPEN":
            return {"ok": True, "qty": qty, "order_id": o.order_id, "status": "OPEN", "note": "limit not marketable"}

        # Protect the position immediately. In LIVE the order is only PLACED here; place the GTT
        # once the fill is confirmed (postback/websocket), see on_live_fill().
        if o.status == "FILLED":
            return self._open_position(strategy_id, symbol, exchange, product, qty, fill, stop, target, o.order_id)
        return {"ok": True, "qty": qty, "order_id": o.order_id, "status": o.status}

    def on_live_fill(self, strategy_id, symbol, exchange, product, qty, fill, stop, target, order_id) -> dict:
        """Call from your Kite postback / order-update handler when a BUY is COMPLETE."""
        self._log(
            strategy_id=strategy_id, symbol=symbol, exchange=exchange, side="BUY", qty=qty, order_type="LIMIT",
            product=product, fill_price=fill, stop_loss=stop, target=target, broker_order_id=order_id,
            status="FILLED", charges=charges(qty * fill, 0, product).total,
        )
        return self._open_position(strategy_id, symbol, exchange, product, qty, fill, stop, target, order_id)

    def _open_position(self, strategy_id, symbol, exchange, product, qty, fill, stop, target, order_id) -> dict:
        try:
            self.rl.wait()
            if target:
                gtt = self.broker.place_gtt_oco(symbol, exchange, qty, fill, stop, target, product)
            else:
                gtt = self.broker.place_gtt_single(symbol, exchange, qty, fill, stop, product)
        except Exception as e:
            # Unprotected position: stop everything new until a human looks at it.
            self.risk.kill.engage(f"GTT failed for {symbol}: {e!r}")
            gtt = None
        pid = db.insert(
            self.conn,
            "positions",
            dict(
                mode=self.mode, strategy_id=strategy_id, symbol=symbol, exchange=exchange, product=product,
                qty=qty, avg_price=fill, stop_loss=stop, target=target, highest_close=fill, gtt_id=gtt,
            ),
        )
        return {"ok": True, "position_id": pid, "qty": qty, "fill": fill, "gtt_id": gtt, "order_id": order_id}

    # ------------------------------------------------------------------ GTT entries (used by Jarvis)
    def preview_entry(self, symbol: str, entry: float, stop: float) -> int:
        """Run every pre-trade check and return the share count, without placing anything."""
        self.risk.pre_trade_check(symbol, "BUY")
        if self.conn.execute("SELECT 1 FROM gtt_entries WHERE mode=? AND symbol=? AND status='ACTIVE'",
                             (self.mode, symbol)).fetchone():
            raise RiskError(f"An active GTT entry for {symbol} already exists")
        return self.risk.size(entry, stop)

    def place_gtt_entry(self, strategy_id: str, symbol: str, trigger: float, stop: float, target: float | None = None,
                        exchange: str = "NSE", product: str = "CNC", qty: int | None = None) -> dict:
        """GTT BUY: wait until price crosses `trigger`, then buy and protect with the stop/target GTT."""
        base = dict(strategy_id=strategy_id, symbol=symbol, exchange=exchange, side="BUY", order_type="GTT_BUY",
                    product=product, limit_price=trigger, stop_loss=stop, target=target)
        try:
            sized = self.preview_entry(symbol, trigger, stop)
            qty = min(qty, sized) if qty else sized  # never more than the risk rules allow right now
        except RiskError as e:
            self._log(**base, qty=0, status="BLOCKED_BY_RISK", reason=str(e))
            return {"ok": False, "reason": str(e)}
        try:
            ltp = self.broker.ltp(symbol, exchange)
        except Exception:  # noqa: BLE001 - no price: assume trigger is above (breakout)
            ltp = trigger * 0.99
        direction = "UP" if trigger >= ltp else "DOWN"
        limit = round_tick(trigger * (1 + self.s.limit_buffer_pct / 100), up=True)
        try:
            self.rl.wait()
            gid = self.broker.place_gtt_buy(symbol, exchange, qty, ltp, trigger, limit, product)
        except Exception as e:  # noqa: BLE001
            self._log(**base, qty=qty, status="REJECTED", reason=repr(e))
            return {"ok": False, "reason": repr(e)}
        eid = db.insert(self.conn, "gtt_entries", dict(
            mode=self.mode, strategy_id=strategy_id, symbol=symbol, exchange=exchange, product=product, trigger=trigger,
            direction=direction, qty=qty, stop=stop, target=target, broker_gtt_id=gid))
        self._log(**base, qty=qty, gtt_id=gid, status="GTT_PLACED", reason=f"trigger {direction} through {trigger}")
        return {"ok": True, "gtt_entry_id": eid, "qty": qty, "trigger": trigger, "direction": direction, "gtt_id": gid}

    def active_gtt_entries(self) -> list[dict]:
        return db.rows(self.conn, "SELECT * FROM gtt_entries WHERE mode=? AND status='ACTIVE' ORDER BY id", (self.mode,))

    def _fire_paper_gtt_entries(self, prices: dict[str, float]) -> list[dict]:
        out = []
        for g in self.active_gtt_entries():
            px = prices.get(g["symbol"])
            if px is None:
                continue
            if (g["direction"] == "UP" and px >= g["trigger"]) or (g["direction"] == "DOWN" and px <= g["trigger"]):
                with db.tx(self.conn):
                    self.conn.execute("UPDATE gtt_entries SET status='TRIGGERED', triggered_at=datetime('now') WHERE id=?", (g["id"],))
                out.append(self.enter_long(g["strategy_id"], g["symbol"], max(px, g["trigger"]) if g["direction"] == "UP"
                                           else g["trigger"], g["stop"], g["target"], g["exchange"], g["product"]))
        return out

    # ------------------------------------------------------------------ exits
    def exit_position(self, position_id: int, reason: str, price: float | None = None) -> dict:
        p = self._position(position_id)
        if not p:
            return {"ok": False, "reason": "no such open position"}
        px = price if price is not None else self.broker.ltp(p["symbol"], p["exchange"])
        limit = round_tick(px * (1 - self.s.limit_buffer_pct / 100))
        self.rl.wait()
        o = self.broker.place_order(p["symbol"], p["exchange"], "SELL", p["qty"], limit, p["product"], self.s.order_tag)
        if p["gtt_id"]:
            try:
                self.broker.cancel_gtt(p["gtt_id"])
            except Exception:
                pass
        fill = o.fill_price if o.fill_price is not None else px
        return self._close(p, fill, reason, o.order_id, o.status)

    def _close(self, p: dict, fill: float, reason: str, order_id: str | None, status: str = "FILLED") -> dict:
        sell_ch = charges(0, fill * p["qty"], p["product"]).total
        buy_ch = charges(p["avg_price"] * p["qty"], 0, p["product"]).total
        pnl = round((fill - p["avg_price"]) * p["qty"] - sell_ch - buy_ch, 2)
        with db.tx(self.conn):
            self.conn.execute(
                "UPDATE positions SET closed_at=?, exit_price=?, realized_pnl=? WHERE id=?",
                (datetime.now().isoformat(timespec="seconds"), fill, pnl, p["id"]),
            )
        self._log(
            strategy_id=p["strategy_id"], symbol=p["symbol"], exchange=p["exchange"], side="SELL", qty=p["qty"],
            order_type="LIMIT", product=p["product"], fill_price=fill, charges=sell_ch, broker_order_id=order_id,
            gtt_id=p["gtt_id"], status=status, reason=reason, realized_pnl=pnl,
        )
        return {"ok": True, "position_id": p["id"], "exit": fill, "pnl": pnl, "reason": reason}

    def _position(self, pid: int) -> dict | None:
        r = db.rows(self.conn, "SELECT * FROM positions WHERE id=? AND closed_at IS NULL", (pid,))
        return r[0] if r else None

    # ------------------------------------------------------------------ daily maintenance
    def monitor_paper(self, prices: dict[str, float]) -> list[dict]:
        """PAPER only: simulate the exchange-side GTT. Call with latest prices (e.g. every minute)."""
        if self.mode != "PAPER":
            return []
        out = self._fire_paper_gtt_entries(prices)
        for p in self.open_positions():
            px = prices.get(p["symbol"])
            if px is None:
                continue
            if px <= p["stop_loss"]:
                out.append(self._close(p, min(px, p["stop_loss"]), "stop", "PAPER-GTT"))
            elif p["target"] and px >= p["target"]:
                out.append(self._close(p, p["target"], "target", "PAPER-GTT"))
        return out

    def update_trailing_stops(self, closes: dict[str, float], atrs: dict[str, float], mult: float = 3.0) -> list[dict]:
        """Run after the close. Moves stops up only, and updates the GTT at the broker."""
        changes = []
        for p in self.open_positions():
            sym = p["symbol"]
            if sym not in closes or sym not in atrs:
                continue
            hc = max(p["highest_close"] or p["avg_price"], closes[sym])
            new_stop = trailing_stop(p["stop_loss"], hc, atrs[sym], mult)
            if new_stop > p["stop_loss"] and p["gtt_id"]:
                self.rl.wait()
                self.broker.modify_gtt(
                    p["gtt_id"], sym, p["exchange"], p["qty"], closes[sym], new_stop, p["target"], p["product"]
                )
            with db.tx(self.conn):
                self.conn.execute("UPDATE positions SET highest_close=?, stop_loss=? WHERE id=?", (hc, new_stop, p["id"]))
            if new_stop > p["stop_loss"]:
                changes.append({"symbol": sym, "old_stop": p["stop_loss"], "new_stop": new_stop})
        return changes

    def engage_kill_switch(self, reason: str = "manual") -> None:
        """Blocks all new entries. Existing GTT stop-losses stay in place on purpose."""
        self.risk.kill.engage(reason)

    def release_kill_switch(self) -> None:
        self.risk.kill.release()
