"""Offline rehearsal of one full UTC day: fake venue, fake clock, no network, no keys.

The day (D) runs from 23:55 on D-1 to 00:06 on D+1 with a tick every 2.5 s, like the live
loop. It includes:
- every hourly flatten (last 3 min of each hour) and the pre-midnight flatten (last 10 min);
- a taker who fills one of JANUS's resting quotes every 5 minutes, and a mark that moves;
- a service restart at 14:30: graceful shutdown, 15 s down, a new process (new Engine, same
  journal file, same key), as systemd's Restart=always would do;
- the daily key routine: key 1 expires at 23:20, so JANUS warns from 20:20; at 23:10 the
  renewed key arrives in-process. Just before that the account's fee mode has gone back to
  FIXED, so JANUS must set PNL again, and the new key must arm its dead man's switch before
  any entry.
It then checks the day's stamps: 25 boundaries (00:00 to 24:00), each within 5 minutes of its
hour, give 24 hourly returns.

Run ``python -m tests.rehearsal`` for the hour table; tests/test_rehearsal.py asserts it.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import random
import tempfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from janus.config import SecretPaths
from janus.engine import Engine
from janus.journal import Journal
from janus.models import BUY, SELL, FillView, Outcome
from janus.scoring import DAY_MS, HOUR_MS, MAX_STAMP_LAG_MS, day_start, day_stats

from tests.fakes import T0, FakeAdapter, FakeClock, FakePublic, make_config

TICK_S = 2.5
SHARED = ("position", "wallet", "orders", "fills", "fee_mode", "leverage", "ids", "mark",
          "market_kwargs")


class Venue:
    """One account, seen by every key and process."""

    def __init__(self) -> None:
        self.position, self.wallet, self.realized = "0", "1000", Decimal(0)
        self.orders: dict[str, Any] = {}
        self.fills: list[FillView] = []
        self.fee_mode, self.leverage = "PNL", "10"
        self.ids = itertools.count(1)
        self.mark = "58330.0"
        self.market_kwargs: dict[str, Any] = {"bid": "58314.6", "ask": "58354.6"}
        self.signed: list[tuple[int, str, str]] = []  # (wall_ms, agent, action type)

    def set_mark(self, mark: Decimal) -> None:
        self.mark = str(mark)
        self.market_kwargs = {"bid": str(mark - Decimal("15.4")), "ask": str(mark + Decimal("24.6"))}

    def fill(self, order_id: str, at_ms: int, role: str, price: Decimal, side: str,
             qty: Decimal, edge: Decimal) -> None:
        sign = 1 if side == BUY else -1
        self.position = str(Decimal(self.position) + sign * qty)
        self.realized += edge
        self.wallet = str(Decimal(self.wallet) + edge)
        self.fills.append(FillView(f"{order_id}:{at_ms}", order_id, at_ms, side, role, "trade",
                                   price, qty, Decimal(0), "proved"))


class VenueAdapter(FakeAdapter):
    """FakeAdapter whose account state lives in a shared Venue."""

    def __init__(self, clock: FakeClock, venue: Venue, agent: str, expires_at_ms: int) -> None:
        self.__dict__["venue"] = venue
        self.__dict__["_booting"] = True
        super().__init__(clock)
        self.__dict__["_booting"] = False
        self.agent, self.expires_at_ms = agent, expires_at_ms

    def __setattr__(self, name: str, value: Any) -> None:
        if name in SHARED:
            if not self.__dict__.get("_booting"):
                setattr(self.__dict__["venue"], name, value)
            return
        object.__setattr__(self, name, value)

    def __getattr__(self, name: str) -> Any:
        if name in SHARED:
            return getattr(self.__dict__["venue"], name)
        raise AttributeError(name)

    async def account(self, with_context: bool):
        now = self.clock.wall_ms()
        for order in self.venue.orders.values():  # GTC orders expire at their lifetime.
            if order.status == "resting" and order.expires_at_ms <= now:
                order.status = "expired"
        acct = await super().account(with_context)
        acct.realized_pnl = self.venue.realized
        acct.fills = list(self.venue.fills[-50:])
        acct.fill_count = len(self.venue.fills)
        acct.fills_truncated = len(self.venue.fills) > 50
        return acct

    async def submit(self, action: dict[str, Any], lifetime_ms: int) -> Outcome:
        now = self.clock.wall_ms()
        assert now < self.expires_at_ms - 90_000, "signed within 90 s of key expiry"
        self.venue.signed.append((now, self.agent, action["type"]))
        outcome = await super().submit(action, lifetime_ms)
        order = action.get("order") or {}
        if outcome.status == "accepted" and order.get("order_type") == "MARKET":
            qty = Decimal(order["quantity"])
            if qty <= abs(Decimal(self.venue.position)):  # Reduce-only IOC fills at the mark.
                self.venue.fill(outcome.order_id or "ioc", now, "taker", Decimal(self.venue.mark),
                                order["side"], qty, Decimal("-0.007"))
        return outcome


@dataclass
class Rehearsal:
    day_ms: int
    journal_path: Path
    venue: Venue
    hour_end_positions: dict[int, Decimal] = field(default_factory=dict)
    states: dict[int, set[str]] = field(default_factory=dict)
    restart_down_s: float = 0.0
    adapters: list[VenueAdapter] = field(default_factory=list)

    def journal(self) -> Journal:
        return Journal(self.journal_path)

    def events(self, kind: str) -> list[tuple[int, dict[str, Any]]]:
        rows = self.journal().rows("SELECT ts_ms, data FROM events WHERE kind = ? ORDER BY rowid",
                                   (kind,))
        return [(ts, json.loads(data)) for ts, data in rows]


def taker(venue: Venue, now_ms: int, rng: random.Random) -> None:
    """Fill one resting order at its price (a taker crossing JANUS's quote)."""
    resting = [o for o in venue.orders.values() if o.status == "resting"]
    if not resting:
        return
    order = rng.choice(resting)
    order.status, order.filled, order.remaining = "filled", order.quantity, Decimal(0)
    mark = Decimal(venue.mark)
    edge = (mark - order.price if order.side == BUY else order.price - mark) * order.quantity
    venue.fill(order.order_id, now_ms, "maker", order.price, order.side, order.quantity, edge)


def rehearse(tmp: str | None = None, seed: int = 7) -> Rehearsal:
    tmp = tmp or tempfile.mkdtemp()
    state = Path(tmp)
    keys = state / "keys"
    keys.mkdir(parents=True, exist_ok=True)
    (keys / "key.json").write_text("key 1")
    paths = SecretPaths(keys / "key.json", keys / "incoming.json", keys / "pins.json",
                        state / "custody")
    day = day_start(T0) + DAY_MS
    clock = FakeClock(day - 5 * 60_000)
    venue = Venue()
    rng = random.Random(seed)
    cfg = make_config(tmp)
    r = Rehearsal(day, state / "j.sqlite", venue)
    key1 = ("1" * 16, day + 23 * HOUR_MS + 20 * 60_000)
    key2 = ("2" * 16, day + DAY_MS + 23 * HOUR_MS + 10 * 60_000)
    current = {"key": key1}

    def reopen(p: SecretPaths) -> VenueAdapter:
        adapter = VenueAdapter(clock, venue, *current["key"])
        r.adapters.append(adapter)
        return adapter

    def validate(p: SecretPaths, k: Path) -> dict[str, Any]:
        current["key"] = key2
        return {"agent": key2[0], "expires_at_ms": key2[1]}

    def start() -> Engine:
        adapter = reopen(paths)
        public = FakePublic(clock)
        engine = Engine(cfg, "live", Journal(r.journal_path), public=public, adapter=adapter,
                        paths=paths, clock=clock, reopen=reopen, validate_key=validate)
        engine.journal.event("started", mode="live", agent=adapter.agent,
                             expires_at_ms=adapter.expires_at_ms)
        return engine

    async def main() -> None:
        engine = start()
        end = day + DAY_MS + 6 * 60_000
        restart_at, rotate_at = day + 14 * HOUR_MS + 30 * 60_000, day + 23 * HOUR_MS + 10 * 60_000
        mark = Decimal(venue.mark)
        while clock.wall_ms() < end:
            now = clock.wall_ms()
            if now % 60_000 < TICK_S * 1000:  # Once a minute the mark moves a little.
                mark += Decimal(rng.choice((-3, -2, -1, 0, 1, 2, 3))) / 2
                venue.set_mark(mark)
                engine.public.kwargs = {"mark": venue.mark, **venue.market_kwargs}
            if now % 300_000 < TICK_S * 1000 and now % 300_000 >= 0:
                taker(venue, now, rng)
            if restart_at <= now < restart_at + TICK_S * 1000:
                await engine.shutdown()  # systemd stop or a crash and restart.
                engine.journal.close()
                clock.advance(15)
                r.restart_down_s = 15
                engine = start()
                engine.public.kwargs = {"mark": venue.mark, **venue.market_kwargs}
            if rotate_at <= now < rotate_at + TICK_S * 1000:
                venue.fee_mode = "FIXED"  # The account went back to FIXED meanwhile.
                paths.incoming.write_text("key 2")
            await engine.tick()
            hour = now - now % HOUR_MS
            r.states.setdefault(hour, set()).add(engine.sentinel.state)
            if (now + int(TICK_S * 1000)) % HOUR_MS < TICK_S * 1000 and engine.echo.account:
                r.hour_end_positions[hour] = engine.echo.account.position
            clock.advance(TICK_S)
        await engine.shutdown()
        engine.journal.close()

    import janus.journal as journal_module

    real_now = journal_module.now_ms
    journal_module.now_ms = clock.wall_ms  # Event times on the rehearsal clock.
    try:
        asyncio.run(main())
    finally:
        journal_module.now_ms = real_now
    return r


def summary(r: Rehearsal) -> dict[str, Any]:
    journal = r.journal()
    day = r.day_ms
    bounds = journal.boundaries(day, day + DAY_MS)
    stats = day_stats(bounds, day)
    fills = journal.rows("SELECT at_ms, role FROM fills WHERE at_ms >= ? AND at_ms < ?",
                         (day, day + DAY_MS))
    rotated = r.events("key_rotated")
    rotation_ms = rotated[0][0] if rotated else None
    return {"boundaries": bounds, "stats": stats, "fills": fills, "rotation_ms": rotation_ms}


def main() -> None:
    from datetime import datetime, timezone

    r = rehearse()
    s = summary(r)
    stats, bounds = s["stats"], s["boundaries"]
    utc = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%H:%M:%S")
    print(f"Rehearsal of one UTC day, tick {TICK_S} s (fake venue, fake clock)")
    print("hour   stamp     lag   equity      return      fills  pos@hh:59:57  states")
    by_hour = {h: (sampled, equity) for h, sampled, equity, _ in bounds}
    for k in range(25):
        h = r.day_ms + k * HOUR_MS
        sampled, equity = by_hour.get(h, (None, None))
        ret = stats.returns[k] if k < len(stats.returns) else None
        n = sum(1 for at, _ in s["fills"] if h <= at < h + HOUR_MS)
        pos = r.hour_end_positions.get(h)
        print(f"{k:02d}:00  {utc(sampled) if sampled else 'MISSING':8}  "
              f"{(sampled - h) / 1000 if sampled else '-':>4}  {equity!s:10}  "
              f"{'' if ret is None else f'{ret:+.2e}':10}  {n:5}  {pos!s:12}  "
              f"{','.join(sorted(r.states.get(h, set())))}")
    print(f"stamps {stats.stamps}/25, returns {len(stats.returns)}/24, complete {stats.complete}, "
          f"nonzero variance {stats.nonzero_variance}, day PnL {stats.pnl}")
    for kind in ("started", "stopped", "key_expiring", "key_rotated", "settings_rechecked",
                 "day_open", "reopen_failed"):
        rows = r.events(kind)
        print(f"{kind}: {len(rows)}" + (f" (first {utc(rows[0][0])})" if rows else ""))
    print(f"fee mode at the end: {r.venue.fee_mode}; signed actions: {len(r.venue.signed)}")


if __name__ == "__main__":
    main()
