"""Durable decisions and exchange ownership for the live trader."""

import fcntl
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from .client import PendingEntry


@contextmanager
def trading_journal(directory: Path, fingerprint: str):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / "instance.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another poopreal trader holds the instance lock") from exc
        with closing(sqlite3.connect(directory / "trades.sqlite")) as db:
            yield Journal(db, fingerprint)


class Journal:
    def __init__(self, db, fingerprint):
        self.db = db
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS config (fingerprint TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS decisions (
                candle TEXT PRIMARY KEY, signal TEXT NOT NULL, symbol TEXT,
                intent TEXT, phase TEXT NOT NULL CHECK(phase IN
                ('skipped','pending','owned','closed')))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_entry
                ON decisions ((1)) WHERE phase IN ('pending','owned')""")
            previous = db.execute("SELECT fingerprint FROM config").fetchone()
            if previous is None:
                db.execute("INSERT INTO config VALUES (?)", (fingerprint,))
            elif previous[0] != fingerprint:
                raise ValueError(
                    "Account or settings differ from the live trading journal"
                )

    def processed(self, candle):
        return (
            self.db.execute(
                "SELECT 1 FROM decisions WHERE candle=?", (candle,)
            ).fetchone()
            is not None
        )

    def entered(self):
        return (
            self.db.execute(
                "SELECT 1 FROM decisions WHERE intent IS NOT NULL AND phase != 'skipped' LIMIT 1"
            ).fetchone()
            is not None
        )

    def record(self, candle, signal, symbol, entry=None):
        with self.db:
            self.db.execute(
                "INSERT INTO decisions VALUES (?,?,?,?,?)",
                (
                    candle,
                    json.dumps(asdict(signal), default=str),
                    symbol,
                    json.dumps(asdict(entry), default=str) if entry else None,
                    "pending" if entry else "skipped",
                ),
            )

    def active(self):
        row = self.db.execute(
            "SELECT candle,symbol,intent,phase FROM decisions WHERE phase IN ('pending','owned')"
        ).fetchone()
        if row is None:
            return None
        candle, symbol, content, phase = row
        values = json.loads(content)
        for key in ("quantity", "stop", "target"):
            amount = Decimal(values[key])
            if not amount.is_finite() or amount <= 0:
                raise ValueError("Invalid journal entry amount")
            values[key] = amount
        if values["side"] not in ("Buy", "Sell") or not values["link"]:
            raise ValueError("Invalid journal order identity")
        return candle, symbol, PendingEntry(**values), phase

    def transition(self, candle, phase):
        with self.db:
            self.db.execute(
                "UPDATE decisions SET phase=? WHERE candle=?", (phase, candle)
            )
