"""Forex: shorts, currency conversion, and the OANDA broker against a mocked v20 API."""
import json
from pathlib import Path

import pytest

from trading_team.agents import TradeDecision
from trading_team.brokers import PaperBroker
from trading_team.config import RiskLimits, Settings
from trading_team.journal import Journal
from trading_team.oanda import OandaBroker, OandaClient, OandaData
from trading_team.risk import RiskManager
from trading_team.team import Desk
from tests.test_desk import ScriptedLLM, acct

FX_LIMITS = RiskLimits(risk_per_trade_pct=0.5, max_position_pct=100, max_total_exposure_pct=200,
                       min_stop_pct=0.15, max_stop_pct=2, max_daily_loss_pct=2)


def short(price, stop_pct=0.5, rr=2.0, conf=0.8):
    stop = price * (1 + stop_pct / 100)
    return TradeDecision(action="SHORT", size_pct=100, stop_loss=stop,
                         take_profit=price - (stop - price) * rr, confidence=conf, reasoning="")


# ---------------- risk ----------------

def test_short_approved_and_sized_in_account_currency():
    rm = RiskManager(FX_LIMITS, allow_short=True)
    # USD/JPY at 150 on a USD account: 1 JPY = 1/150 USD
    v = rm.review(short(150.0), "USD/JPY", 150.0, acct(buying_power=1e9), conv=1 / 150)
    assert v.approved and v.side == "short"
    # 0.5% risk / 0.5% stop -> notional = 100% of equity = 10,000 USD = 10,000 units of USD/JPY
    assert v.qty == pytest.approx(10_000)


def test_short_with_stop_on_wrong_side_rejected():
    rm = RiskManager(FX_LIMITS, allow_short=True)
    bad = TradeDecision(action="SHORT", size_pct=50, stop_loss=1.08, take_profit=1.12,
                        confidence=0.9, reasoning="")
    assert "short needs stop above" in rm.review(bad, "EUR/USD", 1.10, acct()).reason


def test_exposure_cap_limits_leverage():
    rm = RiskManager(FX_LIMITS, allow_short=True)
    v = rm.review(short(1.10), "EUR/USD", 1.10, acct(exposure=19_000, buying_power=1e9))
    assert v.approved and v.qty * 1.10 == pytest.approx(1_000)  # 200% cap - 190% used
    assert "exposure" in v.reason


def test_tighter_stop_for_short():
    rm = RiskManager(FX_LIMITS, allow_short=True)
    pos = {"side": "short", "stop": 1.105}
    assert rm.tighter_stop(pos, 1.102, 1.100)
    assert not rm.tighter_stop(pos, 1.108, 1.100)   # looser
    assert not rm.tighter_stop(pos, 1.099, 1.100)   # past the price


# ---------------- paper desk on forex ----------------

class FxData:
    def __init__(self, prices):
        self.prices = prices

    def price(self, symbol):
        if symbol not in self.prices:
            raise KeyError(symbol)
        return self.prices[symbol]

    def candles(self, symbol, timeframe, limit=300):
        from trading_team.market import SyntheticData
        df = SyntheticData(seed=3, start=self.prices[symbol]).candles(symbol, timeframe, limit).copy()
        df.loc[df.index[-1], "close"] = self.prices[symbol]
        return df


@pytest.fixture
def fx_desk(tmp_path: Path):
    s = Settings(market="forex", symbols=["USD/JPY"], allow_short=True, account_currency="USD",
                 db_path=tmp_path / "fx.db", kill_file=tmp_path / "KILL", risk=FX_LIMITS)
    j = Journal(s.db_path)
    llm = ScriptedLLM()
    data = FxData({"USD/JPY": 150.0})
    return Desk(s, llm, data, PaperBroker(j, 10_000, 0, 0, leverage=20), j), llm


def test_conv_uses_inverse_pair(fx_desk):
    d, _ = fx_desk
    assert d.conv("USD/JPY") == pytest.approx(1 / 150)  # JPY/USD doesn't exist -> 1/USD_JPY
    d.data.prices["GBP/USD"] = 1.25
    assert d.conv("EUR/GBP") == pytest.approx(1.25)
    assert d.conv("EUR/USD") == 1.0


def test_paper_short_profit_in_usd(fx_desk):
    d, llm = fx_desk
    llm.next_decision = short(150.0)
    out = d.cycle()
    assert out[0]["verdict"].approved
    pos = d.j.positions()["USD/JPY"]
    assert pos["side"] == "short" and pos["qty"] == pytest.approx(10_000)
    # yen strengthens to 148.5 -> target (148.5) hit; profit = 1.5 JPY * 10,000 / 148.5 ≈ 101 USD
    d.data.prices["USD/JPY"] = 148.5
    acct_now = d.account()
    assert acct_now.equity == pytest.approx(10_000 + 1.5 * 10_000 / 148.5, rel=1e-6)
    d.guard()
    assert d.j.positions() == {}
    fill = d.j.recent_fills()[0]
    assert fill["reason"] == "take_profit"
    assert fill["pnl"] == pytest.approx(1.5 * 10_000 / 148.5, rel=1e-6)
    assert d.broker.balance() == pytest.approx(10_000 + fill["pnl"])


def test_forex_prompts_allow_short(fx_desk):
    d, _ = fx_desk
    assert "SHORT: open a short" in d.pm.system and "forex and CFD desk" in d.pm.system
    assert "central bank" in d.news.system


def test_forex_settings_from_env(monkeypatch):
    for k, v in {"MARKET": "forex", "TRADING_MODE": "testnet", "SYMBOLS": "eur/usd,USD/JPY"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("ALLOW_SHORT", raising=False)
    monkeypatch.delenv("ACCOUNT_CURRENCY", raising=False)
    s = Settings.from_env(env_file=None)
    assert s.allow_short and s.account_currency == "USD" and s.oanda_env == "practice"
    assert s.symbols == ["EUR/USD", "USD/JPY"] and s.paper_leverage == 20
    assert s.db_path.name == "trading_team_forex_oanda_testnet.db" and s.broker == "oanda"


# ---------------- OANDA, against a fake v20 server ----------------

class FakeResp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, json.dumps(body)

    def json(self):
        return self._body


class FakeOanda:
    """Minimal in-memory v20 server. Records every request."""

    def __init__(self):
        self.headers = {}
        self.calls = []
        self.trades = {}       # id -> trade
        self.next_id = 100
        self.reject_next = False

    def request(self, method, url, params=None, json=None, timeout=None):
        path = url.split(".com", 1)[1]
        self.calls.append((method, path, params, json))
        if path.endswith("/summary"):
            return FakeResp(200, {"account": {"NAV": "10050.0", "balance": "10000.0",
                                              "marginAvailable": "9000.0", "marginRate": "0.0333",
                                              "currency": "USD"}})
        if path.endswith("/instruments"):
            return FakeResp(200, {"instruments": [{"name": params["instruments"], "displayPrecision": 5,
                                                   "marginRate": "0.05", "minimumTradeSize": "1",
                                                   "tradeUnitsPrecision": 0}]})
        if "/candles" in path:
            candles = [{"time": f"2026-{1 + i // 6 // 28:02d}-{1 + i // 6 % 28:02d}T{(i % 6) * 4:02d}"
                                ":00:00.000000000Z", "volume": 100 + i,
                        "complete": True,
                        "mid": {"o": "1.1000", "h": "1.1010", "l": "1.0990", "c": "1.1005"}}
                       for i in range(params["count"])]
            return FakeResp(200, {"instrument": "EUR_USD", "granularity": params["granularity"],
                                  "candles": candles})
        if path.endswith("/pricing"):
            return FakeResp(200, {"prices": [{"instrument": params["instruments"], "status": "tradeable",
                                              "bids": [{"price": "1.10000"}], "asks": [{"price": "1.10020"}]}]})
        if path.endswith("/orders") and method == "POST":
            if self.reject_next:
                return FakeResp(400, {"errorMessage": "Insufficient margin", "orderRejectTransaction": {}})
            tid = str(self.next_id); self.next_id += 1
            o = json["order"]
            self.trades[tid] = {"id": tid, "state": "OPEN", "currentUnits": o["units"], "price": "1.10020"}
            return FakeResp(201, {"orderFillTransaction": {
                "price": "1.10020", "units": o["units"], "commission": "0.0000",
                "tradeOpened": {"tradeID": tid, "units": o["units"], "price": "1.10020"}}})
        if path.endswith("/openTrades"):
            return FakeResp(200, {"trades": [t for t in self.trades.values() if t["state"] == "OPEN"]})
        if "/trades/" in path and path.endswith("/close"):
            tid = path.split("/")[-2]
            self.trades[tid]["state"] = "CLOSED"
            return FakeResp(200, {"orderFillTransaction": {"price": "1.10500", "pl": "48.0000",
                                                           "financing": "-0.5000", "commission": "0"}})
        if "/trades/" in path and path.endswith("/orders"):
            return FakeResp(200, {"stopLossOrderTransaction": {"price": json["stopLoss"]["price"]}})
        if "/trades/" in path:
            return FakeResp(200, {"trade": self.trades[path.split("/")[-1]]})
        return FakeResp(404, {"errorMessage": "not found"})


@pytest.fixture
def oanda():
    srv = FakeOanda()
    client = OandaClient("tok", "001-001-1-001", "practice", session=srv)
    return srv, OandaData(client), OandaBroker(client)


def test_oanda_auth_and_data(oanda):
    srv, data, _ = oanda
    assert srv.headers["Authorization"] == "Bearer tok"
    df = data.candles("EUR/USD", "4h", limit=60)
    m, path, params, _ = srv.calls[-1]
    assert path == "/v3/accounts/001-001-1-001/instruments/EUR_USD/candles"
    assert params == {"granularity": "H4", "count": 60, "price": "M"}
    assert len(df) == 60 and df["close"].iloc[-1] == pytest.approx(1.1005)
    assert data.price("EUR/USD") == pytest.approx(1.1001)
    assert data.is_open("EUR/USD")


def test_oanda_order_carries_stop_and_target(oanda):
    srv, _, broker = oanda
    fill = broker.open("EUR/USD", "short", 5000.4, 1.1, 1.10551234, 1.0912345)
    body = srv.calls[-1][3]["order"]
    assert body["type"] == "MARKET" and body["instrument"] == "EUR_USD" and body["timeInForce"] == "FOK"
    assert body["units"] == "-5000"
    assert body["stopLossOnFill"] == {"price": "1.10551", "timeInForce": "GTC"}
    assert body["takeProfitOnFill"]["price"] == "1.09123"
    assert fill.ref == "100" and fill.qty == 5000 and fill.price == pytest.approx(1.1002)


def test_oanda_rejection_returns_none(oanda):
    srv, _, broker = oanda
    srv.reject_next = True
    assert broker.open("EUR/USD", "long", 1000, 1.1, 1.09, 1.12) is None


def test_oanda_buying_power_uses_margin_rate(oanda):
    _, _, broker = oanda
    # 9,000 margin available / max(0.05 instrument, 0.0333 account) * 0.9
    assert broker.buying_power(0, 0, "EUR/USD") == pytest.approx(9000 / 0.05 * 0.9)
    assert broker.equity({}, {}) == pytest.approx(10050.0)


def test_oanda_close_and_stop_update(oanda):
    srv, _, broker = oanda
    f = broker.open("EUR/USD", "long", 1000, 1.1, 1.09, 1.12)
    pos = {"side": "long", "qty": 1000, "entry": 1.1002, "stop": 1.09, "target": 1.12, "ref": f.ref}
    assert broker.update_stop("EUR/USD", pos, 1.0955)
    assert srv.calls[-1][1].endswith(f"/trades/{f.ref}/orders")
    assert srv.calls[-1][3] == {"stopLoss": {"price": "1.09550", "timeInForce": "GTC"}}
    out = broker.close("EUR/USD", pos, 1.105)
    assert srv.calls[-1][3] == {"units": "ALL"}
    assert out.pnl == pytest.approx(47.5) and out.price == pytest.approx(1.105)


def test_desk_records_trades_closed_at_oanda(tmp_path, oanda):
    srv, data, broker = oanda
    s = Settings(market="forex", symbols=["EUR/USD"], allow_short=True, account_currency="USD",
                 db_path=tmp_path / "o.db", kill_file=tmp_path / "KILL", risk=FX_LIMITS)
    j = Journal(s.db_path)
    d = Desk(s, ScriptedLLM(), data, broker, j)
    f = broker.open("EUR/USD", "long", 1000, 1.1, 1.09, 1.12)
    j.open_position("EUR/USD", "long", 1000, 1.1002, 1.09, 1.12, 0.0, f.ref)
    # OANDA's own stop fires while we are not looking
    srv.trades[f.ref].update(state="CLOSED", averageClosePrice="1.09000", realizedPL="-10.2",
                             financing="-0.1")
    d.guard()
    assert j.positions() == {}
    fill = j.recent_fills()[0]
    assert fill["reason"] == "stop_loss (at OANDA)" and fill["pnl"] == pytest.approx(-10.3)
    # the guard must not send its own closes when the broker holds the stops
    assert not any(c[1].endswith("/close") for c in srv.calls)
