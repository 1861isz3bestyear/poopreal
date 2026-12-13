"""Public market inputs for the three BTCUSDT oscillators."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from math import fsum

import requests

from .bitget import fetch_growth, growth_momentum
from .bybit_retest import load_retest_history
from .retest import RetestSettings
from .validation import numeric_rows

class ConfirmationRule(Enum):
    FLOW = "imbalance or margin-loan"
    EITHER = "retest + (imbalance or margin-loan)"


@dataclass(frozen=True)
class Signals:
    sample: datetime
    book_time: datetime
    loan: float | None
    bid_share: float
    retest: int | None

    def side(self, now: datetime, rule: ConfirmationRule = ConfirmationRule.EITHER) -> str | None:
        if not (self.sample <= now < self.sample + timedelta(minutes=5)):
            return None
        if not timedelta() <= now - self.book_time <= timedelta(seconds=600):
            return None
        book = _direction(self.bid_share)
        loan = _direction(self.loan)
        if book * loan < 0:
            return None
        direction = book or loan
        if not direction or (rule is not ConfirmationRule.FLOW and self.retest != direction):
            return None
        return "Buy" if direction == 1 else "Sell"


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


def snapshot(session: requests.Session) -> Signals:
    symbol = "BTCUSDT"
    try:
        points = fetch_growth("BTC", period="24h")
    except (requests.RequestException, ValueError, TypeError, OverflowError, OSError):
        points = ()
    now = datetime.now(UTC)
    loan = None
    if points and timedelta() <= now - points[-1].timestamp < timedelta(hours=2):
        loan = growth_momentum(points, period="24h")[-1]
    settings = RetestSettings()
    sample = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
    retest = None
    try:
        history = load_retest_history(session, now, now, settings=settings, symbol=symbol)
    except (requests.RequestException, ValueError, TypeError, KeyError, OverflowError, OSError):
        pass  # USDT uses flow alone; USDC requires a valid directional retest.
    else:
        for assessment in history.assess(lookback=settings.lookback):
            if assessment.sample.time == sample and assessment.levels is not None:
                retest = int(assessment.touches_low) - int(assessment.touches_high)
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
    return Signals(
        sample,
        datetime.fromtimestamp(int(book["ts"]) / 1000, UTC),
        loan,
        book_share(book),
        retest,
    )
