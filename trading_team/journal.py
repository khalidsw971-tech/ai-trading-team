"""SQLite journal: every report, decision, verdict and fill, plus the bot's position book."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class Journal:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS decisions(
            id INTEGER PRIMARY KEY, ts TEXT, symbol TEXT, price REAL,
            technical TEXT, news TEXT, decision TEXT, verdict TEXT, review TEXT);
        CREATE TABLE IF NOT EXISTS fills(
            id INTEGER PRIMARY KEY, ts TEXT, day TEXT, symbol TEXT, side TEXT,
            qty REAL, price REAL, fee REAL, reason TEXT, pnl REAL);
        CREATE TABLE IF NOT EXISTS positions(
            symbol TEXT PRIMARY KEY, side TEXT, qty REAL, entry REAL, stop REAL, target REAL,
            fee REAL, ref TEXT, opened TEXT);
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS equity(ts TEXT, equity REAL);
        CREATE TABLE IF NOT EXISTS audits(
            id INTEGER PRIMARY KEY, ts TEXT, period_start TEXT, period_end TEXT,
            stats TEXT, report TEXT);
        """)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(decisions)")}
        if "review" not in cols:  # journals created before the auditor joined
            self.db.execute("ALTER TABLE decisions ADD COLUMN review TEXT")
        self.db.commit()

    # ---- key/value state ----
    def get(self, k: str, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(row["v"]) if row else default

    def set(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v)))
        self.db.commit()

    # ---- positions ----
    def positions(self) -> dict:
        return {r["symbol"]: dict(r) for r in self.db.execute("SELECT * FROM positions")}

    def open_position(self, symbol, side, qty, entry, stop, target, fee=0.0, ref=None):
        """side is 'long' or 'short'; ref is the broker's trade id, if it has one."""
        self.db.execute("INSERT OR REPLACE INTO positions"
                        "(symbol,side,qty,entry,stop,target,fee,ref,opened) VALUES(?,?,?,?,?,?,?,?,?)",
                        (symbol, side, qty, entry, stop, target, fee, ref, now()))
        self.db.commit()

    def set_stop(self, symbol, stop):
        self.db.execute("UPDATE positions SET stop=? WHERE symbol=?", (stop, symbol))
        self.db.commit()

    def close_position(self, symbol):
        self.db.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
        self.db.commit()

    # ---- records ----
    def log_decision(self, symbol, price, technical, news, decision, verdict, review=None):
        dump = lambda x: json.dumps(x.model_dump() if hasattr(x, "model_dump") else x,
                                    ensure_ascii=False, default=str)
        self.db.execute("INSERT INTO decisions(ts,symbol,price,technical,news,decision,verdict,review)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (now(), symbol, price, dump(technical), dump(news), dump(decision),
                         dump(verdict.__dict__ if verdict else None), dump(review)))
        self.db.commit()

    def log_fill(self, symbol, side, qty, price, fee, reason, pnl=None):
        self.db.execute("INSERT INTO fills(ts,day,symbol,side,qty,price,fee,reason,pnl)"
                        " VALUES(?,?,?,?,?,?,?,?,?)",
                        (now(), today(), symbol, side, qty, price, fee, reason, pnl))
        self.db.commit()

    def log_equity(self, equity: float):
        self.db.execute("INSERT INTO equity VALUES(?,?)", (now(), equity))
        self.db.commit()

    def entries_today(self) -> int:
        return self.db.execute("SELECT COUNT(*) c FROM fills WHERE day=? AND side IN ('long','short')",
                               (today(),)).fetchone()["c"]

    def recent_fills(self, n=20):
        return [dict(r) for r in self.db.execute("SELECT * FROM fills ORDER BY id DESC LIMIT ?", (n,))]

    # ---- period queries for the auditor (ts are ISO-8601 UTC, so they sort as text) ----
    def _between(self, table, start, end, cols="*"):
        return [dict(r) for r in self.db.execute(
            f"SELECT {cols} FROM {table} WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end))]

    def decisions_between(self, start, end) -> list[dict]:
        rows = self._between("decisions", start, end)
        for r in rows:
            for k in ("technical", "news", "decision", "verdict", "review"):
                r[k] = json.loads(r[k]) if r.get(k) else None
        return rows

    def fills_between(self, start, end) -> list[dict]:
        return self._between("fills", start, end)

    def equity_between(self, start, end) -> list[dict]:
        return self._between("equity", start, end)

    def equity_before(self, ts) -> float | None:
        row = self.db.execute("SELECT equity FROM equity WHERE ts < ? ORDER BY ts DESC LIMIT 1",
                              (ts,)).fetchone()
        return row["equity"] if row else None

    def save_audit(self, start, end, stats, report) -> None:
        self.db.execute("INSERT INTO audits(ts,period_start,period_end,stats,report) VALUES(?,?,?,?,?)",
                        (now(), start, end, json.dumps(stats, ensure_ascii=False),
                         json.dumps(report.model_dump() if report else None, ensure_ascii=False)))
        self.db.commit()

    def realized_pnl(self) -> float:
        return self.db.execute("SELECT COALESCE(SUM(pnl),0) s FROM fills").fetchone()["s"]
