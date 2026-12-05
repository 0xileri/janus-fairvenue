"""Validated TOML configuration. Money and bps are decimal strings, never floats.

Secrets never live here: key, pin and custody paths come from the environment.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, get_type_hints

PINNED_COMMIT = "cfe897df2ab29153630e83a8365d95ca41ebc07e"
PINS_SHA256 = "ba25da81e3ebc9f6679a184993dbc4a64fd089684f54e174e8ad654b725232d4"
SETTLEMENT = "0xfd5e17a1a722e0890669aa8c71a024ea4e4277bd"
CONFIG_HASH = "0x416ca6d7eeae85857f387b55e829052eb6474065874774f299e09c0484364bbd"
CHAIN_ID = 421614
API_ORIGIN = "https://app.fairvenue.xyz/"


class ConfigError(ValueError):
    pass


@dataclass
class Approval:
    operator_approved: bool = False
    evidence: str = ""


@dataclass
class Paths:
    state_dir: str = "~/.janus"
    journal_db: str = "~/.janus/janus.sqlite"


@dataclass
class Market:
    symbol: str = "BTCUSDC"
    poll_seconds: Decimal = Decimal("2.5")
    account_reconcile_seconds: Decimal = Decimal("5")
    context_refresh_seconds: Decimal = Decimal("60")
    response_stale_seconds: Decimal = Decimal("6")
    mark_stale_seconds: Decimal = Decimal("15")
    clock_skew_warn_seconds: Decimal = Decimal("2")
    lp_refresh_min_levels: int = 3


@dataclass
class QuoteCfg:
    size_steps: int = 1
    improve_ticks: int = 1
    entry_min_mark_distance_ticks: int = 1
    # Hysteresis: a resting entry is cancelled only once it is this many ticks through the
    # mark (exits: this many ticks past their exit bound). New quotes still use the place cap.
    restriction_cancel_ticks: int = 3
    inventory_skew_bps: Decimal = Decimal("2")
    heavy_widen_ticks_max: int = 4
    light_tighten_ticks_max: int = 2
    vol_half_width_multiple: Decimal = Decimal("0")
    gtc_lifetime_seconds: int = 90
    # Retention: requote distances are fractions of the live external half-spread,
    # floored at requote_floor_ticks; discretionary cancels wait min_requote_seconds.
    reprice_half_spread_fraction: Decimal = Decimal("0.25")
    behind_half_spread_fraction: Decimal = Decimal("0.25")
    requote_floor_ticks: int = 50
    min_requote_seconds: Decimal = Decimal("20")


@dataclass
class ExitCfg:
    max_through_mark_bps: Decimal = Decimal("3")
    ioc_max_slippage_bps: int = 20
    one_shot_lifetime_seconds: int = 20


@dataclass
class Inventory:
    soft_steps: int = 3
    hard_steps: int = 5
    margin_buffer_fraction: Decimal = Decimal("0.5")


@dataclass
class Flatten:
    # The last hour_window_seconds of every UTC hour always cancel entries and reduce toward
    # flat; the last hour_emergency_seconds add a reduce-only IOC at 2+ steps of inventory.
    hour_window_seconds: int = 180
    hour_emergency_seconds: int = 30
    hour_emergency_min_steps: int = 2
    day_window_seconds: int = 600
    day_emergency_seconds: int = 60
    vol_lookback_minutes: int = 30


@dataclass
class Risk:
    hour_loss_stop_usdc: Decimal = Decimal("3")
    day_loss_stop_usdc: Decimal = Decimal("8")
    max_commands_per_minute: int = 10
    backoff_start_seconds: Decimal = Decimal("3")
    backoff_cap_seconds: Decimal = Decimal("60")
    # Quote until this long before the key expires, then cancel entries and go flat. All
    # signing stops 90 s before expiry whatever this says.
    key_expiry_margin_seconds: int = 120
    # Warn in the log, journal and status from this long before the key expires.
    key_warn_minutes: int = 180


@dataclass
class Dms:
    deadline_seconds: int = 90
    refresh_seconds: int = 30


@dataclass
class Settings:
    # Day-open ritual: switch to PNL fee mode when flat with no working orders.
    allow_fee_mode_change: bool = True
    target_fee_mode: str = "PNL"
    # Leverage changes only if the user opts in.
    allow_leverage_change: bool = False
    target_leverage: str = "keep"


@dataclass
class Scoring:
    flow_tolerance_usdc: Decimal = Decimal("0.5")


@dataclass
class Adaptive:
    enabled: bool = False
    max_size_steps: int = 2
    min_fills: int = 10
    markout_horizon_seconds: int = 30
    adverse_markout_bps: Decimal = Decimal("-1.0")
    adverse_widen_ticks: int = 3
    adverse_pause_seconds: int = 300


@dataclass
class Config:
    approval: Approval = field(default_factory=Approval)
    paths: Paths = field(default_factory=Paths)
    market: Market = field(default_factory=Market)
    quote: QuoteCfg = field(default_factory=QuoteCfg)
    exit: ExitCfg = field(default_factory=ExitCfg)
    inventory: Inventory = field(default_factory=Inventory)
    flatten: Flatten = field(default_factory=Flatten)
    risk: Risk = field(default_factory=Risk)
    dms: Dms = field(default_factory=Dms)
    settings: Settings = field(default_factory=Settings)
    scoring: Scoring = field(default_factory=Scoring)
    adaptive: Adaptive = field(default_factory=Adaptive)

    def path(self, value: str) -> Path:
        return Path(os.path.expanduser(value))

    @property
    def state_dir(self) -> Path:
        return self.path(self.paths.state_dir)

    @property
    def journal_db(self) -> Path:
        return self.path(os.environ.get("JANUS_DB_PATH") or self.paths.journal_db)


def _coerce(section: str, name: str, kind: Any, value: Any) -> Any:
    where = f"[{section}] {name}"
    if kind is Decimal:
        if isinstance(value, float):
            raise ConfigError(f"{where}: write decimals as strings, for example \"2.5\"")
        try:
            return Decimal(str(value))
        except InvalidOperation:
            raise ConfigError(f"{where}: not a decimal") from None
    if kind is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: must be true or false")
        return value
    if kind is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: must be a whole number")
        return value
    if kind is str:
        if not isinstance(value, str):
            raise ConfigError(f"{where}: must be a string")
        return value
    raise ConfigError(f"{where}: unsupported type")


def from_dict(raw: dict[str, Any]) -> Config:
    cfg = Config()
    hints = get_type_hints(Config)
    for section, values in raw.items():
        if section not in hints:
            raise ConfigError(f"unknown section [{section}]")
        if not isinstance(values, dict):
            raise ConfigError(f"[{section}] must be a table")
        target = getattr(cfg, section)
        kinds = get_type_hints(type(target))
        for name, value in values.items():
            if name not in kinds:
                raise ConfigError(f"unknown key [{section}] {name}")
            setattr(target, name, _coerce(section, name, kinds[name], value))
    validate(cfg)
    return cfg


def load(path: str | os.PathLike[str] | None) -> Config:
    if path is None:
        cfg = Config()
        validate(cfg)
        return cfg
    with open(path, "rb") as handle:
        return from_dict(tomllib.load(handle))


def validate(cfg: Config) -> None:
    def need(condition: bool, message: str) -> None:
        if not condition:
            raise ConfigError(message)

    q, e, i, f, r, d = cfg.quote, cfg.exit, cfg.inventory, cfg.flatten, cfg.risk, cfg.dms
    need(cfg.market.symbol == "BTCUSDC", "market.symbol must be BTCUSDC")
    need(Decimal("1") <= cfg.market.poll_seconds <= Decimal("10"), "market.poll_seconds 1..10")
    need(cfg.market.account_reconcile_seconds >= Decimal("2"), "account reconcile >= 2 s")
    need(cfg.market.response_stale_seconds > cfg.market.poll_seconds,
         "response_stale_seconds must exceed poll_seconds")
    need(q.size_steps >= 1, "quote.size_steps >= 1 (whole lots)")
    need(q.improve_ticks >= 0, "quote.improve_ticks >= 0")
    need(q.entry_min_mark_distance_ticks >= 1, "entries must stay at least 1 tick off the mark")
    need(q.inventory_skew_bps >= 0, "quote.inventory_skew_bps >= 0")
    need(q.heavy_widen_ticks_max >= 0 and q.light_tighten_ticks_max >= 0, "skew ticks >= 0")
    need(q.vol_half_width_multiple >= 0, "quote.vol_half_width_multiple >= 0")
    need(10 <= q.gtc_lifetime_seconds <= 23 * 3600, "quote.gtc_lifetime_seconds 10..82800")
    for name in ("reprice_half_spread_fraction", "behind_half_spread_fraction"):
        need(Decimal(0) < getattr(q, name) <= Decimal(1), f"quote.{name} must be in (0, 1]")
    need(q.requote_floor_ticks >= 1, "quote.requote_floor_ticks >= 1")
    need(1 <= q.restriction_cancel_ticks <= 100, "quote.restriction_cancel_ticks 1..100")
    need(Decimal(0) <= q.min_requote_seconds <= Decimal(300), "quote.min_requote_seconds 0..300")
    need(Decimal(0) <= e.max_through_mark_bps <= Decimal(20), "exit.max_through_mark_bps 0..20")
    need(1 <= e.ioc_max_slippage_bps <= 100, "exit.ioc_max_slippage_bps 1..100")
    need(15 <= e.one_shot_lifetime_seconds <= 30, "exit.one_shot_lifetime_seconds 15..30")
    need(1 <= i.soft_steps <= i.hard_steps, "1 <= inventory.soft_steps <= hard_steps")
    need(q.size_steps <= i.soft_steps, "quote.size_steps must not exceed inventory.soft_steps")
    need(i.margin_buffer_fraction >= 0, "inventory.margin_buffer_fraction >= 0")
    need(f.hour_emergency_seconds < f.hour_window_seconds <= 900, "hour flatten windows")
    need(f.day_emergency_seconds < f.day_window_seconds <= 3600, "day flatten windows")
    need(f.hour_emergency_min_steps >= 1, "flatten.hour_emergency_min_steps >= 1")
    need(f.vol_lookback_minutes >= 5, "flatten.vol_lookback_minutes >= 5")
    need(r.hour_loss_stop_usdc > 0 and r.day_loss_stop_usdc > 0, "loss stops must be positive")
    need(3 <= r.max_commands_per_minute <= 30, "risk.max_commands_per_minute 3..30")
    need(Decimal(0) < r.backoff_start_seconds <= r.backoff_cap_seconds, "backoff range")
    need(120 <= r.key_expiry_margin_seconds <= 3600, "risk.key_expiry_margin_seconds 120..3600")
    need(0 <= r.key_warn_minutes <= 1440, "risk.key_warn_minutes 0..1440")
    need(d.deadline_seconds >= 30 + d.refresh_seconds, "dms deadline >= refresh + 30 s")
    need(d.refresh_seconds >= 10, "dms.refresh_seconds >= 10")
    s = cfg.settings
    need(s.target_fee_mode in ("keep", "PNL", "FIXED"), "settings.target_fee_mode keep|PNL|FIXED")
    need(s.target_leverage == "keep" or (s.target_leverage.isdigit()
                                         and 1 <= int(s.target_leverage) <= 100),
         "settings.target_leverage keep or 1..100")
    a = cfg.adaptive
    need(1 <= a.max_size_steps <= 3, "adaptive.max_size_steps 1..3 (bounded)")
    need(a.max_size_steps <= i.soft_steps, "adaptive.max_size_steps <= inventory.soft_steps")
    need(a.min_fills >= 3, "adaptive.min_fills >= 3")
    need(a.markout_horizon_seconds in (5, 15, 30, 60), "adaptive.markout_horizon_seconds 5/15/30/60")
    need(a.adverse_widen_ticks >= 0 and a.adverse_pause_seconds >= 0, "adaptive bounds")


def require_approval(cfg: Config) -> None:
    """Operator approval gate before any network command (SDK requirement)."""
    if not cfg.approval.operator_approved or not cfg.approval.evidence.strip():
        raise ConfigError(
            "Operator approval is required before connecting to the testnet: set "
            "[approval] operator_approved = true and evidence = \"<where the operator approved "
            f"{API_ORIGIN} with settlement {SETTLEMENT}>\".")


@dataclass
class SecretPaths:
    key: Path
    incoming: Path
    installation: Path
    custody_dir: Path


def secret_paths(environ: dict[str, str] | None = None) -> tuple[SecretPaths | None, list[str]]:
    """Key, pin and custody paths from the environment. Returns what is missing, by name."""
    env = os.environ if environ is None else environ
    names = ("FAIRVENUE_BOT_KEY_PATH", "FAIRVENUE_INSTALLATION_PATH", "FAIRVENUE_CUSTODY_DIR")
    missing = [name for name in names if not env.get(name, "").strip()]
    if missing:
        return None, missing
    key = Path(os.path.expanduser(env["FAIRVENUE_BOT_KEY_PATH"]))
    incoming = env.get("FAIRVENUE_BOT_KEY_INCOMING_PATH", "").strip()
    return SecretPaths(
        key=key,
        incoming=Path(os.path.expanduser(incoming)) if incoming else key.parent / "incoming.json",
        installation=Path(os.path.expanduser(env["FAIRVENUE_INSTALLATION_PATH"])),
        custody_dir=Path(os.path.expanduser(env["FAIRVENUE_CUSTODY_DIR"])),
    ), []


def as_public_dict(cfg: Config) -> dict[str, Any]:
    """Config for logs: no paths that could point at secrets."""
    out: dict[str, Any] = {}
    for item in fields(cfg):
        section = getattr(cfg, item.name)
        if item.name == "paths":
            continue
        out[item.name] = {f.name: str(getattr(section, f.name)) for f in fields(section)}
    return out
