"""Execution. Every broker speaks the same small interface, used by the desk:

    balance()                                   account balance, account currency
    equity(positions, marks)                    balance + open P&L
    buying_power(equity, exposure, symbol)      notional the broker still allows
    open(symbol, side, qty, price, stop, target, conv) -> Fill | None
    close(symbol, pos, price, conv)             -> Fill (with pnl) | None
    update_stop(symbol, pos, stop)              -> bool
    closed_externally(positions)                -> {symbol: (Fill, reason)}  (broker-side stops)
    native_stops                                True if stops/targets live at the broker

`marks` is {symbol: (price, conv)}; conv turns the symbol's quote currency into the account
currency. All money returned is in the account currency.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from .journal import Journal

log = logging.getLogger(__name__)


@dataclass
class Fill:
    qty: float
    price: float
    fee: float = 0.0           # account currency
    ref: str | None = None     # broker trade id
    pnl: float | None = None   # on closes: realized P&L after all fees, account currency


def sign(side: str) -> int:
    return 1 if side == "long" else -1


class BaseBroker:
    native_stops = False

    def update_stop(self, symbol: str, pos: dict, stop: float) -> bool:
        return True  # the desk's guard enforces stops itself

    def closed_externally(self, positions: dict) -> dict:
        return {}


class PaperBroker(BaseBroker):
    """Local margin-style simulation: the balance moves by realized P&L and fees only.
    leverage=1 behaves like a spot account; forex uses the broker-like PAPER_LEVERAGE."""

    def __init__(self, journal: Journal, start_balance: float, fee_pct: float,
                 slippage_pct: float, leverage: float = 1.0):
        self.j = journal
        self.fee = fee_pct / 100
        self.slip = slippage_pct / 100
        self.leverage = leverage
        if self.j.get("paper_balance") is None:
            self.j.set("paper_balance", start_balance)

    def balance(self) -> float:
        return float(self.j.get("paper_balance"))

    def _add(self, amount: float) -> None:
        self.j.set("paper_balance", self.balance() + amount)

    def equity(self, positions: dict, marks: dict) -> float:
        open_pnl = sum(sign(p["side"]) * (marks[s][0] - p["entry"]) * p["qty"] * marks[s][1]
                       for s, p in positions.items())
        return self.balance() + open_pnl

    def buying_power(self, equity: float, exposure: float, symbol: str) -> float:
        return equity * self.leverage - exposure

    def open(self, symbol, side, qty, price, stop, target, conv=1.0):
        px = price * (1 + sign(side) * self.slip)          # you always pay the spread
        fee = qty * px * conv * self.fee
        self._add(-fee)
        return Fill(qty, px, fee)

    def close(self, symbol, pos, price, conv=1.0):
        px = price * (1 - sign(pos["side"]) * self.slip)
        gross = sign(pos["side"]) * (px - pos["entry"]) * pos["qty"] * conv
        fee = pos["qty"] * px * conv * self.fee
        self._add(gross - fee)
        return Fill(pos["qty"], px, fee, pnl=gross - fee - (pos.get("fee") or 0))


class CcxtBroker(BaseBroker):
    """Crypto spot market orders through ccxt. Long only. The exchange key must have trading
    permission only, never withdrawal."""

    def __init__(self, exchange, quote: str = "USDT"):
        self.ex = exchange
        self.quote = quote
        self.ex.load_markets()

    def _bal(self, kind: str, ccy: str) -> float:
        return float(self.ex.fetch_balance().get(kind, {}).get(ccy, 0) or 0)

    def balance(self) -> float:
        return self._bal("total", self.quote)

    def equity(self, positions: dict, marks: dict) -> float:
        return self.balance() + sum(p["qty"] * marks[s][0] * marks[s][1] for s, p in positions.items())

    def buying_power(self, equity: float, exposure: float, symbol: str) -> float:
        return self._bal("free", self.quote) * 0.98

    def _check_min(self, symbol: str, qty: float, price: float) -> bool:
        lim = self.ex.market(symbol).get("limits", {})
        min_amt = (lim.get("amount") or {}).get("min") or 0
        min_cost = (lim.get("cost") or {}).get("min") or 0
        if qty < min_amt or qty * price < min_cost:
            log.warning("%s: order %.8f (~%.2f) below exchange minimum", symbol, qty, qty * price)
            return False
        return True

    def _fill(self, order: dict, symbol: str, fallback_price: float) -> Fill:
        try:
            order = self.ex.fetch_order(order["id"], symbol)
        except Exception:  # some exchanges return the full order already
            pass
        qty = float(order.get("filled") or order.get("amount") or 0)
        px = float(order.get("average") or order.get("price") or fallback_price)
        fee = 0.0
        f = order.get("fee") or {}
        if f.get("cost"):
            fee = float(f["cost"]) * (px if f.get("currency") != self.quote else 1)
        return Fill(qty, px, fee)

    def open(self, symbol, side, qty, price, stop, target, conv=1.0):
        if side != "long":
            log.error("ccxt spot broker cannot short")
            return None
        amount = float(self.ex.amount_to_precision(symbol, qty))
        if not self._check_min(symbol, amount, price):
            return None
        fill = self._fill(self.ex.create_order(symbol, "market", "buy", amount), symbol, price)
        # Fees charged in the base coin shrink what we hold; record what we can actually sell.
        base = self.ex.market(symbol)["base"]
        fill.qty = min(fill.qty, self._bal("free", base))
        fill.fee *= conv
        return fill

    def close(self, symbol, pos, price, conv=1.0):
        base = self.ex.market(symbol)["base"]
        amount = float(self.ex.amount_to_precision(symbol, min(pos["qty"], self._bal("free", base))))
        if amount <= 0 or not self._check_min(symbol, amount, price):
            return None
        fill = self._fill(self.ex.create_order(symbol, "market", "sell", amount), symbol, price)
        fill.fee *= conv
        fill.pnl = (fill.price - pos["entry"]) * fill.qty * conv - fill.fee - (pos.get("fee") or 0)
        return fill
