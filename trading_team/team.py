"""The desk: runs the team on a schedule and keeps stops and targets enforced in between."""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from .agents import Auditor, NewsAnalyst, PortfolioManager, TechnicalAnalyst
from .audit import day_bounds, run_audit
from .config import Settings
from .indicators import summarize
from .journal import Journal, today
from .risk import Account, RiskManager, Verdict

log = logging.getLogger("desk")


class Desk:
    def __init__(self, settings: Settings, llm, data, broker, journal: Journal):
        self.s = settings
        self.data = data
        self.broker = broker
        self.j = journal
        m, short = settings.market, settings.allow_short
        self.tech = TechnicalAnalyst(llm, m, short)
        self.news = NewsAnalyst(llm, m) if settings.enable_news else None
        self.pm = PortfolioManager(llm, m, short)
        self.risk = RiskManager(settings.risk, allow_short=short)
        self.auditor = Auditor(llm, m) if settings.audit_enabled else None

    # ---------- prices ----------
    def conv(self, symbol: str) -> float:
        """Value of one unit of the symbol's quote currency in the account currency."""
        from_broker = getattr(self.data, "conv", None)
        if from_broker:  # MT5 values every symbol itself (gold, indices, crosses)
            return from_broker(symbol)
        quote, acct = symbol.split("/")[1], self.s.account_currency
        if quote == acct:
            return 1.0
        try:
            return self.data.price(f"{quote}/{acct}")
        except Exception:
            return 1.0 / self.data.price(f"{acct}/{quote}")

    def mark(self, symbol: str, price: float | None = None) -> tuple[float, float]:
        return (price if price is not None else self.data.price(symbol)), self.conv(symbol)

    # ---------- state ----------
    def account(self, known: dict[str, float] | None = None) -> Account:
        positions = self.j.positions()
        known = known or {}
        marks = {s: self.mark(s, known.get(s)) for s in positions}
        exposure = sum(p["qty"] * marks[s][0] * marks[s][1] for s, p in positions.items())
        equity = self.broker.equity(positions, marks)
        day = self.j.get("day_start")
        if not day or day["day"] != today():
            day = {"day": today(), "equity": equity}
            self.j.set("day_start", day)
        return Account(equity=equity, cash=self.broker.balance(), exposure=exposure,
                       buying_power=0.0, open_positions=positions,
                       day_start_equity=day["equity"], trades_today=self.j.entries_today(),
                       killed=self.s.kill_file.exists())

    # ---------- execution ----------
    def _enter(self, symbol, side, qty, price, conv, stop, target, reason):
        fill = self.broker.open(symbol, side, qty, price, stop, target, conv)
        if not fill or fill.qty <= 0:
            return
        self.j.open_position(symbol, side, fill.qty, fill.price, stop, target, fill.fee, fill.ref)
        self.j.log_fill(symbol, side, fill.qty, fill.price, fill.fee, reason)
        log.info("OPEN %s %s qty=%.6f @ %.5f stop=%.5f target=%.5f",
                 side.upper(), symbol, fill.qty, fill.price, stop, target)

    def _record_close(self, symbol, fill, reason):
        self.j.close_position(symbol)
        self.j.log_fill(symbol, "close", fill.qty, fill.price, fill.fee, reason, fill.pnl)
        log.info("CLOSE %s qty=%.6f @ %.5f (%s) pnl=%.2f", symbol, fill.qty, fill.price, reason, fill.pnl)

    def _exit(self, symbol, price, reason):
        pos = self.j.positions().get(symbol)
        if not pos:
            return
        fill = self.broker.close(symbol, pos, price, self.conv(symbol))
        if not fill or fill.qty <= 0:
            log.error("could not close %s (%s) - check the broker manually", symbol, reason)
            self._reconcile()
            return
        self._record_close(symbol, fill, reason)

    def _reconcile(self) -> None:
        """Record positions the broker closed on its own (broker-side stop or target)."""
        try:
            closed = self.broker.closed_externally(self.j.positions())
        except Exception as e:
            log.error("reconcile failed: %s", e)
            return
        for sym, (fill, reason) in closed.items():
            self._record_close(sym, fill, reason)

    # ---------- guard: runs every GUARD_SECONDS, no AI involved ----------
    def guard(self) -> None:
        self._reconcile()
        if self.broker.native_stops:
            return  # the broker enforces stops and targets itself
        for sym, pos in self.j.positions().items():
            try:
                px = self.data.price(sym)
            except Exception as e:
                log.error("guard: no price for %s: %s", sym, e)
                continue
            long = pos["side"] == "long"
            if (px <= pos["stop"]) if long else (px >= pos["stop"]):
                self._exit(sym, px, "stop_loss")
            elif (px >= pos["target"]) if long else (px <= pos["target"]):
                self._exit(sym, px, "take_profit")

    # ---------- full team cycle ----------
    def analyze(self, symbol: str) -> dict | None:
        is_open = getattr(self.data, "is_open", None)
        if is_open and not is_open(symbol):
            log.info("%s: market closed, skipping", symbol)
            return None
        df = self.data.candles(symbol, self.s.timeframe, limit=300)
        snap = summarize(df)
        price = snap["last_price"]
        conv = self.conv(symbol)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_tech = pool.submit(self.tech.analyze, symbol, self.s.timeframe, snap)
            f_news = pool.submit(self.news.analyze, symbol) if self.news else None
            tech = f_tech.result()
            news = f_news.result() if f_news else None

        acct = self.account({symbol: price})
        acct.buying_power = self.broker.buying_power(acct.equity, acct.exposure, symbol)
        portfolio = {
            "account_currency": self.s.account_currency,
            "equity": round(acct.equity, 2), "balance": round(acct.cash, 2),
            "open_positions": acct.open_positions, "trades_today": acct.trades_today,
            "desk_halted": acct.killed or self.risk.daily_loss_hit(acct),
        }
        decision = self.pm.decide(symbol, price, tech, news, portfolio, asdict(self.s.risk))

        # The auditor sees every proposal to open a position. Closing and holding never wait on it.
        review = verdict = None
        final = decision
        if self.auditor and decision and decision.action in ("LONG", "SHORT"):
            review = self.auditor.review(symbol, price, decision, tech, news, portfolio,
                                         self.j.recent_fills(10))
            if review is None:
                final = None
                verdict = Verdict(False, "auditor unavailable - not opening")
            elif review.verdict == "REJECT":
                final = None
                verdict = Verdict(False, "auditor rejected: " + "; ".join(review.concerns[:3]))
            else:
                # the auditor can only lower confidence, never raise it
                conf = min(decision.confidence, max(0.0, review.adjusted_confidence))
                final = decision.model_copy(update={"confidence": conf})
        if verdict is None:  # the auditor didn't block it: the risk manager has the last word
            verdict = self.risk.review(final, symbol, price, acct, conv)
        self.j.log_decision(symbol, price, tech, news, decision, verdict, review)
        log.info("%s %s -> %s", symbol, decision.action if decision else "NONE", verdict.reason)
        decision = final

        if verdict.approved and verdict.side in ("long", "short"):
            self._enter(symbol, verdict.side, verdict.qty, price, conv, verdict.stop, verdict.target,
                        f"team (conf {decision.confidence:.2f})")
        elif verdict.approved and verdict.side == "close":
            self._exit(symbol, price, "team decision")
        elif decision and decision.action == "HOLD" and symbol in acct.open_positions:
            pos = acct.open_positions[symbol]
            if self.risk.tighter_stop(pos, decision.stop_loss, price):
                if self.broker.update_stop(symbol, pos, decision.stop_loss):
                    self.j.set_stop(symbol, decision.stop_loss)
                    log.info("%s stop moved %.5f -> %.5f", symbol, pos["stop"], decision.stop_loss)
        return {"symbol": symbol, "price": price, "decision": decision, "verdict": verdict}

    def cycle(self) -> list[dict]:
        self.guard()
        results = []
        for sym in self.s.symbols:
            try:
                r = self.analyze(sym)
                if r:
                    results.append(r)
            except Exception as e:  # one bad symbol must not stop the desk
                log.exception("cycle failed for %s: %s", sym, e)
        self.j.log_equity(self.account().equity)
        return results

    # ---------- auditor's report ----------
    def audit(self, start: str, end: str):
        if not self.auditor:
            raise ValueError("the auditor is disabled (AUDIT_ENABLED=false)")
        stats, report, path = run_audit(self.s, self.j, self.auditor, start, end)
        if report and report.should_pause and self.s.auditor_can_halt:
            self.s.kill_file.write_text("auditor recommended a pause")
            log.warning("auditor switched the kill switch ON")
        return stats, report, path

    def daily_audit(self) -> None:
        """Once per UTC day, audit the previous day the desk was running."""
        if not self.auditor:
            return
        last = self.j.get("last_audit_day")
        if last == today():
            return
        self.j.set("last_audit_day", today())
        if last:
            try:
                self.audit(*day_bounds(last))
            except Exception as e:
                log.exception("daily audit failed: %s", e)

    def flatten(self, reason="manual flatten") -> None:
        self._reconcile()
        for sym in list(self.j.positions()):
            self._exit(sym, self.data.price(sym), reason)

    def run_forever(self) -> None:
        log.info("desk started: market=%s mode=%s symbols=%s", self.s.market, self.s.mode, self.s.symbols)
        next_cycle = 0.0
        while True:
            try:
                if time.time() >= next_cycle:
                    self.daily_audit()
                    self.cycle()
                    next_cycle = time.time() + self.s.cycle_minutes * 60
                else:
                    self.guard()
            except Exception as e:
                log.exception("loop error: %s", e)
            time.sleep(self.s.guard_seconds)
