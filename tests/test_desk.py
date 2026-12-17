from pathlib import Path

import pytest

from trading_team.agents import AuditReport, AuditReview, NewsView, TechnicalView, TradeDecision
from trading_team.brokers import PaperBroker
from trading_team.config import RiskLimits, Settings
from trading_team.journal import Journal
from trading_team.market import SyntheticData
from trading_team.risk import Account, RiskManager
from trading_team.team import Desk


def acct(**kw):
    base = dict(equity=10_000, cash=10_000, exposure=0, buying_power=10_000, open_positions={},
                day_start_equity=10_000, trades_today=0)
    base.update(kw)
    return Account(**base)


def long_(stop=97.0, target=106.0, conf=0.8, size=50.0):
    return TradeDecision(action="LONG", size_pct=size, stop_loss=stop, take_profit=target,
                         confidence=conf, reasoning="test")


def act(action, stop=0.0):
    return TradeDecision(action=action, size_pct=0, stop_loss=stop, take_profit=0,
                         confidence=0.9, reasoning="")


# ---------------- risk manager ----------------

def test_risk_sizes_by_risk_per_trade():
    v = RiskManager(RiskLimits()).review(long_(), "X/USDT", 100.0, acct())
    assert v.approved and v.side == "long"
    # 1% risk with a 3% stop -> 3,333 notional, but max position 10% = 1,000 binds
    assert v.qty * 100 == pytest.approx(1000)
    assert "max_position" in v.reason


def test_risk_size_capped_by_risk_when_stop_wide():
    lim = RiskLimits(max_position_pct=50)
    v = RiskManager(lim).review(long_(stop=94.0, target=115.0), "X/USDT", 100.0, acct())
    assert v.approved and v.qty * 100 == pytest.approx(10_000 * 0.01 / 0.06)


def test_risk_size_capped_by_buying_power():
    v = RiskManager(RiskLimits()).review(long_(), "X/USDT", 100.0, acct(buying_power=300))
    assert v.approved and v.qty * 100 == pytest.approx(300) and "buying_power" in v.reason


@pytest.mark.parametrize("decision,why", [
    (long_(conf=0.3), "confidence"),
    (long_(stop=99.9), "too tight"),
    (long_(stop=80.0, target=200.0), "too wide"),
    (long_(target=101.0), "reward/risk"),
    (long_(stop=101.0), "stop below price"),
])
def test_risk_rejects_bad_trades(decision, why):
    v = RiskManager(RiskLimits()).review(decision, "X/USDT", 100.0, acct())
    assert not v.approved and why in v.reason


def test_risk_halts_entries_but_allows_exits():
    rm = RiskManager(RiskLimits())
    assert "daily loss" in rm.review(long_(), "X/USDT", 100.0, acct(equity=9_600)).reason
    assert "kill switch" in rm.review(long_(), "X/USDT", 100.0, acct(killed=True)).reason
    pos = {"X/USDT": {"side": "long", "qty": 5, "entry": 100, "stop": 95, "target": 110}}
    v = rm.review(act("CLOSE"), "X/USDT", 100.0, acct(killed=True, equity=9_000, open_positions=pos))
    assert v.approved and v.side == "close"


def test_risk_limits_and_no_short_on_crypto():
    rm = RiskManager(RiskLimits(max_open_positions=1, max_trades_per_day=2))
    assert "without an open position" in rm.review(act("CLOSE"), "X/USDT", 100.0, acct()).reason
    short = TradeDecision(action="SHORT", size_pct=10, stop_loss=103, take_profit=94,
                          confidence=0.9, reasoning="")
    assert "shorting is disabled" in rm.review(short, "X/USDT", 100.0, acct()).reason
    assert "max trades" in rm.review(long_(), "X/USDT", 100.0, acct(trades_today=2)).reason
    other = {"Y/USDT": {"side": "long", "qty": 1, "entry": 1, "stop": 1, "target": 2}}
    assert "max open" in rm.review(long_(), "X/USDT", 100.0, acct(open_positions=other)).reason
    assert not rm.review(None, "X/USDT", 100.0, acct()).approved


# ---------------- full desk with a scripted LLM ----------------

class ScriptedLLM:
    """Stands in for Claude. Returns whatever the test queues per schema."""

    def __init__(self):
        self.calls = []
        self.next_decision = None
        self.next_review = AuditReview(verdict="APPROVE", adjusted_confidence=1.0, concerns=[],
                                       summary="سليم")
        self.next_report = AuditReport(grade="B", summary="أداء مقبول", what_went_well=["التزام بالوقف"],
                                       mistakes=[], rule_concerns=[], recommendations=["استمر"],
                                       should_pause=False)
        self.last_user = {}

    def ask(self, system, user, schema, effort="medium", web_search=False):
        self.calls.append((schema.__name__, effort, web_search))
        self.last_user[schema.__name__] = user
        if schema is TechnicalView:
            return TechnicalView(trend="bullish", strength=0.7, support_levels=[1], resistance_levels=[2],
                                 long_stop=1, long_target=2, short_stop=0, short_target=0, summary="صاعد")
        if schema is NewsView:
            return NewsView(sentiment="neutral", score=0, major_events=[], upcoming_events=[],
                            risk_flags=[], summary="لا شيء")
        if schema is AuditReview:
            return self.next_review
        if schema is AuditReport:
            return self.next_report
        return self.next_decision


@pytest.fixture
def desk(tmp_path: Path):
    s = Settings(symbols=["BTC/USDT"], db_path=tmp_path / "t.db", kill_file=tmp_path / "KILL")
    j = Journal(s.db_path)
    llm = ScriptedLLM()
    d = Desk(s, llm, SyntheticData(seed=1), PaperBroker(j, 10_000, 0.1, 0.05), j)
    return d, llm


def test_cycle_buy_then_stop_loss(desk):
    d, llm = desk
    price = d.data.price("BTC/USDT")
    llm.next_decision = long_(stop=price * 0.97, target=price * 1.06)

    out = d.cycle()
    assert out[0]["verdict"].approved
    assert sorted(c[0] for c in llm.calls) == ["AuditReview", "NewsView", "TechnicalView", "TradeDecision"]
    assert ("AuditReview", "high", False) in llm.calls
    assert ("NewsView", "low", True) in llm.calls
    pos = d.j.positions()["BTC/USDT"]
    assert pos["side"] == "long"
    assert pos["qty"] * pos["entry"] == pytest.approx(1000, rel=0.01)
    assert d.broker.balance() == pytest.approx(10_000 - 1.0, abs=0.01)  # entry fee only

    # price collapses below the stop -> the guard closes it without asking the AI
    d.data.prices["BTC/USDT"] = price * 0.95
    n = len(llm.calls)
    d.guard()
    assert "BTC/USDT" not in d.j.positions()
    assert len(llm.calls) == n
    fills = d.j.recent_fills()
    assert fills[0]["reason"] == "stop_loss" and fills[0]["pnl"] < 0
    # roughly 5% of 1,000 lost plus fees and slippage
    assert -70 < d.j.realized_pnl() < -45
    assert d.broker.balance() == pytest.approx(10_000 + d.j.realized_pnl(), abs=0.01)


def test_hold_tightens_stop_only(desk):
    d, llm = desk
    price = d.data.price("BTC/USDT")
    d.j.open_position("BTC/USDT", "long", 1.0, price, price * 0.95, price * 1.1)
    for new_stop, expect in [(price * 0.90, price * 0.95), (price * 0.98, price * 0.98)]:
        llm.next_decision = act("HOLD", stop=new_stop)
        d.cycle()
        assert d.j.positions()["BTC/USDT"]["stop"] == pytest.approx(expect)


def test_no_decision_means_no_trade(desk):
    d, llm = desk
    llm.next_decision = None
    d.cycle()
    assert d.j.positions() == {} and d.broker.balance() == 10_000


def test_kill_switch_blocks_entries(desk):
    d, llm = desk
    price = d.data.price("BTC/USDT")
    d.s.kill_file.write_text("stop")
    llm.next_decision = long_(stop=price * 0.97, target=price * 1.06)
    out = d.cycle()
    assert "kill switch" in out[0]["verdict"].reason and d.j.positions() == {}


def test_live_mode_is_locked(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.delenv("LIVE_CONFIRM", raising=False)
    with pytest.raises(ValueError, match="locked"):
        Settings.from_env(env_file=None)


def test_crypto_cannot_enable_short(monkeypatch):
    monkeypatch.setenv("MARKET", "crypto")
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setenv("ALLOW_SHORT", "true")
    with pytest.raises(ValueError, match="spot only"):
        Settings.from_env(env_file=None)
