"""Public market inputs for the three BTCUSDT oscillators."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from math import fsum

import requests

from .bitget import fetch_growth, growth_momentum
from .bybit_retest import load_retest_history
from .retest import RetestSettings
from .validation import numeric_rows

@dataclass(frozen=True)
class Signals:
    sample: datetime
    book_time: datetime | None
    loan: float | None
    bid_share: float | None
    retest: int | None

    loan_time: datetime | None = None

    def side(self, now: datetime) -> str | None:
        if not (self.sample <= now < self.sample + timedelta(minutes=5)):
            return None
        book = _direction(self.bid_share) if fresh(self.book_time, now) else 0
        loan = _direction(self.loan) if fresh(self.loan_time, now) else 0
        direction = book or loan
        # An either-mode retest supports both sides and cannot resolve a tie.
        if not direction or book * loan < 0:
            return None
        return "Buy" if direction == 1 else "Sell"


def fresh(receipt: datetime | None, now: datetime) -> bool:
    return receipt is not None and timedelta() <= now - receipt <= timedelta(minutes=10)


def _direction(rate: float | None) -> int:
    if rate is None:
        return 0
    return int(rate >= 60) - int(rate <= 40)



def book_share(book: dict) -> float:
    bids, asks = (numeric_rows(book[key], 2) for key in ("b", "a"))
    if not bids or not asks or max(p for p, _ in bids) >= min(p for p, _ in asks):
        raise ValueError("Empty or crossed Bybit book")
    if any(min(level) <= 0 for level in bids + asks):
        raise ValueError("Invalid book level")
    bid = fsum(price * size for price, size in bids)
    ask = fsum(price * size for price, size in asks)
    return 100 * bid / (bid + ask)


def margin_reading(points, received, root):
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(root / "margin.sqlite")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS latest "
                   "(id INTEGER PRIMARY KEY, observed REAL, received REAL, score REAL)")
        if points and points[-1].timestamp <= received:
            score = growth_momentum(points, period="24h")[-1]
            db.execute("INSERT INTO latest VALUES (1, ?, ?, ?) "
                       "ON CONFLICT(id) DO UPDATE SET observed=excluded.observed, "
                       "received=excluded.received, score=excluded.score "
                       "WHERE excluded.observed > latest.observed",
                       (points[-1].timestamp.timestamp(), received.timestamp(), score))
        row = db.execute("SELECT score, received FROM latest").fetchone()
    if row:
        return row[0], datetime.fromtimestamp(row[1], UTC)
    return None, None


def snapshot(session: requests.Session, root: Path | None = None) -> Signals:
    symbol = "BTCUSDT"
    if root is None:
        root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "poopreal"
    try:
        points = fetch_growth("BTC", period="24h")
    except (requests.RequestException, ValueError, TypeError, OverflowError, OSError):
        points = ()
    now = datetime.now(UTC)
    loan, loan_time = margin_reading(points, now, root)
    settings = RetestSettings()
    sample = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    retest = None
    try:
        history = load_retest_history(session, now, now, settings=settings, symbol=symbol)
    except (requests.RequestException, ValueError, TypeError, KeyError, OverflowError, OSError):
        pass
    else:
        for assessment in history.assess(lookback=settings.lookback):
            if assessment.sample.time == sample and assessment.levels is not None:
                retest = 2 if assessment.touches_low or assessment.touches_high else 0
    bid_share = book_time = None
    try:
        response = session.get(
            "https://api.bybit.com/v5/market/orderbook",
            params={"category": "linear", "symbol": symbol, "limit": 50},
            timeout=10,
        )
        response.raise_for_status()
        payload = response.json()
        if payload["retCode"] != 0 or payload["result"]["s"] != symbol:
            raise ValueError(f"Bybit {symbol} book unavailable")
        book = payload["result"]
        received = datetime.now(UTC)
        observed = datetime.fromtimestamp(int(book["ts"]) / 1000, UTC)
        if timedelta() <= received - observed <= timedelta(seconds=10):
            bid_share = book_share(book)
            book_time = received
    except (requests.RequestException, ValueError, TypeError, KeyError, OverflowError, OSError):
        pass
    return Signals(sample, book_time, loan, bid_share, retest, loan_time)
