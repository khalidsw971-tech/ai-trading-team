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
            technical TEXT, news TEXT, decision TEXT, verdict TEXT);
        CREATE TABLE IF NOT EXISTS fills(
            id INTEGER PRIMARY KEY, ts TEXT, day TEXT, symbol TEXT, side TEXT,
            qty REAL, price REAL, fee REAL, reason TEXT, pnl REAL);
        CREATE TABLE IF NOT EXISTS positions(
            symbol TEXT PRIMARY KEY, side TEXT, qty REAL, entry REAL, stop REAL, target REAL,
            fee REAL, ref TEXT, opened TEXT);
        CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS equity(ts TEXT, equity REAL);
        """)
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
    def log_decision(self, symbol, price, technical, news, decision, verdict):
        dump = lambda x: json.dumps(x.model_dump() if hasattr(x, "model_dump") else x,
                                    ensure_ascii=False, default=str)
        self.db.execute("INSERT INTO decisions(ts,symbol,price,technical,news,decision,verdict)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (now(), symbol, price, dump(technical), dump(news), dump(decision),
                         dump(verdict.__dict__ if verdict else None)))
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

    def realized_pnl(self) -> float:
        return self.db.execute("SELECT COALESCE(SUM(pnl),0) s FROM fills").fetchone()["s"]
