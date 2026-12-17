"""Market data: real candles through ccxt, or synthetic candles for offline tests."""
from __future__ import annotations

import ccxt
import numpy as np
import pandas as pd


def make_exchange(name: str, api_key: str = "", secret: str = "", sandbox: bool = False):
    klass = getattr(ccxt, name, None)
    if klass is None:
        raise ValueError(f"Unknown exchange {name!r} (see ccxt.exchanges)")
    ex = klass({"apiKey": api_key, "secret": secret, "enableRateLimit": True,
                "options": {"defaultType": "spot"}})
    if sandbox:
        ex.set_sandbox_mode(True)
    return ex


class CcxtData:
    def __init__(self, exchange):
        self.ex = exchange
        self.ex.load_markets()

    def candles(self, symbol: str, timeframe: str, limit: int = 300) -> pd.DataFrame:
        rows = self.ex.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        return df

    def price(self, symbol: str) -> float:
        t = self.ex.fetch_ticker(symbol)
        return float(t.get("last") or t["close"])


class SyntheticData:
    """Random-walk candles, fixed per symbol. For tests and dry runs only.
    Set .prices[symbol] to move the live price (e.g. to trigger a stop)."""

    def __init__(self, seed: int = 7, start: float = 100.0):
        self.seed = seed
        self.start = start
        self.prices: dict[str, float] = {}
        self._frames: dict[str, pd.DataFrame] = {}

    def candles(self, symbol: str, timeframe: str, limit: int = 300) -> pd.DataFrame:
        if symbol not in self._frames:
            rng = np.random.default_rng(self.seed + sum(map(ord, symbol)))
            rets = rng.normal(0.0004, 0.01, limit)
            close = self.start * np.exp(np.cumsum(rets))
            open_ = np.concatenate([[self.start], close[:-1]])
            spread = np.abs(rng.normal(0, 0.004, limit)) * close
            self._frames[symbol] = pd.DataFrame({
                "ts": pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=limit, freq="h"),
                "open": open_, "high": np.maximum(open_, close) + spread,
                "low": np.minimum(open_, close) - spread, "close": close,
                "volume": rng.uniform(100, 1000, limit),
            })
            self.prices.setdefault(symbol, float(close[-1]))
        return self._frames[symbol]

    def price(self, symbol: str) -> float:
        if symbol not in self.prices:
            self.candles(symbol, "1h")
        return self.prices[symbol]
