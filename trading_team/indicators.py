"""Deterministic technical indicators. The numbers come from code, not from the model."""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return (100 - 100 / (1 + rs)).fillna(100)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1
    ).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def summarize(df: pd.DataFrame) -> dict:
    """Compact indicator snapshot handed to the technical analyst."""
    close = df["close"]
    last = float(close.iloc[-1])
    macd_line = ema(close, 12) - ema(close, 26)
    signal = ema(macd_line, 9)
    mid = close.rolling(20).mean()
    std = close.rolling(20).std()
    a = atr(df)

    def pct_change(bars: int) -> float:
        return round((last / float(close.iloc[-1 - bars]) - 1) * 100, 2) if len(close) > bars else 0.0

    return {
        "last_price": last,
        "change_pct": {"1_bar": pct_change(1), "24_bars": pct_change(24), "72_bars": pct_change(72)},
        "ema20": round(float(ema(close, 20).iloc[-1]), 6),
        "ema50": round(float(ema(close, 50).iloc[-1]), 6),
        "ema200": round(float(ema(close, 200).iloc[-1]), 6),
        "rsi14": round(float(rsi(close).iloc[-1]), 2),
        "macd": round(float(macd_line.iloc[-1]), 6),
        "macd_signal": round(float(signal.iloc[-1]), 6),
        "macd_hist_last3": [round(float(x), 6) for x in (macd_line - signal).iloc[-3:]],
        "bollinger": {
            "upper": round(float(mid.iloc[-1] + 2 * std.iloc[-1]), 6),
            "middle": round(float(mid.iloc[-1]), 6),
            "lower": round(float(mid.iloc[-1] - 2 * std.iloc[-1]), 6),
        },
        "atr14": round(float(a.iloc[-1]), 6),
        "atr14_pct": round(float(a.iloc[-1]) / last * 100, 3),
        "high_50": float(df["high"].iloc[-50:].max()),
        "low_50": float(df["low"].iloc[-50:].min()),
        "volume_vs_20avg": round(float(df["volume"].iloc[-1] / df["volume"].iloc[-20:].mean()), 2),
        "recent_closes": [round(float(x), 6) for x in close.iloc[-12:]],
    }
