"""Local scoring estimates: UTC boundaries, external flows, hourly returns, Sharpe.

Never an official rank. Missing boundary stamps are never invented.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .models import AccountState

HOUR_MS = 3_600_000
DAY_MS = 86_400_000
MAX_STAMP_LAG_MS = 300_000  # A stamp later than 5 minutes after its boundary is not valid.
ANNUALIZE = Decimal(8760).sqrt()


def hour_start(ms: int) -> int:
    return ms - ms % HOUR_MS


def day_start(ms: int) -> int:
    return ms - ms % DAY_MS


def seconds_to_hour_end(ms: int) -> float:
    return (hour_start(ms) + HOUR_MS - ms) / 1000


def seconds_to_day_end(ms: int) -> float:
    return (day_start(ms) + DAY_MS - ms) / 1000


def external_flow(prev: AccountState, cur: AccountState, new_fills: int, fees: Decimal,
                  tolerance: Decimal) -> Decimal:
    """Wallet change not explained by trading, beyond ``tolerance`` (else 0).

    With no new fills, realized PnL cannot move, so any wallet move except funding is
    external (this catches a balance reset that also zeroes realized PnL).
    """
    d_wallet = cur.wallet - prev.wallet
    d_funding = cur.funding_paid - prev.funding_paid
    explained = -d_funding
    if new_fills:
        explained += (cur.realized_pnl - prev.realized_pnl) - fees
    flow = d_wallet - explained
    return flow if abs(flow) > tolerance else Decimal(0)


class Scorebook:
    """Tracks equity, flows and boundary stamps; gives hour/day open equity for stops."""

    def __init__(self, journal: Any, tolerance: Decimal) -> None:
        self.journal, self.tolerance = journal, tolerance
        self.prev: AccountState | None = None
        self.flow_since_stamp = Decimal(0)
        self.last_stamp_hour: int | None = None
        self.hour_open: Decimal | None = None
        self.day_open: Decimal | None = None
        self.day_key: int | None = None
        self.hour_key: int | None = None
        self.last_equity: Decimal | None = None

    def on_account(self, acct: AccountState, mark: Decimal | None, new_fills: int,
                   new_fee_total: Decimal, now_ms: int) -> dict[str, Any]:
        events: dict[str, Any] = {}
        equity = acct.equity(mark)
        if self.prev is not None and acct.funded:
            flow = external_flow(self.prev, acct, new_fills, new_fee_total, self.tolerance)
            if flow:
                self.journal.flow(now_ms, flow, "unexplained wallet change (reset or top-up)")
                self.flow_since_stamp += flow
                # Stops are measured on trading results, so move the baselines with the flow.
                if self.hour_open is not None:
                    self.hour_open += flow
                if self.day_open is not None:
                    self.day_open += flow
                events["flow"] = flow
        self.prev = acct
        if not acct.funded:
            return events
        self.last_equity = equity
        self.journal.equity(now_ms, equity, acct.wallet, acct.position, mark, acct.realized_pnl,
                            acct.funding_paid)
        hour = hour_start(now_ms)
        if hour != self.hour_key:
            self.hour_key, self.hour_open = hour, equity
            events["new_hour"] = hour
        if day_start(now_ms) != self.day_key:
            self.day_key, self.day_open = day_start(now_ms), equity
            events["new_day"] = self.day_key
        if hour != self.last_stamp_hour:
            if now_ms - hour <= MAX_STAMP_LAG_MS:
                self.journal.boundary(hour, now_ms, equity, self.flow_since_stamp)
                events["stamp"] = hour
            self.flow_since_stamp = Decimal(0)
            self.last_stamp_hour = hour
        return events

    def hour_pnl(self) -> Decimal | None:
        if self.last_equity is None or self.hour_open is None:
            return None
        return self.last_equity - self.hour_open

    def day_pnl(self) -> Decimal | None:
        if self.last_equity is None or self.day_open is None:
            return None
        return self.last_equity - self.day_open


@dataclass
class DayStats:
    day_ms: int
    stamps: int
    returns: list[Decimal]
    pnl: Decimal | None
    mean: Decimal | None
    stdev_pop: Decimal | None
    stdev_sample: Decimal | None
    sharpe_pop: Decimal | None
    sharpe_sample: Decimal | None
    complete: bool
    nonzero_variance: bool
    eligible_volume_prize: bool
    eligible_pnl_prize: bool


def sharpe(returns: list[Decimal]) -> tuple[Decimal | None, Decimal | None, Decimal | None,
                                             Decimal | None, Decimal | None]:
    """(mean, stdev_pop, stdev_sample, sharpe_pop, sharpe_sample); None where undefined."""
    if not returns:
        return None, None, None, None, None
    n = Decimal(len(returns))
    mean = sum(returns, Decimal(0)) / n
    squares = sum(((r - mean) ** 2 for r in returns), Decimal(0))
    pop = (squares / n).sqrt()
    sample = (squares / (n - 1)).sqrt() if len(returns) > 1 else None
    sharpe_pop = mean / pop * ANNUALIZE if pop else None
    sharpe_sample = mean / sample * ANNUALIZE if sample else None
    return mean, pop, sample, sharpe_pop, sharpe_sample


def day_stats(boundaries: list[tuple[int, int, Decimal, Decimal]], day_ms: int) -> DayStats:
    """Stats for one UTC day from boundary stamps (hour_ms, sampled_ms, equity, flow)."""
    valid = {h: (e, f) for h, s, e, f in boundaries if s - h <= MAX_STAMP_LAG_MS}
    returns: list[Decimal] = []
    for k in range(24):
        h0, h1 = day_ms + k * HOUR_MS, day_ms + (k + 1) * HOUR_MS
        if h0 in valid and h1 in valid and valid[h0][0] != 0:
            e0, (e1, f1) = valid[h0][0], valid[h1]
            returns.append((e1 - e0 - f1) / e0)
    start, end = valid.get(day_ms), valid.get(day_ms + DAY_MS)
    pnl = None
    if start and end:
        flows = sum((valid[h][1] for h in valid if day_ms < h <= day_ms + DAY_MS), Decimal(0))
        pnl = end[0] - start[0] - flows
    mean, pop, sample, s_pop, s_sample = sharpe(returns)
    complete = len(returns) == 24
    nonzero = bool(pop)
    lowest = min((s for s in (s_pop, s_sample) if s is not None), default=None)
    positive = pnl is not None and pnl > 0
    return DayStats(day_ms, len([h for h in valid if day_ms <= h <= day_ms + DAY_MS]), returns,
                    pnl, mean, pop, sample, s_pop, s_sample, complete, nonzero,
                    complete and nonzero and positive and lowest is not None and lowest > 1,
                    complete and nonzero and positive and lowest is not None and lowest > 2)


def volumes(fills: list[tuple[Any, ...]]) -> dict[str, Decimal]:
    """Maker and taker filled notional from (role, price, quantity) rows, by exchange role."""
    out = {"maker": Decimal(0), "taker": Decimal(0)}
    for role, price, quantity in fills:
        if role in out:
            out[role] += Decimal(price) * Decimal(quantity)
    return out
