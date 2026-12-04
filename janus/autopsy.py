"""AUTOPSY: markouts, fill intensity, adverse selection, bounded size, fees and reports.

AUTOPSY never signs. Markouts only evaluate past fills with marks already observed;
they feed later decisions, never the decision that made the fill.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from .config import Config
from .models import BUY, SELL, SIDES, TRADE_VERDICTS, FillView, sign
from .scoring import DAY_MS, day_stats, volumes

HORIZONS = (5, 15, 30, 60)


@dataclass
class TradeSummary:
    prints: int
    notional: Decimal
    orders: dict[str, int]  # Taker orders by where JANUS stood (its best verdict among the prints).

    def line(self) -> str:
        total = sum(self.orders.values())
        return (f"{self.prints} prints, {total} taker orders, {self.notional:.2f} USDC ("
                + ", ".join(f"{v} {self.orders.get(v, 0)}" for v in TRADE_VERDICTS) + ")")


def trade_summary(journal: Any, start_ms: int, end_ms: int) -> TradeSummary:
    """Venue-wide public prints in a window. Prints that share a time and taker side are one
    taker order (one market order sweeping several levels)."""
    rows = journal.rows("SELECT at_ms, taker_side, price, quantity, verdict FROM trades "
                        "WHERE at_ms >= ? AND at_ms < ?", (start_ms, end_ms))
    rank = {v: i for i, v in enumerate(TRADE_VERDICTS)}
    best: dict[tuple[int, str], str] = {}
    notional = Decimal(0)
    for at_ms, side, price, quantity, verdict in rows:
        notional += Decimal(price) * Decimal(quantity)
        key = (at_ms, side)
        if key not in best or rank.get(verdict, 99) < rank.get(best[key], 99):
            best[key] = verdict
    orders: dict[str, int] = {}
    for verdict in best.values():
        orders[verdict] = orders.get(verdict, 0) + 1
    return TradeSummary(len(rows), notional, orders)


class Autopsy:
    def __init__(self, cfg: Config, journal: Any, echo: Any) -> None:
        self.cfg, self.journal, self.echo = cfg, journal, echo
        self.pending: list[tuple[FillView, set[int]]] = []
        self.recent: dict[str, deque[Decimal]] = {s: deque(maxlen=100) for s in SIDES}
        self.paused_until: dict[str, float] = {}
        self.quote_seconds = {s: 0.0 for s in SIDES}
        self.fill_counts = {s: 0 for s in SIDES}
        self.size_steps = 1
        self.size_changed_ms: int | None = None
        self.clean_since_change = 0

    # Fills and markouts --------------------------------------------------------------

    def on_fill(self, fill: FillView) -> None:
        if fill.kind != "fill":
            return
        self.pending.append((fill, set(HORIZONS)))
        self.fill_counts[fill.side] += 1

    def on_tick(self) -> int:
        """Record every markout whose mark is now known. Returns how many were recorded."""
        if not self.echo.marks:
            return 0
        newest = self.echo.marks[-1][0]
        recorded = 0
        keep = []
        for fill, left in self.pending:
            for horizon in sorted(left):
                due = fill.at_ms + horizon * 1000
                if newest < due:
                    break
                mark = self.echo.mark_at_or_after(due)
                if mark is None:
                    break
                bps = Decimal(sign(fill.side)) * (mark - fill.price) / fill.price * 10000
                self.journal.markout(fill.key, horizon, mark, bps)
                left.discard(horizon)
                recorded += 1
                if horizon == self.cfg.adaptive.markout_horizon_seconds and fill.role == "maker":
                    self.recent[fill.side].append(bps)
                    self.clean_since_change = self.clean_since_change + 1 if bps >= 0 else 0
            if left:
                keep.append((fill, left))
        self.pending = keep
        return recorded

    def side_adjustments(self, now_mono: float) -> tuple[dict[str, int], set[str]]:
        """Extra ticks for adverse sides and sides paused after sustained adverse markouts."""
        a = self.cfg.adaptive
        ticks: dict[str, int] = {}
        paused: set[str] = set()
        for side in SIDES:
            if self.paused_until.get(side, 0) > now_mono:
                paused.add(side)
            window = list(self.recent[side])[-a.min_fills:]
            if len(window) < a.min_fills:
                continue
            average = sum(window, Decimal(0)) / len(window)
            if average < a.adverse_markout_bps:
                ticks[side] = a.adverse_widen_ticks
                if average < 2 * a.adverse_markout_bps and side not in paused:
                    self.paused_until[side] = now_mono + a.adverse_pause_seconds
                    paused.add(side)
        return ticks, paused

    def on_quote_time(self, ts_ms: int, side: str, seconds: float, at_top: bool) -> None:
        self.quote_seconds[side] += seconds
        self.journal.quoting(ts_ms, side, seconds, at_top)

    def fill_intensity(self) -> dict[str, float | None]:
        """Fills per minute of quoting, per side (this process lifetime)."""
        return {s: (self.fill_counts[s] / (self.quote_seconds[s] / 60)
                    if self.quote_seconds[s] >= 60 else None) for s in SIDES}

    def size(self, now_ms: int, stopped_today: bool, adverse: bool) -> int:
        """Bounded adaptive size: 1..max_size_steps, up at most once an hour, down at once."""
        a = self.cfg.adaptive
        if not a.enabled:
            return self.cfg.quote.size_steps
        if stopped_today or adverse:
            if self.size_steps != 1:
                self.size_steps, self.size_changed_ms = 1, now_ms
            self.clean_since_change = 0
            return self.size_steps
        hour_ok = self.size_changed_ms is None or now_ms - self.size_changed_ms >= 3_600_000
        if hour_ok and self.clean_since_change >= a.min_fills and self.size_steps < a.max_size_steps:
            self.size_steps += 1
            self.size_changed_ms = now_ms
            self.clean_since_change = 0
        return self.size_steps


# Fee comparison ----------------------------------------------------------------------


@dataclass
class FeeComparison:
    actual: Decimal
    fixed: Decimal
    pnl: Decimal
    fills: int
    note: str = ("PNL counterfactual is an estimate: base rate on each profitable closing fill "
                 "(average-cost), plus the taker surcharge on taker closes. Confirm against "
                 "charges observed in PNL mode.")


def compare_fees(rows: list[tuple[str, str, str, str, str]], fees: dict[str, Decimal]) -> FeeComparison:
    """rows: (side, role, price, quantity, fee) in time order."""
    maker = fees.get("fixed_maker_rate", Decimal("0.00003"))
    taker = fees.get("fixed_taker_rate", Decimal("0.00012"))
    base = fees.get("pnl_base_rate", Decimal("0.02"))
    surcharge = fees.get("pnl_taker_surcharge_rate", Decimal("0.04"))
    position, average = Decimal(0), Decimal(0)
    actual = fixed = pnl = Decimal(0)
    for side, role, price_s, qty_s, fee_s in rows:
        price, qty = Decimal(price_s), Decimal(qty_s)
        actual += Decimal(fee_s)
        fixed += price * qty * (maker if role == "maker" else taker)
        signed = qty if side == BUY else -qty
        if position == 0 or (position > 0) == (signed > 0):
            total = position + signed
            average = (average * abs(position) + price * qty) / abs(total)
            position = total
            continue
        closed = min(qty, abs(position))
        profit = closed * (price - average) * (1 if position > 0 else -1)
        if profit > 0:
            pnl += profit * (base + (surcharge if role == "taker" else 0))
        position += signed
        if position == 0:
            average = Decimal(0)
        elif (position > 0) == (signed > 0):
            average = price  # Flipped: the remainder opened at this price.
    return FeeComparison(actual, fixed, pnl, len(rows))


# Report (P2) --------------------------------------------------------------------------


def _pct(values: list[float], q: float) -> str:
    if not values:
        return "n/a"
    ordered = sorted(values)
    return f"{ordered[min(len(ordered) - 1, int(q * len(ordered)))]:.0f}"


def build_report(journal: Any, day_ms: int, fees: dict[str, Decimal] | None = None) -> str:
    end = day_ms + DAY_MS
    day = datetime.fromtimestamp(day_ms / 1000, timezone.utc).strftime("%Y-%m-%d")
    stats = day_stats(journal.boundaries(day_ms, end), day_ms)
    fills = journal.rows("SELECT side, role, price, quantity, fee FROM fills WHERE at_ms >= ? AND "
                         "at_ms < ? ORDER BY at_ms", (day_ms, end))
    vol = volumes([(r[1], r[2], r[3]) for r in fills])
    fee = compare_fees(fills, fees or {})
    requests = journal.rows("SELECT kind, status, reason, rtt_ms FROM requests WHERE ts_ms >= ? "
                            "AND ts_ms < ?", (day_ms, end))
    outcomes: dict[str, int] = {}
    rtts = [float(r[3]) for r in requests if r[3] is not None and r[1] == "accepted"]
    for kind, status, reason, _ in requests:
        key = f"{kind} {status}" + (f" ({reason})" if reason else "")
        outcomes[key] = outcomes.get(key, 0) + 1
    market = journal.rows("SELECT mark, bid, ask, mark_age_s, response_age_s, lp_refresh, ts_ms "
                          "FROM market WHERE ts_ms >= ? AND ts_ms < ? ORDER BY ts_ms", (day_ms, end))
    mark_mid, spreads, ages, refresh_times = [], [], [], []
    for mark, bid, ask, mark_age, _, refresh, ts in market:
        if mark and bid and ask:
            mid = (Decimal(bid) + Decimal(ask)) / 2
            mark_mid.append(float((Decimal(mark) - mid) / mid * 10000))
            spreads.append(float((Decimal(ask) - Decimal(bid)) / mid * 10000))
        if mark_age is not None:
            ages.append(float(mark_age))
        if refresh:
            refresh_times.append(ts)
    intervals = [(b - a) / 1000 for a, b in zip(refresh_times, refresh_times[1:])]
    markouts = journal.rows("SELECT m.horizon_s, m.bps FROM markouts m JOIN fills f ON "
                            "f.fill_key = m.fill_key WHERE f.at_ms >= ? AND f.at_ms < ?", (day_ms, end))
    by_h: dict[int, list[float]] = {}
    for horizon, bps in markouts:
        by_h.setdefault(horizon, []).append(float(bps))
    events = journal.rows("SELECT kind, COUNT(*) FROM events WHERE ts_ms >= ? AND ts_ms < ? "
                          "GROUP BY kind", (day_ms, end))
    flows = journal.rows("SELECT ts_ms, amount, note FROM flows WHERE ts_ms >= ? AND ts_ms < ?",
                         (day_ms, end))
    quoting = journal.rows("SELECT side, SUM(seconds), SUM(at_top * seconds) FROM quoting WHERE "
                           "ts_ms >= ? AND ts_ms < ? GROUP BY side", (day_ms, end))
    trades = trade_summary(journal, day_ms, end)

    def num(value: Decimal | None, places: int = 6) -> str:
        return "n/a" if value is None else f"{value:.{places}f}"

    lines = [
        f"# JANUS testnet analysis, {day} (UTC)", "",
        "Local measurements from the JANUS journal on the FairVenue TS2 season 2 TESTNET "
        "(mock tokens). Estimates only, not an official score. No credentials or account "
        "identifiers are included.", "",
        "## Scoring estimate", "",
        f"- Boundary stamps: {stats.stamps} of 25, hourly returns: {len(stats.returns)} of 24",
        f"- Day PnL (excluding external flows): {num(stats.pnl, 4)} USDC",
        f"- Sharpe (population / sample): {num(stats.sharpe_pop, 3)} / {num(stats.sharpe_sample, 3)}",
        f"- Non-zero variance: {stats.nonzero_variance}. Eligible for a volume prize (PnL > 0, "
        f"Sharpe > 1): {stats.eligible_volume_prize}. For top PnL (Sharpe > 2): "
        f"{stats.eligible_pnl_prize}",
        f"- Maker volume: {vol['maker']:.2f} USDC, taker volume: {vol['taker']:.2f} USDC, "
        f"fills: {len(fills)}",
        f"- External flows detected: {len(flows)}" + "".join(
            f"\n  - {datetime.fromtimestamp(ts / 1000, timezone.utc):%H:%M:%S} {amount} ({note})"
            for ts, amount, note in flows), "",
        "## Fees: actual vs counterfactual", "",
        f"- Charged: {fee.actual:.6f} USDC. FIXED estimate: {fee.fixed:.6f}. PNL estimate: "
        f"{fee.pnl:.6f}.", f"- {fee.note}", "",
        "## Microstructure", "",
        f"- Market samples: {len(market)}. Mark minus mid (bps) p10/p50/p90: "
        f"{_pct(mark_mid, 0.1)}/{_pct(mark_mid, 0.5)}/{_pct(mark_mid, 0.9)}",
        f"- Book spread (bps) p10/p50/p90: {_pct(spreads, 0.1)}/{_pct(spreads, 0.5)}/"
        f"{_pct(spreads, 0.9)}",
        f"- Mark data age (s) p50/p90/max: {_pct(ages, 0.5)}/{_pct(ages, 0.9)}/"
        f"{max(ages) if ages else 'n/a'}",
        f"- LP ladder refreshes observed: {len(refresh_times)}; interval (s) p50/p90: "
        f"{_pct(intervals, 0.5)}/{_pct(intervals, 0.9)}",
        "- Quoting time per side (s, at top of book): " + ", ".join(
            f"{side} {total:.0f} ({top or 0:.0f})" for side, total, top in quoting), "",
        "## Public trades (venue-wide)", "",
        f"- {trades.line()}",
        "- Per taker order, where JANUS stood on the maker side: `reached` (its order was at or "
        "inside the taker's price), `behind` (the taker filled at better prices), `no_quote`, "
        "`blind` (JANUS was not reading the market), `not_running`. Judged from JANUS's own "
        "order state, which lags the book by up to one signed round trip.", "",
        "## Markouts (signed bps, positive = favourable)", "",
        *[f"- {h}s: n={len(v)}, mean {statistics.fmean(v):.2f}, median {statistics.median(v):.2f}"
          for h, v in sorted(by_h.items())], "",
        "## Execution reliability", "",
        f"- Signed requests: {len(requests)}. Accepted RTT (ms) p50/p90/max: {_pct(rtts, 0.5)}/"
        f"{_pct(rtts, 0.9)}/{max(rtts) if rtts else 'n/a'} (FairLag is 100 ms)",
        *[f"- {key}: {count}" for key, count in sorted(outcomes.items())],
        *[f"- event {kind}: {count}" for kind, count in events], "",
        "## Notes", "",
        "- Official hourly sampling is not published (see issue #8). These returns use the first "
        "equity sample after each UTC hour, rejected if more than 5 minutes late.",
        "- `accepted` is a journaled receipt, not a fill. Fills come from the signed account view "
        "(latest 64 rows); gaps are logged as `fill_history_gap` events.",
        "- Season 2 proves fills. Cancels, kill-all and the dead man's switch are enforced by the "
        "operator's matching engine, not by the proof.",
    ]
    return "\n".join(lines) + "\n"
