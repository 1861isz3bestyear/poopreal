# Copyright 2026 anchored-vwam-backtest contributors
"""Evaluate spot opening prices against completed hourly extremes."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from collections.abc import Iterator


@dataclass(frozen=True)
class RetestSettings:
    lookback: int = 5
    interval: Literal["1m", "5m"] = "5m"


HOUR = timedelta(hours=1)


@dataclass(frozen=True, kw_only=True)
class SpotBar:
    """A verified spot kline with its opening timestamp."""

    time: datetime
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True, kw_only=True)
class HourlyLevels:
    """The most recent candles setting the active high and low."""

    peak: SpotBar
    trough: SpotBar


@dataclass(frozen=True, kw_only=True)
class RetestHistory:
    """Spot bars and opening samples available within one decision window."""

    hourly: tuple[SpotBar, ...] = ()
    samples: tuple[SpotBar, ...] = ()

    def assess(self, *, lookback: int) -> Iterator[RetestAssessment]:
        """Match each opening sample to its completed hourly window.

        Yields:
            Chronological assessments, including samples missing their warmup.

        """
        levels = dict(_hourly_windows(self.hourly, lookback=lookback))
        for sample in self.samples:
            hour = sample.time.replace(minute=0, second=0, microsecond=0)
            yield RetestAssessment(sample=sample, levels=levels.get(hour))


@dataclass(frozen=True, kw_only=True)
class RetestAssessment:
    """A sampled quote and the extremes available when it opened."""

    sample: SpotBar
    levels: HourlyLevels | None

    @property
    def touches_high(self) -> bool:
        """Whether the opening spot quote reaches the available high."""
        return self.levels is not None and self.sample.open >= self.levels.peak.high

    @property
    def touches_low(self) -> bool:
        """Whether the opening spot quote reaches the available low."""
        return self.levels is not None and self.sample.open <= self.levels.trough.low


def _hourly_windows(
    bars: tuple[SpotBar, ...], *, lookback: int
) -> Iterator[tuple[datetime, HourlyLevels]]:
    window: deque[SpotBar] = deque(maxlen=lookback)
    for bar in bars:
        if window and bar.time - window[-1].time != HOUR:
            window.clear()
        window.append(bar)
        if len(window) == lookback:
            yield (
                bar.time + HOUR,
                HourlyLevels(
                    peak=max(reversed(window), key=lambda item: item.high),
                    trough=min(reversed(window), key=lambda item: item.low),
                ),
            )
