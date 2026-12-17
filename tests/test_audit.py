"""The auditor: pre-trade review (veto / lower confidence) and the daily report."""
import json
from pathlib import Path

import pytest

from trading_team.agents import AuditReview
from trading_team.audit import day_bounds, period_stats
from trading_team.brokers import PaperBroker
from trading_team.config import Settings
from trading_team.journal import Journal, now, today
from trading_team.market import SyntheticData
from trading_team.team import Desk
from tests.test_desk import ScriptedLLM, act, long_


@pytest.fixture
def desk(tmp_path: Path):
    s = Settings(symbols=["BTC/USDT"], db_path=tmp_path / "a.db", kill_file=tmp_path / "KILL",
                 report_dir=tmp_path / "reports")
    j = Journal(s.db_path)
    llm = ScriptedLLM()
    return Desk(s, llm, SyntheticData(seed=1), PaperBroker(j, 10_000, 0.1, 0.05), j), llm


def good_long(d):
    p = d.data.price("BTC/USDT")
    return long_(stop=p * 0.97, target=p * 1.06, conf=0.8)


def last_decision_row(d):
    return d.j.decisions_between("0", "9")[-1]


# ---------------- pre-trade review ----------------

def test_auditor_veto_blocks_trade(desk):
    d, llm = desk
    llm.next_decision = good_long(d)
    llm.next_review = AuditReview(verdict="REJECT", adjusted_confidence=0.2,
                                  concerns=["تجاهل خبر مهم"], summary="مرفوض")
    out = d.cycle()
    assert not out[0]["verdict"].approved
    assert out[0]["verdict"].reason.startswith("auditor rejected: تجاهل خبر مهم")
    assert d.j.positions() == {}
    row = last_decision_row(d)
    assert row["review"]["verdict"] == "REJECT" and row["decision"]["action"] == "LONG"
    # the auditor saw the proposal and the analysts' reports
    seen = json.loads(llm.last_user["AuditReview"])
    assert seen["proposal"]["action"] == "LONG" and seen["technical_report"]["trend"] == "bullish"


def test_auditor_lowers_confidence_below_minimum(desk):
    d, llm = desk
    llm.next_decision = good_long(d)
    llm.next_review = AuditReview(verdict="APPROVE", adjusted_confidence=0.5, concerns=["ثقة زايدة"],
                                  summary="")
    out = d.cycle()
    assert "confidence 0.50 below 0.6" in out[0]["verdict"].reason and d.j.positions() == {}


def test_auditor_cannot_raise_confidence(desk):
    d, llm = desk
    dec = good_long(d)
    llm.next_decision = dec.model_copy(update={"confidence": 0.65})
    llm.next_review = AuditReview(verdict="APPROVE", adjusted_confidence=0.99, concerns=[], summary="")
    out = d.cycle()
    assert out[0]["verdict"].approved and out[0]["decision"].confidence == pytest.approx(0.65)
    assert "conf 0.65" in d.j.recent_fills()[0]["reason"]


def test_auditor_unavailable_fails_closed(desk):
    d, llm = desk
    llm.next_decision = good_long(d)
    llm.next_review = None
    out = d.cycle()
    assert out[0]["verdict"].reason == "auditor unavailable - not opening" and d.j.positions() == {}


def test_auditor_never_delays_close_or_hold(desk):
    d, llm = desk
    p = d.data.price("BTC/USDT")
    d.j.open_position("BTC/USDT", "long", 1.0, p, p * 0.95, p * 1.1)
    llm.next_review = None  # even with the auditor down
    llm.next_decision = act("CLOSE")
    d.cycle()
    assert d.j.positions() == {}
    assert not any(c[0] == "AuditReview" for c in llm.calls)


def test_auditor_can_be_disabled(desk):
    d, llm = desk
    d.auditor = None
    llm.next_decision = good_long(d)
    assert d.cycle()[0]["verdict"].approved


# ---------------- report ----------------

def seed_day(j: Journal):
    j.log_equity(10_000)
    j.log_fill("BTC/USDT", "long", 1, 100, 0.1, "team")
    j.log_fill("BTC/USDT", "close", 1, 106, 0.1, "take_profit", 5.8)
    j.log_fill("ETH/USDT", "long", 1, 100, 0.1, "team")
    j.log_fill("ETH/USDT", "close", 1, 97, 0.1, "stop_loss", -3.2)
    j.log_equity(10_100)
    j.log_equity(9_900)
    j.log_equity(10_002.6)


def test_period_stats(tmp_path):
    j = Journal(tmp_path / "s.db")
    seed_day(j)
    st = period_stats(j, *day_bounds(today()))
    assert st["trades_opened"] == 2 and st["trades_closed"] == 2
    assert st["wins"] == 1 and st["losses"] == 1 and st["win_rate_pct"] == 50.0
    assert st["realized_pnl"] == pytest.approx(2.6) and st["profit_factor"] == pytest.approx(5.8 / 3.2, abs=0.01)
    assert st["exits_by_reason"] == {"take_profit": 1, "stop_loss": 1}
    assert st["max_drawdown_pct"] == pytest.approx(200 / 10_100 * 100, abs=0.01)
    assert st["equity_start"] == 10_000 and st["equity_end"] == pytest.approx(10_002.6)


def test_audit_report_written(desk):
    d, llm = desk
    llm.next_decision = good_long(d)
    d.cycle()
    seed_day(d.j)
    stats, report, path = d.audit(*day_bounds(today()))
    assert report.grade == "B" and path.exists()
    md = path.read_text(encoding="utf-8")
    assert "التقييم: B" in md and "التزام بالوقف" in md and "| رابحة | 1 |" in md
    sent = json.loads(llm.last_user["AuditReport"])
    assert sent["stats"]["auditor_reviews"] == 1 and sent["decisions"][0]["auditor_review"]["verdict"] == "APPROVE"
    assert ("AuditReport", "high", False) in llm.calls
    row = d.j.db.execute("SELECT * FROM audits").fetchone()
    assert json.loads(row["report"])["grade"] == "B"


def test_pause_recommendation_halts_only_when_allowed(desk):
    d, llm = desk
    seed_day(d.j)
    llm.next_report = llm.next_report.model_copy(update={"should_pause": True})
    d.audit(*day_bounds(today()))
    assert not d.s.kill_file.exists()
    d.s.auditor_can_halt = True
    _, _, path = d.audit(*day_bounds(today()))
    assert d.s.kill_file.exists() and "إيقاف التداول" in path.read_text(encoding="utf-8")


def test_daily_audit_runs_once_for_previous_day(desk):
    d, llm = desk
    d.daily_audit()  # first start: nothing to audit yet
    assert not any(c[0] == "AuditReport" for c in llm.calls)
    d.j.set("last_audit_day", "2026-01-01")
    d.j.db.execute("INSERT INTO fills(ts,day,symbol,side,qty,price,fee,reason,pnl) VALUES"
                   "('2026-01-01T10:00:00+00:00','2026-01-01','BTC/USDT','close',1,1,0,'stop_loss',-1)")
    d.j.db.commit()
    d.daily_audit()
    d.daily_audit()
    assert sum(c[0] == "AuditReport" for c in llm.calls) == 1
    assert (d.s.report_dir / "audit_crypto_paper_2026-01-01.md").exists()


def test_quiet_day_skips_llm_but_writes_numbers(desk):
    d, llm = desk
    _, report, path = d.audit(*day_bounds("2026-01-02"))
    assert report is None and path.exists() and not llm.calls


def test_old_journal_gets_review_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE decisions(id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT, price REAL,"
                " technical TEXT, news TEXT, decision TEXT, verdict TEXT)")
    con.commit(); con.close()
    j = Journal(db)
    j.log_decision("X/USDT", 1.0, None, None, None, None, None)
    assert "review" in j.decisions_between("0", "9")[0]
