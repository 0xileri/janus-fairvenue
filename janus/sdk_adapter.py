"""Thin adapter over the pinned native SDK plus the public ``native_market`` read.

This is the only module that imports ``fairvenue_schema6``. It never reads, prints or
returns key material: the SDK loads the key file itself, and only public fields
(agent id, expiry) leave this module.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import shutil
import ssl
import time
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .config import CONFIG_HASH, PINS_SHA256, SETTLEMENT, SecretPaths
from .models import (SIDES, AccountState, FillView, Level, MarketSnapshot, Outcome, OrderView,
                     PublicTrade)

NOT_PLACED = ("rejected", "invalid_request", "admission_closed", "rate_limited")
TERMINAL = ("accepted", "rejected", "not_placed", "not_settled")
FEE_MODES = {0: "FIXED", 1: "PNL", "0": "FIXED", "1": "PNL", "FIXED": "FIXED", "PNL": "PNL"}
MAX_PUBLIC_BYTES = 262_144


class PublicError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _ms(value: Any) -> int | None:
    return None if value is None else int(value)


def _levels(rows: list[dict[str, Any]]) -> list[Level]:
    return [Level(Decimal(str(row["price"])), Decimal(str(row["quantity"]))) for row in rows]


# Public market --------------------------------------------------------------------


class PublicMarket:
    """Bounded, uncredentialed ``POST /api/v1/info`` reads against the approved origin."""

    def __init__(self, api_url: str, timeout: float = 10.0) -> None:
        url = urlsplit(api_url)
        if url.scheme != "https" or not url.hostname or url.path != "/" or url.query:
            raise ValueError("public API origin must be an https origin ending in /")
        self.host, self.port, self.timeout = url.hostname, url.port, timeout

    async def native_market(self) -> MarketSnapshot:
        raw = await asyncio.wait_for(asyncio.to_thread(self._post, {"type": "native_market"}),
                                     self.timeout + 5)
        return parse_public_market(raw, time.monotonic(), int(time.time() * 1000))

    def _post(self, body: dict[str, str]) -> dict[str, Any]:
        data = json.dumps(body, separators=(",", ":")).encode()
        connection = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                 context=ssl.create_default_context())
        try:
            connection.request("POST", "/api/v1/info", body=data, headers={
                "Content-Type": "application/json", "Accept": "application/json",
                "Cache-Control": "no-store", "Connection": "close",
                "User-Agent": f"janus/{__version__}",
                "X-FairVenue-Testnet-Deployment": SETTLEMENT})
            response = connection.getresponse()
            status, payload = response.status, response.read(MAX_PUBLIC_BYTES + 1)
        except (OSError, http.client.HTTPException):
            raise PublicError("unavailable") from None
        finally:
            connection.close()
        if status == 429:
            raise PublicError("rate_limited")
        if status != 200 or len(payload) > MAX_PUBLIC_BYTES:
            raise PublicError("unavailable")
        try:
            value = json.loads(payload.decode("utf-8"), parse_float=Decimal)
        except ValueError:
            raise PublicError("response_invalid") from None
        if not isinstance(value, dict):
            raise PublicError("response_invalid")
        return value


def parse_public_market(raw: dict[str, Any], mono: float, wall_ms: int) -> MarketSnapshot:
    if (raw.get("environment") != "TESTNET" or raw.get("symbol") != "BTCUSDC"
            or str(raw.get("settlement", "")).lower() != SETTLEMENT
            or str(raw.get("config_hash", "")).lower() != CONFIG_HASH):
        raise PublicError("foreign_deployment")
    rules = raw.get("market_rules") or {}
    admission = raw.get("admission") or {}
    fees = {key: Decimal(str(value)) for key, value in (raw.get("fee_schedule") or {}).items()}
    mark = raw.get("mark_price")
    return MarketSnapshot(
        source="public", received_mono=mono, received_wall_ms=wall_ms,
        server_time_ms=_ms(raw.get("protocol_time_ms")),
        mark=Decimal(str(mark)) if mark is not None else None,
        mark_observed_ms=_ms(raw.get("mark_observed_at_ms")),
        bids=_levels(raw.get("bids") or []), asks=_levels(raw.get("asks") or []),
        tick=Decimal(str(rules["tick_size"])), step=Decimal(str(rules["step_size"])),
        admission_open=bool(admission.get("open")),
        admission_reasons=list(admission.get("reasons") or []), fees=fees,
        trades=parse_trades(raw.get("trades") or []))


def parse_trades(rows: list[Any]) -> list[PublicTrade]:
    """Public prints (the server keeps the latest 50). A malformed row is skipped, never fatal."""
    out = []
    for row in rows:
        try:
            side = row["side"]  # The taker's side.
            if side not in SIDES:
                continue
            out.append(PublicTrade(str(row["trade_id"]), int(row["timestamp_ms"]), side,
                                   Decimal(str(row["price"])), Decimal(str(row["quantity"]))))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
    return out


# Signed account view ----------------------------------------------------------------


def parse_view(read: dict[str, Any], mono: float, wall_ms: int) -> AccountState:
    """``client.account()`` reply to an AccountState. Exact decimal strings throughout."""
    view, context = read["view"], read.get("context")
    market = view["market"]
    snap = MarketSnapshot(
        source="account", received_mono=mono, received_wall_ms=wall_ms,
        server_time_ms=_ms(view.get("observed_at_ms")),
        mark=Decimal(market["mark_price"]) if market.get("mark_price") else None,
        mark_observed_ms=_ms(market.get("mark_observed_at_ms")),
        bids=_levels(market.get("bids") or []), asks=_levels(market.get("asks") or []),
        tick=Decimal(market["tick_size"]), step=Decimal(market["step_size"]),
        admission_open=view.get("admission") == "open",
        admission_reasons=[] if view.get("admission") == "open" else [str(view.get("admission"))])
    soft = view.get("account")
    orders = []
    for row in view.get("orders") or []:
        pending = row["status"] == "pending"
        orders.append(OrderView(
            order_id=row["order_id"], status=row["status"],
            side=None if pending else row.get("side"),
            price=None if pending else Decimal(row["price"]),
            quantity=None if pending else Decimal(row["quantity"]),
            filled=None if pending else Decimal(row["filled"]),
            remaining=None if pending else Decimal(row["remaining"]),
            expires_at_ms=None if pending else _ms(row.get("expires_at_ms")),
            post_only=None if pending else row.get("post_only"),
            reduce_only=None if pending else row.get("reduce_only")))
    fills = []
    for row in view.get("fills") or []:
        settlement = row.get("settlement")
        state = settlement.get("state") if isinstance(settlement, dict) else str(settlement)
        fills.append(FillView(
            key=f"{row['lineage']}:{row['position']}", order_id=row["order_id"],
            at_ms=int(row["at_ms"]), side=row["side"], role=row["role"], kind=row["kind"],
            price=Decimal(row["price"]), quantity=Decimal(row["quantity"]),
            fee=Decimal(row["fee"]), settlement=state or "unknown"))
    history = view.get("history") or {}
    state = AccountState(
        received_mono=mono, observed_ms=int(view["observed_at_ms"]), funded=soft is not None,
        wallet=Decimal(soft["wallet_balance"]) if soft else Decimal(0),
        realized_pnl=Decimal(soft["realized_pnl"]) if soft else Decimal(0),
        funding_paid=Decimal(soft["funding_paid"]) if soft else Decimal(0),
        position=Decimal(soft["position_quantity"]) if soft else Decimal(0),
        entry_price=(Decimal(soft["position_entry_price"])
                     if soft and soft.get("position_entry_price") is not None else None),
        reserved_margin=Decimal(soft["reserved_order_margin"]) if soft else Decimal(0),
        locked_margin=Decimal(soft["locked_position_margin"]) if soft else Decimal(0),
        orders=orders, fills=fills, trading_enabled=bool(view.get("trading_enabled")),
        admission=str(view.get("admission")), order_count=int(history.get("order_count", 0)),
        fill_count=int(history.get("fill_count", 0)),
        fills_truncated=bool(history.get("fills_truncated")), market=snap)
    if context:
        apply_context(state, context)
    return state


def apply_context(state: AccountState, context: dict[str, Any]) -> None:
    state.fee_mode = FEE_MODES.get(context.get("fee_mode"))
    leverage = context.get("leverage")
    state.leverage = Decimal(str(leverage)) if leverage is not None else None
    state.account_settings_enabled = context.get("account_settings_enabled")
    admission = context.get("admission") or {}
    if admission:
        state.market.admission_open = bool(admission.get("open"))
        state.market.admission_reasons = list(admission.get("reasons") or [])


# Signed client ---------------------------------------------------------------------


def install_pins(target: Path) -> Path:
    """Copy the packaged reviewed pins once to an owner-only file. Never overwrites."""
    import fairvenue_schema6

    if not target.exists():
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        source = (Path(fairvenue_schema6.__file__).parent / "deployments"
                  / "arbitrum-sepolia-ts2.json")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle, open(source, "rb") as src:
            shutil.copyfileobj(src, handle)
    return target


class SignedAdapter:
    """One SDK client for one key, with that key's own custody namespace."""

    def __init__(self, client: Any, agent: str, expires_at_ms: int, api_url: str) -> None:
        self.client, self.agent, self.expires_at_ms, self.api_url = client, agent, expires_at_ms, api_url

    # Construction ------------------------------------------------------------------

    @staticmethod
    def load_installation(paths: SecretPaths) -> Any:
        from fairvenue_schema6 import load_native_testnet_installation

        return load_native_testnet_installation(str(install_pins(paths.installation)),
                                                expected_sha256=PINS_SHA256)

    @staticmethod
    def key_public(installed: Any, key: Path) -> dict[str, Any]:
        from fairvenue_schema6 import load_native_testnet_agent_key

        _, grant = load_native_testnet_agent_key(str(key), policy=installed.policy,
                                                 approved_api_url=installed.api_url)
        material = grant["material"]
        return {"agent": material["agent_public_key"][2:18],
                "expires_at_ms": int(material["expires_at_ms"])}

    @classmethod
    def open(cls, paths: SecretPaths, key: Path | None = None) -> tuple["SignedAdapter", bool]:
        """Open ``key`` (default the current key). Returns (adapter, custody_initialized).

        The key's custody folder ``<custody_dir>/<agent id>/`` marks an established
        namespace. It is created with initialize=True only when absent. A present folder
        whose database is missing fails closed in the SDK.
        """
        from fairvenue_schema6 import NativeTestnetClient

        key = key or paths.key
        installed = cls.load_installation(paths)
        public = cls.key_public(installed, key)
        paths.custody_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(paths.custody_dir, 0o700)
        folder = paths.custody_dir / public["agent"]
        initialize = not folder.exists()
        if initialize:
            folder.mkdir(mode=0o700)
        os.chmod(folder, 0o700)
        client = NativeTestnetClient.from_credentials(
            str(key), policy=installed.policy, approved_api_url=installed.api_url,
            custody_path=str(folder / "original.sqlite"), initialize=initialize)
        return cls(client, public["agent"], public["expires_at_ms"], installed.api_url), initialize

    # Calls -------------------------------------------------------------------------

    def has_pending(self) -> bool:
        return bool(self.client.has_pending_request())

    def admission_reasons(self) -> list[str]:
        context = self.client.last_context() or {}
        return list((context.get("admission") or {}).get("reasons") or [])

    async def snapshot_public(self) -> dict[str, Any]:
        """Signed context with only public, loggable fields."""
        context = (await self.client.snapshot())["context"]
        return {"fee_mode": FEE_MODES.get(context.get("fee_mode")),
                "leverage": context.get("leverage"), "admission": context.get("admission"),
                "account_settings_enabled": context.get("account_settings_enabled")}

    async def account(self, with_context: bool) -> AccountState:
        read = await self.client.account(with_context=with_context)
        return parse_view(read, time.monotonic(), int(time.time() * 1000))

    async def submit(self, action: dict[str, Any], lifetime_ms: int) -> Outcome:
        started = time.monotonic()
        try:
            result = await self.client.submit(action, lifetime_ms=lifetime_ms)
        except Exception as error:  # noqa: BLE001 - the SDK raises content-free AgentError.
            rtt = int((time.monotonic() - started) * 1000)
            code = getattr(error, "code", "unavailable")
            if code == "outcome_unknown" or self.has_pending():
                return Outcome("outcome_unknown", code, rtt_ms=rtt)
            if code in NOT_PLACED:
                return Outcome("not_placed", code, rtt_ms=rtt)
            return Outcome("failed", code, rtt_ms=rtt)  # Refused before admission.
        rtt = int((time.monotonic() - started) * 1000)
        status = result["recovery"].get("status")
        order_id = (result.get("ack") or {}).get("order_id")
        return Outcome(status if status in TERMINAL else "outcome_unknown",
                       result["recovery"].get("reason"), order_id=order_id, rtt_ms=rtt)

    async def recover(self) -> str:
        try:
            result = await self.client.recover_original()
        except Exception as error:  # noqa: BLE001
            code = getattr(error, "code", "unavailable")
            return "nothing_pending" if code == "no_pending_request" else f"error:{code}"
        return str(result.get("status"))

    def close(self) -> None:
        self.client.close()
