"""Forex through OANDA's v20 REST API: market data and a broker.

Stops and targets are attached to every order at OANDA (stopLossOnFill / takeProfitOnFill),
so positions stay protected even if this program stops. The desk reconciles trades that
OANDA closed on its own.

Symbols are written EUR/USD in settings and sent as EUR_USD.
"""
from __future__ import annotations

import logging

import pandas as pd
import requests

from .brokers import BaseBroker, Fill

log = logging.getLogger(__name__)

HOSTS = {"practice": "https://api-fxpractice.oanda.com", "live": "https://api-fxtrade.oanda.com"}
GRANULARITY = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "1h": "H1", "2h": "H2",
               "4h": "H4", "6h": "H6", "8h": "H8", "12h": "H12", "1d": "D", "1w": "W"}


class OandaError(RuntimeError):
    def __init__(self, status: int, body: dict):
        self.status, self.body = status, body
        super().__init__(f"OANDA {status}: {body.get('errorMessage') or body}")


def instrument(symbol: str) -> str:
    return symbol.replace("/", "_").upper()


class OandaClient:
    def __init__(self, token: str, account_id: str, env: str = "practice",
                 session: requests.Session | None = None):
        if not token or not account_id:
            raise ValueError("OANDA_TOKEN and OANDA_ACCOUNT_ID are required for forex")
        self.base = HOSTS[env]
        self.account_id = account_id
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                               "Accept-Datetime-Format": "RFC3339"})

    def request(self, method: str, path: str, **kw) -> dict:
        path = path.replace("{acct}", self.account_id)
        r = self.s.request(method, self.base + path, timeout=20, **kw)
        try:
            body = r.json()
        except ValueError:
            body = {"errorMessage": r.text[:200]}
        if r.status_code >= 400:
            raise OandaError(r.status_code, body)
        return body

    def get(self, path, **params):
        return self.request("GET", path, params=params or None)

    def instrument_info(self, symbol: str) -> dict:
        res = self.get("/v3/accounts/{acct}/instruments", instruments=instrument(symbol))
        return res["instruments"][0]


class OandaData:
    def __init__(self, client: OandaClient):
        self.c = client

    def candles(self, symbol: str, timeframe: str, limit: int = 300) -> pd.DataFrame:
        res = self.c.get(f"/v3/accounts/{{acct}}/instruments/{instrument(symbol)}/candles",
                         granularity=GRANULARITY[timeframe], count=limit, price="M")
        rows = [{
            "ts": pd.Timestamp(c["time"]), "open": float(c["mid"]["o"]), "high": float(c["mid"]["h"]),
            "low": float(c["mid"]["l"]), "close": float(c["mid"]["c"]), "volume": float(c["volume"]),
        } for c in res["candles"]]
        return pd.DataFrame(rows)

    def _quote(self, symbol: str) -> dict:
        return self.c.get("/v3/accounts/{acct}/pricing", instruments=instrument(symbol))["prices"][0]

    def price(self, symbol: str) -> float:
        p = self._quote(symbol)
        return (float(p["bids"][0]["price"]) + float(p["asks"][0]["price"])) / 2

    def is_open(self, symbol: str) -> bool:
        p = self._quote(symbol)
        return bool(p.get("tradeable", p.get("status") == "tradeable"))


class OandaBroker(BaseBroker):
    native_stops = True

    def __init__(self, client: OandaClient):
        self.c = client
        self._info: dict[str, dict] = {}

    # ---- account ----
    def _account(self) -> dict:
        acct = self.c.get("/v3/accounts/{acct}/summary")["account"]
        if "marginAvailable" not in acct:
            acct = self.c.get("/v3/accounts/{acct}")["account"]
        return acct

    def balance(self) -> float:
        return float(self._account()["balance"])

    def equity(self, positions: dict, marks: dict) -> float:
        return float(self._account()["NAV"])

    def info(self, symbol: str) -> dict:
        if symbol not in self._info:
            self._info[symbol] = self.c.instrument_info(symbol)
        return self._info[symbol]

    def buying_power(self, equity: float, exposure: float, symbol: str) -> float:
        acct = self._account()
        rate = max(float(self.info(symbol)["marginRate"]), float(acct.get("marginRate") or 0))
        return float(acct["marginAvailable"]) / rate * 0.9  # keep 10% of margin spare

    def _px(self, symbol: str, price: float) -> str:
        return f"{price:.{int(self.info(symbol)['displayPrecision'])}f}"

    # ---- orders ----
    def open(self, symbol, side, qty, price, stop, target, conv=1.0):
        info = self.info(symbol)
        units = round(qty, int(info.get("tradeUnitsPrecision", 0)))
        if info.get("tradeUnitsPrecision", 0) == 0:
            units = int(units)
        if units < float(info.get("minimumTradeSize", 1)):
            log.warning("%s: %s units below OANDA minimum", symbol, units)
            return None
        order = {"order": {
            "type": "MARKET", "instrument": instrument(symbol),
            "units": str(units if side == "long" else -units),
            "timeInForce": "FOK", "positionFill": "DEFAULT",
            "stopLossOnFill": {"price": self._px(symbol, stop), "timeInForce": "GTC"},
            "takeProfitOnFill": {"price": self._px(symbol, target), "timeInForce": "GTC"},
        }}
        try:
            res = self.c.request("POST", "/v3/accounts/{acct}/orders", json=order)
        except OandaError as e:
            log.error("%s order rejected: %s", symbol, e)
            return None
        fill = res.get("orderFillTransaction")
        if not fill or not fill.get("tradeOpened"):
            reason = (res.get("orderCancelTransaction") or {}).get("reason", "unknown")
            log.error("%s order not filled: %s", symbol, reason)
            return None
        t = fill["tradeOpened"]
        return Fill(abs(float(t["units"])), float(t.get("price") or fill["price"]),
                    abs(float(fill.get("commission") or 0)), ref=t["tradeID"])

    def close(self, symbol, pos, price, conv=1.0):
        try:
            res = self.c.request("PUT", f"/v3/accounts/{{acct}}/trades/{pos['ref']}/close",
                                 json={"units": "ALL"})
        except OandaError as e:
            log.error("%s close failed: %s", symbol, e)
            return None
        f = res["orderFillTransaction"]
        fee = abs(float(f.get("commission") or 0))
        pnl = float(f.get("pl") or 0) + float(f.get("financing") or 0) - fee
        return Fill(pos["qty"], float(f["price"]), fee, ref=pos["ref"], pnl=pnl)

    def update_stop(self, symbol, pos, stop) -> bool:
        try:
            self.c.request("PUT", f"/v3/accounts/{{acct}}/trades/{pos['ref']}/orders",
                           json={"stopLoss": {"price": self._px(symbol, stop), "timeInForce": "GTC"}})
            return True
        except OandaError as e:
            log.error("%s stop update failed: %s", symbol, e)
            return False

    def closed_externally(self, positions: dict) -> dict:
        if not positions:
            return {}
        open_ids = {t["id"] for t in self.c.get("/v3/accounts/{acct}/openTrades")["trades"]}
        out = {}
        for sym, pos in positions.items():
            if not pos.get("ref") or pos["ref"] in open_ids:
                continue
            t = self.c.get(f"/v3/accounts/{{acct}}/trades/{pos['ref']}")["trade"]
            if t.get("state") != "CLOSED":
                continue
            px = float(t.get("averageClosePrice") or 0)
            pnl = float(t.get("realizedPL") or 0) + float(t.get("financing") or 0)
            reason = ("stop_loss" if abs(px - pos["stop"]) <= abs(px - pos["target"])
                      else "take_profit") + " (at OANDA)"
            out[sym] = (Fill(pos["qty"], px, 0.0, ref=pos["ref"], pnl=pnl), reason)
        return out
