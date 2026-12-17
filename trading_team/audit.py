"""The auditor's periodic report. Numbers are computed here, in code; the auditor (Claude)
judges the process behind them. Reports are saved in the journal and as Markdown files."""
from __future__ import annotations

import logging
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .agents import AuditReport, Auditor
from .config import Settings
from .journal import Journal

log = logging.getLogger("audit")

MAX_DECISIONS = 60  # most recent decisions sent to the auditor, to bound the request size


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def day_bounds(day: str) -> tuple[str, str]:
    start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    return iso(start), iso(start + timedelta(days=1))


def period_stats(j: Journal, start: str, end: str) -> dict:
    fills = j.fills_between(start, end)
    closes = [f for f in fills if f["side"] == "close" and f["pnl"] is not None]
    wins = [f["pnl"] for f in closes if f["pnl"] > 0]
    losses = [f["pnl"] for f in closes if f["pnl"] <= 0]

    curve = [e["equity"] for e in j.equity_between(start, end)]
    start_eq = j.equity_before(start) or (curve[0] if curve else None)
    if start_eq is not None:
        curve = [start_eq] + curve
    peak, max_dd = float("-inf"), 0.0
    for e in curve:
        peak = max(peak, e)
        if peak > 0:
            max_dd = max(max_dd, (peak - e) / peak * 100)

    decisions = j.decisions_between(start, end)
    actions = Counter((d["decision"] or {}).get("action", "NONE") for d in decisions)
    rejected = Counter(d["verdict"]["reason"] for d in decisions
                       if d["verdict"] and not d["verdict"]["approved"] and d["verdict"]["reason"] != "HOLD")
    reviews = [d["review"] for d in decisions if d["review"]]

    return {
        "period": {"start": start, "end": end},
        "trades_opened": sum(f["side"] in ("long", "short") for f in fills),
        "trades_closed": len(closes),
        "exits_by_reason": dict(Counter(f["reason"] for f in closes)),
        "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(closes) * 100, 1) if closes else None,
        "realized_pnl": round(sum(wins) + sum(losses), 2),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
        "largest_loss": round(min(losses), 2) if losses else None,
        "equity_start": round(curve[0], 2) if curve else None,
        "equity_end": round(curve[-1], 2) if curve else None,
        "return_pct": round((curve[-1] / curve[0] - 1) * 100, 2) if curve and curve[0] else None,
        "max_drawdown_pct": round(max_dd, 2),
        "decisions": len(decisions),
        "decisions_by_action": dict(actions),
        "blocked_by_risk_manager": dict(rejected),
        "auditor_reviews": len(reviews),
        "auditor_rejections": sum(r.get("verdict") == "REJECT" for r in reviews),
    }


def _compact(d: dict) -> dict:
    """One decision, trimmed to what the auditor needs."""
    tech, news = d.get("technical") or {}, d.get("news") or {}
    return {
        "ts": d["ts"], "symbol": d["symbol"], "price": d["price"],
        "technical": {k: tech.get(k) for k in ("trend", "strength", "summary")} if tech else None,
        "news": {k: news.get(k) for k in ("sentiment", "score", "risk_flags", "upcoming_events")} if news else None,
        "decision": d.get("decision"), "risk_verdict": d.get("verdict"), "auditor_review": d.get("review"),
    }


def to_markdown(s: Settings, stats: dict, r: AuditReport | None) -> str:
    def bullets(items):
        return "\n".join(f"- {x}" for x in items) or "- لا شيء"

    p = stats["period"]
    lines = [f"# تقرير التدقيق: {s.market} ({s.mode})",
             f"الفترة: {p['start']} إلى {p['end']}", ""]
    if r is None:
        lines += ["**المدقق ما رد.** الأرقام تحت محسوبة بالكود.", ""]
    else:
        if r.should_pause:
            lines += ["> ⚠️ **المدقق بيوصي بإيقاف التداول لحد ما حدا يراجع.**", ""]
        lines += [f"## التقييم: {r.grade}", r.summary, "",
                  "## شو مشي صح", bullets(r.what_went_well), "",
                  "## الأخطاء", bullets(r.mistakes), "",
                  "## ملاحظات على قواعد المخاطر", bullets(r.rule_concerns), "",
                  "## التوصيات", bullets(r.recommendations), ""]
    labels = {
        "trades_opened": "صفقات مفتوحة", "trades_closed": "صفقات مسكّرة", "wins": "رابحة",
        "losses": "خاسرة", "win_rate_pct": "نسبة الربح %", "realized_pnl": "الربح/الخسارة المحققة",
        "avg_win": "متوسط الربح", "avg_loss": "متوسط الخسارة", "profit_factor": "معامل الربح",
        "largest_loss": "أكبر خسارة", "equity_start": "رأس المال بالبداية", "equity_end": "رأس المال بالنهاية",
        "return_pct": "العائد %", "max_drawdown_pct": "أقصى تراجع %", "decisions": "عدد القرارات",
        "auditor_reviews": "مراجعات المدقق", "auditor_rejections": "صفقات رفضها المدقق",
    }
    lines += [f"## الأرقام ({s.account_currency})", "| | |", "|---|---|"]
    lines += [f"| {label} | {stats[k] if stats[k] is not None else '-'} |" for k, label in labels.items()]
    for k, label in (("decisions_by_action", "القرارات حسب النوع"),
                     ("blocked_by_risk_manager", "رفض مدير المخاطر"),
                     ("exits_by_reason", "أسباب التسكير")):
        lines += ["", f"### {label}", bullets(f"{a}: {n}" for a, n in stats[k].items())]
    return "\n".join(lines) + "\n"


def run_audit(s: Settings, j: Journal, auditor: Auditor, start: str, end: str,
              out_dir: Path | None = None) -> tuple[dict, AuditReport | None, Path]:
    stats = period_stats(j, start, end)
    decisions = j.decisions_between(start, end)[-MAX_DECISIONS:]
    record = {
        "market": s.market, "mode": s.mode, "account_currency": s.account_currency,
        "risk_limits": asdict(s.risk), "stats": stats,
        "decisions": [_compact(d) for d in decisions],
        "fills": j.fills_between(start, end),
        "open_positions_now": j.positions(),
    }
    report = auditor.report(record) if stats["decisions"] or stats["trades_closed"] else None
    j.save_audit(start, end, stats, report)

    out_dir = out_dir or s.report_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"audit_{s.market}_{s.mode}_{start[:10]}.md"
    path.write_text(to_markdown(s, stats, report), encoding="utf-8")
    if report and report.should_pause:
        log.warning("AUDITOR RECOMMENDS PAUSING TRADING - see %s", path)
    log.info("audit written: %s", path)
    return stats, report, path
