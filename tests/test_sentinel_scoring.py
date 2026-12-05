import os
import tempfile
import unittest
from decimal import Decimal

from janus.config import Config, ConfigError, from_dict, require_approval, secret_paths
from janus.echo import Echo, Freshness, external_levels, OwnLevel
from janus.journal import Journal, redact
from janus.models import BUY, Level
from janus.scoring import (DAY_MS, HOUR_MS, Scorebook, day_stats, external_flow, sharpe)
from janus.sentinel import Context, Sentinel, entry_invariants

from tests.fakes import FakeClock, account, snapshot

DAY = 1_796_083_200_000 - 1_796_083_200_000 % DAY_MS
FRESH = Freshness(True, True, True)


def ctx(**kw):
    base = dict(now_ms=DAY + 10 * HOUR_MS + 600_000, now_mono=1000.0, live=True, pending=False,
                journal_healthy=True, fresh=FRESH, two_sided=True, admission_open=True,
                admission_reasons=[], position=Decimal(0), step=Decimal("0.001"),
                mark=Decimal("58330"), ext_half_spread=Decimal("20"),
                sigma_per_sqrt_s=Decimal("0.00002"), taker_fee_rate=Decimal("0.00012"),
                hour_pnl=Decimal(0), day_pnl=Decimal(0), key_expires_ms=None,
                ritual_pending=False)
    base.update(kw)
    return Context(**base)


def armed(cfg=None):
    s = Sentinel(cfg or Config())
    s.on_dms(True, 1000.0)
    return s


class States(unittest.TestCase):
    def test_quote_when_all_invariants_hold(self):
        d = armed().evaluate(ctx())
        self.assertEqual((d.state, d.mode, d.allow_entries), ("QUOTE", "normal", True))

    def test_recovery_overrides_everything(self):
        d = armed().evaluate(ctx(pending=True, day_pnl=Decimal(-50)))
        self.assertEqual(d.state, "RECOVERY")
        self.assertTrue(d.sign_nothing)

    def test_dms_unarmed_blocks_entries(self):
        d = Sentinel(Config()).evaluate(ctx())
        self.assertFalse(d.allow_entries)
        self.assertEqual(d.reasons, ["dms_unarmed"])

    def test_dms_expiry_and_refresh(self):
        s = armed()
        self.assertTrue(s.dms_armed(1060.0))
        self.assertFalse(s.dms_armed(1080.0))  # 90 s deadline minus the 15 s safety margin.
        self.assertTrue(s.dms_due(1031.0))

    def test_stale_response_vs_stale_mark_are_distinct(self):
        echo = Echo(Config())
        clock = FakeClock()
        echo.on_market(snapshot(clock, mark_age_s=40), [])
        fresh = echo.freshness(clock.mono(), need_account=False)
        self.assertTrue(fresh.response_ok)
        self.assertFalse(fresh.mark_ok)  # A fresh reply carrying a stale mark.
        clock.advance(10)
        fresh = echo.freshness(clock.mono(), need_account=False)
        self.assertFalse(fresh.response_ok)
        d = armed().evaluate(ctx(fresh=fresh))
        self.assertEqual(d.state, "PAUSED")
        self.assertFalse(d.allow_entries)

    def test_admission_reasons(self):
        lag = armed().evaluate(ctx(admission_open=False, admission_reasons=["mark_lagging"],
                                   position=Decimal("0.002")))
        self.assertEqual(lag.mode, "reduce")
        owed = armed().evaluate(ctx(admission_open=False, admission_reasons=["funding_owed"],
                                    position=Decimal("0.002")))
        self.assertEqual(owed.mode, "flat")

    def test_one_sided_book_pauses(self):
        self.assertEqual(armed().evaluate(ctx(two_sided=False)).state, "PAUSED")

    def test_hour_and_day_stops_then_resume(self):
        s = armed()
        d = s.evaluate(ctx(hour_pnl=Decimal("-3.1"), position=Decimal("0.001")))
        self.assertEqual((d.state, d.mode, d.allow_entries), ("REDUCE", "reduce", False))
        next_hour = DAY + 11 * HOUR_MS + 1000
        s.on_dms(True, 2000.0)
        self.assertTrue(s.evaluate(ctx(now_ms=next_hour, now_mono=2000.0)).allow_entries)
        d = s.evaluate(ctx(now_ms=next_hour, now_mono=2000.0, day_pnl=Decimal("-8")))
        self.assertEqual(d.state, "DAY_HALT")
        d = s.evaluate(ctx(now_ms=DAY + 23 * HOUR_MS, now_mono=2000.0))
        self.assertEqual(d.state, "DAY_HALT")  # Stays halted for the rest of the UTC day.
        tomorrow = DAY + DAY_MS + 30 * 60_000
        self.assertTrue(s.evaluate(ctx(now_ms=tomorrow, now_mono=2000.0)).allow_entries)

    def test_midnight_window_is_mandatory_with_ioc_at_the_end(self):
        s = armed()
        d = s.evaluate(ctx(now_ms=DAY + DAY_MS - 300_000, position=Decimal("0.001")))
        self.assertEqual((d.mode, d.allow_entries, d.emergency_ioc), ("reduce", False, False))
        d = s.evaluate(ctx(now_ms=DAY + DAY_MS - 30_000, position=Decimal("0.001")))
        self.assertTrue(d.emergency_ioc)
        flat = s.evaluate(ctx(now_ms=DAY + DAY_MS - 300_000))
        self.assertEqual(flat.mode, "flat")

    def test_hour_window_always_reduces_even_when_calm(self):
        end = DAY + 11 * HOUR_MS - 100_000  # Inside the last 180 s of the hour.
        calm = armed().evaluate(ctx(now_ms=end, position=Decimal("0.001"),
                                    sigma_per_sqrt_s=Decimal("0.000001")))
        self.assertEqual((calm.state, calm.mode, calm.allow_entries, calm.cancel_entries),
                         ("REDUCE", "reduce", False, True))  # Never carried through the hour.
        flat = armed().evaluate(ctx(now_ms=end))
        self.assertEqual((flat.state, flat.mode, flat.allow_entries), ("REDUCE", "flat", False))
        self.assertEqual(flat.reasons, ["hour_window"])

    def test_hour_window_emergency_ioc_only_at_two_steps_in_last_30s(self):
        late = DAY + 11 * HOUR_MS - 10_000
        one = armed().evaluate(ctx(now_ms=late, position=Decimal("0.001")))
        self.assertFalse(one.emergency_ioc)
        two = armed().evaluate(ctx(now_ms=late, position=Decimal("-0.002")))
        self.assertTrue(two.emergency_ioc)
        early = armed().evaluate(ctx(now_ms=DAY + 11 * HOUR_MS - 100_000,
                                     position=Decimal("0.002")))
        self.assertFalse(early.emergency_ioc)

    def test_quoting_resumes_after_the_hour_boundary(self):
        after = armed().evaluate(ctx(now_ms=DAY + 11 * HOUR_MS + 5_000))
        self.assertEqual((after.state, after.allow_entries), ("QUOTE", True))

    def test_key_expiry(self):
        now = ctx().now_ms
        # Quotes until 2 minutes before expiry (v1.3.4).
        still = armed().evaluate(ctx(key_expires_ms=now + 200_000))
        self.assertEqual((still.state, still.allow_entries), ("QUOTE", True))
        expiring = armed().evaluate(ctx(key_expires_ms=now + 110_000))
        self.assertEqual((expiring.state, expiring.allow_entries, expiring.cancel_entries),
                         ("REDUCE", False, True))
        self.assertEqual(expiring.reasons, ["key_expiring"])
        self.assertFalse(expiring.emergency_ioc)  # Flat: nothing to close.
        holding = armed().evaluate(ctx(key_expires_ms=now + 110_000, position=Decimal("0.001")))
        self.assertTrue(holding.emergency_ioc)  # Goes flat from one step.
        expired = armed().evaluate(ctx(key_expires_ms=now + 30_000))
        self.assertTrue(expired.sign_nothing)

    def test_journal_failure_halts_new_exposure(self):
        d = armed().evaluate(ctx(journal_healthy=False))
        self.assertFalse(d.allow_entries)

    def test_entry_invariants_margin_and_hard_cap(self):
        ok = entry_invariants(Config(), side=BUY, price=Decimal("58320"), quantity=Decimal("0.001"),
                              position=Decimal(0), working_same_side=Decimal(0),
                              step=Decimal("0.001"), mark=Decimal("58330"),
                              leverage=Decimal("10"), available=Decimal("1000"))
        self.assertEqual(ok, [])
        poor = entry_invariants(Config(), side=BUY, price=Decimal("58320"), quantity=Decimal("0.001"),
                                position=Decimal(0), working_same_side=Decimal(0),
                                step=Decimal("0.001"), mark=Decimal("58330"),
                                leverage=Decimal("1"), available=Decimal("60"))
        self.assertIn("margin_buffer", poor)
        capped = entry_invariants(Config(), side=BUY, price=Decimal("58320"),
                                  quantity=Decimal("0.001"), position=Decimal("0.004"),
                                  working_same_side=Decimal("0.001"), step=Decimal("0.001"),
                                  mark=Decimal("58330"), leverage=Decimal("10"),
                                  available=Decimal("1000"))
        self.assertIn("hard_cap_if_all_fill", capped)


class Scoring(unittest.TestCase):
    def stamps(self, equities, flows=None, lag=1000):
        flows = flows or {}
        return [(DAY + k * HOUR_MS, DAY + k * HOUR_MS + lag, Decimal(e), Decimal(flows.get(k, 0)))
                for k, e in enumerate(equities)]

    def test_hourly_returns_and_sharpe(self):
        equities = [Decimal("1000") + Decimal(k) / 10 + (Decimal("0.05") if k % 2 else 0)
                    for k in range(25)]
        stats = day_stats(self.stamps(equities), DAY)
        self.assertTrue(stats.complete)
        self.assertEqual(len(stats.returns), 24)
        self.assertTrue(stats.nonzero_variance)
        self.assertGreater(stats.pnl, 0)
        self.assertIsNotNone(stats.sharpe_pop)
        self.assertTrue(stats.eligible_volume_prize)

    def test_zero_variance_is_ineligible_not_infinite(self):
        flat = day_stats(self.stamps(["1000"] * 25), DAY)
        self.assertFalse(flat.nonzero_variance)
        self.assertIsNone(flat.sharpe_pop)
        self.assertFalse(flat.eligible_volume_prize)
        mean, pop, sample, s_pop, s_sample = sharpe([Decimal("0.001")] * 24)
        self.assertIsNone(s_pop)

    def test_missing_or_late_stamps_are_not_invented(self):
        rows = self.stamps(["1000"] * 25)
        del rows[5]
        late = list(rows)
        late[3] = (late[3][0], late[3][0] + 400_000, late[3][2], late[3][3])
        stats = day_stats(late, DAY)
        self.assertFalse(stats.complete)
        self.assertEqual(len(stats.returns), 20)

    def test_flows_excluded_from_returns_and_pnl(self):
        equities = ["1000"] * 12 + ["1500"] * 13  # A 500 top-up during hour 11.
        stats = day_stats(self.stamps(equities, flows={12: "500"}), DAY)
        self.assertEqual(stats.pnl, 0)
        self.assertTrue(all(r == 0 for r in stats.returns))

    def test_daily_reset_detected_as_flow(self):
        clock = FakeClock(DAY + 10_000)
        journal = Journal(":memory:")
        book = Scorebook(journal, Decimal("0.5"))
        market = snapshot(clock)
        book.on_account(account(clock, market, wallet="1012.5", realized="12.5"),
                        Decimal("58330"), 0, Decimal(0), clock.wall_ms())
        clock.advance(10)
        events = book.on_account(account(clock, market, wallet="1000", realized="0"),
                                 Decimal("58330"), 0, Decimal(0), clock.wall_ms())
        self.assertEqual(events["flow"], Decimal("-12.5"))
        self.assertEqual(book.day_pnl(), 0)  # The reset is not a trading loss.

    def test_trading_pnl_is_not_a_flow(self):
        clock = FakeClock()
        market = snapshot(clock)
        prev = account(clock, market, wallet="1000", realized="0")
        cur = account(clock, market, wallet="1000.4", realized="0.4")
        self.assertEqual(external_flow(prev, cur, 1, Decimal(0), Decimal("0.5")), 0)


class JournalAndConfig(unittest.TestCase):
    def test_redaction(self):
        sig = "0x" + "ab" * 64
        order_id = "0x" + "cd" * 32
        clean = redact({"signature": sig, "seed": "x", "note": f"sig {sig}", "order_id": order_id,
                        "nested": [{"private_key": "y"}]})
        self.assertEqual(clean["signature"], "[redacted]")
        self.assertEqual(clean["seed"], "[redacted]")
        self.assertNotIn("ab" * 64, clean["note"])
        self.assertEqual(clean["order_id"], order_id)
        self.assertEqual(clean["nested"][0]["private_key"], "[redacted]")

    def test_fill_is_inserted_once(self):
        from janus.models import FillView
        journal = Journal(":memory:")
        fill = FillView("11:7", "0x1", 1, "BUY", "maker", "fill", Decimal("1"), Decimal("1"),
                        Decimal("0"), "operator_soft")
        self.assertTrue(journal.fill(fill, "FIXED"))
        self.assertFalse(journal.fill(fill, "FIXED"))
        other = FillView("11:8", "0x1", 1, "BUY", "maker", "fill", Decimal("1"), Decimal("1"),
                         Decimal("0"), "operator_soft")  # Same order, second partial fill.
        self.assertTrue(journal.fill(other, "FIXED"))

    def test_journal_failure_marks_unhealthy(self):
        journal = Journal(":memory:")
        journal.db.execute("DROP TABLE events")
        self.assertFalse(journal.event("x"))
        self.assertFalse(journal.healthy)

    def test_floats_and_unknown_keys_refused(self):
        with self.assertRaises(ConfigError):
            from_dict({"quote": {"inventory_skew_bps": 2.5}})
        with self.assertRaises(ConfigError):
            from_dict({"quote": {"bogus": 1}})
        with self.assertRaises(ConfigError):
            from_dict({"inventory": {"soft_steps": 6, "hard_steps": 5}})

    def test_operator_approval_gate(self):
        with self.assertRaises(ConfigError):
            require_approval(Config())
        cfg = from_dict({"approval": {"operator_approved": True, "evidence": "brief"}})
        require_approval(cfg)

    def test_secret_paths_from_env_only(self):
        paths, missing = secret_paths({})
        self.assertIsNone(paths)
        self.assertEqual(len(missing), 3)
        paths, missing = secret_paths({"FAIRVENUE_BOT_KEY_PATH": "/k/key.json",
                                       "FAIRVENUE_INSTALLATION_PATH": "/k/pins.json",
                                       "FAIRVENUE_CUSTODY_DIR": "/k/custody"})
        self.assertEqual(str(paths.incoming), "/k/incoming.json")

    def test_external_levels_remove_our_quantity(self):
        book = [Level(Decimal("100.1"), Decimal("0.001")), Level(Decimal("100.0"), Decimal("0.002"))]
        ext = external_levels(book, [OwnLevel(BUY, Decimal("100.1"), Decimal("0.001")),
                                     OwnLevel(BUY, Decimal("100.0"), Decimal("0.001"))], BUY)
        self.assertEqual(ext, [Level(Decimal("100.0"), Decimal("0.001"))])


if __name__ == "__main__":
    unittest.main()
