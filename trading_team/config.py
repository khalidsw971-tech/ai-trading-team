"""Settings, read from the environment (and a .env file if present)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

LIVE_CONFIRM_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"
VALID_MODES = ("paper", "testnet", "live")
VALID_MARKETS = ("crypto", "forex")
VALID_FX_BROKERS = ("oanda", "mt5")


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


def _b(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class RiskLimits:
    risk_per_trade_pct: float = 1.0      # equity lost if the stop is hit
    max_position_pct: float = 10.0       # largest single position, % of equity
    max_total_exposure_pct: float = 40.0 # all open positions together
    max_open_positions: int = 3
    max_daily_loss_pct: float = 3.0      # halt new entries for the UTC day
    max_trades_per_day: int = 6
    min_confidence: float = 0.6
    min_stop_pct: float = 0.5            # stop must be at least this far
    max_stop_pct: float = 8.0            # ...and at most this far
    min_reward_risk: float = 1.5


@dataclass
class Settings:
    market: str = "crypto"               # crypto (ccxt, spot) | forex (OANDA)
    mode: str = "paper"
    model: str = "claude-opus-5-5"
    exchange: str = "binance"
    api_key: str = ""
    api_secret: str = ""
    symbols: list[str] = field(default_factory=lambda: ["BTC/USDT"])
    timeframe: str = "4h"
    cycle_minutes: int = 240
    guard_seconds: int = 60
    enable_news: bool = True
    paper_start_balance: float = 10_000.0
    paper_fee_pct: float = 0.1
    paper_slippage_pct: float = 0.05
    paper_leverage: float = 1.0          # buying power of the simulated account
    allow_short: bool = False
    account_currency: str = "USDT"
    oanda_token: str = ""
    oanda_account_id: str = ""
    oanda_env: str = "practice"          # practice | live (data source in paper mode)
    broker: str = "oanda"                # forex broker: oanda | mt5 (CFI and other MT5 brokers)
    mt5_login: int = 0
    mt5_password: str = ""
    mt5_server: str = ""
    mt5_path: str = ""
    mt5_symbol_suffix: str = ""
    mt5_magic: int = 20261217
    mt5_deviation: int = 20
    audit_enabled: bool = True           # auditor reviews every new position + daily report
    auditor_can_halt: bool = False       # let a should_pause report switch the kill switch on
    report_dir: Path = Path("reports")
    db_path: Path = Path("trading_team.db")
    kill_file: Path = Path("KILL")
    risk: RiskLimits = field(default_factory=RiskLimits)

    @classmethod
    def from_env(cls, env_file: str | None = ".env") -> "Settings":
        if env_file:
            load_dotenv(env_file)
        market = os.getenv("MARKET", "crypto").strip().lower()
        if market not in VALID_MARKETS:
            raise ValueError(f"MARKET must be one of {VALID_MARKETS}, got {market!r}")
        forex = market == "forex"
        mode = os.getenv("TRADING_MODE", "paper").strip().lower()
        if mode not in VALID_MODES:
            raise ValueError(f"TRADING_MODE must be one of {VALID_MODES}, got {mode!r}")
        if mode == "live" and os.getenv("LIVE_CONFIRM", "") != LIVE_CONFIRM_PHRASE:
            raise ValueError(
                "Live trading is locked. Set LIVE_CONFIRM="
                f"{LIVE_CONFIRM_PHRASE} only after weeks of paper/testnet results you trust."
            )
        risk = RiskLimits(
            risk_per_trade_pct=_f("RISK_PER_TRADE_PCT", 1.0),
            max_position_pct=_f("MAX_POSITION_PCT", 10.0),
            max_total_exposure_pct=_f("MAX_TOTAL_EXPOSURE_PCT", 40.0),
            max_open_positions=_i("MAX_OPEN_POSITIONS", 3),
            max_daily_loss_pct=_f("MAX_DAILY_LOSS_PCT", 3.0),
            max_trades_per_day=_i("MAX_TRADES_PER_DAY", 6),
            min_confidence=_f("MIN_CONFIDENCE", 0.6),
            min_stop_pct=_f("MIN_STOP_PCT", 0.5),
            max_stop_pct=_f("MAX_STOP_PCT", 8.0),
            min_reward_risk=_f("MIN_REWARD_RISK", 1.5),
        )
        default_symbols = "EUR/USD" if forex else "BTC/USDT"
        symbols = [x.strip().upper() for x in os.getenv("SYMBOLS", default_symbols).split(",") if x.strip()]
        allow_short = _b("ALLOW_SHORT", forex)
        if not forex and allow_short:
            raise ValueError("ALLOW_SHORT is not supported for crypto: the desk trades spot only")
        # testnet means the OANDA practice account, live means the real one
        oanda_env = {"testnet": "practice", "live": "live"}.get(mode, os.getenv("OANDA_ENV", "practice"))
        broker = os.getenv("BROKER", "oanda").strip().lower() if forex else "ccxt"
        if forex and broker not in VALID_FX_BROKERS:
            raise ValueError(f"BROKER must be one of {VALID_FX_BROKERS}, got {broker!r}")
        return cls(
            market=market,
            mode=mode,
            model=os.getenv("MODEL", "claude-opus-5-5"),
            exchange=os.getenv("EXCHANGE", "binance"),
            api_key=os.getenv("EXCHANGE_API_KEY", ""),
            api_secret=os.getenv("EXCHANGE_API_SECRET", ""),
            symbols=symbols,
            timeframe=os.getenv("TIMEFRAME", "4h"),
            cycle_minutes=_i("CYCLE_MINUTES", 240),
            guard_seconds=_i("GUARD_SECONDS", 60),
            enable_news=_b("ENABLE_NEWS", True),
            paper_start_balance=_f("PAPER_START_BALANCE", 10_000.0),
            paper_fee_pct=_f("PAPER_FEE_PCT", 0.1),
            paper_slippage_pct=_f("PAPER_SLIPPAGE_PCT", 0.05),
            paper_leverage=_f("PAPER_LEVERAGE", 20.0 if forex else 1.0),
            allow_short=allow_short,
            account_currency=os.getenv("ACCOUNT_CURRENCY", "USD" if forex else symbols[0].split("/")[1]),
            oanda_token=os.getenv("OANDA_TOKEN", ""),
            oanda_account_id=os.getenv("OANDA_ACCOUNT_ID", ""),
            oanda_env=oanda_env,
            broker=broker,
            mt5_login=_i("MT5_LOGIN", 0),
            mt5_password=os.getenv("MT5_PASSWORD", ""),
            mt5_server=os.getenv("MT5_SERVER", ""),
            mt5_path=os.getenv("MT5_PATH", ""),
            mt5_symbol_suffix=os.getenv("MT5_SYMBOL_SUFFIX", ""),
            mt5_magic=_i("MT5_MAGIC", 20261217),
            mt5_deviation=_i("MT5_DEVIATION", 20),
            audit_enabled=_b("AUDIT_ENABLED", True),
            auditor_can_halt=_b("AUDITOR_CAN_HALT", False),
            report_dir=Path(os.getenv("REPORT_DIR", "reports")),
            db_path=Path(os.getenv("DB_PATH", f"trading_team_{market}_{broker}_{mode}.db"
                                   if forex else f"trading_team_{market}_{mode}.db")),
            kill_file=Path(os.getenv("KILL_FILE", "KILL")),
            risk=risk,
        )
