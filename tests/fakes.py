"""Offline fakes: clock, public market, signed adapter. No network, no SDK, no keys."""

from __future__ import annotations

import copy
import itertools
from collections import deque
from decimal import Decimal
from typing import Any

from janus.config import Config
from janus.journal import Journal
from janus.models import (AccountState, FillView, Level, MarketSnapshot, OrderView, Outcome,
                          PublicTrade)

T0 = 1_796_000_000_000 + 60_000  # A wall time 1 minute after an hour boundary... adjusted below.
T0 = T0 - T0 % 3_600_000 + 20 * 60_000  # 20 minutes into an hour, mid-day.


class FakeClock:
    def __init__(self, wall_ms: int = T0) -> None:
        self.wall = wall_ms
        self.m = 1000.0

    def mono(self) -> float:
        return self.m

    def wall_ms(self) -> int:
        return self.wall

    def advance(self, seconds: float) -> None:
        self.m += seconds
        self.wall += int(seconds * 1000)


def levels(*pairs: tuple[str, str]) -> list[Level]:
    return [Level(Decimal(p), Decimal(q)) for p, q in pairs]


def snapshot(clock: FakeClock, mark: str | None = "58330.0", bid: str | None = "58314.6",
             ask: str | None = "58354.6", mark_age_s: float = 1.0, source: str = "public",
             admission_open: bool = True, reasons: list[str] | None = None,
             trades: list[PublicTrade] | None = None) -> MarketSnapshot:
    server = clock.wall_ms()
    bids = [Level(Decimal(bid) - Decimal(i), Decimal("0.001")) for i in range(5)] if bid else []
    asks = [Level(Decimal(ask) + Decimal(i), Decimal("0.001")) for i in range(5)] if ask else []
    return MarketSnapshot(source=source, received_mono=clock.mono(), received_wall_ms=server,
                          server_time_ms=server, mark=Decimal(mark) if mark else None,
                          mark_observed_ms=server - int(mark_age_s * 1000), bids=bids, asks=asks,
                          tick=Decimal("0.1"), step=Decimal("0.001"),
                          admission_open=admission_open, admission_reasons=reasons or [],
                          fees={"fixed_maker_rate": Decimal("0.00003"),
                                "fixed_taker_rate": Decimal("0.00012"),
                                "pnl_base_rate": Decimal("0.02"),
                                "pnl_taker_surcharge_rate": Decimal("0.04")},
                          trades=list(trades or []))


def account(clock: FakeClock, market: MarketSnapshot, position: str = "0", wallet: str = "1000",
            orders: list[OrderView] | None = None, fills: list[FillView] | None = None,
            entry: str | None = None, realized: str = "0", fill_count: int | None = None,
            truncated: bool = False, fee_mode: str = "FIXED", leverage: str = "10") -> AccountState:
    fills = fills or []
    return AccountState(
        received_mono=clock.mono(), observed_ms=clock.wall_ms(), funded=True,
        wallet=Decimal(wallet), realized_pnl=Decimal(realized), funding_paid=Decimal(0),
        position=Decimal(position), entry_price=Decimal(entry) if entry else None,
        reserved_margin=Decimal(0), locked_margin=Decimal(0), orders=orders or [], fills=fills,
        trading_enabled=True, admission="open", order_count=len(orders or []),
        fill_count=len(fills) if fill_count is None else fill_count, fills_truncated=truncated,
        market=copy.copy(market), fee_mode=fee_mode, leverage=Decimal(leverage),
        account_settings_enabled=True)


class FakePublic:
    def __init__(self, clock: FakeClock, **kwargs: Any) -> None:
        self.clock, self.kwargs = clock, kwargs
        self.fail: str | None = None
        self.calls = 0

    async def native_market(self) -> MarketSnapshot:
        self.calls += 1
        if self.fail:
            error = Exception(self.fail)
            error.code = self.fail  # type: ignore[attr-defined]
            raise error
        return snapshot(self.clock, **self.kwargs)


class FakeAdapter:
    """Signs nothing. Simulates the exchange's effect of accepted places and cancels."""

    def __init__(self, clock: FakeClock, position: str = "0", wallet: str = "1000") -> None:
        self.clock = clock
        self.agent = "a" * 16
        self.expires_at_ms = clock.wall_ms() + 20 * 3600 * 1000
        self.pending = False
        self.submits: list[tuple[dict[str, Any], int]] = []
        self.outcomes: deque[Outcome] = deque()
        self.recoveries: deque[str] = deque()
        self.recover_calls = 0
        self.position, self.wallet = position, wallet
        self.orders: dict[str, OrderView] = {}
        self.fills: list[FillView] = []
        self.fill_count: int | None = None
        self.truncated = False
        self.fail_account: str | None = None
        self.hide_new_orders = False
        self.mark = "58330.0"
        self.ids = itertools.count(1)
        self.closed = False
        self.market_kwargs: dict[str, Any] = {}
        self.log: list[str] = []
        self.fill_on_cancel: str | None = None  # Simulate a fill that beats the cancel.
        # Already PNL by default so most tests see no day-open settings command.
        self.fee_mode, self.leverage = "PNL", "10"

    def has_pending(self) -> bool:
        return self.pending

    async def account(self, with_context: bool) -> AccountState:
        self.log.append("account")
        if self.fail_account:
            error = Exception(self.fail_account)
            error.code = self.fail_account  # type: ignore[attr-defined]
            raise error
        market = snapshot(self.clock, mark=self.mark, source="account", **self.market_kwargs)
        return account(self.clock, market, self.position, self.wallet,
                       [o for o in self.orders.values()], list(self.fills),
                       fill_count=self.fill_count, truncated=self.truncated,
                       entry=self.mark if Decimal(self.position) else None,
                       fee_mode=self.fee_mode, leverage=self.leverage)

    async def submit(self, action: dict[str, Any], lifetime_ms: int) -> Outcome:
        assert not self.pending, "signed while an original was pending"
        self.submits.append((action, lifetime_ms))
        self.log.append(action["type"])
        outcome = self.outcomes.popleft() if self.outcomes else Outcome("accepted")
        if outcome.status == "outcome_unknown":
            self.pending = True
            return outcome
        if outcome.status != "accepted":
            return outcome
        if action["type"] == "place":
            order = action["order"]
            order_id = "0x" + f"{next(self.ids):064x}"
            outcome = Outcome("accepted", order_id=order_id, rtt_ms=1500)
            if order["order_type"] == "LIMIT" and not self.hide_new_orders:
                self.orders[order_id] = OrderView(
                    order_id, "resting", order["side"], Decimal(order["price"]),
                    Decimal(order["quantity"]), Decimal(0), Decimal(order["quantity"]),
                    self.clock.wall_ms() + lifetime_ms, order["post_only"], order["reduce_only"])
        elif action["type"] == "cancel":
            order = self.orders.get(action["order_id"])
            if order is not None and self.fill_on_cancel is not None:
                order.status, order.filled, order.remaining = "filled", order.quantity, Decimal(0)
                self.position = self.fill_on_cancel  # The fill beat the cancel.
                self.fill_on_cancel = None
            elif order is not None:
                order.status = "canceled"
        elif action["type"] == "fee_mode":
            self.fee_mode = action["mode"]
        elif action["type"] == "leverage":
            self.leverage = action["leverage"]
        elif action["type"] == "kill_all":
            for order in self.orders.values():
                order.status = "killed"
        return outcome

    async def recover(self) -> str:
        self.recover_calls += 1
        status = self.recoveries.popleft() if self.recoveries else "accepted"
        if status in ("accepted", "rejected", "not_placed", "not_settled"):
            self.pending = False
        return status

    def close(self) -> None:
        self.closed = True

    def kinds(self) -> list[str]:
        return [a["type"] if a["type"] != "place" else a["order"]["order_type"].lower()
                for a, _ in self.submits]


def make_config(tmp: str, **sections: dict[str, Any]) -> Config:
    from janus.config import from_dict

    raw: dict[str, Any] = {"paths": {"state_dir": tmp, "journal_db": f"{tmp}/j.sqlite"}}
    raw.update(sections)
    return from_dict(raw)


def make_engine(tmp: str, mode: str = "live", clock: FakeClock | None = None,
                adapter: FakeAdapter | None = None, cfg: Config | None = None, **kw: Any):
    from janus.engine import Engine

    clock = clock or FakeClock()
    cfg = cfg or make_config(tmp)
    adapter = adapter if adapter is not None else (FakeAdapter(clock) if mode != "observe" else None)
    engine = Engine(cfg, mode, Journal(":memory:"), public=FakePublic(clock), adapter=adapter,
                    clock=clock, **kw)  # type: ignore[arg-type]
    engine.ritual_day = None
    return engine, clock, adapter


async def warm(engine: Any, ticks: int = 1, seconds: float = 3.0) -> list[Any]:
    out = []
    for _ in range(ticks):
        out.append(await engine.tick())
        engine.clock.advance(seconds)
    return out
