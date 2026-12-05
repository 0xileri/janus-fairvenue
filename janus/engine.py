"""The JANUS loop: observe, reconcile, decide, and sign through one serialized executor.

Recovery is an absolute signing lock. Dry-run and observe never call ``submit``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import __version__
from .autopsy import Autopsy
from .config import Config, SecretPaths, as_public_dict
from .echo import Echo
from .health import write_heartbeat
from .journal import Journal, redact
from .models import (BUY, P_DMS, P_EMERGENCY, P_REDUCE, P_SETTINGS, SELL, SIDES, AccountState,
                     Intent, Outcome, PublicTrade, Quote, fmt, opposite)
from .pulse import OwnOrders, PlanInputs, QuoteInputs, compute_quotes, plan
from .scoring import Scorebook, day_start
from .sentinel import Context, Decision, Sentinel, entry_invariants

log = logging.getLogger("janus")
RECOVERY_TERMINAL = ("accepted", "rejected", "not_placed", "not_settled", "nothing_pending")
# A print more than this long after the last good public read happened while JANUS was not
# watching (PC asleep, reads failing): its quote state then is unknown.
BLIND_GAP_MS = 30_000
# Key warnings: every 30 minutes from key_warn_minutes before expiry, every 5 in the last 30.
KEY_WARN_EVERY_MS = 30 * 60_000
KEY_WARN_LAST_MS = 30 * 60_000
KEY_WARN_LAST_EVERY_MS = 5 * 60_000
REOPEN_RETRY_S = 15.0


def utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()


class Clock:
    def mono(self) -> float:
        return time.monotonic()

    def wall_ms(self) -> int:
        return int(time.time() * 1000)


def event(name: str, **values: Any) -> str:
    return json.dumps({"event": name, **redact(values)}, default=str)


# Executor ----------------------------------------------------------------------------


class Executor:
    """Signs intents one at a time, highest priority first, inside a command budget."""

    def __init__(self, cfg: Config, adapter: Any, journal: Journal, clock: Clock) -> None:
        self.cfg, self.adapter, self.journal, self.clock = cfg, adapter, journal, clock
        self.sent: deque[float] = deque()
        self.backoff_until = 0.0
        self.backoff_s = float(cfg.risk.backoff_start_seconds)
        self.blocked = False  # True after outcome_unknown until recovery resolves.

    def budget_ok(self, priority: int) -> bool:
        now = self.clock.mono()
        while self.sent and now - self.sent[0] >= 60:
            self.sent.popleft()
        limit = self.cfg.risk.max_commands_per_minute
        # Emergency, heartbeat and risk-reducing actions get headroom; never unlimited.
        if priority <= P_REDUCE:
            limit = limit + limit // 2
        return len(self.sent) < limit

    def in_backoff(self) -> bool:
        return self.clock.mono() < self.backoff_until

    def build(self, intent: Intent, tick: Decimal, step: Decimal) -> tuple[dict[str, Any], int]:
        one_shot = self.cfg.exit.one_shot_lifetime_seconds * 1000
        if intent.kind == "place":
            order = {"symbol": "BTCUSDC", "side": intent.side, "order_type": "LIMIT",
                     "time_in_force": "GTC", "price": fmt(intent.price, tick),  # type: ignore[arg-type]
                     "quantity": fmt(intent.quantity, step),  # type: ignore[arg-type]
                     "reduce_only": intent.reduce_only, "post_only": True}
            return {"type": "place", "order": order}, self.cfg.quote.gtc_lifetime_seconds * 1000
        if intent.kind == "ioc":
            order = {"symbol": "BTCUSDC", "side": intent.side, "order_type": "MARKET",
                     "time_in_force": "IOC", "price": None,
                     "quantity": fmt(intent.quantity, step),  # type: ignore[arg-type]
                     "reduce_only": True, "post_only": False,
                     "max_slippage_bps": self.cfg.exit.ioc_max_slippage_bps}
            return {"type": "place", "order": order}, one_shot
        if intent.kind == "cancel":
            return {"type": "cancel", "order_id": intent.order_id}, one_shot
        if intent.kind == "kill_all":
            return {"type": "kill_all"}, one_shot
        if intent.kind == "dms":
            deadline = self.clock.wall_ms() + self.cfg.dms.deadline_seconds * 1000
            return {"type": "dead_man_switch", "deadline_ms": str(deadline)}, one_shot
        if intent.kind == "settings":
            assert intent.settings is not None
            return dict(intent.settings), one_shot
        raise ValueError(f"unknown intent {intent.kind}")

    async def run(self, intents: list[Intent], tick: Decimal, step: Decimal,
                  revalidate: Callable[[Intent], bool],
                  on_result: Callable[[Intent, Outcome], None] | None = None,
                  ) -> list[tuple[Intent, Outcome]]:
        """Sign in priority order. ``on_result`` updates state before the next revalidation."""
        results: list[tuple[Intent, Outcome]] = []
        for intent in sorted(intents, key=lambda i: i.priority):
            if self.blocked or self.adapter.has_pending():
                self.blocked = True
                break
            if self.in_backoff() and intent.priority > P_EMERGENCY:
                continue
            if not self.budget_ok(intent.priority):
                self.journal.event("budget_skip", intent=intent.describe())
                continue
            if not revalidate(intent):
                continue
            action, lifetime = self.build(intent, tick, step)
            self.sent.append(self.clock.mono())
            outcome = await self.adapter.submit(action, lifetime)
            self.journal.request(intent.kind, intent.side, intent.price, intent.quantity,
                                 intent.reduce_only, lifetime, outcome.status, outcome.reason,
                                 outcome.rtt_ms, outcome.order_id, intent.reason)
            log.info(event("signed", intent=intent.describe(), status=outcome.status,
                           reason=outcome.reason, rtt_ms=outcome.rtt_ms,
                           order_id=outcome.order_id))
            results.append((intent, outcome))
            if on_result is not None:
                on_result(intent, outcome)
            if outcome.status == "outcome_unknown":
                self.blocked = True
                break
            if outcome.status == "failed" and outcome.reason in ("busy", "deadline"):
                # The SDK is still finishing an earlier call (a timed-out one keeps running
                # for up to 15 s) and refuses every call until then. Nothing was signed.
                # Stop the batch; the next tick rebuilds it from a fresh read.
                break
            if outcome.status == "not_placed" and outcome.reason == "rate_limited":
                wait = self.backoff_s * random.uniform(0.5, 1.0)
                self.backoff_until = self.clock.mono() + wait
                self.backoff_s = min(self.backoff_s * 2, float(self.cfg.risk.backoff_cap_seconds))
                self.journal.event("rate_limited", backoff_s=round(wait, 1))
                break
            if outcome.status == "accepted":
                self.backoff_s = float(self.cfg.risk.backoff_start_seconds)
        return results


# Engine ------------------------------------------------------------------------------


@dataclass
class TickResult:
    decision: Decision | None
    quotes: dict[str, Quote]
    intents: list[Intent]
    signed: list[tuple[Intent, Outcome]]


class Engine:
    def __init__(self, cfg: Config, mode: str, journal: Journal, public: Any = None,
                 adapter: Any = None, paths: SecretPaths | None = None, clock: Clock | None = None,
                 flatten_on_stop: bool = False,
                 reopen: Callable[[SecretPaths], Any] | None = None,
                 validate_key: Callable[[SecretPaths, Path], dict[str, Any]] | None = None) -> None:
        assert mode in ("observe", "dry_run", "live", "flatten")
        self.cfg, self.mode, self.journal, self.public = cfg, mode, journal, public
        self.adapter, self.paths, self.clock = adapter, paths, clock or Clock()
        self.flatten_on_stop, self.reopen = flatten_on_stop, reopen
        self.validate_key = validate_key
        self.lp_refresh_seen = False
        self.ritual_attempts = 0
        self.ritual_waits = 0
        self.echo = Echo(cfg)
        self.own = OwnOrders()
        self.sentinel = Sentinel(cfg)
        self.score = Scorebook(journal, cfg.scoring.flow_tolerance_usdc)
        self.autopsy = Autopsy(cfg, journal, self.echo)
        self.executor = Executor(cfg, adapter, journal, self.clock) if adapter else None
        self.stop = asyncio.Event()
        self.last_public = self.last_account = self.last_context = -1e9
        self.next_recover = 0.0
        self.recover_delay = 5.0
        self.dirty = True
        self.last_change = {BUY: -1e9, SELL: -1e9}
        self.ritual_day: int | None = None
        self.fee_mode: str | None = None
        self.leverage: Decimal | None = None
        self.settings_enabled: bool | None = None
        self.last_fill_count: int | None = None
        self.last_quote_tick: float | None = None
        self.public_backoff_until = 0.0
        self.decision: Decision | None = None
        self.expiry_noted = False
        # After a key swap: re-read the account context and re-assert the fee mode.
        self.settings_recheck = False
        self.key_warned: tuple[int, int, int] | None = None
        self.reopen_failed = False
        self.next_reopen = 0.0
        self.stop_reason: str | None = None
        self.last_account_wall_ms: int | None = None
        # systemd notify (READY, WATCHDOG, STATUS, STOPPING). The CLI wires it; tests may too.
        self.notify: Callable[[str], Any] = lambda _message: None
        # Public prints: our best working price per side each time it changes (local wall
        # time), so each new print can be judged against where JANUS stood when it happened.
        self.started_wall_ms = self.clock.wall_ms()
        self.quote_trail: deque[tuple[int, Decimal | None, Decimal | None]] = deque(maxlen=4000)
        self.trade_ids: set[str] = set()
        self.last_public_ok_ms: int | None = None
        self._note_quotes()

    @property
    def signed(self) -> bool:
        return self.mode in ("dry_run", "live", "flatten") and self.adapter is not None

    @property
    def live(self) -> bool:
        return self.mode in ("live", "flatten")

    def key_expired(self) -> bool:
        """True once the signing key has expired: it can neither read the account nor sign."""
        expires = getattr(self.adapter, "expires_at_ms", None) if self.signed else None
        return expires is not None and self.clock.wall_ms() >= expires

    # Reads ---------------------------------------------------------------------------

    async def poll_public(self) -> None:
        now = self.clock.mono()
        if self.public is None or now < self.public_backoff_until:
            return
        if now - self.last_public < float(self.cfg.market.poll_seconds):
            return
        self.last_public = now
        try:
            snap = await self.public.native_market()
        except Exception as error:  # noqa: BLE001
            code = getattr(error, "code", type(error).__name__)
            self.journal.event("public_read_failed", code=code)
            if code == "rate_limited":
                self.public_backoff_until = now + 10
            return
        info = self.echo.on_market(snap, self.own.own_levels())
        self._journal_market(snap, info)
        self._note_trades(snap)
        self.last_public_ok_ms = snap.received_wall_ms
        if snap.fees and snap.fees != getattr(self, "last_fees", None):
            self.last_fees = snap.fees
            self.journal.event("fee_schedule", **{k: str(v) for k, v in snap.fees.items()})

    def _note_quotes(self) -> None:
        """Remember our best working price per side whenever it changes."""
        working = [o for o in self.own.orders.values() if o.status != "cancel_sent"]
        bid = max((o.price for o in working if o.side == BUY), default=None)
        ask = min((o.price for o in working if o.side == SELL), default=None)
        if not self.quote_trail or self.quote_trail[-1][1:] != (bid, ask):
            self.quote_trail.append((self.clock.wall_ms(), bid, ask))

    def _note_trades(self, snap: Any) -> None:
        """Journal each new public print once, with where JANUS stood when it happened."""
        current = set()
        for trade in snap.trades:
            current.add(trade.trade_id)
            if trade.trade_id in self.trade_ids:
                continue
            verdict, ours = self._judge_trade(trade)
            if self.journal.trade(trade, snap.received_wall_ms, verdict, ours, snap.mark) \
                    and verdict != "not_running":
                log.info(event("public_trade", taker=trade.taker_side, price=trade.price,
                               quantity=trade.quantity, verdict=verdict, ours=ours))
        self.trade_ids = current

    def _judge_trade(self, trade: PublicTrade) -> tuple[str, Decimal | None]:
        """Where JANUS stood on the maker side of one print.

        ``reached``: we had an order there and the taker's price reached it. ``behind``: we
        had one, but the taker filled at better prices. ``no_quote``: none on that side.
        ``blind``: JANUS was not reading the market then. ``not_running``: before this
        process started. Our state is the one we knew locally, so it lags the book by up to
        one signed round trip, and local and server clocks may differ by a second or so.
        """
        if trade.at_ms < self.started_wall_ms:
            return "not_running", None
        if self.last_public_ok_ms is not None and trade.at_ms > self.last_public_ok_ms + BLIND_GAP_MS:
            return "blind", None
        state = next((entry for entry in reversed(self.quote_trail) if entry[0] <= trade.at_ms), None)
        if state is None:
            return "not_running", None
        ours = state[2] if trade.taker_side == BUY else state[1]
        if ours is None:
            return "no_quote", None
        reached = trade.price >= ours if trade.taker_side == BUY else trade.price <= ours
        return ("reached" if reached else "behind"), ours

    def _journal_market(self, snap: Any, info: dict[str, Any]) -> None:
        self.journal.market(snap.received_wall_ms, snap.source, snap.mark, snap.best_bid,
                            snap.best_ask, info.get("ext_bid"), info.get("ext_ask"),
                            snap.response_age_s(self.clock.mono()), snap.mark_age_s(),
                            bool(info.get("lp_refresh")))
        if info.get("lp_refresh"):
            self.lp_refresh_seen = True

    async def reconcile(self) -> AccountState | None:
        if self.key_expired():
            return None  # A read with an expired key can only fail.
        now = self.clock.mono()
        with_context = now - self.last_context >= float(self.cfg.market.context_refresh_seconds)
        try:
            acct = await self.adapter.account(with_context)
        except Exception as error:  # noqa: BLE001
            self.journal.event("account_read_failed", code=getattr(error, "code", "error"))
            return None
        self.last_account = now
        self.last_account_wall_ms = self.clock.wall_ms()
        self.notify("WATCHDOG=1")
        if with_context:
            self.last_context = now
            self.fee_mode, self.leverage = acct.fee_mode, acct.leverage
            self.settings_enabled = acct.account_settings_enabled
        else:
            acct.fee_mode, acct.leverage = self.fee_mode, self.leverage
            acct.account_settings_enabled = self.settings_enabled
        for note in self.own.reconcile(acct.orders, now, self.cfg.quote.gtc_lifetime_seconds):
            self.journal.event("order", note=note)
        self._note_quotes()
        info = self.echo.on_account(acct, self.own.own_levels())
        self._journal_market(acct.market, info)
        new_fills = [f for f in acct.fills if self.journal.fill(f, self.fee_mode)]
        for fill in new_fills:
            self.autopsy.on_fill(fill)
            log.info(event("fill", side=fill.side, role=fill.role, price=fill.price,
                           quantity=fill.quantity, fee=fill.fee))
        if (self.last_fill_count is not None and acct.fills_truncated
                and acct.fill_count - self.last_fill_count > len(new_fills)):
            self.journal.event("fill_history_gap",
                               missing=acct.fill_count - self.last_fill_count - len(new_fills))
        self.last_fill_count = acct.fill_count
        latest = self.echo.latest()
        fees = sum((f.fee for f in new_fills), Decimal(0))
        happened = self.score.on_account(acct, latest.mark if latest else acct.market.mark,
                                         len(new_fills), fees, self.clock.wall_ms())
        if "new_day" in happened and self.ritual_day != happened["new_day"]:
            self.ritual_day = None  # (Not when the ritual already ran for this day.)
        if "flow" in happened:
            log.info(event("external_flow", amount=happened["flow"]))
        self.dirty = False
        return acct

    # Recovery ------------------------------------------------------------------------

    async def recover(self) -> str:
        now = self.clock.mono()
        if now < self.next_recover:
            return "waiting"
        status = await self.adapter.recover()
        self.journal.event("recover", status=status)
        log.info(event("recover", status=status))
        if status in RECOVERY_TERMINAL:
            self.recover_delay = 5.0
            if self.executor:
                self.executor.blocked = False
            self.dirty = True
        else:
            self.next_recover = now + self.recover_delay
            self.recover_delay = min(self.recover_delay * 1.5, 60.0)
        return status

    # Decision ------------------------------------------------------------------------

    def context(self) -> Context:
        latest = self.echo.latest()
        acct = self.echo.account
        mark = latest.mark if latest else None
        ext_half = None
        if self.echo.ext_best_bid is not None and self.echo.ext_best_ask is not None:
            ext_half = (self.echo.ext_best_ask - self.echo.ext_best_bid) / 2
        fees = (self.echo.public.fees if self.echo.public else {}) or {}
        return Context(
            now_ms=self.clock.wall_ms(), now_mono=self.clock.mono(), live=self.live,
            pending=bool(self.signed and self.adapter.has_pending()),
            journal_healthy=self.journal.healthy,
            fresh=self.echo.freshness(self.clock.mono(), need_account=self.signed),
            two_sided=ext_half is not None,
            admission_open=latest.admission_open if latest else False,
            admission_reasons=latest.admission_reasons if latest else ["no_market"],
            position=acct.position if acct else Decimal(0),
            step=latest.step if latest else Decimal("0.001"), mark=mark, ext_half_spread=ext_half,
            sigma_per_sqrt_s=self.echo.sigma_per_sqrt_s(self.clock.wall_ms()),
            taker_fee_rate=fees.get("fixed_taker_rate", Decimal("0.00012")),
            hour_pnl=self.score.hour_pnl(), day_pnl=self.score.day_pnl(),
            key_expires_ms=getattr(self.adapter, "expires_at_ms", None) if self.signed else None,
            ritual_pending=self.signed and (self.ritual_day != day_start(self.clock.wall_ms())
                                            or self.settings_recheck))

    def build_intents(self, d: Decision) -> tuple[dict[str, Quote], list[Intent]]:
        latest, acct = self.echo.latest(), self.echo.account
        if latest is None or (self.signed and acct is None):
            return {}, []
        position = acct.position if acct else Decimal(0)
        ticks, paused = self.autopsy.side_adjustments(self.clock.mono())
        size = self.autopsy.size(self.clock.wall_ms(), self.sentinel.day_halt_until is not None
                                 or self.sentinel.hour_halt_until is not None, bool(ticks or paused))
        # Sentinel picks the mode. allow_entries=False in "normal" mode (dead man's switch not
        # yet armed) keeps working quotes; revalidate() refuses new entries until it is armed.
        mode = d.mode
        quotes, notes = compute_quotes(self.cfg, QuoteInputs(
            mark=latest.mark, ext_bid=self.echo.ext_best_bid, ext_ask=self.echo.ext_best_ask,
            best_bid=latest.best_bid, best_ask=latest.best_ask, tick=latest.tick,
            step=latest.step, position=position, mode=mode, size_steps=size,
            sigma_per_sqrt_s=self.echo.sigma_per_sqrt_s(self.clock.wall_ms()),
            working_buy=self.own.working_entry_qty(BUY),
            working_sell=self.own.working_entry_qty(SELL),
            adverse_ticks=ticks, paused_sides=paused))
        intents: list[Intent] = []
        if d.sign_nothing:
            return quotes, intents
        if latest.mark is not None:
            intents += plan(self.cfg, quotes, self.own, PlanInputs(
                mark=latest.mark, ext_bid=self.echo.ext_best_bid, ext_ask=self.echo.ext_best_ask,
                tick=latest.tick, now_mono=self.clock.mono(), last_change=self.last_change))
        elif self.own.any_working():
            intents.append(Intent(P_EMERGENCY, "kill_all", "no_mark"))
        if d.emergency_ioc and position and abs(position) >= latest.step:
            intents.append(Intent(P_REDUCE, "ioc", "emergency_flatten", side=SELL if position > 0
                                  else BUY, quantity=abs(position), reduce_only=True))
        wants_cover = self.own.any_working() or d.state == "QUOTE" or bool(quotes)
        if self.live and wants_cover and self.sentinel.dms_due(self.clock.mono()):
            intents.append(Intent(P_DMS, "dms", "heartbeat"))
        intents += self.ritual_intents(d)
        return quotes, intents

    def ritual_intents(self, d: Decision) -> list[Intent]:
        """Day-open: set the target fee mode (PNL by default) and, only if opted in, leverage.

        Settings change only when flat with no working orders and admission allows it. If
        flat but orders are still working, wait a few ticks while OBSERVE cancels them. With
        a position, finish without touching settings so quoting is never blocked. The same
        check runs again after a key swap (``settings_rechecked``), in case the account went
        back to another fee mode.
        """
        acct = self.echo.account
        today = day_start(self.clock.wall_ms())
        if not self.signed or acct is None or (self.ritual_day == today and not self.settings_recheck):
            return []
        s = self.cfg.settings
        flat, idle = acct.position == 0, not self.own.any_working()
        intents: list[Intent] = []
        if self.live and flat and not idle and self.ritual_waits < 10:
            self.ritual_waits += 1
            return []
        if (self.live and flat and idle and self.settings_enabled is not False
                and self.ritual_attempts < 2 and d.reasons in (["day_open_ritual"], [])):
            if (s.allow_fee_mode_change and s.target_fee_mode != "keep" and self.fee_mode is not None
                    and self.fee_mode != s.target_fee_mode):
                intents.append(Intent(P_SETTINGS, "settings", "day_open_fee_mode",
                                      settings={"type": "fee_mode", "mode": s.target_fee_mode}))
            if (s.allow_leverage_change and s.target_leverage != "keep"
                    and self.leverage != Decimal(s.target_leverage)):
                intents.append(Intent(P_SETTINGS, "settings", "day_open_leverage",
                                      settings={"type": "leverage", "leverage": s.target_leverage}))
        if intents:
            self.ritual_attempts += 1
        if not intents and d.reasons in (["day_open_ritual"], []) and self.score.last_equity is not None:
            kind = "day_open" if self.ritual_day != today else "settings_rechecked"
            self.ritual_day = today
            self.settings_recheck = False
            self.ritual_attempts = self.ritual_waits = 0
            self.journal.event(kind, equity=self.score.day_open, fee_mode=self.fee_mode,
                               leverage=self.leverage, position=acct.position, flat=flat)
            log.info(event(kind, equity=self.score.day_open, fee_mode=self.fee_mode,
                           leverage=self.leverage, flat=flat))
        return intents

    def revalidate(self, intent: Intent) -> bool:
        """Last check against the newest state, just before signing."""
        if self.adapter.has_pending():
            return False
        decision = self.sentinel.evaluate(self.context())
        if decision.sign_nothing:
            return False
        latest, acct = self.echo.latest(), self.echo.account
        if intent.kind == "place" and not intent.reduce_only:
            if not decision.allow_entries or latest is None or acct is None or latest.mark is None:
                return False
            problems = entry_invariants(
                self.cfg, side=intent.side, price=intent.price, quantity=intent.quantity,  # type: ignore[arg-type]
                position=acct.position, working_same_side=self.own.working_entry_qty(intent.side),  # type: ignore[arg-type]
                step=latest.step, mark=latest.mark, leverage=self.leverage,
                available=acct.available_margin())
            if problems:
                self.journal.event("entry_refused", intent=intent.describe(), problems=problems)
                return False
        if intent.kind in ("place", "ioc") and intent.reduce_only:
            if acct is None or intent.quantity is None or intent.quantity > abs(acct.position):
                return False  # Never oversize a reduce-only order.
            if intent.side == (BUY if acct.position > 0 else SELL):
                return False  # Must reduce, never add.
        if intent.kind == "settings":
            return acct is not None and acct.position == 0 and not self.own.any_working()
        return True

    # One tick ------------------------------------------------------------------------

    async def tick(self) -> TickResult:
        """One loop step. Once it completes: key warnings, heartbeat file, watchdog ping.

        A tick that raises writes no heartbeat and sends no ping, so a loop that keeps
        failing (or hangs) for 60 s is restarted by the systemd watchdog.
        """
        result = await self._tick()
        self._key_watch()
        self._heartbeat(result)
        return result

    async def _tick(self) -> TickResult:
        if (self.cfg.state_dir / "STOP").exists():
            self.stop_reason = "stop_file"
            self.stop.set()
            return TickResult(None, {}, [], [])
        if self.reopen_failed:
            if self.clock.mono() >= self.next_reopen:
                self._reopen()
            return TickResult(None, {}, [], [])
        if self.key_expired():
            return await self._expired_tick()
        await self.poll_public()
        if not self.signed:
            d = self.sentinel.evaluate(self.context())
            self.decision = d
            quotes, _ = self.build_intents(d) if self.echo.latest() else ({}, [])
            self.autopsy.on_tick()
            return TickResult(d, quotes, [], [])
        if self.adapter.has_pending():
            self.sentinel.state = "RECOVERY"
            await self.recover()
            return TickResult(None, {}, [], [])
        if self.mode == "live" and self.paths is not None and self.paths.incoming.exists():
            await self.rotate_key()
            return TickResult(None, {}, [], [])
        now = self.clock.mono()
        read_failed = False
        if self.dirty or now - self.last_account >= float(self.cfg.market.account_reconcile_seconds):
            read_failed = await self.reconcile() is None
        self.autopsy.on_tick()
        self._account_quote_time()
        d = self.sentinel.evaluate(self.context())
        self.decision = d
        if read_failed and self.live:
            # The account view is stale, and after a read deadline the SDK refuses every
            # call as busy until the old read finishes. Sign nothing this tick: the next
            # tick reads again, and the dead man's switch covers working orders meanwhile.
            self.lp_refresh_seen = False
            return TickResult(d, {}, [], [])
        quotes, intents = self.build_intents(d)
        if self.mode == "dry_run":
            log.info(event("would", state=d.state, reasons=d.reasons,
                           quotes={s: f"{q.price} x {q.quantity}{' RO' if q.reduce_only else ''}"
                                   for s, q in quotes.items()},
                           intents=[i.describe() for i in intents]))
            self.lp_refresh_seen = False
            return TickResult(d, quotes, intents, [])
        latest = self.echo.latest()
        if latest is None:
            return TickResult(d, quotes, intents, [])
        signed = await self._execute(intents, latest)
        if any(i.kind == "cancel" and o.took_effect for i, o in signed) and not self.executor.blocked:
            if await self.reconcile() is None:  # Cancel/fill races: re-read before placing again.
                self.lp_refresh_seen = False  # No fresh read: place nothing this tick.
                return TickResult(d, quotes, intents, signed)
            d = self.sentinel.evaluate(self.context())
            quotes, intents = self.build_intents(d)
            intents = [i for i in intents if i.kind == "place"]
            latest = self.echo.latest() or latest
            signed += await self._execute(intents, latest)
        self.lp_refresh_seen = False
        return TickResult(d, quotes, intents, signed)

    async def _expired_tick(self) -> TickResult:
        """The key has expired: no reads and no actions, only a wait for the renewed key.

        Exact-original recovery is the one exception, because a pending original locks all
        signing and blocks the swap. The sentinel already stopped new actions 90 s before
        expiry, and orders placed before that have expired, so the swap skips kill_all.
        """
        self.sentinel.state = "STOPPED"
        if not self.expiry_noted:
            self.expiry_noted = True
            self.journal.event("key_expired", agent=getattr(self.adapter, "agent", None),
                               expires_at_ms=self.adapter.expires_at_ms)
            log.warning(event("key_expired", agent=getattr(self.adapter, "agent", None),
                              action="waiting for a renewed key"))
        if self.adapter.has_pending():
            await self.recover()
        elif self.live and self.paths is not None and self.paths.incoming.exists():
            await self.rotate_key()
        return TickResult(None, {}, [], [])

    async def _execute(self, intents: list[Intent], latest: Any) -> list[tuple[Intent, Outcome]]:
        assert self.executor is not None
        return await self.executor.run(intents, latest.tick, latest.step, self.revalidate,
                                       on_result=self._apply)

    def _apply(self, intent: Intent, outcome: Outcome) -> None:
        """State changes from one signed result, applied before the next intent is checked."""
        self.notify("WATCHDOG=1")  # A long batch is progress, not a hang.
        now = self.clock.mono()
        if intent.kind == "dms":
            self.sentinel.on_dms(outcome.took_effect, now)
        if not outcome.took_effect:
            if intent.kind == "dms":
                self.journal.event("dms_not_armed", status=outcome.status, reason=outcome.reason)
            return
        self.dirty = True
        if intent.kind == "place" and outcome.order_id:
            self.own.add(outcome.order_id, Quote(intent.side, intent.price, intent.quantity,  # type: ignore[arg-type]
                                                 intent.reduce_only), now,
                         self.cfg.quote.gtc_lifetime_seconds)
            self.last_change[intent.side] = now  # type: ignore[index]
        elif intent.kind == "cancel" and intent.order_id:
            self.own.cancel_sent(intent.order_id)
            if intent.side:
                self.last_change[intent.side] = now
        elif intent.kind == "kill_all":
            for order_id in list(self.own.orders):
                self.own.cancel_sent(order_id)
        elif intent.kind == "settings":
            self.last_context = -1e9  # Read the context again to confirm.
        self._note_quotes()

    def _account_quote_time(self) -> None:
        now = self.clock.mono()
        latest = self.echo.latest()
        if self.last_quote_tick is not None and latest is not None:
            dt = now - self.last_quote_tick
            for side in SIDES:
                for order in self.own.by_side(side):
                    if order.seen and not order.reduce_only:
                        best = latest.best_bid if side == BUY else latest.best_ask
                        self.autopsy.on_quote_time(self.clock.wall_ms(), side, dt,
                                                   best is not None and order.price == best)
                        break
        self.last_quote_tick = now

    # Heartbeat and key warnings --------------------------------------------------------

    def _heartbeat(self, result: TickResult) -> None:
        """Write heartbeat.json (read by ``janus health``) and ping the systemd watchdog."""
        acct = self.echo.account
        d = result.decision or self.decision
        expires = getattr(self.adapter, "expires_at_ms", None) if self.signed else None
        working = sum(1 for o in self.own.orders.values() if o.status != "cancel_sent")
        data = {"version": __version__, "pid": os.getpid(), "mode": self.mode,
                "wall_ms": self.clock.wall_ms(), "state": self.sentinel.state,
                "reasons": d.reasons if d else [],
                "agent": getattr(self.adapter, "agent", None) if self.signed else None,
                "key_expires_ms": expires, "position": str(acct.position) if acct else None,
                "working": working, "fee_mode": self.fee_mode,
                "last_account_ms": self.last_account_wall_ms,
                "last_public_ms": self.last_public_ok_ms,
                "dms_armed": self.sentinel.dms_armed(self.clock.mono()) if self.live else None}
        try:
            write_heartbeat(self.cfg.state_dir, data)
            self.heartbeat_failed = False
        except OSError as error:
            if not getattr(self, "heartbeat_failed", False):
                self.heartbeat_failed = True
                log.warning(event("heartbeat_failed", error=type(error).__name__))
        key = "" if expires is None else f", key {(expires - self.clock.wall_ms()) / 3_600_000:.1f} h"
        self.notify(f"WATCHDOG=1\nSTATUS={self.sentinel.state}, position {data['position']}, "
                    f"working {working}{key}")

    def _key_watch(self) -> None:
        """Warn in the log and journal from ``key_warn_minutes`` before the key expires."""
        expires = getattr(self.adapter, "expires_at_ms", None) if self.signed else None
        if expires is None or self.reopen_failed:
            return
        left = expires - self.clock.wall_ms()
        if left <= 0 or left > self.cfg.risk.key_warn_minutes * 60_000:
            return
        every = KEY_WARN_LAST_EVERY_MS if left <= KEY_WARN_LAST_MS else KEY_WARN_EVERY_MS
        slot = (expires, every, left // every)
        if slot == self.key_warned:
            return
        self.key_warned = slot
        margin = self.cfg.risk.key_expiry_margin_seconds * 1000
        values = {"agent": getattr(self.adapter, "agent", None), "expires_utc": utc_iso(expires),
                  "minutes_left": left // 60_000, "quoting_until_utc": utc_iso(expires - margin),
                  "renew": "deploy/renew-key-remote.sh HOST"}
        self.journal.event("key_expiring", **values)
        log.warning(event("key_expiring", **values))

    # Key rotation, shutdown, flatten ---------------------------------------------------

    async def rotate_key(self) -> None:
        """Swap to the renewed key: no pending original, kill orders, retire old key."""
        assert self.paths is not None and self.reopen is not None
        incoming, current = self.paths.incoming, self.paths.key
        try:
            if self.validate_key is not None:
                public = self.validate_key(self.paths, incoming)
            else:
                from .sdk_adapter import SignedAdapter
                installed = SignedAdapter.load_installation(self.paths)
                public = SignedAdapter.key_public(installed, incoming)
        except Exception as error:  # noqa: BLE001
            refused = incoming.with_name(f"refused-{self.clock.wall_ms()}.json")
            incoming.rename(refused)
            self.journal.event("incoming_key_refused", code=getattr(error, "code", "invalid"))
            return
        if self.adapter.has_pending():
            return
        await self._kill_all("key_rotation")
        if self.adapter.has_pending():
            return
        self.adapter.close()
        retired = current.parent / "retired"
        retired.mkdir(mode=0o700, exist_ok=True)
        current.rename(retired / f"{self.adapter.agent}.json")
        incoming.rename(current)
        self.journal.event("key_rotated", agent=public["agent"], expires_at_ms=public["expires_at_ms"])
        log.info(event("key_rotated", agent=public["agent"],
                       expires_utc=utc_iso(int(public["expires_at_ms"]))))
        self._reopen()

    def _reopen(self) -> bool:
        """Open the (new) current key. On failure, retry every 15 s and sign nothing meanwhile.

        Afterwards the next tick reads the account and its context at once (the hourly stamp
        and the fee mode come from that read), re-checks the fee mode like day open, and arms
        the new key's dead man's switch before any new entry.
        """
        assert self.paths is not None and self.reopen is not None and self.executor is not None
        try:
            adapter = self.reopen(self.paths)
        except Exception as error:  # noqa: BLE001
            self.reopen_failed = True
            self.next_reopen = self.clock.mono() + REOPEN_RETRY_S
            code = getattr(error, "code", type(error).__name__)
            self.journal.event("reopen_failed", code=code)
            log.warning(event("reopen_failed", code=code, retry_s=REOPEN_RETRY_S))
            return False
        if self.reopen_failed:
            self.journal.event("reopened", agent=getattr(adapter, "agent", None))
        self.reopen_failed = False
        self.adapter = adapter
        self.executor.adapter = adapter
        self.sentinel.dms_armed_mono = None
        self.dirty = True
        self.last_context = -1e9
        self.settings_recheck = True
        self.expiry_noted = False
        self.key_warned = None
        return True

    async def _kill_all(self, reason: str) -> Outcome | None:
        if self.executor is None or self.adapter.has_pending() or self.key_expired():
            return None
        latest = self.echo.latest()
        tick = latest.tick if latest else Decimal("0.1")
        step = latest.step if latest else Decimal("0.001")
        signed = await self.executor.run([Intent(P_EMERGENCY, "kill_all", reason)], tick, step,
                                         lambda _: True)
        for intent, outcome in signed:
            if outcome.took_effect:
                for order_id in list(self.own.orders):
                    self.own.cancel_sent(order_id)
            return outcome
        return None

    async def flatten(self, attempts: int = 5) -> Decimal | None:
        """Kill orders, then reduce-only IOC closes until flat or out of attempts."""
        await self._kill_all("flatten")
        position = None
        for _ in range(attempts):
            while self.adapter.has_pending():
                await self.recover()
                await asyncio.sleep(1)
            await asyncio.sleep(1)
            acct = await self.reconcile()
            if acct is None:
                continue
            position, latest = acct.position, self.echo.latest()
            if latest is None or abs(position) < latest.step:
                break
            intent = Intent(P_REDUCE, "ioc", "flatten", side=SELL if position > 0 else BUY,
                            quantity=abs(position), reduce_only=True)
            await self.executor.run([intent], latest.tick, latest.step, self.revalidate)  # type: ignore[union-attr]
        self.journal.event("flatten_done", position=position)
        return position

    async def shutdown(self) -> None:
        self.notify("STOPPING=1")
        if self.reopen_failed:  # No usable key: nothing can be signed or read.
            self.journal.event("stopped", mode=self.mode, reason=self.stop_reason)
            return
        if self.signed and self.live:
            for _ in range(60):  # Up to about a minute of exact-original recovery.
                self.notify("WATCHDOG=1")
                if not self.adapter.has_pending():
                    break
                await self.recover()
                await asyncio.sleep(1)
            outcome = await self._kill_all("shutdown")
            self.notify("WATCHDOG=1")
            log.info(event("shutdown_kill_all", status=outcome.status if outcome else None))
            if self.flatten_on_stop:
                await self.flatten()
        if self.signed:
            acct = await self.reconcile()
            if acct is not None:
                self.journal.event("final_snapshot", position=acct.position, wallet=acct.wallet,
                                   working=len(self.own.orders))
            self.adapter.close()
        self.journal.event("stopped", mode=self.mode, reason=self.stop_reason)

    async def run(self) -> None:
        expires = getattr(self.adapter, "expires_at_ms", None) if self.signed else None
        self.journal.event("started", mode=self.mode, version=__version__,
                           config=as_public_dict(self.cfg),
                           agent=getattr(self.adapter, "agent", None), expires_at_ms=expires)
        log.info(event("started", mode=self.mode, version=__version__,
                       agent=getattr(self.adapter, "agent", None)))
        self.notify("READY=1")
        if self.signed and self.adapter.has_pending():
            log.info(event("startup_pending_original"))
        while not self.stop.is_set():
            try:
                await self.tick()
            except Exception as error:  # noqa: BLE001
                self.journal.event("tick_failed", error=type(error).__name__)
                log.warning(event("tick_failed", error=type(error).__name__))
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=float(self.cfg.market.poll_seconds))
            except TimeoutError:
                pass
        await self.shutdown()
