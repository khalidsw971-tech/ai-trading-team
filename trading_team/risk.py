"""Risk manager. Deterministic code with the final say: the model proposes, this disposes.

All money values here are in the account currency. `conv` converts one unit of the symbol's
quote currency into the account currency (1.0 for BTC/USDT on a USDT account or EUR/USD on a
USD account; about 1/150 for USD/JPY on a USD account)."""
from __future__ import annotations

from dataclasses import dataclass

from .agents import TradeDecision
from .config import RiskLimits


@dataclass
class Account:
    equity: float               # balance + open P&L (account currency)
    cash: float                 # balance
    exposure: float             # notional of open positions (account currency)
    buying_power: float         # notional the broker still lets us open
    open_positions: dict        # symbol -> {"side", "qty", "entry", "stop", "target", ...}
    day_start_equity: float
    trades_today: int
    killed: bool = False


@dataclass
class Verdict:
    approved: bool
    reason: str
    side: str = ""              # long | short | close
    qty: float = 0.0
    stop: float = 0.0
    target: float = 0.0


class RiskManager:
    def __init__(self, limits: RiskLimits, allow_short: bool = False):
        self.l = limits
        self.allow_short = allow_short

    def daily_loss_hit(self, acct: Account) -> bool:
        if acct.day_start_equity <= 0:
            return False
        dd = (acct.day_start_equity - acct.equity) / acct.day_start_equity * 100
        return dd >= self.l.max_daily_loss_pct

    def tighter_stop(self, pos: dict, new_stop: float, price: float) -> bool:
        """A stop may only move toward the price, never away from it, and never past it."""
        if pos["side"] == "long":
            return pos["stop"] < new_stop < price
        return price < new_stop < pos["stop"]

    def review(self, d: TradeDecision | None, symbol: str, price: float, acct: Account,
               conv: float = 1.0) -> Verdict:
        if d is None:
            return Verdict(False, "no decision from the team")
        if d.action == "HOLD":
            return Verdict(False, "HOLD")

        pos = acct.open_positions.get(symbol)
        if d.action == "CLOSE":
            # Exits are always allowed, even when the desk is halted.
            if not pos:
                return Verdict(False, "CLOSE without an open position")
            return Verdict(True, "close position", side="close", qty=pos["qty"])

        # ---- opening a position: every check below must pass ----
        side = "long" if d.action == "LONG" else "short"
        if side == "short" and not self.allow_short:
            return Verdict(False, "shorting is disabled on this desk")
        if acct.killed:
            return Verdict(False, "kill switch is on")
        if self.daily_loss_hit(acct):
            return Verdict(False, f"daily loss limit {self.l.max_daily_loss_pct}% reached")
        if acct.trades_today >= self.l.max_trades_per_day:
            return Verdict(False, "max trades per day reached")
        if pos:
            return Verdict(False, "position already open in this symbol")
        if len(acct.open_positions) >= self.l.max_open_positions:
            return Verdict(False, "max open positions reached")
        if not (0 <= d.confidence <= 1) or d.confidence < self.l.min_confidence:
            return Verdict(False, f"confidence {d.confidence:.2f} below {self.l.min_confidence}")
        if price <= 0 or conv <= 0:
            return Verdict(False, "no valid price")
        if side == "long" and not (0 < d.stop_loss < price < d.take_profit):
            return Verdict(False, "long needs stop below price and target above it")
        if side == "short" and not (0 < d.take_profit < price < d.stop_loss):
            return Verdict(False, "short needs stop above price and target below it")

        stop_pct = abs(price - d.stop_loss) / price * 100
        if stop_pct < self.l.min_stop_pct:
            return Verdict(False, f"stop too tight ({stop_pct:.2f}%)")
        if stop_pct > self.l.max_stop_pct:
            return Verdict(False, f"stop too wide ({stop_pct:.2f}%)")
        rr = abs(d.take_profit - price) / abs(price - d.stop_loss)
        if rr < self.l.min_reward_risk:
            return Verdict(False, f"reward/risk {rr:.2f} below {self.l.min_reward_risk}")

        # Notional: the smallest of risk-based size, max position, the model's ask,
        # room under the exposure cap, and what the broker will let us open.
        caps = {
            "risk": acct.equity * self.l.risk_per_trade_pct / stop_pct,
            "max_position": acct.equity * self.l.max_position_pct / 100,
            "model": acct.equity * max(d.size_pct, 0) / 100,
            "exposure": acct.equity * self.l.max_total_exposure_pct / 100 - acct.exposure,
            "buying_power": acct.buying_power,
        }
        binding = min(caps, key=caps.get)
        value = caps[binding]
        if value <= 0:
            return Verdict(False, f"no room to open (limited by {binding})")
        return Verdict(True, f"approved {side}, size limited by {binding}, R/R {rr:.2f}",
                       side=side, qty=value / (price * conv), stop=d.stop_loss, target=d.take_profit)
