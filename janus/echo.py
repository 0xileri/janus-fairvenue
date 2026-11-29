"""ECHO: market state, freshness, external book, LP refresh and volatility.

Fair value is the mark. Mid and spread are only for logging and two-sidedness checks.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable

from .config import Config
from .models import BUY, SELL, AccountState, Level, MarketSnapshot


@dataclass
class Freshness:
    response_ok: bool
    mark_ok: bool
    account_ok: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.response_ok and self.mark_ok and self.account_ok


@dataclass
class OwnLevel:
    side: str
    price: Decimal
    remaining: Decimal


def external_levels(levels: list[Level], own: Iterable[OwnLevel], side: str) -> list[Level]:
    """Book levels with our own resting quantity removed (what other traders show)."""
    mine: dict[Decimal, Decimal] = {}
    for order in own:
        if order.side == side:
            mine[order.price] = mine.get(order.price, Decimal(0)) + order.remaining
    out = []
    for level in levels:
        left = level.quantity - mine.get(level.price, Decimal(0))
        if left > 0:
            out.append(Level(level.price, left))
    return out


class Echo:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.public: MarketSnapshot | None = None
        self.account: AccountState | None = None
        self.marks: deque[tuple[int, Decimal]] = deque()  # (server or wall ms, mark)
        self.prev_ext: tuple[tuple[Decimal, ...], tuple[Decimal, ...]] | None = None
        self.last_refresh_ms: int | None = None
        self.refresh_intervals_s: deque[float] = deque(maxlen=200)
        self.ext_bids: list[Level] = []
        self.ext_asks: list[Level] = []

    # Inputs ------------------------------------------------------------------------

    def latest(self) -> MarketSnapshot | None:
        """The most recently received market view (public poll or account read)."""
        candidates = [s for s in (self.public, self.account.market if self.account else None) if s]
        return max(candidates, key=lambda s: s.received_mono) if candidates else None

    def on_market(self, snap: MarketSnapshot, own: list[OwnLevel]) -> dict[str, Any]:
        if snap.source == "public":
            self.public = snap
        self._sample_mark(snap)
        return self.refresh_external(snap, own)

    def on_account(self, acct: AccountState, own: list[OwnLevel]) -> dict[str, Any]:
        self.account = acct
        self._sample_mark(acct.market)
        latest = self.latest()
        return self.refresh_external(latest, own) if latest else {}

    def refresh_external(self, snap: MarketSnapshot, own: list[OwnLevel]) -> dict[str, Any]:
        self.ext_bids = external_levels(snap.bids, own, BUY)
        self.ext_asks = external_levels(snap.asks, own, SELL)
        key = (tuple(l.price for l in self.ext_bids), tuple(l.price for l in self.ext_asks))
        refresh = False
        if self.prev_ext is not None:
            changed_bids = len(set(key[0]) - set(self.prev_ext[0]))
            changed_asks = len(set(key[1]) - set(self.prev_ext[1]))
            minimum = self.cfg.market.lp_refresh_min_levels
            refresh = changed_bids >= minimum or changed_asks >= minimum
        self.prev_ext = key
        now_ms = snap.server_time_ms or snap.received_wall_ms
        if refresh:
            if self.last_refresh_ms is not None:
                self.refresh_intervals_s.append((now_ms - self.last_refresh_ms) / 1000)
            self.last_refresh_ms = now_ms
        return {"lp_refresh": refresh, "ext_bid": self.ext_best_bid, "ext_ask": self.ext_best_ask}

    def _sample_mark(self, snap: MarketSnapshot) -> None:
        if snap.mark is None:
            return
        ts = snap.mark_observed_ms or snap.server_time_ms or snap.received_wall_ms
        if self.marks and ts <= self.marks[-1][0]:
            return
        self.marks.append((ts, snap.mark))
        horizon = max(self.cfg.flatten.vol_lookback_minutes, 2) * 60_000 + 120_000
        while self.marks and self.marks[0][0] < ts - horizon:
            self.marks.popleft()

    # Views -------------------------------------------------------------------------

    @property
    def ext_best_bid(self) -> Decimal | None:
        return self.ext_bids[0].price if self.ext_bids else None

    @property
    def ext_best_ask(self) -> Decimal | None:
        return self.ext_asks[0].price if self.ext_asks else None

    def freshness(self, now_mono: float, need_account: bool) -> Freshness:
        reasons: list[str] = []
        latest = self.latest()
        response_ok = latest is not None and latest.response_age_s(now_mono) <= float(
            self.cfg.market.response_stale_seconds)
        if not response_ok:
            reasons.append("response_stale")
        mark_ok = False
        if latest is not None and latest.mark is not None:
            age = latest.mark_age_s()
            mark_ok = (age is None or age <= float(self.cfg.market.mark_stale_seconds)) and (
                "mark_lagging" not in latest.admission_reasons)
        if not mark_ok:
            reasons.append("mark_stale")
        account_ok = True
        if need_account:
            limit = float(self.cfg.market.account_reconcile_seconds
                          + self.cfg.market.response_stale_seconds)
            account_ok = self.account is not None and (
                now_mono - self.account.received_mono) <= limit
            if not account_ok:
                reasons.append("account_stale")
        return Freshness(response_ok, mark_ok, account_ok, reasons)

    def clock_skew_s(self) -> float | None:
        latest = self.latest()
        if latest is None or latest.server_time_ms is None:
            return None
        return (latest.received_wall_ms - latest.server_time_ms) / 1000

    def sigma_per_sqrt_s(self, now_ms: int | None = None, min_samples: int = 20) -> Decimal | None:
        """Root-mean-square mark return per sqrt(second) over the lookback (zero-mean)."""
        samples = list(self.marks)
        if now_ms is not None:
            cutoff = now_ms - self.cfg.flatten.vol_lookback_minutes * 60_000
            samples = [s for s in samples if s[0] >= cutoff]
        if len(samples) < min_samples:
            return None
        total, count = Decimal(0), 0
        for (t0, m0), (t1, m1) in zip(samples, samples[1:]):
            dt = Decimal(t1 - t0) / 1000
            if dt <= 0 or m0 <= 0:
                continue
            r = (m1 - m0) / m0
            total += r * r / dt
            count += 1
        if count < min_samples - 1:
            return None
        return (total / count).sqrt()

    def mark_at_or_after(self, ts_ms: int) -> Decimal | None:
        for ts, mark in self.marks:
            if ts >= ts_ms:
                return mark
        return None

    def mark_vs_mid_bps(self) -> Decimal | None:
        latest = self.latest()
        if latest is None or latest.mark is None or latest.mid is None:
            return None
        return (latest.mark - latest.mid) / latest.mid * 10000
