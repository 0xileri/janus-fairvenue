"""v1.3.4 uptime: key expiry guard and warnings, seamless rotation, heartbeat, watchdog, health."""

import asyncio
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from janus import cli
from janus.config import SecretPaths
from janus.health import (HEARTBEAT, load_alert_env, run_health, status_line, snapshot,
                          write_heartbeat)
from janus.journal import Journal
from janus.models import SELL
from janus.scoring import DAY_MS, HOUR_MS, day_start
from janus.systemd import notify

from tests.fakes import FakeAdapter, FakeClock, make_engine, warm


def run(coro):
    return asyncio.run(coro)


def places(adapter):
    return [a["order"] for a, _ in adapter.submits if a["type"] == "place"]


class UptimeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def engine(self, mode="live", **kw):
        return make_engine(self.tmp, mode, **kw)

    def events(self, engine, kind):
        return [json.loads(d) for (d,) in
                engine.journal.rows("SELECT data FROM events WHERE kind = ? ORDER BY rowid", (kind,))]

    def key_paths(self):
        keys = Path(self.tmp) / "keys"
        keys.mkdir()
        (keys / "key.json").write_text("old")
        return keys, SecretPaths(keys / "key.json", keys / "incoming.json", keys / "pins.json",
                                 Path(self.tmp) / "custody")


class KeyExpiry(UptimeCase):
    def test_quotes_until_two_minutes_then_goes_flat_and_waits(self):
        engine, clock, adapter = self.engine()
        adapter.expires_at_ms = clock.wall_ms() + 10 * 60_000
        run(warm(engine, ticks=3))
        self.assertTrue(places(adapter))  # Still quoting with 10 minutes left.
        clock.wall = adapter.expires_at_ms - 115_000  # Inside the 2-minute guard.
        adapter.position = "0.001"
        count = len(adapter.submits)
        run(warm(engine, ticks=3, seconds=2.5))
        after = [a for a, _ in adapter.submits[count:]]
        iocs = [a["order"] for a in after if a["type"] == "place" and a["order"]["order_type"] == "MARKET"]
        self.assertTrue(iocs)
        self.assertEqual((iocs[0]["side"], iocs[0]["quantity"], iocs[0]["reduce_only"]),
                         (SELL, "0.001", True))
        entries = [a for a in after if a["type"] == "place" and not a["order"]["reduce_only"]]
        self.assertEqual(entries, [])
        self.assertEqual(engine.decision.reasons, ["key_expiring"])
        clock.wall = adapter.expires_at_ms - 60_000  # Under 90 s: nothing is signed at all.
        count = len(adapter.submits)
        run(warm(engine, ticks=3, seconds=2.5))
        self.assertEqual(adapter.submits[count:], [])

    def test_warns_from_three_hours_before_expiry(self):
        engine, clock, adapter = self.engine()
        adapter.expires_at_ms = clock.wall_ms() + 3 * 3_600_000 + 60_000
        run(warm(engine, ticks=2))
        self.assertEqual(self.events(engine, "key_expiring"), [])
        with self.assertLogs("janus", "WARNING") as logs:
            while adapter.expires_at_ms - clock.wall_ms() > 130_000:
                clock.advance(60)
                run(engine.tick())
        warnings = self.events(engine, "key_expiring")
        self.assertGreaterEqual(len(warnings), 9)  # Every 30 min, then every 5 in the last 30.
        self.assertLessEqual(len(warnings), 13)
        self.assertGreaterEqual(warnings[0]["minutes_left"], 178)
        self.assertLessEqual(warnings[-1]["minutes_left"], 5)
        self.assertIn("expires_utc", warnings[0])
        self.assertTrue(any("key_expiring" in line for line in logs.output))
        line = cli.key_line(engine.cfg, engine.journal, clock.wall_ms())
        self.assertIn("RENEW SOON", line)


class Rotation(UptimeCase):
    def test_rotation_across_an_hour_boundary_keeps_the_stamp(self):
        keys, paths = self.key_paths()
        clock = FakeClock()
        hour_end = clock.wall - clock.wall % HOUR_MS + HOUR_MS
        clock.wall = hour_end - 62_000
        old, fresh = FakeAdapter(clock), FakeAdapter(clock)
        fresh.agent = "b" * 16
        fresh.expires_at_ms = clock.wall_ms() + 24 * 3_600_000
        fresh.fee_mode = "FIXED"  # The account went back to FIXED meanwhile.
        engine, clock, _ = self.engine(
            clock=clock, adapter=old, paths=paths, reopen=lambda p: fresh,
            validate_key=lambda p, k: {"agent": fresh.agent, "expires_at_ms": fresh.expires_at_ms})
        engine.ritual_day = day_start(clock.wall_ms())  # Today's day open already ran.
        run(warm(engine, ticks=24, seconds=2.5))  # Up to hh:59:58.
        self.assertEqual(clock.wall_ms(), hour_end - 2_000)
        (keys / "incoming.json").write_text("new")
        with self.assertLogs("janus", "INFO") as logs:
            run(engine.tick())  # The swap, 2 s before the hour.
        self.assertIs(engine.adapter, fresh)
        self.assertEqual(old.kinds()[-1], "kill_all")
        self.assertTrue(any('"key_rotated"' in l and "expires_utc" in l for l in logs.output))
        clock.advance(2.5)  # Past the boundary.
        run(warm(engine, ticks=30, seconds=2.5))
        stamps = engine.journal.boundaries(hour_end, hour_end)
        self.assertEqual(len(stamps), 1)
        self.assertLessEqual(stamps[0][1] - hour_end, 5_000)  # Stamped within 5 s of the hour.
        kinds = fresh.kinds()
        self.assertIn("fee_mode", kinds)  # PNL re-set with the new key...
        self.assertEqual(fresh.fee_mode, "PNL")
        self.assertTrue(self.events(engine, "settings_rechecked"))
        self.assertEqual(self.events(engine, "day_open"), [])  # ...without a second day open.
        self.assertIn("dead_man_switch", kinds)  # The new key arms its own switch...
        self.assertLess(kinds.index("dead_man_switch"), kinds.index("limit"))  # ...before entries.

    def test_failed_reopen_retries_and_signs_nothing_meanwhile(self):
        keys, paths = self.key_paths()
        clock = FakeClock()
        fresh = FakeAdapter(clock)
        failures = [OSError("custody busy")]

        def reopen(p):
            if failures:
                raise failures.pop()
            return fresh

        engine, clock, old = self.engine(
            clock=clock, paths=paths, reopen=reopen,
            validate_key=lambda p, k: {"agent": "b" * 16, "expires_at_ms": fresh.expires_at_ms})
        run(warm(engine, ticks=3))
        (keys / "incoming.json").write_text("new")
        run(engine.tick())
        self.assertTrue(engine.reopen_failed)
        self.assertEqual(self.events(engine, "reopen_failed")[0]["code"], "OSError")
        count, log = len(old.submits), len(old.log)
        run(warm(engine, ticks=3, seconds=2.5))  # Within the 15 s retry wait.
        self.assertEqual((len(old.submits), len(old.log)), (count, log))
        self.assertIsNot(engine.adapter, fresh)
        clock.advance(10)
        run(warm(engine, ticks=3, seconds=2.5))
        self.assertIs(engine.adapter, fresh)
        self.assertFalse(engine.reopen_failed)
        self.assertTrue(self.events(engine, "reopened"))
        self.assertIn("account", fresh.log)


class DayOpen(UptimeCase):
    def test_day_open_is_not_repeated_by_the_first_read_of_the_day(self):
        clock = FakeClock()
        day_end = day_start(clock.wall) + DAY_MS
        clock.wall = day_end - 10_000
        engine, clock, adapter = self.engine(clock=clock)
        run(warm(engine, ticks=2, seconds=3))  # Reads before midnight.
        clock.advance(6)
        engine.ritual_day = day_start(clock.wall_ms())  # The ritual ran at 00:00:00, before a read.
        run(engine.reconcile())  # The first read of the new day.
        self.assertEqual(engine.ritual_day, day_start(clock.wall_ms()))


class HeartbeatAndWatchdog(UptimeCase):
    def test_heartbeat_file_and_watchdog_ping_after_each_tick(self):
        engine, clock, adapter = self.engine()
        sent = []
        engine.notify = sent.append
        run(warm(engine, ticks=3))
        beat = json.loads((Path(self.tmp) / HEARTBEAT).read_text())
        self.assertEqual((beat["mode"], beat["key_expires_ms"], beat["agent"]),
                         ("live", adapter.expires_at_ms, adapter.agent))
        self.assertEqual(beat["position"], "0")
        self.assertGreaterEqual(beat["working"], 1)
        self.assertTrue(beat["dms_armed"])
        self.assertEqual(oct(os.stat(Path(self.tmp) / HEARTBEAT).st_mode & 0o777), "0o600")
        self.assertTrue(any(m.startswith("WATCHDOG=1\nSTATUS=") for m in sent))
        # A tick that raises writes no heartbeat and sends no ping.
        before, pings = beat["wall_ms"], len(sent)
        clock.advance(5)

        async def boom():
            raise RuntimeError("boom")

        engine.poll_public = boom
        with self.assertRaises(RuntimeError):
            run(engine.tick())
        self.assertEqual(json.loads((Path(self.tmp) / HEARTBEAT).read_text())["wall_ms"], before)
        self.assertEqual(len(sent), pings)

    def test_run_sends_ready_and_a_stop_file_exits_75(self):
        engine, clock, adapter = self.engine()
        sent = []
        engine.notify = sent.append
        (Path(self.tmp) / "STOP").write_text("")
        run(engine.run())
        self.assertEqual(sent[0], "READY=1")
        self.assertIn("STOPPING=1", sent)
        self.assertEqual(engine.stop_reason, "stop_file")
        self.assertEqual(cli.exit_code(engine), cli.EXIT_STOP_FILE)
        started = self.events(engine, "started")[0]
        self.assertEqual(started["expires_at_ms"], adapter.expires_at_ms)
        self.assertEqual(self.events(engine, "stopped")[0]["reason"], "stop_file")

    @unittest.skipUnless(hasattr(socket, "AF_UNIX") and os.name == "posix", "needs AF_UNIX")
    def test_notify_sends_one_datagram_to_notify_socket(self):
        path = os.path.join(self.tmp, "notify.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        server.bind(path)
        server.settimeout(2)
        try:
            with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path}):
                self.assertTrue(notify("WATCHDOG=1\nSTATUS=QUOTE"))
            self.assertEqual(server.recv(200), b"WATCHDOG=1\nSTATUS=QUOTE")
        finally:
            server.close()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertFalse(notify("READY=1"))
        with mock.patch.dict(os.environ, {"NOTIFY_SOCKET": path + ".missing"}):
            self.assertFalse(notify("READY=1"))  # Never raises.


class Health(UptimeCase):
    TOKEN = "123456:SECRET-test-token-value"

    def setUp(self):
        super().setUp()
        self.state = Path(self.tmp)
        self.db = self.state / "j.sqlite"
        self.journal = Journal(self.db)
        self.now = day_start(1_796_000_000_000) + 10 * HOUR_MS + 20 * 60_000  # 10:20 UTC.
        self.sent = []

    def sender(self, token, chat, text):
        self.sent.append((token, chat, text))
        return None

    def beat(self, wall_ms, expires_ms, **extra):
        write_heartbeat(self.state, {"version": "1.3.4", "mode": "live", "state": "QUOTE",
                                     "wall_ms": wall_ms, "key_expires_ms": expires_ms,
                                     "agent": "2ad47367aaaa", "position": "0", "working": 2, **extra})

    def env(self, mode=0o600):
        path = self.state / "alerts.env"
        path.write_text(f"TELEGRAM_BOT_TOKEN={self.TOKEN}\nTELEGRAM_CHAT_ID='42'\n")
        os.chmod(path, mode)
        return path

    def health(self, now, env):
        return run_health(self.state, self.db, self.state / "health.txt", True, env, now_ms=now,
                          sender=self.sender)

    def test_one_line_status_and_alerts_once_per_incident(self):
        hour = self.now - self.now % HOUR_MS
        self.journal.boundary(hour, hour + 5_000, 1010, 0)
        self.journal.db.execute("INSERT INTO events VALUES(?,?,?)", (hour - HOUR_MS, "started", "{}"))
        self.journal.db.execute("INSERT INTO fills(fill_key, at_ms) VALUES('f1', ?)", (hour,))
        env = self.env()
        self.beat(self.now - 3_000, self.now + 24 * 3_600_000)
        line = self.health(self.now, env)
        for part in ("mode=live", "state=QUOTE", "tick_age=3s", "key_left_min=1440", "position=0",
                     "working=2", "+5s", "fills_today=1", "starts_today=1", "alerts=on"):
            self.assertIn(part, line)
        self.assertEqual(self.sent, [])  # Healthy, and a first run never reports old starts.
        self.assertEqual((self.state / "health.txt").read_text().strip(), line)
        # Key under 90 minutes: one alert, not repeated.
        self.beat(self.now + 300_000 - 2_000, self.now + 300_000 + 80 * 60_000)
        self.health(self.now + 300_000, env)
        self.health(self.now + 300_000, env)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("80 min left", self.sent[0][2])
        # A stale tick, then recovery.
        later = self.now + 600_000
        self.beat(later - 200_000, self.now + 24 * 3_600_000)
        self.health(later, env)
        self.assertIn("last completed a tick 200 s ago", self.sent[-1][2])
        self.beat(later + 60_000 - 1_000, self.now + 24 * 3_600_000)
        self.health(later + 60_000, env)
        self.assertIn("ticks again", self.sent[-1][2])
        # The next hour gets no stamp: one missed-stamp alert after 6 minutes.
        next_hour = hour + HOUR_MS
        for at in (next_hour + 200_000, next_hour + 7 * 60_000, next_hour + 12 * 60_000):
            self.beat(at - 2_000, self.now + 24 * 3_600_000)
            self.health(at, env)
        missed = [t for _, _, t in self.sent if "missed" in t]
        self.assertEqual(len(missed), 1)
        self.assertIn("11:00 UTC hourly stamp", missed[0])
        # A restart.
        self.journal.db.execute("INSERT INTO events VALUES(?,?,?)", (next_hour + 13 * 60_000,
                                                                     "started", "{}"))
        self.beat(next_hour + 15 * 60_000 - 2_000, self.now + 24 * 3_600_000)
        self.health(next_hour + 15 * 60_000, env)
        self.assertIn("JANUS started at 11:13:00 UTC", self.sent[-1][2])
        # The token is only ever handed to the sender.
        for name in ("health.txt", "health-state.json", HEARTBEAT):
            self.assertNotIn(self.TOKEN, (self.state / name).read_text())
        self.assertTrue(all(token == self.TOKEN and chat == "42" for token, chat, _ in self.sent))

    def test_alerts_refused_unless_env_file_is_owner_only(self):
        self.beat(self.now - 1_000, self.now + 60 * 60_000)  # Would alert: key under 90 min.
        line = self.health(self.now, self.env(0o644))
        self.assertIn("alerts=refused_env_not_0600", line)
        self.assertEqual(self.sent, [])
        self.assertEqual(load_alert_env(self.state / "missing.env")[2], "off")
        self.assertNotIn(self.TOKEN, line)

    def test_send_failure_is_reported_without_the_token(self):
        self.beat(self.now - 1_000, self.now + 60 * 60_000)

        def failing(token, chat, text):
            return "http_401"

        line = run_health(self.state, self.db, self.state / "health.txt", True, self.env(),
                          now_ms=self.now, sender=failing)
        self.assertIn("alerts=send_failed_http_401", line)
        self.assertIn("RENEW_KEY_NOW", line)

    def test_no_heartbeat_and_no_journal(self):
        s = snapshot(self.state / "empty", self.state / "none.sqlite", self.now)
        line = status_line(s, "off")
        self.assertIn("mode=unknown", line)
        self.assertIn("tick_age=-", line)


if __name__ == "__main__":
    unittest.main()
