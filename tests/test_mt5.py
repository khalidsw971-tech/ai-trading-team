"""CFI / MetaTrader 5, against a fake terminal that mimics the MetaTrader5 package.
Constant values are the ones in MetaTrader5 5.0.6231."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

from trading_team.__main__ import build_mt5
from trading_team.brokers import PaperBroker
from trading_team.config import Settings
from trading_team.journal import Journal
from trading_team.mt5 import Mt5Broker, Mt5Data, Mt5Error, Mt5Session, fx_weekend
from trading_team.team import Desk
from tests.test_desk import ScriptedLLM
from tests.test_forex import FX_LIMITS, short


class FakeMT5:
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    TRADE_RETCODE_DONE, TRADE_RETCODE_REQUOTE, TRADE_RETCODE_PRICE_OFF = 10009, 10004, 10021
    TRADE_RETCODE_INVALID_STOPS = 10016
    SYMBOL_TRADE_MODE_DISABLED, SYMBOL_TRADE_MODE_LONGONLY = 0, 1
    SYMBOL_TRADE_MODE_SHORTONLY, SYMBOL_TRADE_MODE_CLOSEONLY, SYMBOL_TRADE_MODE_FULL = 2, 3, 4
    ACCOUNT_TRADE_MODE_DEMO, ACCOUNT_TRADE_MODE_REAL = 0, 2
    DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
    DEAL_REASON_CLIENT, DEAL_REASON_EXPERT, DEAL_REASON_SL, DEAL_REASON_TP = 0, 3, 4, 5
    TIMEFRAME_H4 = 4 | 0x4000

    def __init__(self, trade_mode=0, currency="USD"):
        self.init_kw = None
        self.sent = []
        self.requote_next = 0
        self.reject_next = None
        self.ticks = {"EURUSD.cfi": (1.10000, 1.10010), "USDJPY.cfi": (149.99, 150.01),
                      "XAUUSD.cfi": (2400.0, 2400.5)}
        self.syms = {
            "EURUSD.cfi": dict(contract=100_000, digits=5, quote_to_usd=1.0),
            "USDJPY.cfi": dict(contract=100_000, digits=3, quote_to_usd=None),  # 1/price
            "XAUUSD.cfi": dict(contract=100, digits=2, quote_to_usd=1.0),
        }
        self.trade_modes = {}
        self.acct = NS(login=555, trade_mode=trade_mode, currency=currency, balance=10_000.0,
                       equity=10_020.0, margin_free=9_000.0)
        self.positions = {}
        self.deals = {}
        self.next_ticket = 7000
        self.selected = []

    # --- terminal ---
    def initialize(self, **kw):
        self.init_kw = kw
        return True

    def last_error(self):
        return (1, "fake error")

    def account_info(self):
        return self.acct

    def symbol_info(self, name):
        if name not in self.syms:
            return None
        m = self.syms[name]
        return NS(name=name, visible=False, digits=m["digits"], trade_contract_size=m["contract"],
                  volume_min=0.01, volume_max=50.0, volume_step=0.01, filling_mode=2,
                  trade_mode=self.trade_modes.get(name, self.SYMBOL_TRADE_MODE_FULL))

    def symbol_select(self, name, enable):
        self.selected.append(name)
        return True

    def symbol_info_tick(self, name):
        if name not in self.ticks:
            return None
        b, a = self.ticks[name]
        return NS(bid=b, ask=a, time=0)

    def copy_rates_from_pos(self, name, tf, start, count):
        assert tf == self.TIMEFRAME_H4
        dt = [("time", "<i8"), ("open", "<f8"), ("high", "<f8"), ("low", "<f8"), ("close", "<f8"),
              ("tick_volume", "<u8"), ("spread", "<i4"), ("real_volume", "<u8")]
        rng = np.random.default_rng(5)
        close = np.exp(np.cumsum(rng.normal(0, 0.002, count)))
        close = close / close[-1] * sum(self.ticks[name]) / 2  # ends at the live mid price
        rows = [(1_700_000_000 + i * 14_400, c, c * 1.001, c * 0.999, c, 100 + i, 10, 0)
                for i, c in enumerate(close)]
        return np.array(rows, dtype=dt)

    # --- valuation, in USD ---
    def _quote_usd(self, name):
        q = self.syms[name]["quote_to_usd"]
        return q if q is not None else 1 / self.ticks[name][1]

    def order_calc_profit(self, otype, name, volume, open_px, close_px):
        return (close_px - open_px) * volume * self.syms[name]["contract"] * self._quote_usd(name)

    def order_calc_margin(self, otype, name, volume, px):
        return volume * self.syms[name]["contract"] * px * self._quote_usd(name) / 30  # 1:30

    # --- trading ---
    def order_send(self, req):
        self.sent.append(dict(req))
        if self.requote_next:
            self.requote_next -= 1
            return NS(retcode=self.TRADE_RETCODE_REQUOTE, comment="Requote", order=0, volume=0, price=0)
        if self.reject_next:
            code, self.reject_next = self.reject_next, None
            return NS(retcode=code, comment="Invalid stops", order=0, volume=0, price=0)
        if req["action"] == self.TRADE_ACTION_SLTP:
            self.positions[req["position"]].sl = req["sl"]
            return NS(retcode=self.TRADE_RETCODE_DONE, comment="", order=0, volume=0, price=0)
        if "position" in req:  # close
            p = self.positions.pop(req["position"])
            sign = 1 if p.type == self.ORDER_TYPE_BUY else -1
            profit = self.order_calc_profit(0, p.symbol, p.volume, p.price_open, req["price"]) * sign
            self.deals[p.ticket].append(NS(entry=self.DEAL_ENTRY_OUT, price=req["price"], profit=profit,
                                           commission=-3.5, swap=-0.4, fee=0.0, reason=self.DEAL_REASON_EXPERT))
            return NS(retcode=self.TRADE_RETCODE_DONE, comment="", order=self.next_ticket, volume=p.volume,
                      price=req["price"])
        t = self.next_ticket
        self.next_ticket += 1
        self.positions[t] = NS(ticket=t, symbol=req["symbol"], type=req["type"], volume=req["volume"],
                               price_open=req["price"], sl=req["sl"], tp=req["tp"], magic=req["magic"],
                               time_msc=t)
        self.deals[t] = [NS(entry=self.DEAL_ENTRY_IN, price=req["price"], profit=0.0, commission=-3.5,
                            swap=0.0, fee=0.0, reason=self.DEAL_REASON_EXPERT)]
        return NS(retcode=self.TRADE_RETCODE_DONE, comment="", order=t, volume=req["volume"], price=req["price"])

    def positions_get(self, ticket=None, symbol=None):
        if ticket is not None:
            return (self.positions[ticket],) if ticket in self.positions else ()
        return tuple(p for p in self.positions.values() if symbol in (None, p.symbol))

    def history_deals_get(self, position=None):
        return tuple(self.deals.get(position, []))

    # simulate the broker's own stop firing
    def hit_stop(self, ticket, price):
        p = self.positions.pop(ticket)
        sign = 1 if p.type == self.ORDER_TYPE_BUY else -1
        profit = self.order_calc_profit(0, p.symbol, p.volume, p.price_open, price) * sign
        self.deals[ticket].append(NS(entry=self.DEAL_ENTRY_OUT, price=price, profit=profit, commission=-3.5,
                                     swap=0.0, fee=0.0, reason=self.DEAL_REASON_SL))


@pytest.fixture
def fake():
    return FakeMT5()


@pytest.fixture
def session(fake):
    return Mt5Session(12345, "pw", "CFI-Demo", suffix=".cfi", mt5=fake)


def test_login_and_symbol_names(fake, session):
    assert fake.init_kw == {"login": 12345, "password": "pw", "server": "CFI-Demo"}
    assert session.name("EUR/USD") == "EURUSD.cfi" and session.name("xauusd") == "XAUUSD.cfi"
    session.info("EUR/USD")
    assert "EURUSD.cfi" in fake.selected  # hidden symbols get added to Market Watch
    with pytest.raises(Mt5Error, match="not offered"):
        session.info("BTC/USD")


def test_data_and_conversion(fake, session):
    d = Mt5Data(session, fx_hours=False)
    df = d.candles("EUR/USD", "4h", 120)
    assert list(df.columns) == ["ts", "open", "high", "low", "close", "volume"] and len(df) == 120
    assert d.price("EUR/USD") == pytest.approx(1.10005)
    assert d.conv("EUR/USD") == pytest.approx(1.0)
    assert d.conv("USD/JPY") == pytest.approx(1 / 150.01)
    assert d.conv("XAU/USD") == pytest.approx(1.0)
    assert d.is_open("EUR/USD")
    fake.trade_modes["EURUSD.cfi"] = fake.SYMBOL_TRADE_MODE_CLOSEONLY
    assert not d.is_open("EUR/USD")


def test_weekend_detection():
    utc = lambda *a: datetime(*a, tzinfo=timezone.utc)
    assert fx_weekend(utc(2026, 12, 19, 12))       # Saturday
    assert fx_weekend(utc(2026, 12, 18, 22))       # Friday night
    assert fx_weekend(utc(2026, 12, 20, 20))       # Sunday before the open
    assert not fx_weekend(utc(2026, 12, 20, 22))   # Sunday after the open
    assert not fx_weekend(utc(2026, 12, 16, 12))   # Wednesday


def test_open_short_with_broker_stops(fake, session):
    b = Mt5Broker(session)
    fill = b.open("EUR/USD", "short", 23_456, 1.1, 1.105555555, 1.0912345)
    req = fake.sent[-1]
    assert req["type"] == fake.ORDER_TYPE_SELL and req["volume"] == 0.23  # rounded down to lots
    assert req["sl"] == 1.10556 and req["tp"] == 1.09123                   # broker's digits
    assert req["price"] == 1.10000 and req["magic"] == 20261217
    assert req["type_filling"] == fake.ORDER_FILLING_IOC                   # filling_mode=2 -> IOC
    assert fill.qty == pytest.approx(23_000) and fill.ref == "7000" and fill.fee == pytest.approx(3.5)


def test_requote_retry_and_rejection(fake, session):
    b = Mt5Broker(session)
    fake.requote_next = 1
    assert b.open("EUR/USD", "long", 10_000, 1.1, 1.09, 1.12) is not None
    assert len(fake.sent) == 2
    fake.reject_next = fake.TRADE_RETCODE_INVALID_STOPS
    assert b.open("EUR/USD", "long", 10_000, 1.1, 1.0999, 1.12) is None


def test_lots_below_minimum_and_close_only(fake, session):
    b = Mt5Broker(session)
    assert b.open("EUR/USD", "long", 500, 1.1, 1.09, 1.12) is None   # 0.005 lots < 0.01
    fake.trade_modes["EURUSD.cfi"] = fake.SYMBOL_TRADE_MODE_LONGONLY
    assert b.open("EUR/USD", "short", 10_000, 1.1, 1.11, 1.08) is None
    assert b.open("EUR/USD", "long", 10_000, 1.1, 1.09, 1.12) is not None
    assert fake.sent == [fake.sent[-1]]


def test_close_reports_net_pnl(fake, session):
    b = Mt5Broker(session)
    f = b.open("XAU/USD", "long", 100, 2400.5, 2390, 2420)  # 1 lot of gold
    fake.ticks["XAUUSD.cfi"] = (2410.5, 2411.0)
    pos = {"side": "long", "qty": f.qty, "entry": f.price, "stop": 2390, "target": 2420, "ref": f.ref}
    out = b.close("XAU/USD", pos, 2410.75)
    req = fake.sent[-1]
    assert req["type"] == fake.ORDER_TYPE_SELL and req["position"] == int(f.ref) and req["price"] == 2410.5
    # (2410.5 - 2400.5) * 100 oz = 1000, minus 2 x 3.5 commission and 0.4 swap
    assert out.pnl == pytest.approx(1000 - 7 - 0.4)


def test_update_stop(fake, session):
    b = Mt5Broker(session)
    f = b.open("EUR/USD", "long", 10_000, 1.1, 1.09, 1.12)
    assert b.update_stop("EUR/USD", {"ref": f.ref, "target": 1.12}, 1.0950123)
    assert fake.sent[-1]["action"] == fake.TRADE_ACTION_SLTP and fake.positions[7000].sl == 1.09501


def test_buying_power_from_free_margin(fake, session):
    b = Mt5Broker(session)
    # 1:30 margin -> 9,000 * 0.9 free margin buys 243,000 USD of EUR/USD notional
    assert b.buying_power(0, 0, "EUR/USD") == pytest.approx(9000 * 0.9 * 30, rel=1e-6)
    assert b.equity({}, {}) == 10_020.0 and b.balance() == 10_000.0


def test_build_refuses_wrong_account_type(tmp_path):
    s = Settings(market="forex", broker="mt5", mode="testnet", symbols=["EUR/USD"],
                 mt5_symbol_suffix=".cfi", db_path=tmp_path / "x.db", kill_file=tmp_path / "K")
    with pytest.raises(ValueError, match="REAL account"):
        build_mt5(s, Journal(s.db_path), mt5=FakeMT5(trade_mode=2))
    s.mode = "live"
    with pytest.raises(ValueError, match="demo account"):
        build_mt5(s, Journal(s.db_path), mt5=FakeMT5(trade_mode=0))
    s.mode, s.symbols = "paper", ["EUR/USD", "NOPE/USD"]
    with pytest.raises(Mt5Error, match="NOPEUSD.cfi"):
        build_mt5(s, Journal(s.db_path), mt5=FakeMT5())


def test_build_paper_uses_mt5_prices_and_account_currency(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    s = Settings(market="forex", broker="mt5", mode="paper", symbols=["EUR/USD"],
                 mt5_symbol_suffix=".cfi", db_path=tmp_path / "x.db", kill_file=tmp_path / "K")
    d = build_mt5(s, Journal(s.db_path), mt5=FakeMT5(currency="EUR"))
    assert isinstance(d.broker, PaperBroker) and isinstance(d.data, Mt5Data) and s.account_currency == "EUR"


def test_desk_short_then_broker_stop(tmp_path, fake, session):
    s = Settings(market="forex", broker="mt5", symbols=["USD/JPY"], allow_short=True,
                 db_path=tmp_path / "m.db", kill_file=tmp_path / "K", risk=FX_LIMITS, enable_news=False)
    j = Journal(s.db_path)
    llm = ScriptedLLM()
    desk = Desk(s, llm, Mt5Data(session, fx_hours=False), Mt5Broker(session), j)

    llm.next_decision = short(150.0)
    out = desk.cycle()
    assert out[0]["verdict"].approved, out[0]["verdict"].reason
    pos = j.positions()["USD/JPY"]
    assert pos["side"] == "short" and pos["ref"] == "7000"
    # 0.5% risk, 0.5% stop -> 100% of 10,020 equity in USD notional -> 0.10 lots of USD/JPY
    assert fake.sent[-1]["volume"] == 0.10

    # the broker's stop fires; the guard records it and sends nothing itself
    fake.hit_stop(7000, 150.76)
    n = len(fake.sent)
    desk.guard()
    assert j.positions() == {} and len(fake.sent) == n
    fill = j.recent_fills()[0]
    assert fill["reason"] == "stop_loss (at MT5)" and fill["pnl"] < 0


def test_settings_for_cfi(monkeypatch):
    env = {"MARKET": "forex", "BROKER": "mt5", "TRADING_MODE": "testnet", "MT5_LOGIN": "998877",
           "MT5_SERVER": "CFI-Demo", "MT5_SYMBOL_SUFFIX": ".r", "SYMBOLS": "EUR/USD,XAU/USD"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings.from_env(env_file=None)
    assert s.broker == "mt5" and s.mt5_login == 998877 and s.mt5_symbol_suffix == ".r"
    assert s.db_path.name == "trading_team_forex_mt5_testnet.db"
    monkeypatch.setenv("BROKER", "ib")
    with pytest.raises(ValueError, match="BROKER"):
        Settings.from_env(env_file=None)
