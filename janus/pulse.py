"""PULSE: mark-anchored post-only quotes, inventory skew, exits and quote retention."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal

from .config import Config
from .echo import OwnLevel
from .models import (BUY, P_CANCEL, P_EMERGENCY, P_ENTRY, P_REDUCE, SELL, SIDES, WORKING, Intent,
                     OrderView, Quote, ceil_to, floor_to, opposite)

UNCONFIRMED_GRACE_S = 15.0  # A sent order not yet visible blocks its side for this long.


# Own order registry (duplicate prevention) ---------------------------------------------


@dataclass
class OwnOrder:
    order_id: str
    side: str
    price: Decimal
    quantity: Decimal
    remaining: Decimal
    reduce_only: bool
    placed_mono: float
    lifetime_s: float
    status: str = "sent"  # sent | pending | resting | partially_filled | cancel_sent
    seen: bool = False


@dataclass
class OwnOrders:
    orders: dict[str, OwnOrder] = field(default_factory=dict)
    unknown_pending: bool = False

    def add(self, order_id: str, quote: Quote, now_mono: float, lifetime_s: float) -> None:
        self.orders[order_id] = OwnOrder(order_id, quote.side, quote.price, quote.quantity,
                                         quote.quantity, quote.reduce_only, now_mono, lifetime_s)

    def cancel_sent(self, order_id: str) -> None:
        if order_id in self.orders:
            self.orders[order_id].status = "cancel_sent"

    def reconcile(self, view: list[OrderView], now_mono: float, lifetime_s: float) -> list[str]:
        """Match the account's latest orders. Terminal orders leave; unknown working ones join."""
        notes = []
        by_id = {order.order_id: order for order in view}
        for order_id, own in list(self.orders.items()):
            seen = by_id.get(order_id)
            if seen is None:
                if now_mono - own.placed_mono > own.lifetime_s + 30:
                    del self.orders[order_id]
                    notes.append(f"aged_out {order_id[:10]}")
                continue
            if seen.status in WORKING:
                own.seen = True
                if own.status != "cancel_sent":
                    own.status = seen.status
                if seen.remaining is not None:
                    own.remaining = seen.remaining
            else:
                del self.orders[order_id]
                notes.append(f"{seen.status} {order_id[:10]}")
        self.unknown_pending = False
        for seen in view:
            if seen.status not in WORKING or seen.order_id in self.orders:
                continue
            if seen.side is None or seen.price is None or seen.remaining is None:
                self.unknown_pending = True  # FairLag-held and not ours: wait.
                continue
            self.orders[seen.order_id] = OwnOrder(
                seen.order_id, seen.side, seen.price, seen.quantity or seen.remaining,
                seen.remaining, bool(seen.reduce_only), now_mono, lifetime_s, seen.status, True)
            notes.append(f"adopted {seen.order_id[:10]}")
        return notes

    def by_side(self, side: str) -> list[OwnOrder]:
        return [order for order in self.orders.values() if order.side == side]

    def own_levels(self) -> list[OwnLevel]:
        """Our orders the book can already show (seen in the account view)."""
        return [OwnLevel(o.side, o.price, o.remaining) for o in self.orders.values()
                if o.seen and o.status != "pending"]

    def working_entry_qty(self, side: str) -> Decimal:
        return sum((o.remaining for o in self.by_side(side) if not o.reduce_only),
                   Decimal(0))

    def any_working(self) -> bool:
        return bool(self.orders) or self.unknown_pending


# Quote computation -----------------------------------------------------------------------


@dataclass
class QuoteInputs:
    mark: Decimal | None
    ext_bid: Decimal | None
    ext_ask: Decimal | None
    best_bid: Decimal | None  # including our own orders
    best_ask: Decimal | None
    tick: Decimal
    step: Decimal
    position: Decimal
    mode: str = "normal"  # normal | reduce | flat
    size_steps: int = 1
    sigma_per_sqrt_s: Decimal | None = None
    working_buy: Decimal = Decimal(0)
    working_sell: Decimal = Decimal(0)
    adverse_ticks: dict[str, int] = field(default_factory=dict)
    paused_sides: set[str] = field(default_factory=set)


def entry_bound(cfg: Config, side: str, mark: Decimal, tick: Decimal,
                reservation: Decimal | None = None) -> Decimal:
    """Place cap for entries: at least N ticks off the mark (and off the skewed reservation).

    A bid stays strictly below both the mark and the reservation, an ask strictly above.
    """
    distance = cfg.quote.entry_min_mark_distance_ticks * tick
    if side == BUY:
        anchor = mark if reservation is None else min(mark, reservation)
        return floor_to(anchor - distance, tick)
    anchor = mark if reservation is None else max(mark, reservation)
    return ceil_to(anchor + distance, tick)


def exit_bound(cfg: Config, side: str, mark: Decimal, tick: Decimal) -> Decimal:
    """Most aggressive reduce-only exit price: up to max_through_mark_bps through the mark."""
    through = cfg.exit.max_through_mark_bps / Decimal(10000)
    return floor_to(mark * (1 + through), tick) if side == BUY else ceil_to(mark * (1 - through), tick)


def compute_quotes(cfg: Config, x: QuoteInputs) -> tuple[dict[str, Quote], list[str]]:
    notes: list[str] = []
    if x.mode == "flat":
        return {}, ["mode_flat"]
    if x.mark is None or x.ext_bid is None or x.ext_ask is None:
        return {}, ["book_empty_or_one_sided"]
    tick, step, q = x.tick, x.step, cfg.quote
    size = x.size_steps * step
    hard = cfg.inventory.hard_steps * step
    soft = cfg.inventory.soft_steps * step
    ratio = max(Decimal(-1), min(Decimal(1), x.position / hard))
    reservation = x.mark * (1 - q.inventory_skew_bps * ratio / Decimal(10000))
    heavy = BUY if x.position > 0 else SELL if x.position < 0 else None
    widen = math.ceil(q.heavy_widen_ticks_max * abs(ratio))
    tighten = math.floor(q.light_tighten_ticks_max * abs(ratio))

    def away(side: str) -> int:
        """Ticks to step back from the touch: heavy side and adverse sides further away."""
        ticks = x.adverse_ticks.get(side, 0)
        if heavy == side:
            ticks += widen
        elif heavy is not None:
            ticks -= tighten
        return ticks

    # Join the touch: improve the external best by improve_ticks. _entry_quote keeps it
    # strictly on the safe side of the mark (and of the skewed reservation).
    prices = {BUY: x.ext_bid + (q.improve_ticks - away(BUY)) * tick,
              SELL: x.ext_ask - (q.improve_ticks - away(SELL)) * tick}
    if x.sigma_per_sqrt_s is not None and q.vol_half_width_multiple:
        vol_half = q.vol_half_width_multiple * x.sigma_per_sqrt_s * Decimal(60).sqrt() * x.mark
        prices[BUY] = min(prices[BUY], floor_to(reservation - vol_half, tick))
        prices[SELL] = max(prices[SELL], ceil_to(reservation + vol_half, tick))
    reducing = opposite(heavy) if heavy else None
    exits_only = x.mode == "reduce" or abs(x.position) >= soft
    quotes: dict[str, Quote] = {}
    for side in SIDES:
        if side in x.paused_sides and side != reducing:
            notes.append(f"{side}_paused_adverse")
            continue
        if side == reducing and exits_only:
            quote = _exit_quote(cfg, x, side, step)
        elif exits_only:
            notes.append(f"{side}_no_entry_{x.mode}")
            continue
        else:
            quote = _entry_quote(cfg, x, side, prices[side], size, hard, reservation)
        if quote is None:
            notes.append(f"{side}_skipped")
        else:
            quotes[side] = quote
    if BUY in quotes and SELL in quotes and quotes[BUY].price >= quotes[SELL].price:
        notes.append("self_cross_guard")
        for side in SIDES:
            if not quotes[side].reduce_only:
                quotes.pop(side)
    return quotes, notes


def _entry_quote(cfg: Config, x: QuoteInputs, side: str, price: Decimal, size: Decimal,
                 hard: Decimal, reservation: Decimal) -> Quote | None:
    tick = x.tick
    bound = entry_bound(cfg, side, x.mark, tick, reservation)  # type: ignore[arg-type]
    if side == BUY:
        if x.position + x.working_buy + size > hard:
            return None
        price = min(price, bound)
        if x.best_ask is not None and price >= x.best_ask:
            price = x.best_ask - tick
        legal = price <= bound and (x.best_ask is None or price < x.best_ask)
    else:
        if x.position - x.working_sell - size < -hard:
            return None
        price = max(price, bound)
        if x.best_bid is not None and price <= x.best_bid:
            price = x.best_bid + tick
        legal = price >= bound and (x.best_bid is None or price > x.best_bid)
    if not legal or price <= 0:
        return None
    return Quote(side, price, size, reduce_only=False, kind="entry")


def _exit_quote(cfg: Config, x: QuoteInputs, side: str, step: Decimal) -> Quote | None:
    tick = x.tick
    quantity = floor_to(min(x.size_steps * step, abs(x.position)), step)
    if quantity < step:
        return None
    bound = exit_bound(cfg, side, x.mark, tick)  # type: ignore[arg-type]
    if side == SELL:
        price = max(bound, x.ext_ask - cfg.quote.improve_ticks * tick)  # type: ignore[operator]
        if x.best_bid is not None and price <= x.best_bid:
            price = x.best_bid + tick
    else:
        price = min(bound, x.ext_bid + cfg.quote.improve_ticks * tick)  # type: ignore[operator]
        if x.best_ask is not None and price >= x.best_ask:
            price = x.best_ask - tick
    if price <= 0:
        return None
    return Quote(side, price, quantity, reduce_only=True, kind="exit")


# Quote retention -----------------------------------------------------------------------


@dataclass
class PlanInputs:
    mark: Decimal
    ext_bid: Decimal | None
    ext_ask: Decimal | None
    tick: Decimal
    now_mono: float
    last_change: dict[str, float]
    hard_cancel: bool = False


def requote_ticks(cfg: Config, fraction: Decimal, p: PlanInputs) -> Decimal:
    """Requote distance: a fraction of the live external half-spread, floored in ticks."""
    floor = Decimal(cfg.quote.requote_floor_ticks)
    if p.ext_bid is None or p.ext_ask is None:
        return floor
    half_spread_ticks = (p.ext_ask - p.ext_bid) / 2 / p.tick
    return max(floor, fraction * half_spread_ticks)


def at_touch(order: OwnOrder, p: PlanInputs) -> bool:
    """Our order is still the best price on its side (no external order beats it)."""
    if order.side == BUY:
        return p.ext_bid is None or order.price >= p.ext_bid
    return p.ext_ask is None or order.price <= p.ext_ask


def violates(cfg: Config, order: OwnOrder, mark: Decimal, tick: Decimal) -> bool:
    """A resting order to cancel for its restriction, with hysteresis.

    Entries: at least ``restriction_cancel_ticks`` through the mark (a bid that far above
    it, an ask that far below). Exits: that far past their exit bound. The place cap for
    new quotes stays at mark +/- ``entry_min_mark_distance_ticks``, so a one-tick mark
    wiggle never cancels a quote that was placed legally.
    """
    margin = cfg.quote.restriction_cancel_ticks * tick
    anchor = exit_bound(cfg, order.side, mark, tick) if order.reduce_only else mark
    if order.side == BUY:
        return order.price - anchor >= margin
    return anchor - order.price >= margin


def plan(cfg: Config, desired: dict[str, Quote], own: OwnOrders, p: PlanInputs) -> list[Intent]:
    """Cancels and places toward ``desired``, with retention.

    Immediate (risk): hard cancel, side not wanted, wrong reduce-only kind, restriction
    breach, duplicates. Discretionary, only after ``min_requote_seconds`` on that side:
    behind the external best, or a reprice, each by at least ``requote_ticks``. A quote
    that is still the best price on its side is never repriced.
    """
    intents: list[Intent] = []
    q = cfg.quote
    reprice = requote_ticks(cfg, q.reprice_half_spread_fraction, p)
    behind_by = requote_ticks(cfg, q.behind_half_spread_fraction, p)
    for side in SIDES:
        target = desired.get(side)
        orders = sorted(own.by_side(side), key=lambda o: o.price, reverse=side == BUY)
        waiting = own.unknown_pending or any(
            o.status == "cancel_sent" or (not o.seen and p.now_mono - o.placed_mono < UNCONFIRMED_GRACE_S)
            for o in orders)
        keep = None
        cancelled = False
        for order in orders:
            if order.status == "cancel_sent":
                continue
            if p.hard_cancel or target is None:
                intents.append(Intent(P_EMERGENCY if p.hard_cancel else P_CANCEL, "cancel",
                                      "hard_risk" if p.hard_cancel else "not_wanted", side=side,
                                      order_id=order.order_id))
                cancelled = True
                continue
            if order.reduce_only != target.reduce_only or violates(cfg, order, p.mark, p.tick):
                intents.append(Intent(P_REDUCE, "cancel", "restriction_or_kind", side=side,
                                      order_id=order.order_id))
                cancelled = True
                continue
            if keep is not None:
                intents.append(Intent(P_CANCEL, "cancel", "duplicate", side=side,
                                      order_id=order.order_id))
                cancelled = True
                continue
            idle = p.now_mono - p.last_change.get(side, -1e9) >= float(q.min_requote_seconds)
            behind = (
                (side == BUY and p.ext_bid is not None
                 and order.price <= p.ext_bid - behind_by * p.tick)
                or (side == SELL and p.ext_ask is not None
                    and order.price >= p.ext_ask + behind_by * p.tick))
            moved = (not at_touch(order, p)
                     and abs(order.price - target.price) / p.tick >= reprice)
            if idle and (behind or moved):
                intents.append(Intent(P_CANCEL, "cancel", "behind_best" if behind else "reprice",
                                      side=side, order_id=order.order_id))
                cancelled = True
            else:
                keep = order
        if target is not None and keep is None and not cancelled and not waiting:
            intents.append(Intent(P_REDUCE if target.reduce_only else P_ENTRY, "place",
                                  target.kind, side=side, price=target.price,
                                  quantity=target.quantity, reduce_only=target.reduce_only))
    return intents
