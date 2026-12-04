"""Causal entry checks on closed five-minute bars in the quote currency."""

from dataclasses import dataclass
from math import sqrt
from statistics import fmean, median


@dataclass(frozen=True)
class EntryQuality:
    confirmed: bool
    rms: float
    last_move: float

    @classmethod
    def measure(cls, history, midpoint):
        closes = history[-33:]
        if len(closes) < 6 or min(closes) <= 0:
            return cls(False, 0.0, 0.0)
        returns = [b / a - 1 for a, b in zip(closes, closes[1:])]
        return cls(
            median(closes[-3:]) > median(closes[-6:-3]),
            sqrt(fmean(r * r for r in returns)),
            abs(midpoint / closes[-1] - 1),
        )

    @property
    def exposure_limit(self):
        return min(0.12, 0.001 / max(0.01, 2 * self.rms))

    def buy_rejection(self, target, cost, *, autonomous=False):
        if not self.confirmed or self.last_move > max(3 * self.rms, 2 * cost):
            return "confirmation"
        if not autonomous and target > self.exposure_limit:
            return "volatility_limit"
        return None
