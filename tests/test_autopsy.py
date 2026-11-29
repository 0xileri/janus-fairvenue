import unittest
from decimal import Decimal

from janus.autopsy import Autopsy, build_report, compare_fees
from janus.config import Config, from_dict
from janus.echo import Echo
from janus.journal import Journal
from janus.models import BUY, SELL, FillView
from janus.pulse import QuoteInputs, compute_quotes
from janus.scoring import DAY_MS, HOUR_MS

from tests.fakes import FakeClock, snapshot

DAY = 1_796_083_200_000 - 1_796_083_200_000 % DAY_MS


def fill(key, side="BUY", price="58300", at=0, role="maker", qty="0.001", fee="0.001749"):
    return FillView(key, "0x1", at, side, role, "fill", Decimal(price), Decimal(qty),
                    Decimal(fee), "operator_soft")


class Markouts(unittest.TestCase):
    def setUp(self):
        self.cfg = from_dict({"adaptive": {"enabled": True, "min_fills": 3}})
        self.echo = Echo(self.cfg)
        self.journal = Journal(":memory:")
        self.autopsy = Autopsy(self.cfg, self.journal, self.echo)

    def mark(self, ts, value):
        self.echo.marks.append((ts, Decimal(value)))

    def test_markouts_only_when_marks_are_known(self):
        self.autopsy.on_fill(fill("1:1", at=1_000))
        self.mark(1_000, "58300")
        self.assertEqual(self.autopsy.on_tick(), 0)  # No mark at +5 s yet.
        self.mark(6_000, "58310")
        self.assertEqual(self.autopsy.on_tick(), 1)
        self.mark(61_000, "58290")
        self.assertEqual(self.autopsy.on_tick(), 3)
        rows = dict(self.journal.rows("SELECT horizon_s, bps FROM markouts"))
        self.assertGreater(Decimal(rows[5]), 0)  # Bought, mark rose: favourable.
        self.assertLess(Decimal(rows[60]), 0)

    def test_adverse_side_widened_then_paused(self):
        for k in range(3):
            self.autopsy.on_fill(fill(f"1:{k}", at=k))
        self.mark(40_000, "58290")  # About -1.7 bps for each buy at 30 s.
        self.autopsy.on_tick()
        ticks, paused = self.autopsy.side_adjustments(now_mono=0.0)
        self.assertEqual(ticks.get(BUY), self.cfg.adaptive.adverse_widen_ticks)
        self.assertNotIn(BUY, paused)
        for k in range(3, 6):
            self.autopsy.on_fill(fill(f"1:{k}", at=50_000 + k))
        self.mark(90_000, "58270")  # About -5 bps: sustained adverse selection.
        self.autopsy.on_tick()
        ticks, paused = self.autopsy.side_adjustments(now_mono=0.0)
        self.assertIn(BUY, paused)

    def test_adaptive_size_is_bounded_and_slow(self):
        for k in range(3):
            self.autopsy.on_fill(fill(f"1:{k}", at=k))
        self.mark(40_000, "58320")
        self.autopsy.on_tick()
        self.assertEqual(self.autopsy.size(DAY, False, False), 2)
        for k in range(3, 6):
            self.autopsy.on_fill(fill(f"1:{k}", at=50_000 + k))
        self.mark(90_000, "58340")
        self.autopsy.on_tick()
        self.assertEqual(self.autopsy.size(DAY + 60_000, False, False), 2)  # Capped at max 2.
        self.assertEqual(self.autopsy.size(DAY + 120_000, True, False), 1)  # A stop resets it.

    def test_adaptive_off_keeps_base_size(self):
        autopsy = Autopsy(Config(), self.journal, self.echo)
        self.assertEqual(autopsy.size(DAY, False, False), 1)


class EchoSignals(unittest.TestCase):
    def test_lp_refresh_detection(self):
        clock = FakeClock()
        echo = Echo(Config())
        echo.on_market(snapshot(clock), [])
        same = echo.on_market(snapshot(clock), [])
        self.assertFalse(same["lp_refresh"])
        moved = echo.on_market(snapshot(clock, bid="58320.0", ask="58360.0"), [])
        self.assertTrue(moved["lp_refresh"])

    def test_volatility_needs_enough_samples(self):
        echo = Echo(Config())
        for k in range(10):
            echo.marks.append((k * 3000, Decimal("58330") + k))
        self.assertIsNone(echo.sigma_per_sqrt_s())
        for k in range(10, 40):
            echo.marks.append((k * 3000, Decimal("58330") + (k % 2) * 5))
        self.assertGreater(echo.sigma_per_sqrt_s(), 0)

    def test_dynamic_width_widens_with_volatility(self):
        cfg = from_dict({"quote": {"vol_half_width_multiple": "1"}})
        base = dict(mark=Decimal("58330"), ext_bid=Decimal("58328.0"), ext_ask=Decimal("58352.0"),
                    best_bid=Decimal("58328.0"), best_ask=Decimal("58352.0"),
                    tick=Decimal("0.1"), step=Decimal("0.001"), position=Decimal(0))
        calm, _ = compute_quotes(cfg, QuoteInputs(**base, sigma_per_sqrt_s=Decimal("0.000001")))
        wild, _ = compute_quotes(cfg, QuoteInputs(**base, sigma_per_sqrt_s=Decimal("0.0001")))
        self.assertLess(wild[BUY].price, calm[BUY].price)


class FeesAndReport(unittest.TestCase):
    def test_fee_comparison(self):
        rows = [("BUY", "maker", "58300", "0.001", "0.001749"),
                ("SELL", "maker", "58400", "0.001", "0.001752")]  # +0.1 USDC round trip.
        fees = {"fixed_maker_rate": Decimal("0.00003"), "fixed_taker_rate": Decimal("0.00012"),
                "pnl_base_rate": Decimal("0.02"), "pnl_taker_surcharge_rate": Decimal("0.04")}
        result = compare_fees(rows, fees)
        self.assertEqual(result.fixed, Decimal("0.003501"))
        self.assertEqual(result.pnl, Decimal("0.002"))  # 2% of the 0.1 profit, maker close.
        losing = compare_fees([("BUY", "maker", "58400", "0.001", "0"),
                               ("SELL", "maker", "58300", "0.001", "0")], fees)
        self.assertEqual(losing.pnl, 0)  # Nothing on a losing round trip.

    def test_report_is_reproducible_from_journal(self):
        journal = Journal(":memory:")
        for k in range(25):
            journal.boundary(DAY + k * HOUR_MS, DAY + k * HOUR_MS + 500,
                             Decimal("1000") + Decimal(k) / 20 + (Decimal("0.01") if k % 2 else 0),
                             Decimal(0))
        journal.fill(fill("1:1", at=DAY + 1000), "FIXED")
        journal.fill(fill("1:2", side="SELL", price="58320", at=DAY + 9000), "FIXED")
        journal.market(DAY + 5000, "public", "58330", "58314.6", "58354.6", "58314.6", "58354.6",
                       0.2, 1.0, True)
        journal.request("place", "BUY", "58314.7", "0.001", False, 90000, "accepted", None,
                        1500, "0xabc", "entry")
        first = build_report(journal, DAY)
        self.assertEqual(first, build_report(journal, DAY))
        self.assertIn("Hourly returns: 24 of 24", first.replace("hourly returns", "Hourly returns"))
        self.assertIn("Maker volume", first)
        self.assertNotIn("seed", first.lower())


if __name__ == "__main__":
    unittest.main()
