"""Risk & Execution Guardrail Agent: the ONLY path from a voice/text command to an order.

A voice command can only *prepare* an order. Nothing is placed until a second,
separate, explicit act from the user:

    1. "Prepare a GTT buy order for ITC at 452"
       -> checks: kill switch, daily loss, max positions, duplicates, stop-loss rule,
          position size, and a mis-hearing guard (price within ±15% of last close)
       -> stores a PENDING order with a random 4-digit code and a 2-minute expiry
       -> reads back the exact order: "... Say 'confirm 4 7 2 1' or tap Confirm."
    2. The user says "confirm 4 7 2 1" (a bare "yes"/"confirm" is NOT accepted), or
       clicks Confirm in the dashboard (the click carries the order id + code).
    3. On confirmation every risk check runs AGAIN (things change in 2 minutes),
       the order is claimed atomically (no double execution), then placed through
       the ExecutionBridge: PAPER by default, Kite GTT only in LIVE mode (Phase 2).

Three wrong codes, a new prepare, "cancel", or the expiry all void the pending order.
Every step is written to `pending_orders` and `trade_log` for audit.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta

from terminal import db
from terminal.execution.bridge import ExecutionBridge
from terminal.execution.risk import RiskError, round_tick

from . import tools
from .schemas import AgentReply, Intent, PendingOrderView, Table

NAME = "guardrail"
MAX_ATTEMPTS = 3


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _new_code() -> str:
    while True:
        c = f"{secrets.randbelow(10000):04d}"
        if len(set(c)) > 1:  # avoid "0000"/"1111", which are easy to say by accident
            return c


def _spell(code: str) -> str:
    return " ".join(code)


def _view(row: dict) -> PendingOrderView:
    return PendingOrderView(id=row["id"], code=row["code"], expires_at=row["expires_at"], readback=row["readback"],
                            symbol=row["symbol"], side=row["side"], order_type=row["order_type"], qty=row["qty"],
                            price=row["price"], stop=row["stop"], target=row["target"], risk_rupees=row["risk_rupees"] or 0,
                            mode=row["mode"])


def _refuse(msg: str, intent: Intent | None = None) -> AgentReply:
    return AgentReply(agent=NAME, ok=False, title="Order not prepared", speech=msg, intent=intent)


def pending_for(conn, session_id: str) -> dict | None:
    expire_stale(conn)
    r = db.rows(conn, "SELECT * FROM pending_orders WHERE session_id=? AND status='PENDING' ORDER BY created_at DESC LIMIT 1",
                (session_id,))
    return r[0] if r else None


def expire_stale(conn) -> None:
    with db.tx(conn):
        conn.execute("UPDATE pending_orders SET status='EXPIRED', decided_at=? WHERE status='PENDING' AND expires_at < ?",
                     (_now().isoformat(), _now().isoformat()))


def prepare(conn, settings, intent: Intent, session_id: str) -> AgentReply:
    if settings.public_readonly:
        return _refuse("Orders are disabled on the hosted read-only site. Run the terminal locally to paper-trade.", intent)
    if intent.side != "BUY":
        return _refuse("I only prepare buy entries by voice. Exits are handled by your stop-loss GTT or the dashboard.", intent)
    if not intent.symbol:
        return _refuse("Which stock? Say, for example, prepare a GTT buy order for ITC at 452.", intent)
    if not intent.price:
        return _refuse(f"At what price should the {intent.symbol} order trigger?", intent)
    sym, price = intent.symbol, round_tick(intent.price)

    # 1) mis-hearing guard: speech-to-text can turn 452 into 4520 or 45.2
    last = db.last_close(conn, sym)
    if last is None:
        return _refuse(f"I have no price data for {sym}, so I can't sanity-check that order. Load its data first.", intent)
    dev = abs(price / last - 1) * 100
    if dev > settings.max_price_deviation_pct:
        return _refuse(f"{tools.fmt_inr(price, 2)} is {dev:.0f} percent away from {sym}'s last close of "
                       f"{tools.fmt_inr(last, 2)}. Please repeat the price.", intent)

    # 2) stop-loss rule: given, or proposed from volatility (2 x ATR); never missing
    if intent.stop:
        stop, stop_src = round_tick(intent.stop), "your stop"
    else:
        a = tools.atr(conn, sym)
        if not a:
            return _refuse(f"I can't compute a volatility stop for {sym}. Please say a stop-loss price too.", intent)
        stop, stop_src = round_tick(price - settings.voice_atr_stop_mult * a), f"{settings.voice_atr_stop_mult:g}× ATR stop"
    if stop >= price:
        return _refuse("The stop-loss must be below the buy price.", intent)
    stop_pct = (price - stop) / price * 100
    if stop_pct > settings.max_stop_pct:
        return _refuse(f"That stop is {stop_pct:.1f} percent away, more than your {settings.max_stop_pct:g} percent limit. "
                       "Give a tighter stop.", intent)
    if stop_pct < settings.min_stop_pct:
        return _refuse(f"That stop is only {stop_pct:.2f} percent away; normal noise would hit it. Give a wider stop.", intent)
    target = round_tick(intent.target) if intent.target else None
    if target is not None and target <= price:
        return _refuse("The target must be above the buy price.", intent)

    # 3) portfolio rules + position size (kill switch, daily loss, max positions, duplicates)
    try:
        bridge = ExecutionBridge(settings, conn)
        qty = bridge.preview_entry(sym, price, stop)
    except RiskError as e:
        return _refuse(f"Blocked by your risk rules: {e}.", intent)

    # 4) park it, replacing any older pending order from this session
    with db.tx(conn):
        conn.execute("UPDATE pending_orders SET status='CANCELLED', decided_at=?, result='superseded' "
                     "WHERE session_id=? AND status='PENDING'", (_now().isoformat(), session_id))
    risk = round((price - stop) * qty, 2)
    code = _new_code()
    mode = bridge.mode
    otype = intent.order_type
    rr = f" Target {tools.fmt_inr(target, 2)}." if target else ""
    readback = (f"{'Paper' if mode == 'PAPER' else 'LIVE'} {otype} buy: {qty} shares of {sym} "
                f"{'when the price reaches' if otype == 'GTT' else 'limit'} {tools.fmt_inr(price, 2)}. "
                f"Stop-loss {tools.fmt_inr(stop, 2)} ({stop_pct:.1f} percent, {stop_src}).{rr} "
                f"Risk {tools.fmt_inr(risk)}, {100 * risk / settings.capital:.1f} percent of capital. "
                + (f"To place it, say confirm {_spell(code)}" if settings.voice_enabled else f"To place it, type confirm {code}")
                + f", or tap Confirm, within {settings.confirm_ttl_sec // 60} minutes.")
    row = dict(id=secrets.token_hex(8), session_id=session_id, created_at=_now().isoformat(),
               expires_at=(_now() + timedelta(seconds=settings.confirm_ttl_sec)).isoformat(), code=code, status="PENDING",
               mode=mode, symbol=sym, side="BUY", order_type=otype, qty=qty, price=price, stop=stop, target=target,
               risk_rupees=risk, readback=readback, source_text=intent.raw[:500])
    db.insert(conn, "pending_orders", row)
    table = Table(title="Order awaiting your confirmation", columns=["Field", "Value"], rows=[
        ["Mode", mode], ["Type", f"{otype} BUY"], ["Symbol", sym], ["Quantity", qty], ["Trigger / price", price],
        ["Stop-loss", f"{stop} ({stop_pct:.1f}%, {stop_src})"], ["Target", target or "—"], ["Risk ₹", risk],
        ["Last close", last], ["Expires", row["expires_at"]], ["Heard", intent.raw]])
    return AgentReply(agent=NAME, title="Confirm order?", speech=readback, tables=[table], pending=_view(row), intent=intent)


def confirm(conn, settings, session_id: str, code: str | None, channel: str, pending_id: str | None = None) -> AgentReply:
    expire_stale(conn)
    p = (db.rows(conn, "SELECT * FROM pending_orders WHERE id=? AND session_id=?", (pending_id, session_id)) or [None])[0] \
        if pending_id else pending_for(conn, session_id)
    if not p or p["status"] != "PENDING":
        state = p["status"].lower() if p else "none"
        return AgentReply(agent=NAME, ok=False, title="Nothing to confirm",
                          speech="There is no order waiting for confirmation." if state == "none"
                          else f"That order is already {state}. Nothing was placed.")
    if not code:
        return AgentReply(agent=NAME, ok=False, title="Code needed", pending=_view(p),
                          speech=f"For safety, {'say' if settings.voice_enabled else 'type'} confirm followed by the code: "
                                 f"{_spell(p['code']) if settings.voice_enabled else p['code']}.")
    if code != p["code"]:
        attempts = p["attempts"] + 1
        with db.tx(conn):
            conn.execute("UPDATE pending_orders SET attempts=? , status=CASE WHEN ?>=? THEN 'CANCELLED' ELSE status END, "
                         "decided_at=CASE WHEN ?>=? THEN ? ELSE decided_at END WHERE id=?",
                         (attempts, attempts, MAX_ATTEMPTS, attempts, MAX_ATTEMPTS, _now().isoformat(), p["id"]))
        if attempts >= MAX_ATTEMPTS:
            return AgentReply(agent=NAME, ok=False, title="Order cancelled", speech="Wrong code three times. I cancelled the order.")
        return AgentReply(agent=NAME, ok=False, title="Wrong code", pending=_view(p),
                          speech=f"That code doesn't match. Nothing was placed. {MAX_ATTEMPTS - attempts} tries left.")

    # claim atomically so two confirmations can never place two orders
    with db.tx(conn):
        cur = conn.execute("UPDATE pending_orders SET status='CONFIRMED', confirmed_via=?, decided_at=? "
                           "WHERE id=? AND status='PENDING'", (channel, _now().isoformat(), p["id"]))
    if cur.rowcount != 1:
        return AgentReply(agent=NAME, ok=False, title="Already handled", speech="That order was already handled.")

    try:
        bridge = ExecutionBridge(settings, conn)  # re-checks everything inside (kill switch, limits, size)
        if p["order_type"] == "GTT":
            res = bridge.place_gtt_entry("jarvis", p["symbol"], p["price"], p["stop"], p["target"], p["exchange"], qty=p["qty"])
        else:
            res = bridge.enter_long("jarvis", p["symbol"], p["price"], p["stop"], p["target"], p["exchange"])
    except RiskError as e:
        res = {"ok": False, "reason": str(e)}
    status = "CONFIRMED" if res.get("ok") else "FAILED"
    with db.tx(conn):
        conn.execute("UPDATE pending_orders SET status=?, result=? WHERE id=?", (status, json.dumps(res, default=str), p["id"]))
    if not res.get("ok"):
        return AgentReply(agent=NAME, ok=False, title="Order blocked",
                          speech=f"I did not place it. The final risk check said: {res.get('reason')}.")
    what = ("GTT is set" if p["order_type"] == "GTT" else "order is placed")
    return AgentReply(agent=NAME, title="Order placed", tables=[Table(title="Result", columns=["Field", "Value"],
                      rows=[[k, v] for k, v in res.items()])],
                      speech=f"Done. Your {p['mode'].lower()} {p['symbol']} {what} for {res.get('qty', p['qty'])} shares, "
                             f"with the stop at {tools.fmt_inr(p['stop'], 2)}.")


def cancel(conn, session_id: str) -> AgentReply:
    with db.tx(conn):
        cur = conn.execute("UPDATE pending_orders SET status='CANCELLED', decided_at=?, result='user cancelled' "
                           "WHERE session_id=? AND status='PENDING'", (_now().isoformat(), session_id))
    return AgentReply(agent=NAME, title="Cancelled",
                      speech="Cancelled. Nothing was placed." if cur.rowcount else "There was nothing to cancel.")
