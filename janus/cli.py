"""``python -m janus`` commands: observe, dry-run, live, flatten, status, report, health."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .config import API_ORIGIN, Config, ConfigError, load, require_approval, secret_paths
from .autopsy import trade_summary
from .journal import Journal
from .scoring import DAY_MS, day_start, day_stats, volumes

log = logging.getLogger("janus")
# Exit status after a stop by the STOP file. The systemd unit lists it in
# RestartPreventExitStatus, so a deliberate stop is not undone by Restart=always.
EXIT_STOP_FILE = 75


def private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and force it owner-only. mkdir's mode skips parents."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def setup_logging(cfg: Config) -> None:
    private_dir(cfg.state_dir)
    logs = private_dir(cfg.state_dir / "logs")
    fmt = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
    fmt.converter = time.gmtime
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(logs / "janus.log", maxBytes=10_000_000,
                                             backupCount=5, encoding="utf-8"),
        logging.StreamHandler(sys.stdout)]
    for handler in handlers:
        handler.setFormatter(fmt)
    log.handlers[:] = handlers
    log.setLevel(logging.INFO)


class ProcessLock:
    """One JANUS process per state directory (and therefore per key)."""

    def __init__(self, path: Path) -> None:
        import fcntl

        private_dir(path.parent)
        self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"Another JANUS process holds {path}.") from None


def journal_for(cfg: Config) -> Journal:
    return Journal(cfg.journal_db)


async def run_engine(engine: Any) -> None:
    from .systemd import notify

    engine.notify = notify  # READY, WATCHDOG and STATUS for Type=notify units; no-op elsewhere.
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, engine.stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    await engine.run()


def exit_code(engine: Any) -> int:
    return EXIT_STOP_FILE if engine.stop_reason == "stop_file" else 0


def open_signed(cfg: Config) -> tuple[Any, Any]:
    paths, missing = secret_paths()
    if missing:
        raise SystemExit("Missing environment variables (paths only, never key contents): "
                         + ", ".join(missing) + ". See .env.example. Nothing was sent.")
    from .sdk_adapter import SignedAdapter

    adapter, initialized = SignedAdapter.open(paths)
    log.info(json.dumps({"event": "key", "agent": adapter.agent,
                         "expires_utc": datetime.fromtimestamp(adapter.expires_at_ms / 1000,
                                                               timezone.utc).isoformat(),
                         "custody_initialized": initialized}))
    return adapter, paths


def cmd_observe(cfg: Config, args: argparse.Namespace) -> int:
    require_approval(cfg)
    from .engine import Engine
    from .sdk_adapter import PublicMarket

    ProcessLock(cfg.state_dir / "janus.lock")
    engine = Engine(cfg, "observe", journal_for(cfg), public=PublicMarket(API_ORIGIN))
    asyncio.run(run_engine(engine))
    return exit_code(engine)


def cmd_dry_run(cfg: Config, args: argparse.Namespace) -> int:
    require_approval(cfg)
    from .engine import Engine
    from .sdk_adapter import PublicMarket

    paths, missing = secret_paths()
    if missing:
        print("dry-run needs these environment variables (paths only): " + ", ".join(missing)
              + ". Nothing was sent.", file=sys.stderr)
        return 2
    ProcessLock(cfg.state_dir / "janus.lock")
    adapter, paths = open_signed(cfg)

    async def main() -> None:
        context = await adapter.snapshot_public()
        log.info(json.dumps({"event": "dry_run_context", "note": "Signed context read. "
                             "No order, cancel, setting or dead man's switch.", **context},
                            default=str))
        engine = Engine(cfg, "dry_run", journal_for(cfg), public=PublicMarket(API_ORIGIN),
                        adapter=adapter, paths=paths)
        if args.once:
            await engine.tick()
            engine.last_public = -1e9
            await engine.tick()
            adapter.close()
        else:
            await run_engine(engine)

    asyncio.run(main())
    return 0


def cmd_live(cfg: Config, args: argparse.Namespace) -> int:
    if not args.confirm_testnet:
        raise SystemExit("live needs --confirm-testnet (FairVenue TS2 season 2 TESTNET only).")
    require_approval(cfg)
    from .engine import Engine
    from .sdk_adapter import PublicMarket, SignedAdapter

    ProcessLock(cfg.state_dir / "janus.lock")
    adapter, paths = open_signed(cfg)
    engine = Engine(cfg, "live", journal_for(cfg), public=PublicMarket(API_ORIGIN),
                    adapter=adapter, paths=paths, flatten_on_stop=args.flatten_on_stop,
                    reopen=lambda p: SignedAdapter.open(p)[0])
    asyncio.run(run_engine(engine))
    return exit_code(engine)


def cmd_flatten(cfg: Config, args: argparse.Namespace) -> int:
    if not args.confirm_testnet:
        raise SystemExit("flatten needs --confirm-testnet (FairVenue TS2 season 2 TESTNET only).")
    require_approval(cfg)
    from .engine import Engine
    from .sdk_adapter import PublicMarket

    ProcessLock(cfg.state_dir / "janus.lock")
    adapter, paths = open_signed(cfg)

    async def main() -> None:
        engine = Engine(cfg, "flatten", journal_for(cfg), public=PublicMarket(API_ORIGIN),
                        adapter=adapter, paths=paths)
        await engine.poll_public()
        await engine.reconcile()
        position = await engine.flatten()
        log.info(json.dumps({"event": "flatten_result", "position": str(position)}))
        adapter.close()

    asyncio.run(main())
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    journal = Journal(args.db or cfg.journal_db)
    now = int(time.time() * 1000)
    stats = day_stats(journal.boundaries(day_start(now), day_start(now) + DAY_MS), day_start(now))
    equity = journal.rows("SELECT ts_ms, equity, position, mark FROM equity ORDER BY ts_ms DESC LIMIT 1")
    fills = journal.rows("SELECT role, price, quantity FROM fills WHERE at_ms >= ?", (day_start(now),))
    events = journal.rows("SELECT ts_ms, kind, data FROM events ORDER BY ts_ms DESC LIMIT 8")
    vol = volumes(fills)
    print(f"JANUS {__version__} status (local journal, estimates only)")
    print(f"  {key_line(cfg, journal, now)}")
    from .health import HEARTBEAT, read_json
    beat = read_json(cfg.state_dir / HEARTBEAT)
    if beat and beat.get("wall_ms"):
        reasons = f" {beat['reasons']}" if beat.get("reasons") else ""
        print(f"  last tick {max(0, now - int(beat['wall_ms'])) // 1000} s ago: mode {beat.get('mode')},"
              f" state {beat.get('state')}{reasons}, working {beat.get('working')},"
              f" dms armed {beat.get('dms_armed')}, fee mode {beat.get('fee_mode')}")
    if equity:
        ts, eq, pos, mark = equity[0]
        print(f"  last equity {eq} at {datetime.fromtimestamp(ts / 1000, timezone.utc):%Y-%m-%d %H:%M:%S}Z,"
              f" position {pos}, mark {mark}")
    print(f"  today: stamps {stats.stamps}/25, returns {len(stats.returns)}/24, "
          f"maker {vol['maker']:.2f} USDC, taker {vol['taker']:.2f} USDC, fills {len(fills)}")
    print(f"  provisional Sharpe pop/sample: {stats.sharpe_pop} / {stats.sharpe_sample}")
    print(f"  public trades today: {trade_summary(journal, day_start(now), now + 1).line()}")
    for ts, kind, data in events:
        print(f"  {datetime.fromtimestamp(ts / 1000, timezone.utc):%H:%M:%S}Z {kind} {data[:120]}")
    return 0


def key_line(cfg: Config, journal: Journal, now: int) -> str:
    """The current key's expiry, from the heartbeat or the last start or rotation event."""
    from .health import HEARTBEAT, read_json

    beat = read_json(cfg.state_dir / HEARTBEAT) or {}
    agent, expires = beat.get("agent"), beat.get("key_expires_ms")
    if expires is None:
        for (data,) in journal.rows("SELECT data FROM events WHERE kind IN ('started', 'key_rotated')"
                                    " ORDER BY ts_ms DESC LIMIT 5"):
            values = json.loads(data)
            if values.get("expires_at_ms"):
                agent, expires = values.get("agent"), int(values["expires_at_ms"])
                break
    if expires is None:
        return "key: unknown (no heartbeat or key event yet)"
    left = (int(expires) - now) / 60_000
    when = datetime.fromtimestamp(int(expires) / 1000, timezone.utc)
    note = ""
    if left <= 0:
        note = " EXPIRED: renew with deploy/renew-key-remote.sh HOST"
    elif left <= cfg.risk.key_warn_minutes:
        note = (f" RENEW SOON (quoting stops {cfg.risk.key_expiry_margin_seconds // 60} min before"
                " expiry): deploy/renew-key-remote.sh HOST")
    return (f"key: agent {str(agent)[:8]}..., expires {when:%Y-%m-%d %H:%M} UTC, "
            f"{left / 60:.1f} h ({left:.0f} min) left{note}")


def cmd_health(cfg: Config, args: argparse.Namespace) -> int:
    from .health import HEALTH_LINE, run_health

    private_dir(cfg.state_dir)
    out = Path(args.out).expanduser() if args.out else cfg.state_dir / HEALTH_LINE
    env = Path(args.alerts_env).expanduser() if args.alerts_env else None
    print(run_health(cfg.state_dir, Path(args.db or cfg.journal_db), out, args.alert, env))
    return 0


def cmd_report(cfg: Config, args: argparse.Namespace) -> int:
    from .autopsy import build_report

    journal = Journal(args.db or cfg.journal_db)
    day = datetime.strptime(args.day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    day_ms = int(day.timestamp() * 1000)
    fees = {}
    latest = journal.rows("SELECT data FROM events WHERE kind = 'fee_schedule' ORDER BY ts_ms DESC LIMIT 1")
    if latest:
        from decimal import Decimal
        fees = {k: Decimal(v) for k, v in json.loads(latest[0][0]).items()}
    text = build_report(journal, day_ms, fees)
    out = Path(args.out) if args.out else cfg.state_dir / "reports" / f"janus-report-{args.day}.md"
    if not args.out:
        private_dir(out.parent)
    out.write_text(text, encoding="utf-8")
    print(f"Report written to {out}")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="janus", description="JANUS FairVenue TESTNET maker bot")
    parser.add_argument("--version", action="version", version=f"janus {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("observe", "dry-run", "live", "flatten", "status", "report", "health"):
        p = sub.add_parser(name)
        p.add_argument("--config", help="TOML config without secrets")
        if name in ("live", "flatten"):
            p.add_argument("--confirm-testnet", action="store_true")
        if name == "live":
            p.add_argument("--flatten-on-stop", action="store_true")
        if name == "dry-run":
            p.add_argument("--once", action="store_true")
        if name in ("status", "report", "health"):
            p.add_argument("--db", help="journal path (default from config)")
        if name == "report":
            p.add_argument("--day", required=True, help="UTC day, YYYY-MM-DD")
            p.add_argument("--out", help="output Markdown path")
        if name == "health":
            p.add_argument("--out", help="status line path (default <state_dir>/health.txt)")
            p.add_argument("--alert", action="store_true", help="send due Telegram alerts")
            p.add_argument("--alerts-env", help="0600 file with TELEGRAM_BOT_TOKEN and "
                           "TELEGRAM_CHAT_ID (never logged)")
    args = parser.parse_args(argv)
    try:
        cfg = load(args.config)
    except (ConfigError, OSError) as error:
        raise SystemExit(f"Config error: {error}") from None
    if args.command in ("observe", "dry-run", "live", "flatten"):
        setup_logging(cfg)
    handler = {"observe": cmd_observe, "dry-run": cmd_dry_run, "live": cmd_live,
               "flatten": cmd_flatten, "status": cmd_status, "report": cmd_report,
               "health": cmd_health}[args.command]
    try:
        raise SystemExit(handler(cfg, args))
    except ConfigError as error:
        raise SystemExit(str(error)) from None
