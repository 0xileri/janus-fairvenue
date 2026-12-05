"""The 24 h offline rehearsal (tests/rehearsal.py): every hourly stamp survives a restart and a
key rotation, the hours end flat or nearly, and the new key re-sets PNL and arms its switch."""

import tempfile
import unittest
from decimal import Decimal

from janus.scoring import DAY_MS, HOUR_MS, MAX_STAMP_LAG_MS

from tests.rehearsal import rehearse, summary


class FullDay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.r = rehearse(tempfile.mkdtemp())
        cls.s = summary(cls.r)
        cls.day = cls.r.day_ms

    def test_24_valid_hourly_returns(self):
        bounds, stats = self.s["boundaries"], self.s["stats"]
        self.assertEqual([h for h, *_ in bounds], [self.day + k * HOUR_MS for k in range(25)])
        for hour, sampled, _, _ in bounds:
            self.assertLessEqual(sampled - hour, 5_000)  # Well inside the 5 min limit.
            self.assertLessEqual(sampled - hour, MAX_STAMP_LAG_MS)
        self.assertEqual((stats.stamps, len(stats.returns)), (25, 24))
        self.assertTrue(stats.complete)
        self.assertTrue(stats.nonzero_variance)

    def test_fills_every_hour_and_flat_at_hour_ends(self):
        for k in range(24):
            hour = self.day + k * HOUR_MS
            self.assertTrue(any(hour <= at < hour + HOUR_MS for at, _ in self.s["fills"]), k)
            position = self.r.hour_end_positions[hour]
            self.assertLess(abs(position), Decimal("0.002"), k)  # The hour IOC fires from 2 steps.
        self.assertEqual(self.r.hour_end_positions[self.day + 23 * HOUR_MS], 0)  # Day ends flat.

    def test_restart_keeps_the_stamps(self):
        started = [ts for ts, _ in self.r.events("started")]
        self.assertEqual(len(started), 2)
        self.assertEqual(started[1] - started[0] > 14 * HOUR_MS, True)
        self.assertEqual(len(self.r.events("stopped")), 2)
        day_opens = [ts for ts, _ in self.r.events("day_open") if self.day <= ts < self.day + DAY_MS]
        self.assertEqual(len(day_opens), 2)  # 00:00 and the new process at 14:30, no repeat.

    def test_key_warnings_then_seamless_rotation(self):
        warnings = self.r.events("key_expiring")
        self.assertGreaterEqual(len(warnings), 9)
        self.assertEqual(warnings[0][0], self.day + 20 * HOUR_MS + 20 * 60_000)  # 3 h before 23:20.
        rotated = self.r.events("key_rotated")
        self.assertEqual(len(rotated), 1)
        rotation = rotated[0][0]
        self.assertEqual(rotation, self.day + 23 * HOUR_MS + 10 * 60_000)
        key1, key2 = "1" * 16, "2" * 16
        self.assertFalse([t for t, agent, _ in self.r.venue.signed if agent == key1 and t > rotation])
        new = [a for a, _ in self.r.adapters[-1].submits]
        kinds = [a["type"] for a in new]
        self.assertIn("fee_mode", kinds)  # The account had gone back to FIXED.
        self.assertEqual(self.r.venue.fee_mode, "PNL")
        self.assertEqual(len(self.r.events("settings_rechecked")), 1)
        first_entry = next(i for i, a in enumerate(new)
                           if a["type"] == "place" and not a["order"]["reduce_only"])
        self.assertLess(kinds.index("dead_man_switch"), first_entry)
        self.assertTrue(all(agent == key2 for t, agent, _ in self.r.venue.signed if t > rotation))


if __name__ == "__main__":
    unittest.main()
