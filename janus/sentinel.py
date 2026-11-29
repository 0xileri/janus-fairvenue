"""SENTINEL: states, risk stops, flatten windows, dead man's switch and entry invariants.

Recovery overrides everything. Unrecognized situations fail closed (no new entries).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .config import Config
from .echo import Freshness
from .models import BUY, SELL
from .scoring import DAY_MS, HOUR_MS, day_start, hour_start, seconds_to_day_end, seconds_to_hour_end

STATES = ("BOOTSTRAP", "OBSERVE", "QUOTE", "REDUCE", "PAUSED", "RECOVERY", "DAY_HALT", "STOPPED")


@dataclass
class Context:
    now_ms: int
    now_mono: float
    live: bool
    pending: bool
    journal_healthy: bool
    fresh: Freshness
    two_sided: bool
    admission_open: bool
    admission_reasons: list[str]
    position: Decimal
    step: Decimal
    mark: Decimal | None
    ext_half_spread: Decimal | None
    sigma_per_sqrt_s: Decimal | None
    taker_fee_rate: Decimal
    hour_pnl: Decimal | None
    day_pnl: Decimal | None
    key_expires_ms: int | None
    ritual_pending: bool


@dataclass
class Decision:
    state: str
    mode: str  # normal | reduce | flat
    allow_entries: bool
    cancel_entries: bool = False
    kill_all: bool = False
    emergency_ioc: bool = False
    sign_nothing: bool = False
    reasons: list[str] = field(default_factory=list)


class Sentinel:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = "BOOTSTRAP"
        self.hour_halt_until: int | None = None
        self.day_halt_until: int | None = None
        self.dms_armed_mono: float | None = None
        self.dms_last_attempt_mono: float | None = None

    # Dead man's switch ---------------------------------------------------------------

    def dms_armed(self, now_mono: float) -> bool:
        """Armed by the last accepted arm, with a safety margin before its deadline."""
        if self.dms_armed_mono is None:
            return False
        margin = min(15, self.cfg.dms.deadline_seconds // 3)
        return now_mono - self.dms_armed_mono < self.cfg.dms.deadline_seconds - margin

    def dms_due(self, now_mono: float) -> bool:
        if self.dms_armed_mono is None:
            return True
        return now_mono - self.dms_armed_mono >= self.cfg.dms.refresh_seconds

    def on_dms(self, accepted: bool, now_mono: float) -> None:
        self.dms_last_attempt_mono = now_mono
        if accepted:
            self.dms_armed_mono = now_mono

    # Risk ------------------------------------------------------------------------------

    def hour_risk_usdc(self, c: Context) -> Decimal | None:
        """One-sigma value change of the position over the next hour."""
        if c.sigma_per_sqrt_s is None or c.mark is None:
            return None
        return abs(c.position) * c.mark * c.sigma_per_sqrt_s * Decimal(3600).sqrt()

    def ioc_cost_usdc(self, c: Context) -> Decimal | None:
        if c.mark is None or c.ext_half_spread is None:
            return None
        slip = c.mark * Decimal(self.cfg.exit.ioc_max_slippage_bps) / Decimal(20000)
        return abs(c.position) * (c.ext_half_spread + slip + c.taker_fee_rate * c.mark)

    def evaluate(self, c: Context) -> Decision:
        d = self._evaluate(c)
        self.state = d.state
        return d

    def _evaluate(self, c: Context) -> Decision:
        f, r = self.cfg.flatten, self.cfg.risk
        step_pos = abs(c.position)
        if c.pending:
            return Decision("RECOVERY", "flat", False, sign_nothing=True, reasons=["pending_original"])
        if c.key_expires_ms is not None:
            left = c.key_expires_ms - c.now_ms
            if left <= 90_000:
                return Decision("STOPPED", "flat", False, sign_nothing=True, reasons=["key_expired"])
            if left <= r.key_expiry_margin_seconds * 1000:
                return Decision("REDUCE", "reduce" if step_pos else "flat", False,
                                cancel_entries=True, reasons=["key_expiring"])
        if not c.journal_healthy:
            return Decision("REDUCE", "reduce" if step_pos else "flat", False, cancel_entries=True,
                            reasons=["journal_unhealthy"])
        if not c.admission_open:
            reasons = c.admission_reasons or ["admission_closed"]
            if reasons == ["mark_lagging"]:
                return Decision("PAUSED", "reduce" if step_pos else "flat", False,
                                cancel_entries=True, reasons=reasons)
            return Decision("PAUSED", "flat", False, cancel_entries=True, reasons=reasons)
        if not c.fresh.ok:
            return Decision("PAUSED", "flat", False, cancel_entries=True, reasons=c.fresh.reasons)
        if not c.two_sided or c.mark is None:
            return Decision("PAUSED", "flat", False, cancel_entries=True,
                            reasons=["book_empty_or_one_sided"])
        # Loss stops: stay flat until the next hour / UTC day, then resume at base size.
        if self.day_halt_until is not None and c.now_ms >= self.day_halt_until:
            self.day_halt_until = None
        if self.hour_halt_until is not None and c.now_ms >= self.hour_halt_until:
            self.hour_halt_until = None
        if c.day_pnl is not None and c.day_pnl <= -r.day_loss_stop_usdc and self.day_halt_until is None:
            self.day_halt_until = day_start(c.now_ms) + DAY_MS
        if (c.hour_pnl is not None and c.hour_pnl <= -r.hour_loss_stop_usdc
                and self.hour_halt_until is None):
            self.hour_halt_until = hour_start(c.now_ms) + HOUR_MS
        if self.day_halt_until is not None:
            return Decision("DAY_HALT", "reduce" if step_pos else "flat", False,
                            cancel_entries=True, emergency_ioc=self._ioc_day(c),
                            reasons=["day_loss_stop"])
        if self.hour_halt_until is not None:
            return Decision("REDUCE", "reduce" if step_pos else "flat", False, cancel_entries=True,
                            reasons=["hour_loss_stop"])
        # Mandatory pre-midnight reduction toward flat.
        to_day_end = seconds_to_day_end(c.now_ms)
        if to_day_end <= f.day_window_seconds:
            return Decision("REDUCE", "reduce" if step_pos else "flat", False, cancel_entries=True,
                            emergency_ioc=self._ioc_day(c), reasons=["midnight_window"])
        if c.ritual_pending:
            return Decision("OBSERVE", "flat", False, reasons=["day_open_ritual"])
        # Conditional hourly reduction.
        to_hour_end = seconds_to_hour_end(c.now_ms)
        if to_hour_end <= f.hour_window_seconds and step_pos >= f.hour_min_steps * c.step:
            risk = self.hour_risk_usdc(c)
            if risk is None or risk >= f.hour_risk_usdc:
                ioc = False
                cost = self.ioc_cost_usdc(c)
                if (to_hour_end <= f.hour_emergency_seconds and risk is not None
                        and cost is not None and step_pos >= f.hour_emergency_min_steps * c.step
                        and risk >= f.hour_emergency_cost_multiple * cost):
                    ioc = True
                return Decision("REDUCE", "reduce", False, cancel_entries=True, emergency_ioc=ioc,
                                reasons=["hour_window_risk" if risk is not None
                                         else "hour_window_no_vol"])
        if step_pos >= self.cfg.inventory.soft_steps * c.step:
            return Decision("REDUCE", "reduce", False, reasons=["soft_cap"])
        if c.live and not self.dms_armed(c.now_mono):
            return Decision("QUOTE", "normal", False, reasons=["dms_unarmed"])
        return Decision("QUOTE", "normal", True)

    def _ioc_day(self, c: Context) -> bool:
        return (seconds_to_day_end(c.now_ms) <= self.cfg.flatten.day_emergency_seconds
                and abs(c.position) >= c.step)


def entry_invariants(cfg: Config, *, side: str, price: Decimal, quantity: Decimal,
                     position: Decimal, working_same_side: Decimal, step: Decimal,
                     mark: Decimal, leverage: Decimal | None, available: Decimal) -> list[str]:
    """Reasons a new entry must not be signed (empty list = allowed)."""
    problems = []
    hard = cfg.inventory.hard_steps * step
    worst = position + working_same_side + quantity if side == BUY else position - working_same_side - quantity
    if abs(worst) > hard:
        problems.append("hard_cap_if_all_fill")
    lev = leverage if leverage and leverage > 0 else Decimal(1)
    reserve = max(price, mark) * quantity / lev
    if available < reserve * (1 + cfg.inventory.margin_buffer_fraction):
        problems.append("margin_buffer")
    if side not in (BUY, SELL):
        problems.append("bad_side")
    return problems
