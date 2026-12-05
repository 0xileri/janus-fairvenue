"""Heartbeat file, one-line health status and optional Telegram alerts.

The engine writes ``heartbeat.json`` after every completed tick. ``python -m janus health``
(a systemd timer runs it every 5 minutes) reads it and the journal read-only, writes one line
to ``health.txt`` and, with ``--alert`` and a 0600 alerts file holding TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID, sends a Telegram message when JANUS restarts, a tick is older than 2
minutes, an hourly stamp is missed, or the key has under 90 minutes left. The token is never
logged or printed: errors show only an HTTP code or an exception type name.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .scoring import DAY_MS, HOUR_MS, MAX_STAMP_LAG_MS, day_start, hour_start

HEARTBEAT = "heartbeat.json"
HEALTH_LINE = "health.txt"
HEALTH_STATE = "health-state.json"
TICK_ALERT_S = 120
KEY_ALERT_MINUTES = 90
STAMP_GRACE_MS = MAX_STAMP_LAG_MS + 60_000  # A stamp is missed once 6 minutes have passed.
STAMP_LOOKBACK_HOURS = 6


def atomic_write(path: Path, text: str) -> None:
    """Write ``text`` owner-only, replacing ``path`` in one step."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)
    os.replace(tmp, path)


def write_heartbeat(state_dir: Path, data: dict[str, Any]) -> None:
    atomic_write(state_dir / HEARTBEAT, json.dumps(data, default=str))


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def utc(ms: int | None, fmt: str = "%H:%M:%S") -> str:
    if ms is None:
        return "-"
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime(fmt)


def _connect(db: Path) -> sqlite3.Connection | None:
    if not db.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn
    except sqlite3.Error:
        return None


def snapshot(state_dir: Path, db: Path, now_ms: int) -> dict[str, Any]:
    """Everything the status line and the alerts need, from local files only."""
    hb = read_json(state_dir / HEARTBEAT) or {}
    s: dict[str, Any] = {
        "now_ms": now_ms, "mode": hb.get("mode", "unknown"), "state": hb.get("state", "-"),
        "version": hb.get("version", "-"),
        "tick_age_s": None if hb.get("wall_ms") is None else max(0, (now_ms - int(hb["wall_ms"])) // 1000),
        "key_expires_ms": hb.get("key_expires_ms"), "agent": hb.get("agent"),
        "position": hb.get("position"), "working": hb.get("working"),
        "stamps": set(), "last_stamp": None, "fills_today": None, "starts_today": None,
        "last_started_ms": None, "stop_file": (state_dir / "STOP").exists()}
    conn = _connect(db)
    if conn is None:
        return s
    try:
        today = day_start(now_ms)
        since = hour_start(now_ms) - STAMP_LOOKBACK_HOURS * HOUR_MS
        rows = conn.execute("SELECT hour_ms, sampled_ms FROM boundaries WHERE hour_ms >= ? "
                            "ORDER BY hour_ms", (since,)).fetchall()
        s["stamps"] = {int(h) for h, _ in rows}
        last = conn.execute("SELECT hour_ms, sampled_ms FROM boundaries ORDER BY hour_ms DESC "
                            "LIMIT 1").fetchone()
        s["last_stamp"] = (int(last[0]), int(last[1])) if last else None
        s["fills_today"] = conn.execute("SELECT COUNT(*) FROM fills WHERE at_ms >= ?",
                                        (today,)).fetchone()[0]
        s["starts_today"] = conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'started' "
                                         "AND ts_ms >= ?", (today,)).fetchone()[0]
        started = conn.execute("SELECT ts_ms, data FROM events WHERE kind = 'started' "
                               "ORDER BY ts_ms DESC LIMIT 1").fetchone()
        s["last_started_ms"] = int(started[0]) if started else None
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return s


def key_minutes_left(s: dict[str, Any]) -> int | None:
    if s.get("key_expires_ms") is None:
        return None
    return int((int(s["key_expires_ms"]) - s["now_ms"]) // 60_000)


def status_line(s: dict[str, Any], alerts: str) -> str:
    stamp = "-"
    if s["last_stamp"]:
        hour, sampled = s["last_stamp"]
        stamp = f"{utc(hour, '%m-%d %H:%M')}+{(sampled - hour) // 1000}s"
    age = "-" if s["tick_age_s"] is None else f"{s['tick_age_s']}s"
    key = key_minutes_left(s)
    parts = [utc(s["now_ms"], "%Y-%m-%dT%H:%M:%SZ"), f"JANUS {s['version']}", f"mode={s['mode']}",
             f"state={s['state']}", f"tick_age={age}",
             f"key_left_min={'-' if key is None else key}",
             f"position={s['position'] if s['position'] is not None else '-'}",
             f"working={s['working'] if s['working'] is not None else '-'}",
             f"last_stamp={stamp}", f"fills_today={s['fills_today'] if s['fills_today'] is not None else '-'}",
             f"starts_today={s['starts_today'] if s['starts_today'] is not None else '-'}",
             f"alerts={alerts}"]
    if s["stop_file"]:
        parts.append("STOP_FILE")
    if key is not None and key < KEY_ALERT_MINUTES:
        parts.append("RENEW_KEY_NOW" if key > 0 else "KEY_EXPIRED")
    return " ".join(parts)


def due_alerts(s: dict[str, Any], state: dict[str, Any]) -> list[str]:
    """Messages to send now. Updates ``state`` so each incident is sent once."""
    now = s["now_ms"]
    out: list[str] = []
    first_run = "since_ms" not in state
    state.setdefault("since_ms", now)
    # Restart: a new 'started' event since the last check.
    started = s["last_started_ms"]
    if started is not None and not first_run and started > int(state.get("last_started_ms") or 0):
        out.append(f"JANUS started at {utc(started)} UTC (mode {s['mode']}, starts today "
                   f"{s['starts_today']}). It restarted, or was started by hand.")
    if started is not None:
        state["last_started_ms"] = started
    # Stale tick.
    age = s["tick_age_s"]
    stale = age is None or age > TICK_ALERT_S
    if stale and not state.get("tick_alerted"):
        state["tick_alerted"] = True
        out.append("JANUS has no heartbeat file." if age is None else
                   f"JANUS last completed a tick {age} s ago (mode {s['mode']}, state {s['state']}).")
    elif not stale and state.get("tick_alerted"):
        state["tick_alerted"] = False
        out.append(f"JANUS ticks again (last tick {age} s ago, state {s['state']}).")
    # Missed hourly stamps (live or dry-run only: observe reads no account).
    if s["mode"] in ("live", "dry_run"):
        alerted = set(state.get("stamp_alerted", []))
        first = max(hour_start(int(state["since_ms"])) + HOUR_MS,
                    hour_start(now) - STAMP_LOOKBACK_HOURS * HOUR_MS)
        for hour in range(first, hour_start(now) + 1, HOUR_MS):
            if now >= hour + STAMP_GRACE_MS and hour not in s["stamps"] and hour not in alerted:
                alerted.add(hour)
                out.append(f"JANUS missed the {utc(hour, '%m-%d %H:%M')} UTC hourly stamp "
                           f"(no account read within 5 min of the hour).")
        state["stamp_alerted"] = sorted(h for h in alerted if h >= now - DAY_MS)
    # Key expiry.
    key = key_minutes_left(s)
    expires = s.get("key_expires_ms")
    if key is not None and key <= 0 and state.get("key_expired_alerted") != expires:
        state["key_expired_alerted"] = expires
        out.append("JANUS key has EXPIRED: it signs nothing until a renewed key arrives. "
                   "Run deploy/renew-key-remote.sh HOST.")
    elif key is not None and 0 < key < KEY_ALERT_MINUTES and state.get("key_alerted") != expires:
        state["key_alerted"] = expires
        out.append(f"JANUS key expires at {utc(expires, '%H:%M')} UTC ({key} min left). "
                   "Renew it now: deploy/renew-key-remote.sh HOST.")
    return out


def load_alert_env(path: Path | None) -> tuple[str | None, str | None, str]:
    """(token, chat_id, status). Status is on, off or a reason alerts are refused."""
    if path is None or not path.exists():
        return None, None, "off"
    info = path.stat()
    if info.st_mode & 0o077:
        return None, None, "refused_env_not_0600"
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return None, None, "refused_env_owner"
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        values[name.strip().removeprefix("export ").strip()] = value.strip().strip("'\"")
    token, chat = values.get("TELEGRAM_BOT_TOKEN"), values.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return None, None, "off"
    return token, chat, "on"


def send_telegram(token: str, chat_id: str, text: str, timeout: float = 10.0) -> str | None:
    """Send one message. Returns None on success, else a code that never contains the token."""
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return None if response.status == 200 else f"http_{response.status}"
    except urllib.error.HTTPError as error:
        return f"http_{error.code}"
    except Exception as error:  # noqa: BLE001 - never echo the message: it may hold the URL.
        return type(error).__name__


def run_health(state_dir: Path, db: Path, out: Path, alert: bool, alerts_env: Path | None,
               now_ms: int | None = None, sender: Any = send_telegram) -> str:
    """Write the one-line status and send due alerts. Returns the line."""
    now = int(time.time() * 1000) if now_ms is None else now_ms
    s = snapshot(state_dir, db, now)
    token = chat = None
    status = "off"
    if alert:
        token, chat, status = load_alert_env(alerts_env)
    state_path = state_dir / HEALTH_STATE
    state = read_json(state_path) or {}
    messages = due_alerts(s, state)
    if token and chat and messages:
        errors = [code for code in (sender(token, chat, m) for m in messages) if code]
        if errors:
            status = f"send_failed_{errors[0]}"
    line = status_line(s, status)
    atomic_write(out, line + "\n")
    atomic_write(state_path, json.dumps(state))
    return line
