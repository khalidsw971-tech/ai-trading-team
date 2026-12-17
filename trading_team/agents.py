"""The team. Three Claude roles; risk and execution are plain code (see risk.py, brokers.py)."""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel

from .llm import LLM


# ---------- what each agent hands over ----------

class TechnicalView(BaseModel):
    trend: Literal["bullish", "bearish", "neutral"]
    strength: float                  # 0..1
    support_levels: list[float]
    resistance_levels: list[float]
    long_stop: float                 # where a long entered now should be stopped out
    long_target: float
    short_stop: float                # same for a short (0 if shorting is not allowed)
    short_target: float
    summary: str


class NewsView(BaseModel):
    sentiment: Literal["positive", "negative", "neutral", "mixed"]
    score: float                     # -1..1, for the first-named asset / base currency
    major_events: list[str]
    upcoming_events: list[str]       # scheduled releases that could move price soon
    risk_flags: list[str]
    summary: str


class TradeDecision(BaseModel):
    action: Literal["LONG", "SHORT", "CLOSE", "HOLD"]
    size_pct: float                  # suggested notional, % of equity (risk manager may cut it)
    stop_loss: float
    take_profit: float
    confidence: float                # 0..1
    reasoning: str


# ---------- market profiles ----------

MARKETS = {
    "crypto": {
        "desk": "a crypto trading desk that trades spot only, long only, with no leverage",
        "news": ("exchange or protocol incidents, hacks, regulation, ETF flows, large token unlocks, "
                 "and macro events (Fed, CPI) that move risk assets"),
    },
    "forex": {
        "desk": ("a forex desk trading major currency pairs through a margin broker; it can go long "
                 "or short, and a risk manager in code limits leverage"),
        "news": ("central bank decisions and speeches, rate expectations, CPI, jobs reports (NFP), "
                 "GDP, PMIs, and geopolitical events affecting both currencies of the pair"),
    },
}

TECH_SYSTEM = """You are the technical analyst on {desk}.
You get a symbol, its timeframe and an indicator snapshot computed by code. Read the structure
of the market: trend, momentum, where price sits in its range, volatility. Give support and
resistance levels taken from the data. Give the stop and target a disciplined trader would use
for a long entered now (stop below a real level, roughly 1-2 ATR away; target at a real level),
and the same for a short{short_note}.
Strength is how clear the picture is, 0 to 1; a choppy or contradictory chart is near 0.
Write the summary in Arabic, 2-4 sentences."""

NEWS_SYSTEM = """You are the news analyst on {desk}.
Search the web for news from the last 72 hours that could move the symbol you are given:
{news}. Also list scheduled events in the next 48 hours that could move it sharply.
For a currency pair, score is from the point of view of the pair's price: positive means the
first currency is likely to strengthen against the second.
Report what you found, not what you expect. If nothing is material, say neutral with a score
near 0. List anything that should stop a new position in risk_flags.
Write major_events, upcoming_events, risk_flags and the summary in Arabic."""

PM_SYSTEM = """You are the portfolio manager of {desk}.
You read your analysts' reports and the current portfolio and decide one action for this symbol:
{actions}
- HOLD: do nothing. This is the right answer most of the time.

A separate risk manager, written in code, enforces hard limits on size, stop distance,
reward/risk, leverage, daily loss and exposure, and rejects anything outside them. Don't try to
reason around those limits; propose the trade you believe in with an honest confidence (0..1).
Only open a position when trend, momentum and news line up and the reward/risk to your target
is clearly better than 1.5. Be wary of opening right before a major scheduled release.
For LONG: stop_loss below the price, take_profit above it. For SHORT: stop_loss above the price,
take_profit below it. Prices in the symbol's units; size_pct as a percent of equity.
For CLOSE or HOLD set size_pct to 0 and take_profit to 0. With HOLD on an open position you may
set stop_loss to a tighter stop (closer to the price, on the protective side); otherwise 0.
Write the reasoning in Arabic, 3-6 sentences, naming the evidence you weighed."""


def _actions(allow_short: bool) -> str:
    lines = ["- LONG: open a long position (only if none is open in this symbol)."]
    if allow_short:
        lines.append("- SHORT: open a short position (only if none is open in this symbol).")
    lines.append("- CLOSE: close the position open in this symbol.")
    if not allow_short:
        lines.append("Shorting is not available on this desk.")
    return "\n".join(lines)


class TechnicalAnalyst:
    def __init__(self, llm: LLM, market: str = "crypto", allow_short: bool = False):
        self.llm = llm
        self.system = TECH_SYSTEM.format(
            desk=MARKETS[market]["desk"],
            short_note="" if allow_short else " (shorting is disabled here, so set both short fields to 0)")

    def analyze(self, symbol: str, timeframe: str, snapshot: dict) -> TechnicalView | None:
        user = f"Symbol: {symbol}\nTimeframe: {timeframe}\nIndicators:\n{json.dumps(snapshot, indent=1)}"
        return self.llm.ask(self.system, user, TechnicalView, effort="medium")


class NewsAnalyst:
    def __init__(self, llm: LLM, market: str = "crypto"):
        self.llm = llm
        self.system = NEWS_SYSTEM.format(**MARKETS[market])

    def analyze(self, symbol: str) -> NewsView | None:
        return self.llm.ask(self.system, f"Symbol: {symbol}", NewsView, effort="low", web_search=True)


class PortfolioManager:
    def __init__(self, llm: LLM, market: str = "crypto", allow_short: bool = False):
        self.llm = llm
        self.system = PM_SYSTEM.format(desk=MARKETS[market]["desk"], actions=_actions(allow_short))

    def decide(self, symbol: str, price: float, tech: TechnicalView | None,
               news: NewsView | None, portfolio: dict, limits: dict) -> TradeDecision | None:
        user = json.dumps({
            "symbol": symbol,
            "price_now": price,
            "technical_report": tech.model_dump() if tech else "unavailable",
            "news_report": news.model_dump() if news else "unavailable",
            "portfolio": portfolio,
            "risk_limits": limits,
        }, ensure_ascii=False, indent=1, default=str)
        return self.llm.ask(self.system, user, TradeDecision, effort="high")
