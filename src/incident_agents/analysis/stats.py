"""Small, dependency-free statistics for baseline comparison and trends."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

Points = list[tuple[float, float]]


def window(points: Points, start: datetime, end: datetime) -> list[float]:
    s, e = start.timestamp(), end.timestamp()
    return [v for t, v in points if s <= t <= e and not math.isnan(v)]


def mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[idx]


def slope_per_minute(points: Points) -> float:
    """Least-squares slope (value units per minute)."""
    if len(points) < 3:
        return 0.0
    xs = [t / 60.0 for t, _ in points]
    ys = [v for _, v in points]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    den = sum((x - mx) ** 2 for x in xs)
    if den == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / den


@dataclass
class Comparison:
    baseline: float | None
    current: float | None
    peak: float | None
    recent: float | None

    @property
    def ratio(self) -> float | None:
        if self.baseline is None or self.current is None:
            return None
        return self.current / max(self.baseline, 1e-9)

    def as_dict(self, digits: int = 4) -> dict[str, float | None]:
        r = lambda v: None if v is None else round(v, digits)  # noqa: E731
        return {"baseline": r(self.baseline), "current": r(self.current), "peak": r(self.peak), "recent": r(self.recent)}


def compare(points: Points, baseline: tuple[datetime, datetime], current: tuple[datetime, datetime]) -> Comparison:
    base = window(points, *baseline)
    cur = window(points, *current)
    recent = cur[-4:] if cur else []  # last minute at a 15 s step
    return Comparison(baseline=mean(base), current=mean(cur), peak=max(cur) if cur else None, recent=mean(recent))


def first_crossing(points: Points, threshold: float, after: datetime) -> float | None:
    """Timestamp at which the series first exceeded `threshold` after `after`."""
    for t, v in points:
        if t >= after.timestamp() and v > threshold:
            return t
    return None
