"""Indian equity transaction costs (Zerodha-style). Rates change: verify against
https://zerodha.com/charges before trusting results, and edit RATES below."""
from __future__ import annotations

from dataclasses import asdict, dataclass

RATES = {
    "delivery": {
        "brokerage_pct": 0.0,
        "brokerage_cap": 0.0,
        "stt_buy": 0.001,  # 0.1%
        "stt_sell": 0.001,  # 0.1%
        "stamp_buy": 0.00015,  # 0.015%
        "dp_per_sell": 15.93,  # ₹13.5 + 18% GST, per scrip per sell day
    },
    "intraday": {
        "brokerage_pct": 0.0003,  # 0.03% or ₹20 per executed order, whichever is lower
        "brokerage_cap": 20.0,
        "stt_buy": 0.0,
        "stt_sell": 0.00025,  # 0.025%
        "stamp_buy": 0.00003,  # 0.003%
        "dp_per_sell": 0.0,
    },
    "common": {
        "exchange_txn": 0.0000297,  # NSE 0.00297%
        "sebi": 0.000001,  # ₹10 / crore
        "gst": 0.18,
    },
}


@dataclass
class Charges:
    brokerage: float = 0.0
    stt: float = 0.0
    exchange: float = 0.0
    sebi: float = 0.0
    stamp: float = 0.0
    gst: float = 0.0
    dp: float = 0.0

    @property
    def total(self) -> float:
        return round(sum(asdict(self).values()), 2)


def charges(buy_value: float = 0.0, sell_value: float = 0.0, product: str = "CNC") -> Charges:
    """Charges for one buy leg and/or one sell leg. product: CNC (delivery) or MIS (intraday)."""
    r = RATES["delivery" if product.upper() == "CNC" else "intraday"]
    c = RATES["common"]
    turnover = buy_value + sell_value
    brk = 0.0
    for leg in (buy_value, sell_value):
        if leg > 0:
            b = leg * r["brokerage_pct"]
            brk += min(b, r["brokerage_cap"]) if r["brokerage_cap"] else b
    ch = Charges(
        brokerage=brk,
        stt=buy_value * r["stt_buy"] + sell_value * r["stt_sell"],
        exchange=turnover * c["exchange_txn"],
        sebi=turnover * c["sebi"],
        stamp=buy_value * r["stamp_buy"],
        dp=r["dp_per_sell"] if sell_value > 0 else 0.0,
    )
    ch.gst = (ch.brokerage + ch.exchange + ch.sebi) * c["gst"]
    return Charges(**{k: round(v, 4) for k, v in asdict(ch).items()})


def round_trip_cost_pct(value: float, product: str = "CNC") -> float:
    """Total cost of buying and selling `value` rupees, as % of value."""
    return round(100 * charges(value, value, product).total / value, 4)
