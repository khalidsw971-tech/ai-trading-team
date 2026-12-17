"""MetaTrader 5 brokers (CFI and any other MT5 broker): market data and a broker.

Requirements: Windows, the broker's MT5 terminal installed and logged in, and
`pip install MetaTrader5`. The official MetaTrader5 package only exists for Windows.

- Stops and targets are attached to every order (sl / tp), so they live at the broker and keep
  working if this program stops.
- Every order carries a magic number; the desk only touches positions it opened itself.
- Prices, margins and P&L conversion come from the terminal (order_calc_margin /
  order_calc_profit), so gold, indices and crosses are valued correctly in the account currency.

Symbols: EUR/USD in settings becomes EURUSD + MT5_SYMBOL_SUFFIX. Names without a slash
(US30, XAUUSD...) are sent as written, plus the suffix.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

import pandas as pd

from .brokers import BaseBroker, Fill

log = logging.getLogger(__name__)

# symbol_info().filling_mode bit flags (not exported by the MetaTrader5 package)
SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2

TIMEFRAMES = {"1m": "TIMEFRAME_M1", "5m": "TIMEFRAME_M5", "15m": "TIMEFRAME_M15",
              "30m": "TIMEFRAME_M30", "1h": "TIMEFRAME_H1", "2h": "TIMEFRAME_H2",
              "4h": "TIMEFRAME_H4", "6h": "TIMEFRAME_H6", "8h": "TIMEFRAME_H8",
              "12h": "TIMEFRAME_H12", "1d": "TIMEFRAME_D1", "1w": "TIMEFRAME_W1"}


class Mt5Error(RuntimeError):
    pass


def load_mt5():
    try:
        import MetaTrader5 as mt5
    except ImportError as e:
        raise Mt5Error("The MetaTrader5 package is missing. It runs on Windows only: "
                       "pip install MetaTrader5, with the MT5 terminal installed.") from e
    return mt5


def fx_weekend(now: datetime | None = None) -> bool:
    """Forex is shut from Friday ~21:00 UTC to Sunday ~21:00 UTC."""
    now = now or datetime.now(timezone.utc)
    wd, h = now.weekday(), now.hour
    return wd == 5 or (wd == 4 and h >= 21) or (wd == 6 and h < 21)


class Mt5Session:
    """One connection to a logged-in MT5 terminal."""

    def __init__(self, login: int | None = None, password: str = "", server: str = "",
                 path: str = "", suffix: str = "", magic: int = 20261217, deviation: int = 20,
                 mt5=None):
        self.mt5 = mt5 or load_mt5()
        self.suffix = suffix
        self.magic = magic
        self.deviation = deviation
        kw = {}
        if path:
            kw["path"] = path
        if login:
            kw.update(login=int(login), password=password, server=server)
        if not self.mt5.initialize(**kw):
            raise Mt5Error(f"MT5 initialize failed: {self.mt5.last_error()}. Is the terminal "
                           "installed, and are MT5_LOGIN / MT5_PASSWORD / MT5_SERVER right?")

    def name(self, symbol: str) -> str:
        return symbol.replace("/", "").upper() + self.suffix

    def info(self, symbol: str):
        n = self.name(symbol)
        info = self.mt5.symbol_info(n)
        if info is None:
            raise Mt5Error(f"{n}: not offered by this broker (check MT5_SYMBOL_SUFFIX)")
        if not info.visible:
            self.mt5.symbol_select(n, True)
        return info

    def tick(self, symbol: str):
        t = self.mt5.symbol_info_tick(self.name(symbol))
        if t is None or not t.bid:
            raise Mt5Error(f"{self.name(symbol)}: no price")
        return t

    def account(self):
        a = self.mt5.account_info()
        if a is None:
            raise Mt5Error(f"MT5 account_info failed: {self.mt5.last_error()}")
        return a

    def conv(self, symbol: str) -> float:
        """Account currency per unit of the symbol's quote currency, from the terminal itself."""
        info = self.info(symbol)
        px = self.tick(symbol).ask
        delta = px * 0.001
        profit = self.mt5.order_calc_profit(self.mt5.ORDER_TYPE_BUY, self.name(symbol), 1.0, px, px + delta)
        if not profit:
            raise Mt5Error(f"{self.name(symbol)}: order_calc_profit failed: {self.mt5.last_error()}")
        return profit / (delta * info.trade_contract_size)


class Mt5Data:
    def __init__(self, session: Mt5Session, fx_hours: bool = True):
        self.s = session
        self.fx_hours = fx_hours

    def candles(self, symbol: str, timeframe: str, limit: int = 300) -> pd.DataFrame:
        mt5 = self.s.mt5
        self.s.info(symbol)
        rates = mt5.copy_rates_from_pos(self.s.name(symbol), getattr(mt5, TIMEFRAMES[timeframe]), 0, limit)
        if rates is None or len(rates) == 0:
            raise Mt5Error(f"{self.s.name(symbol)}: no candles: {mt5.last_error()}")
        df = pd.DataFrame(rates)
        df["ts"] = pd.to_datetime(df["time"], unit="s", utc=True)  # broker server time
        df = df.rename(columns={"tick_volume": "volume"})
        return df[["ts", "open", "high", "low", "close", "volume"]]

    def price(self, symbol: str) -> float:
        t = self.s.tick(symbol)
        return (t.bid + t.ask) / 2

    def conv(self, symbol: str) -> float:
        return self.s.conv(symbol)

    def is_open(self, symbol: str) -> bool:
        if self.fx_hours and fx_weekend():
            return False
        mode = self.s.info(symbol).trade_mode
        return mode == self.s.mt5.SYMBOL_TRADE_MODE_FULL


class Mt5Broker(BaseBroker):
    native_stops = True

    def __init__(self, session: Mt5Session):
        self.s = session
        self.mt5 = session.mt5

    # ---- account ----
    def balance(self) -> float:
        return float(self.s.account().balance)

    def equity(self, positions: dict, marks: dict) -> float:
        return float(self.s.account().equity)

    def buying_power(self, equity: float, exposure: float, symbol: str) -> float:
        info, tick = self.s.info(symbol), self.s.tick(symbol)
        margin_per_lot = self.mt5.order_calc_margin(self.mt5.ORDER_TYPE_BUY, self.s.name(symbol), 1.0, tick.ask)
        if not margin_per_lot:
            return 0.0
        lots = float(self.s.account().margin_free) * 0.9 / margin_per_lot  # keep 10% spare
        return lots * info.trade_contract_size * tick.ask * self.s.conv(symbol)

    # ---- helpers ----
    def _lots(self, info, qty: float) -> float:
        step = info.volume_step
        lots = math.floor(qty / info.trade_contract_size / step + 1e-9) * step
        lots = min(lots, info.volume_max)
        decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
        return round(lots, decimals)

    def _filling(self, info) -> int:
        if info.filling_mode & SYMBOL_FILLING_FOK:
            return self.mt5.ORDER_FILLING_FOK
        if info.filling_mode & SYMBOL_FILLING_IOC:
            return self.mt5.ORDER_FILLING_IOC
        return self.mt5.ORDER_FILLING_RETURN

    def _send(self, req: dict, symbol: str):
        """order_send with a couple of retries on requotes; returns the result or None."""
        mt5 = self.mt5
        for _ in range(3):
            if req["action"] == mt5.TRADE_ACTION_DEAL:
                t = self.s.tick(symbol)
                req["price"] = t.ask if req["type"] == mt5.ORDER_TYPE_BUY else t.bid
            res = mt5.order_send(req)
            if res is None:
                log.error("%s order_send failed: %s", symbol, mt5.last_error())
                return None
            if res.retcode == mt5.TRADE_RETCODE_DONE:
                return res
            if res.retcode not in (mt5.TRADE_RETCODE_REQUOTE, mt5.TRADE_RETCODE_PRICE_OFF):
                log.error("%s order rejected: %s %s", symbol, res.retcode, res.comment)
                return None
        log.error("%s order not filled after requotes", symbol)
        return None

    def _deals(self, ticket: int) -> list:
        return list(self.mt5.history_deals_get(position=int(ticket)) or [])

    def _net(self, deals) -> float:
        """Net result of a closed position: profit + commission + swap + fee, all deals."""
        return sum(d.profit + d.commission + d.swap + getattr(d, "fee", 0.0) for d in deals)

    # ---- orders ----
    def open(self, symbol, side, qty, price, stop, target, conv=1.0):
        mt5 = self.mt5
        info = self.s.info(symbol)
        mode = info.trade_mode
        if mode != mt5.SYMBOL_TRADE_MODE_FULL and not (
                (side == "long" and mode == mt5.SYMBOL_TRADE_MODE_LONGONLY)
                or (side == "short" and mode == mt5.SYMBOL_TRADE_MODE_SHORTONLY)):
            log.warning("%s: broker does not allow opening %s now", symbol, side)
            return None
        lots = self._lots(info, qty)
        if lots < info.volume_min:
            log.warning("%s: %.2f lots below broker minimum %.2f", symbol, lots, info.volume_min)
            return None
        req = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": self.s.name(symbol), "volume": lots,
            "type": mt5.ORDER_TYPE_BUY if side == "long" else mt5.ORDER_TYPE_SELL,
            "sl": round(stop, info.digits), "tp": round(target, info.digits),
            "deviation": self.s.deviation, "magic": self.s.magic, "comment": "ai-trading-team",
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": self._filling(info),
        }
        res = self._send(req, symbol)
        if res is None:
            return None
        ticket = res.order
        pos = self.mt5.positions_get(ticket=ticket)
        if not pos:  # some servers number positions differently: find ours by magic
            mine = [p for p in (self.mt5.positions_get(symbol=self.s.name(symbol)) or [])
                    if p.magic == self.s.magic]
            pos = sorted(mine, key=lambda p: p.time_msc)[-1:] if mine else None
        if pos:
            ticket = pos[0].ticket
        fee = -sum(d.commission + getattr(d, "fee", 0.0) for d in self._deals(ticket))
        return Fill(res.volume * info.trade_contract_size, res.price, max(fee, 0.0), ref=str(ticket))

    def close(self, symbol, pos, price, conv=1.0):
        mt5 = self.mt5
        live = self.mt5.positions_get(ticket=int(pos["ref"]))
        if not live:
            log.error("%s: position %s not open at the broker", symbol, pos["ref"])
            return None
        p = live[0]
        info = self.s.info(symbol)
        req = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": p.symbol, "volume": p.volume,
            "type": mt5.ORDER_TYPE_SELL if p.type == mt5.ORDER_TYPE_BUY else mt5.ORDER_TYPE_BUY,
            "position": p.ticket, "deviation": self.s.deviation, "magic": self.s.magic,
            "comment": "ai-trading-team close", "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._filling(info),
        }
        res = self._send(req, symbol)
        if res is None:
            return None
        deals = self._deals(p.ticket)
        fee = -sum(d.commission + getattr(d, "fee", 0.0) for d in deals if d.entry == mt5.DEAL_ENTRY_OUT)
        return Fill(pos["qty"], res.price, max(fee, 0.0), ref=pos["ref"], pnl=self._net(deals))

    def update_stop(self, symbol, pos, stop) -> bool:
        mt5 = self.mt5
        info = self.s.info(symbol)
        req = {"action": mt5.TRADE_ACTION_SLTP, "symbol": self.s.name(symbol), "position": int(pos["ref"]),
               "sl": round(stop, info.digits), "tp": round(pos["target"], info.digits),
               "magic": self.s.magic}
        return self._send(req, symbol) is not None

    def closed_externally(self, positions: dict) -> dict:
        out = {}
        for sym, pos in positions.items():
            if not pos.get("ref") or self.mt5.positions_get(ticket=int(pos["ref"])):
                continue
            deals = self._deals(pos["ref"])
            exits = [d for d in deals if d.entry == self.mt5.DEAL_ENTRY_OUT]
            if not exits:
                continue
            last = exits[-1]
            reason = {self.mt5.DEAL_REASON_SL: "stop_loss", self.mt5.DEAL_REASON_TP: "take_profit"}.get(
                last.reason, "closed at broker")
            out[sym] = (Fill(pos["qty"], last.price, 0.0, ref=pos["ref"], pnl=self._net(deals)),
                        reason + " (at MT5)")
        return out
