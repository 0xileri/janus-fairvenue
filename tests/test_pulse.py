import unittest
from decimal import Decimal

from janus.config import Config
from janus.models import BUY, SELL, fmt
from janus.pulse import (OwnOrder, OwnOrders, PlanInputs, QuoteInputs, compute_quotes,
                         entry_bound, plan, requote_ticks)
from janus.models import OrderView, Quote

TICK, STEP = Decimal("0.1"), Decimal("0.001")
MARK = Decimal("58330.0")


def inputs(**kw):
    base = dict(mark=MARK, ext_bid=Decimal("58314.6"), ext_ask=Decimal("58354.6"),
                best_bid=Decimal("58314.6"), best_ask=Decimal("58354.6"), tick=TICK, step=STEP,
                position=Decimal(0))
    base.update(kw)
    return QuoteInputs(**base)


class TickAndLot(unittest.TestCase):
    def test_quotes_are_on_grid_and_one_lot(self):
        quotes, _ = compute_quotes(Config(), inputs())
        for quote in quotes.values():
            self.assertEqual(quote.price % TICK, 0)
            self.assertEqual(quote.quantity, STEP)
            fmt(quote.price, TICK)  # Exact string, no rounding needed.

    def test_off_grid_is_refused_never_rounded(self):
        with self.assertRaises(ValueError):
            fmt(Decimal("58314.65"), TICK)
        with self.assertRaises(ValueError):
            fmt(Decimal("0.0015"), STEP)

    def test_size_is_whole_lots_not_notional(self):
        quotes, _ = compute_quotes(Config(), inputs(size_steps=2))
        self.assertEqual(quotes[BUY].quantity, Decimal("0.002"))


class EntryRestrictions(unittest.TestCase):
    def test_improves_external_best_but_stays_off_mark(self):
        quotes, _ = compute_quotes(Config(), inputs())
        self.assertEqual(quotes[BUY].price, Decimal("58314.7"))
        self.assertEqual(quotes[SELL].price, Decimal("58354.5"))

    def test_bid_never_at_or_above_mark(self):
        # Mid above the mark: the improved bid would exceed the mark, so it is clamped.
        quotes, _ = compute_quotes(Config(), inputs(ext_bid=Decimal("58340.0"),
                                                    best_bid=Decimal("58340.0"),
                                                    ext_ask=Decimal("58380.0"),
                                                    best_ask=Decimal("58380.0")))
        self.assertLessEqual(quotes[BUY].price, MARK - TICK)
        self.assertGreaterEqual(quotes[SELL].price, MARK + TICK)

    def test_mark_outside_bbo_keeps_adverse_side_safe(self):
        high = Decimal("58400.0")  # Mark above the best ask.
        quotes, _ = compute_quotes(Config(), inputs(mark=high))
        self.assertLess(quotes[BUY].price, Decimal("58354.6"))  # Post-only below the ask.
        self.assertGreaterEqual(quotes[SELL].price, high + TICK)  # Never sells below the mark.

    def test_empty_or_one_sided_book_gives_no_quotes(self):
        self.assertEqual(compute_quotes(Config(), inputs(ext_bid=None, best_bid=None))[0], {})
        self.assertEqual(compute_quotes(Config(), inputs(ext_ask=None, best_ask=None))[0], {})
        self.assertEqual(compute_quotes(Config(), inputs(mark=None))[0], {})

    def test_joins_touch_when_strictly_safe_even_off_mid(self):
        # Mark below mid: the touch bid is still strictly below the mark, so we join it.
        book = dict(ext_bid=Decimal("58328.0"), best_bid=Decimal("58328.0"),
                    ext_ask=Decimal("58352.0"), best_ask=Decimal("58352.0"))
        quotes, _ = compute_quotes(Config(), inputs(**book))
        self.assertEqual(quotes[BUY].price, Decimal("58328.1"))
        self.assertEqual(quotes[SELL].price, Decimal("58351.9"))

    def test_place_cap_is_one_tick_off_the_mark(self):
        tight = inputs(ext_bid=Decimal("58329.8"), best_bid=Decimal("58329.8"),
                       ext_ask=Decimal("58330.2"), best_ask=Decimal("58330.2"))
        quotes, _ = compute_quotes(Config(), tight)
        self.assertEqual(quotes[BUY].price, MARK - TICK)
        self.assertEqual(quotes[SELL].price, MARK + TICK)


class InventoryAndExits(unittest.TestCase):
    def test_skew_moves_quotes_against_position(self):
        book = dict(ext_bid=Decimal("58328.0"), best_bid=Decimal("58328.0"),
                    ext_ask=Decimal("58352.0"), best_ask=Decimal("58352.0"))
        flat, _ = compute_quotes(Config(), inputs(**book))
        long, _ = compute_quotes(Config(), inputs(position=Decimal("0.002"), **book))
        self.assertEqual(flat[BUY].price, Decimal("58328.1"))
        # Long: the skewed reservation (2 bps * 0.4) caps the bid below the mark-based cap.
        self.assertEqual(long[BUY].price, Decimal("58325.2"))
        self.assertLess(long[BUY].price, flat[BUY].price)

    def test_soft_cap_quotes_only_reduce_only_exit(self):
        quotes, _ = compute_quotes(Config(), inputs(position=Decimal("0.003")))
        self.assertEqual(set(quotes), {SELL})
        self.assertTrue(quotes[SELL].reduce_only)

    def test_hard_cap_counts_working_orders(self):
        quotes, _ = compute_quotes(Config(), inputs(position=Decimal("0.002"),
                                                    working_buy=Decimal("0.003")))
        self.assertNotIn(BUY, quotes)

    def test_exit_may_cross_mark_within_bound_but_not_far_touch(self):
        # Long, LP ask below the mark: the exit may sit up to 3 bps below the mark.
        low_book = inputs(position=Decimal("0.003"), mark=Decimal("58400.0"),
                          ext_ask=Decimal("58354.6"), best_ask=Decimal("58354.6"))
        quotes, _ = compute_quotes(Config(), low_book)
        bound = Decimal("58400.0") * (1 - Decimal("0.0003"))
        self.assertGreaterEqual(quotes[SELL].price, bound.quantize(TICK))
        self.assertLess(quotes[SELL].price, Decimal("58400.0"))
        self.assertGreater(quotes[SELL].price, Decimal("58314.6"))  # Above the best bid.

    def test_reduce_only_quantity_clipped_to_position(self):
        quotes, _ = compute_quotes(Config(), inputs(position=Decimal("0.001"), mode="reduce",
                                                    size_steps=2))
        self.assertEqual(quotes[SELL].quantity, Decimal("0.001"))

    def test_flat_mode_and_paused_side(self):
        self.assertEqual(compute_quotes(Config(), inputs(mode="flat"))[0], {})
        quotes, _ = compute_quotes(Config(), inputs(paused_sides={BUY}))
        self.assertEqual(set(quotes), {SELL})


class Retention(unittest.TestCase):
    def own(self, price, side=BUY, seen=True, status="resting", reduce_only=False, placed=0.0):
        orders = OwnOrders()
        orders.orders["0x1"] = OwnOrder("0x1", side, Decimal(price), STEP, STEP, reduce_only,
                                        placed, 90, status, seen)
        return orders

    def p(self, now=100.0, last=None, ext_bid="58314.6", ext_ask="58354.6", mark=MARK):
        # A 40 USDC LP spread: half-spread 200 ticks, so requote distance max(50, 0.25*200) = 50.
        return PlanInputs(Decimal(mark), Decimal(ext_bid), Decimal(ext_ask), TICK, now,
                          last or {BUY: 0.0, SELL: 0.0})

    def touch(self, ext_bid="58314.6"):
        return {BUY: Quote(BUY, Decimal(ext_bid) + TICK, STEP, False)}

    def test_requote_distance_is_quarter_half_spread_with_floor(self):
        self.assertEqual(requote_ticks(Config(), Decimal("0.25"), self.p()), 50)
        wide = self.p(ext_bid="58230.0", ext_ask="58430.0")  # 100 USDC half-spread.
        self.assertEqual(requote_ticks(Config(), Decimal("0.25"), wide), 250)

    def test_touch_quote_survives_lp_refresh(self):
        # Our bid is the touch. The LP re-lays its ladder lower: we are still best, keep it.
        lower = self.p(ext_bid="58310.0", ext_ask="58350.0", last={BUY: 0.0})
        self.assertEqual(plan(Config(), self.touch("58310.0"), self.own("58314.7"), lower), [])
        # The LP re-lays 1.3 USDC above us: behind by 13 ticks, under 50, keep it.
        higher = self.p(ext_bid="58316.0", ext_ask="58356.0")
        self.assertEqual(plan(Config(), self.touch("58316.0"), self.own("58314.7"), higher), [])

    def test_quarter_half_spread_behind_cancelled_after_min_interval(self):
        moved = dict(ext_bid="58320.0", ext_ask="58360.0")  # LP best now 53 ticks above us.
        early = plan(Config(), self.touch("58320.0"), self.own("58314.7"),
                     self.p(now=100.0, last={BUY: 90.0}, **moved))
        self.assertEqual(early, [])  # Only 10 s since the last change on this side.
        late = plan(Config(), self.touch("58320.0"), self.own("58314.7"),
                    self.p(now=100.0, last={BUY: 75.0}, **moved))
        self.assertEqual([(i.kind, i.reason) for i in late], [("cancel", "behind_best")])

    def test_one_tick_mark_wiggle_does_not_cancel(self):
        for mark in ("58329.9", "58330.1"):
            intents = plan(Config(), self.touch(), self.own("58314.7"), self.p(mark=mark))
            self.assertEqual(intents, [])

    def test_restriction_hysteresis_at_the_cap(self):
        # Placed legally at the cap (mark - 1 tick). The mark then wiggles down.
        bid = self.own("58329.9")
        for mark, cancelled in (("58329.9", False), ("58329.7", False), ("58329.6", True)):
            intents = plan(Config(), self.touch(), bid, self.p(mark=mark, last={BUY: 99.0}))
            reasons = [i.reason for i in intents if i.kind == "cancel"]
            self.assertEqual(reasons == ["restriction_or_kind"], cancelled, mark)
        ask = self.own("58330.1", side=SELL)
        desired = {SELL: Quote(SELL, Decimal("58354.5"), STEP, False)}
        kept = plan(Config(), desired, ask, self.p(mark="58330.3", last={SELL: 99.0}))
        self.assertEqual(kept, [])  # Through the mark by 2 ticks: kept.
        gone = plan(Config(), desired, ask, self.p(mark="58330.4", last={SELL: 99.0}))
        self.assertEqual([i.reason for i in gone], ["restriction_or_kind"])

    def test_restriction_cancel_distance_is_configurable(self):
        from janus.config import from_dict
        strict = from_dict({"quote": {"restriction_cancel_ticks": 1}})
        intents = plan(strict, self.touch(), self.own("58329.9"), self.p(mark="58329.8"))
        self.assertEqual([i.reason for i in intents], ["restriction_or_kind"])

    def test_unsafe_order_replaced_immediately(self):
        desired = {BUY: Quote(BUY, Decimal("58300.0"), STEP, False)}
        intents = plan(Config(), desired, self.own("58335.0"),  # 50 ticks above the mark.
                       self.p(now=100.0, last={BUY: 99.9}))
        self.assertEqual(intents[0].kind, "cancel")
        self.assertEqual(intents[0].reason, "restriction_or_kind")

    def test_no_duplicate_while_unconfirmed_or_pending(self):
        desired = {BUY: Quote(BUY, Decimal("58314.7"), STEP, False)}
        unconfirmed = plan(Config(), desired, self.own("58200.0", seen=False, placed=95.0),
                           self.p(now=100.0))
        self.assertFalse([i for i in unconfirmed if i.kind == "place"])
        orders = OwnOrders()
        orders.reconcile([OrderView("0x9", "pending")], 100.0, 90)
        self.assertTrue(orders.unknown_pending)
        self.assertEqual(plan(Config(), desired, orders, self.p()), [])

    def test_reconcile_partial_fill_and_terminal(self):
        orders = self.own("58314.7")
        orders.reconcile([OrderView("0x1", "partially_filled", BUY, Decimal("58314.7"), STEP,
                                    Decimal("0.0005"), Decimal("0.0005"))], 101.0, 90)
        self.assertEqual(orders.orders["0x1"].remaining, Decimal("0.0005"))
        orders.reconcile([OrderView("0x1", "filled", BUY, Decimal("58314.7"), STEP, STEP,
                                    Decimal(0))], 102.0, 90)
        self.assertEqual(orders.orders, {})

    def test_entry_bound(self):
        self.assertEqual(entry_bound(Config(), BUY, MARK, TICK), Decimal("58329.9"))
        self.assertEqual(entry_bound(Config(), SELL, MARK, TICK), Decimal("58330.1"))


if __name__ == "__main__":
    unittest.main()
