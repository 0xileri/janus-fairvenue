"""Exact-decimal data shapes shared by the engines. No floats for money."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

BUY, SELL = "BUY", "SELL"
SIDES = (BUY, SELL)
WORKING = ("pending", "resting", "partially_filled")
TERMINAL_ORDER = ("filled", "canceled", "killed", "expired", "rejected", "not_in_book")


def D(value: Any) -> Decimal:
    """Exact Decimal from a decimal string or int. Floats are refused."""
    if isinstance(value, float):
        raise TypeError("binary floats are not allowed for money")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def floor_to(value: Decimal, unit: Decimal) -> Decimal:
    return (value / unit).to_integral_value(rounding=ROUND_DOWN) * unit


def ceil_to(value: Decimal, unit: Decimal) -> Decimal:
    return (value / unit).to_integral_value(rounding=ROUND_UP) * unit


def on_grid(value: Decimal, unit: Decimal) -> bool:
    return value % unit == 0


def fmt(value: Decimal, unit: Decimal) -> str:
    """Exact decimal string with the unit's decimals. Refuses off-grid values."""
    if not on_grid(value, unit):
        raise ValueError(f"{value} is not a whole multiple of {unit}")
    return str(value.quantize(unit))


def sign(side: str) -> int:
    return 1 if side == BUY else -1


def opposite(side: str) -> str:
    return SELL if side == BUY else BUY


@dataclass(frozen=True)
class Level:
    price: Decimal
    quantity: Decimal


# Where JANUS stood on the maker side of a public print, best first (see Engine._judge_trade).
TRADE_VERDICTS = ("reached", "behind", "no_quote", "blind", "not_running")


@dataclass(frozen=True)
class PublicTrade:
    """One public print. ``taker_side`` took liquidity; ``at_ms`` is the server's time."""

    trade_id: str
    at_ms: int
    taker_side: str
    price: Decimal
    quantity: Decimal


@dataclass
class MarketSnapshot:
    """One market read. ``received_mono`` is local; the ``*_ms`` times are the server's."""

    source: str
    received_mono: float
    received_wall_ms: int
    server_time_ms: int | None
    mark: Decimal | None
    mark_observed_ms: int | None
    bids: list[Level]
    asks: list[Level]
    tick: Decimal
    step: Decimal
    admission_open: bool = True
    admission_reasons: list[str] = field(default_factory=list)
    fees: dict[str, Decimal] = field(default_factory=dict)
    trades: list[PublicTrade] = field(default_factory=list)  # Newest first, public reads only.

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2

    def response_age_s(self, now_mono: float) -> float:
        """How old our copy of this reply is (local monotonic clock)."""
        return now_mono - self.received_mono

    def mark_age_s(self) -> float | None:
        """How old the mark inside the reply is (server clock minus mark observation)."""
        if self.server_time_ms is None or self.mark_observed_ms is None:
            return None
        return max(0, self.server_time_ms - self.mark_observed_ms) / 1000


@dataclass
class OrderView:
    order_id: str
    status: str
    side: str | None = None
    price: Decimal | None = None
    quantity: Decimal | None = None
    filled: Decimal | None = None
    remaining: Decimal | None = None
    expires_at_ms: int | None = None
    post_only: bool | None = None
    reduce_only: bool | None = None


@dataclass
class FillView:
    key: str
    order_id: str
    at_ms: int
    side: str
    role: str
    kind: str
    price: Decimal
    quantity: Decimal
    fee: Decimal
    settlement: str

    @property
    def notional(self) -> Decimal:
        return self.price * self.quantity


@dataclass
class AccountState:
    received_mono: float
    observed_ms: int
    funded: bool
    wallet: Decimal
    realized_pnl: Decimal
    funding_paid: Decimal
    position: Decimal
    entry_price: Decimal | None
    reserved_margin: Decimal
    locked_margin: Decimal
    orders: list[OrderView]
    fills: list[FillView]
    trading_enabled: bool
    admission: str
    order_count: int
    fill_count: int
    fills_truncated: bool
    market: MarketSnapshot
    fee_mode: str | None = None
    leverage: Decimal | None = None
    account_settings_enabled: bool | None = None

    def equity(self, mark: Decimal | None) -> Decimal:
        equity = self.wallet
        if self.position and self.entry_price is not None and mark is not None:
            equity += self.position * (mark - self.entry_price)
        return equity

    def available_margin(self) -> Decimal:
        return self.wallet - self.reserved_margin - self.locked_margin


@dataclass
class Quote:
    side: str
    price: Decimal
    quantity: Decimal
    reduce_only: bool
    post_only: bool = True
    kind: str = "entry"  # entry | exit


@dataclass
class Intent:
    """Something to sign. Built from fresh state and revalidated just before signing."""

    priority: int
    kind: str  # kill_all | cancel | dms | settings | place | ioc
    reason: str
    side: str | None = None
    price: Decimal | None = None
    quantity: Decimal | None = None
    order_id: str | None = None
    reduce_only: bool = False
    settings: dict[str, str] | None = None

    def describe(self) -> str:
        parts = [self.kind, self.side or "", str(self.price or ""), str(self.quantity or ""),
                 "RO" if self.reduce_only else "", (self.order_id or "")[:10], self.reason]
        return " ".join(part for part in parts if part)


# Priorities, highest first (recovery is handled before any intent).
P_EMERGENCY, P_DMS, P_REDUCE, P_CANCEL, P_ENTRY, P_SETTINGS = 2, 3, 4, 5, 6, 7


@dataclass
class Outcome:
    """What one signed attempt did. Only ``accepted`` may have taken effect."""

    status: str  # accepted | rejected | not_placed | not_settled | failed | outcome_unknown
    reason: str | None = None
    order_id: str | None = None
    rtt_ms: int | None = None

    @property
    def took_effect(self) -> bool:
        return self.status == "accepted"
