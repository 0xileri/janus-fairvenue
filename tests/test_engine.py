import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from janus.autopsy import trade_summary
from janus.config import SecretPaths
from janus.models import BUY, P_CANCEL, P_DMS, P_REDUCE, SELL, Intent, Outcome, PublicTrade
from janus.scoring import DAY_MS
from janus.sdk_adapter import parse_trades

from tests.fakes import FakeAdapter, FakeClock, make_config, make_engine, warm


def run(coro):
    return asyncio.run(coro)


def places(adapter):
    return [a["order"] for a, _ in adapter.submits if a["type"] == "place"]


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def engine(self, mode="live", **kw):
        return make_engine(self.tmp, mode, **kw)


class DryRunAndObserve(EngineCase):
    def test_dry_run_never_calls_submit(self):
        engine, clock, adapter = self.engine("dry_run")
        results = run(warm(engine, ticks=6))
        self.assertEqual(adapter.submits, [])
        self.assertTrue(any(i.kind == "place" for r in results for i in r.intents))

    def test_observe_reads_public_only(self):
        engine, clock, _ = self.engine("observe")
        run(warm(engine, ticks=3))
        self.assertGreaterEqual(engine.public.calls, 2)
        self.assertIsNone(engine.adapter)


class LiveQuoting(EngineCase):
    def test_arms_dms_first_then_places_exact_post_only_orders(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        kinds = adapter.kinds()
        self.assertEqual(kinds[0], "dead_man_switch")
        orders = places(adapter)
        self.assertEqual({o["side"] for o in orders}, {BUY, SELL})
        for order in orders:
            self.assertIsInstance(order["price"], str)
            self.assertEqual(order["quantity"], "0.001")
            self.assertTrue(order["post_only"])
            self.assertEqual(order["time_in_force"], "GTC")
        lifetimes = {a["type"] if a["type"] != "place" else "place": l for a, l in adapter.submits}
        self.assertEqual(lifetimes["place"], 90_000)
        self.assertEqual(lifetimes["dead_man_switch"], 20_000)

    def test_dms_refused_means_no_new_risk(self):
        engine, clock, adapter = self.engine()
        adapter.outcomes.extend([Outcome("not_placed", "rejected")])
        run(warm(engine, ticks=2))  # Tick 1 day-open, tick 2 the refused arm.
        self.assertEqual(places(adapter), [])
        run(warm(engine, ticks=1))
        self.assertTrue(places(adapter))  # Arm accepted on the retry, then quotes.

    def test_no_duplicate_when_order_not_yet_visible(self):
        engine, clock, adapter = self.engine()
        adapter.hide_new_orders = True
        run(warm(engine, ticks=12))
        buys = [o for o in places(adapter) if o["side"] == BUY]
        self.assertEqual(len(buys), 1)

    def test_cancel_fill_race_reconciles_before_placing(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        adapter.mark = "58300.0"  # Mark drops: the resting bid is now too high.
        adapter.market_kwargs = {"bid": "58284.6", "ask": "58324.6"}
        engine.public.kwargs = {"mark": "58300.0", "bid": "58284.6", "ask": "58324.6"}
        adapter.fill_on_cancel = "0.001"  # The bid fills before our cancel lands.
        adapter.log.clear()
        run(warm(engine, ticks=3))
        self.assertIn("cancel", adapter.log)
        after = adapter.log[adapter.log.index("cancel") + 1:]
        if "place" in after:
            self.assertIn("account", after[:after.index("place")])
        self.assertEqual(engine.echo.account.position, Decimal("0.001"))

    def test_partial_fill_reduce_only_never_oversized(self):
        engine, clock, adapter = self.engine()
        adapter.position = "0.001"
        run(warm(engine, ticks=2))
        intent = Intent(P_REDUCE, "place", "exit", side=SELL, price=Decimal("58400.0"),
                        quantity=Decimal("0.002"), reduce_only=True)
        self.assertFalse(engine.revalidate(intent))
        intent.quantity = Decimal("0.001")
        self.assertTrue(engine.revalidate(intent))
        intent.side = BUY  # Would add to a long: refused.
        self.assertFalse(engine.revalidate(intent))

    def test_ioc_uses_one_shot_lifetime_and_slippage_bound(self):
        engine, clock, adapter = self.engine()
        action, lifetime = engine.executor.build(
            Intent(P_REDUCE, "ioc", "x", side=SELL, quantity=Decimal("0.002"), reduce_only=True),
            Decimal("0.1"), Decimal("0.001"))
        self.assertEqual(lifetime, 20_000)
        self.assertEqual(action["order"]["max_slippage_bps"], 20)
        self.assertTrue(action["order"]["reduce_only"])
        self.assertIsNone(action["order"]["price"])

    def test_midnight_emergency_ioc_flattens(self):
        clock = FakeClock()
        clock.wall = clock.wall - clock.wall % DAY_MS + DAY_MS - 40_000  # 40 s before 00:00.
        engine, clock, adapter = self.engine(clock=clock)
        engine.ritual_day = engine.clock.wall_ms() - engine.clock.wall_ms() % DAY_MS
        adapter.position = "0.002"
        run(warm(engine, ticks=2, seconds=2))
        iocs = [o for o in places(adapter) if o["order_type"] == "MARKET"]
        self.assertTrue(iocs)
        self.assertEqual((iocs[0]["side"], iocs[0]["quantity"], iocs[0]["reduce_only"]),
                         (SELL, "0.002", True))


class Outcomes(EngineCase):
    def test_outcome_unknown_is_an_absolute_signing_lock(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=1))
        adapter.outcomes.append(Outcome("outcome_unknown", "deadline"))
        adapter.recoveries.extend(["unresolved", "unresolved", "accepted"])
        run(warm(engine, ticks=1))
        self.assertTrue(adapter.pending)
        count = len(adapter.submits)
        run(warm(engine, ticks=8, seconds=10))  # FakeAdapter asserts nothing is signed.
        self.assertEqual(adapter.recover_calls, 3)
        self.assertFalse(adapter.pending)
        self.assertGreaterEqual(len(adapter.submits), count)

    def test_not_placed_is_definitive_and_rebuilt_fresh(self):
        engine, clock, adapter = self.engine()
        adapter.outcomes.extend([Outcome("accepted"), Outcome("not_placed", "rejected")])
        run(warm(engine, ticks=4))
        self.assertEqual(adapter.recover_calls, 0)
        sides = [o["side"] for o in places(adapter)]
        self.assertGreaterEqual(sides.count(BUY) + sides.count(SELL), 3)  # Refused one rebuilt.

    def test_rate_limit_backs_off(self):
        engine, clock, adapter = self.engine()
        adapter.outcomes.extend([Outcome("accepted"), Outcome("not_placed", "rate_limited")])
        run(warm(engine, ticks=2, seconds=0.1))
        self.assertTrue(engine.executor.in_backoff())
        count = len(adapter.submits)
        run(engine.tick())
        self.assertEqual(len(adapter.submits), count)
        clock.advance(4)
        engine.last_account = -1e9
        run(engine.tick())
        self.assertGreater(len(adapter.submits), count)

    def test_account_outage_pauses_entries(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        adapter.fail_account = "unavailable"
        before = len(places(adapter))
        run(warm(engine, ticks=6))
        self.assertEqual(engine.decision.state, "PAUSED")
        self.assertIn("account_stale", engine.decision.reasons)
        self.assertEqual(len(places(adapter)), before)

    def test_crash_recovery_first(self):
        clock = FakeClock()
        adapter = FakeAdapter(clock)
        adapter.pending = True
        engine, clock, adapter = self.engine(clock=clock, adapter=adapter)
        run(engine.tick())
        self.assertEqual(adapter.recover_calls, 1)
        self.assertEqual(adapter.submits, [])

    def test_fill_history_gap_logged(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=1))
        adapter.fill_count, adapter.truncated = 80, True
        engine.dirty = True
        run(warm(engine, ticks=1))
        events = [k for (k,) in engine.journal.rows("SELECT kind FROM events")]
        self.assertIn("fill_history_gap", events)


class DayOpenAndShutdown(EngineCase):
    def fee_actions(self, adapter):
        return [a for a, _ in adapter.submits if a["type"] == "fee_mode"]

    def test_day_open_sets_pnl_by_default_and_leaves_leverage(self):
        engine, clock, adapter = self.engine()
        adapter.fee_mode = "FIXED"
        run(warm(engine, ticks=3))
        self.assertEqual(self.fee_actions(adapter), [{"type": "fee_mode", "mode": "PNL"}])
        self.assertEqual(adapter.fee_mode, "PNL")
        self.assertNotIn("leverage", adapter.kinds())
        first_place = adapter.kinds().index("limit")
        self.assertLess(adapter.kinds().index("fee_mode"), first_place)  # Before any quote.

    def test_no_fee_change_when_already_pnl(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        self.assertEqual(self.fee_actions(adapter), [])

    def test_no_fee_change_with_a_position(self):
        engine, clock, adapter = self.engine()
        adapter.fee_mode, adapter.position = "FIXED", "0.001"
        run(warm(engine, ticks=3))
        self.assertEqual(self.fee_actions(adapter), [])
        self.assertTrue(engine.ritual_day)  # Ritual finished; quoting is not blocked.

    def test_fee_change_waits_for_working_orders_to_clear(self):
        from janus.models import OrderView
        engine, clock, adapter = self.engine()
        adapter.fee_mode = "FIXED"
        adapter.orders["0x" + "9" * 64] = OrderView(
            "0x" + "9" * 64, "resting", BUY, Decimal("58300.0"), Decimal("0.001"), Decimal(0),
            Decimal("0.001"), clock.wall_ms() + 60_000, True, False)
        run(warm(engine, ticks=4))
        kinds = adapter.kinds()
        self.assertIn("cancel", kinds)
        self.assertLess(kinds.index("cancel"), kinds.index("fee_mode"))

    def test_fee_change_can_be_disabled_and_leverage_is_opt_in(self):
        off = make_config(self.tmp, settings={"allow_fee_mode_change": False})
        engine, clock, adapter = self.engine(cfg=off)
        adapter.fee_mode = "FIXED"
        run(warm(engine, ticks=3))
        self.assertEqual(self.fee_actions(adapter), [])
        opted = make_config(self.tmp, settings={"allow_leverage_change": True,
                                                "target_leverage": "1"})
        engine2, _, adapter2 = make_engine(self.tmp, "live", cfg=opted)
        run(warm(engine2, ticks=3))
        self.assertIn("leverage", adapter2.kinds())

    def test_shutdown_recovers_then_kills_all(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        adapter.pending = True
        adapter.recoveries.append("accepted")
        run(engine.shutdown())
        self.assertEqual(adapter.recover_calls, 1)
        self.assertEqual(adapter.kinds()[-1], "kill_all")
        self.assertTrue(adapter.closed)

    def test_stop_file_stops(self):
        engine, clock, adapter = self.engine()
        (Path(self.tmp) / "STOP").write_text("")
        run(engine.tick())
        self.assertTrue(engine.stop.is_set())

    def test_key_rotation_kills_then_swaps(self):
        keys = Path(self.tmp) / "keys"
        keys.mkdir()
        (keys / "key.json").write_text("old")
        (keys / "incoming.json").write_text("new")
        paths = SecretPaths(keys / "key.json", keys / "incoming.json", keys / "pins.json",
                            Path(self.tmp) / "custody")
        clock = FakeClock()
        fresh = FakeAdapter(clock)
        engine, clock, adapter = self.engine(
            clock=clock, paths=paths, reopen=lambda p: fresh,
            validate_key=lambda p, k: {"agent": "b" * 16, "expires_at_ms": 1})
        run(engine.tick())
        self.assertEqual(adapter.kinds(), ["kill_all"])
        self.assertTrue(adapter.closed)
        self.assertIs(engine.adapter, fresh)
        self.assertEqual((keys / "key.json").read_text(), "new")
        self.assertEqual((keys / "retired" / f"{'a' * 16}.json").read_text(), "old")

    def test_refused_incoming_key_is_set_aside(self):
        keys = Path(self.tmp) / "keys"
        keys.mkdir()
        (keys / "key.json").write_text("old")
        (keys / "incoming.json").write_text("bad")
        paths = SecretPaths(keys / "key.json", keys / "incoming.json", keys / "pins.json",
                            Path(self.tmp) / "custody")

        def refuse(p, k):
            error = Exception("previous_deployment")
            error.code = "previous_deployment"
            raise error

        engine, clock, adapter = self.engine(paths=paths, reopen=lambda p: None, validate_key=refuse)
        run(engine.tick())
        self.assertFalse((keys / "incoming.json").exists())
        self.assertEqual((keys / "key.json").read_text(), "old")
        self.assertEqual(adapter.submits, [])


class BusyAndExpiredKey(EngineCase):
    """The 2026-11-30 outage: busy refusals after read deadlines, then an expired key."""

    def events(self, engine, kind):
        return engine.journal.rows("SELECT data FROM events WHERE kind = ?", (kind,))

    def test_busy_or_deadline_refusal_stops_the_batch(self):
        for reason in ("busy", "deadline"):
            with self.subTest(reason=reason):
                engine, clock, adapter = self.engine()
                adapter.outcomes.append(Outcome("failed", reason))
                intents = [Intent(P_DMS, "dms", "heartbeat"),
                           Intent(P_CANCEL, "cancel", "not_wanted", side=BUY, order_id="0x" + "1" * 64),
                           Intent(P_CANCEL, "cancel", "not_wanted", side=SELL, order_id="0x" + "2" * 64)]
                run(engine.executor.run(intents, Decimal("0.1"), Decimal("0.001"), lambda _: True))
                self.assertEqual(adapter.kinds(), ["dead_man_switch"])

    def test_failed_account_read_signs_nothing_that_tick(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        self.assertTrue(engine.own.any_working())
        clock.advance(31)  # Heartbeat due, account view stale: this tick would sign.
        adapter.fail_account = "deadline"
        count = len(adapter.submits)
        run(engine.tick())
        self.assertEqual(adapter.submits[count:], [])
        self.assertTrue(self.events(engine, "account_read_failed"))
        adapter.fail_account = None
        run(engine.tick())  # Reads again, then signs.
        self.assertIn("dead_man_switch", adapter.kinds()[count:])

    def test_expired_key_reads_and_signs_nothing(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        adapter.expires_at_ms = clock.wall_ms() + 1_000
        clock.advance(2)
        adapter.log.clear()
        count, public_calls = len(adapter.submits), engine.public.calls
        run(warm(engine, ticks=5, seconds=6))
        self.assertEqual(adapter.log, [])  # No account reads, no signed actions.
        self.assertEqual(len(adapter.submits), count)
        self.assertEqual(engine.public.calls, public_calls)
        self.assertEqual(engine.sentinel.state, "STOPPED")
        self.assertEqual(len(self.events(engine, "key_expired")), 1)  # Journaled once.

    def test_expired_key_waits_for_incoming_then_swaps_without_kill_all(self):
        keys = Path(self.tmp) / "keys"
        keys.mkdir()
        (keys / "key.json").write_text("old")
        paths = SecretPaths(keys / "key.json", keys / "incoming.json", keys / "pins.json",
                            Path(self.tmp) / "custody")
        clock = FakeClock()
        old = FakeAdapter(clock)
        old.expires_at_ms = clock.wall_ms() - 1
        fresh = FakeAdapter(clock)
        engine, clock, adapter = self.engine(
            clock=clock, adapter=old, paths=paths, reopen=lambda p: fresh,
            validate_key=lambda p, k: {"agent": "b" * 16, "expires_at_ms": fresh.expires_at_ms})
        run(warm(engine, ticks=3))
        self.assertIs(engine.adapter, old)
        (keys / "incoming.json").write_text("new")
        run(engine.tick())
        self.assertEqual(old.submits, [])  # An expired key cannot kill_all; nothing tried.
        self.assertEqual(old.log, [])
        self.assertTrue(old.closed)
        self.assertIs(engine.adapter, fresh)
        self.assertEqual((keys / "key.json").read_text(), "new")
        run(engine.tick())
        self.assertIn("account", fresh.log)  # The renewed key reads again.

    def test_shutdown_with_expired_key_signs_nothing(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        adapter.expires_at_ms = clock.wall_ms() - 1
        adapter.log.clear()
        count = len(adapter.submits)
        run(engine.shutdown())
        self.assertEqual(adapter.log, [])
        self.assertEqual(len(adapter.submits), count)
        self.assertTrue(adapter.closed)


def tprint(trade_id, at_ms, side, price, quantity="0.001"):
    return PublicTrade(str(trade_id), at_ms, side, Decimal(price), Decimal(quantity))


class PublicTrades(EngineCase):
    """Each public print is journaled once, with where JANUS stood when it happened."""

    def verdicts(self, engine):
        return {tid: (verdict, ours) for tid, verdict, ours in engine.journal.rows(
            "SELECT trade_id, verdict, our_price FROM trades")}

    def quoted(self):
        engine, clock, adapter = self.engine()
        run(warm(engine, ticks=3))
        bid = max(o.price for o in engine.own.by_side(BUY))
        ask = min(o.price for o in engine.own.by_side(SELL))
        return engine, clock, adapter, bid, ask

    def test_parse_trades_keeps_valid_rows_and_skips_malformed_ones(self):
        rows = [
            {"trade_id": "7", "timestamp_ms": "1796396739760", "side": "BUY", "price": "51214.4",
             "quantity": "0.001"},
            {"trade_id": "8", "timestamp_ms": "1", "side": "HOLD", "price": "1", "quantity": "1"},
            {"trade_id": "9", "timestamp_ms": "1", "side": "SELL", "price": "abc", "quantity": "1"},
            {"trade_id": "10", "side": "SELL", "price": "1", "quantity": "1"},
            "not a row",
        ]
        self.assertEqual(parse_trades(rows), [tprint(7, 1796396739760, BUY, "51214.4")])

    def test_reached_behind_against_our_resting_orders(self):
        engine, clock, _, bid, ask = self.quoted()
        at = clock.wall_ms() - 500
        engine.public.kwargs["trades"] = [
            tprint(1, at, BUY, str(ask)),               # Lifted our ask: reached.
            tprint(2, at, BUY, str(ask - Decimal("0.5"))),  # Filled a better ask: behind.
            tprint(3, at, SELL, str(bid - Decimal("1"))),   # Swept through our bid: reached.
        ]
        run(warm(engine, ticks=1))
        self.assertEqual(self.verdicts(engine), {"1": ("reached", str(ask)),
                                                 "2": ("behind", str(ask)),
                                                 "3": ("reached", str(bid))})

    def test_no_quote_when_janus_has_no_order_on_the_maker_side(self):
        engine, clock, _ = self.engine("observe")
        run(warm(engine, ticks=2))
        engine.public.kwargs["trades"] = [tprint(1, clock.wall_ms() - 500, BUY, "58360.0")]
        run(warm(engine, ticks=1))
        self.assertEqual(self.verdicts(engine), {"1": ("no_quote", None)})

    def test_prints_before_start_and_while_not_reading(self):
        engine, clock, _, bid, ask = self.quoted()
        clock.advance(60)  # Asleep: no ticks, no reads.
        engine.public.kwargs["trades"] = [
            tprint(1, engine.started_wall_ms - 1000, BUY, str(ask)),
            tprint(2, clock.wall_ms() - 10_000, BUY, str(ask)),  # 50 s after the last good read.
        ]
        run(warm(engine, ticks=1))
        self.assertEqual(self.verdicts(engine), {"1": ("not_running", None), "2": ("blind", None)})

    def test_each_print_is_journaled_once_with_its_first_verdict(self):
        engine, clock, _, bid, ask = self.quoted()
        engine.public.kwargs["trades"] = [tprint(1, clock.wall_ms() - 500, BUY, str(ask))]
        run(warm(engine, ticks=3))
        engine.own.orders.clear()  # Even if our state changes later, the first verdict stays.
        run(warm(engine, ticks=2))
        self.assertEqual(engine.journal.rows("SELECT COUNT(*) FROM trades")[0][0], 1)
        self.assertEqual(self.verdicts(engine)["1"][0], "reached")

    def test_summary_groups_a_sweep_into_one_taker_order(self):
        engine, clock, _ = self.engine("observe")
        at = clock.wall_ms()
        for trade, verdict in ((tprint(1, at, BUY, "100", "0.001"), "reached"),
                               (tprint(2, at, BUY, "101", "0.002"), "behind"),
                               (tprint(3, at + 5, SELL, "99", "0.001"), "blind")):
            engine.journal.trade(trade, at, verdict, None, None)
        summary = trade_summary(engine.journal, at, at + 10)
        self.assertEqual(summary.prints, 3)
        self.assertEqual(summary.orders, {"reached": 1, "blind": 1})
        self.assertEqual(summary.notional, Decimal("0.401"))


if __name__ == "__main__":
    unittest.main()
