"""Offline quick-resume checks with fake transport, clock and test-only identities."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from relay import config
from relay.breaker import active_trip, is_repeat, quick_state
from relay.same_chat import QUICK_ALERT, REPEAT_ALERT, REPEAT_NOTICE, ack_notice_status
from tests.test_ack_notice import opted_in
from tests.test_features import A, B, C, Case


def settings(n=2, minutes=10, **over):
    data = opted_in(n=n, **over)
    data["breaker"]["quick_resume_minutes"] = minutes
    return data


class QuickResume(Case):
    def setUp(self):
        super().setUp()
        self.gowa.ready_for = lambda end: True
        self.serial = 0

    def message(self, relay, chat=A):
        self.serial += 1
        return relay.handle(self.event(chat, f"m-{self.serial}", f"test line {self.serial}"))

    def burst(self, relay, size):
        self.assertEqual([self.message(relay) for _ in range(size)], ["sent"] * size)

    def trip(self, relay, size=2):
        self.burst(relay, size)
        trip = active_trip(relay.db)
        self.assertIsNotNone(trip)
        return trip, f"OUT{self.gowa.n}"

    def ack(self, relay, ref, identifier="ack", **extra):
        return relay.handle(self.reaction(A, ref, "👍🏽", identifier, **extra))

    def test_opt_in_requires_existing_notice_route_and_bounded_window(self):
        self.assertIsNone(config.parse(opted_in()).breaker_quick_resume_minutes)
        for invalid in (0, 61, True, None, "10"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                config.parse(settings(minutes=invalid))
        data = settings()
        del data["breaker"]["ack_notice_to"]
        with self.assertRaises(ValueError):
            config.parse(data)

    def test_one_fresh_exact_reaction_and_no_replay_or_quota_reset(self):
        relay = self.relay(settings(n=10, forward_reactions=True))
        trip, ref = self.trip(relay, 10)
        self.assertEqual(self.gowa.named("text")[-1], ("d1", A, QUICK_ALERT, None))
        bad = [self.reaction(B, ref, "👍", "wrong-chat"),
               self.reaction(C, ref, "👍", "wrong-device"),
               self.reaction(A, ref, "", "removed"),
               self.reaction(A, "OUT1", "👍", "wrong-alert"),
               self.reaction(A, ref, "👍", "from-me", is_from_me=True),
               self.reaction(A, ref, "👍", "stale", at=self.now - 121)]
        for event in bad:
            self.assertNotEqual(relay.handle(event), "alert_quick_resumed")
            self.assertEqual(active_trip(relay.db), trip)
        self.assertEqual(relay.handle(self.event(A, "paused", "discard")), "breaker_paused")
        old = self.event(A, "late", "discard too")
        with ThreadPoolExecutor(5) as pool:
            result = list(pool.map(lambda i: self.ack(relay, ref, f"ack-{i}"), range(15)))
        self.assertEqual(result.count("alert_quick_resumed"), 1)
        self.assertIsNone(active_trip(relay.db))
        self.assertFalse(relay.stop_file.exists())
        self.assertIsNone(ack_notice_status(relay.db, trip[0]))
        self.assertEqual(relay.db.execute("SELECT count(*) FROM v2_traffic").fetchone(), (0,))
        self.assertEqual(len(self.gowa.calls), 11)
        self.now += 2
        self.assertEqual(relay.handle(old), "pre_resume")
        self.assertEqual(relay.handle(self.event(A, "paused", "discard")), "duplicate")
        self.assertEqual(self.message(relay), "rate_paused")
        self.now += 61
        self.assertEqual(self.message(relay), "sent")

    def test_production_threshold_repeat_after_restart_sends_both_and_stays_latched(self):
        data = settings(n=40)
        relay = self.relay(data)
        for _ in range(3):
            self.burst(relay, 10)
            self.now += 61
        _, ref = self.trip(relay, 10)
        self.assertEqual(self.ack(relay, ref), "alert_quick_resumed")
        _, deadline = quick_state(relay.db)
        relay.db.close()
        self.opened.remove(relay)
        relay = self.relay(data)
        self.assertEqual(self.ack(relay, ref), "alert_reaction_ignored")
        for _ in range(4):
            self.now += 61
            self.burst(relay, 10)
        trip = active_trip(relay.db)
        self.assertLess(self.now, deadline)
        self.assertTrue(is_repeat(relay.db, trip[0]))
        self.assertEqual(trip[3], "accepted")
        self.assertEqual(ack_notice_status(relay.db, trip[0]), "accepted")
        self.assertEqual(self.gowa.named("text")[-2:],
                         [("d1", B, REPEAT_NOTICE.format(trip=trip[0]), None),
                          ("d1", A, REPEAT_ALERT, None)])
        self.now = deadline + 1
        second_ref = f"OUT{self.gowa.n}"
        self.assertEqual(self.ack(relay, second_ref, "ack2"), "alert_acknowledged")
        self.assertEqual(self.message(relay), "breaker_paused")
        self.assertEqual(len(self.gowa.calls), 83)

    def test_repeat_within_60_seconds_can_notify_even_if_alert_slot_is_taken(self):
        relay = self.relay(settings(n=1))
        _, ref = self.trip(relay, 1)
        self.assertEqual(self.ack(relay, ref), "alert_quick_resumed")
        self.now += 2
        trip, _ = self.trip(relay, 1)
        self.assertTrue(is_repeat(relay.db, trip[0]))
        self.assertEqual(trip[3], "blocked")
        self.assertEqual(ack_notice_status(relay.db, trip[0]), "accepted")
        self.assertEqual(self.gowa.named("text")[-1],
                         ("d1", B, REPEAT_NOTICE.format(trip=trip[0]), None))
        self.now += 61
        self.assertEqual(self.message(relay), "breaker_paused")
        self.assertEqual(len(self.gowa.calls), 4)

    def test_notice_slot_blocks_only_the_notice(self):
        relay = self.relay(settings(n=1))
        _, ref = self.trip(relay, 1)
        self.assertEqual(self.ack(relay, ref), "alert_quick_resumed")
        self.now += 61
        # A prior notice can still have a live slot after the alert's slot expires.
        with relay.db:
            relay.db.execute("INSERT INTO v2_ack_notice VALUES ('prior','accepted','prior')")
            relay.db.execute("INSERT INTO v2_quota VALUES ('prior',?,?,?,1,1)",
                             (self.now - 1, relay._hash("p1"), relay._hash("account", relay.cfg.accounts['d1'])))
        trip, ref = self.trip(relay, 1)
        self.assertEqual(trip[3], "accepted")
        self.assertEqual(ack_notice_status(relay.db, trip[0]), "blocked")
        self.assertEqual(self.ack(relay, ref, "ack2"), "alert_acknowledged")
        self.assertTrue(relay.stop_file.exists())

    def test_new_trip_after_window_can_quick_resume(self):
        relay = self.relay(settings())
        _, ref = self.trip(relay)
        self.assertEqual(self.ack(relay, ref), "alert_quick_resumed")
        self.now += 601
        trip, ref = self.trip(relay)
        self.assertFalse(is_repeat(relay.db, trip[0]))
        self.assertEqual(self.ack(relay, ref, "ack2"), "alert_quick_resumed")

    def test_guard_failures_stay_paused(self):
        for guard in ("hard-stop", "hold", "cooldown", "disconnected", "pending",
                      "uncertain", "restart", "stale-during-probe"):
            with self.subTest(guard=guard):
                self.check_guard(guard)

    def check_guard(self, guard):
        # Separate DB and transport per subcase.
        import tempfile
        from relay.core import Relay
        from tests.test_features import FakeGowa, KEY
        with tempfile.TemporaryDirectory() as temp:
            gowa = FakeGowa()
            gowa.ready_for = lambda end: True
            cfg = config.parse(settings())
            relay = Relay(cfg, temp, KEY, None, clock=lambda: self.now, gowa=gowa)
            try:
                trip, _ = self.trip(relay)
                ref = f"OUT{gowa.n}"
                if guard == "hard-stop":
                    def stop_during_probe(end):
                        relay.stop_file.write_bytes(b"")
                        return True
                    gowa.ready_for = stop_during_probe
                elif guard == "hold":
                    relay.hold_until = self.now + 10
                elif guard == "cooldown":
                    relay._cool(relay.cfg.accounts["d2"], "SEND_PACING_LIMITED", 60)
                elif guard == "disconnected":
                    gowa.ready_for = lambda end: end.device_id != "d2"
                elif guard in ("pending", "uncertain"):
                    with relay.db:
                        relay.db.execute("UPDATE v2_seen SET status=?", (guard,))
                elif guard == "restart":
                    relay.db.close()
                    relay = Relay(cfg, temp, KEY, None, clock=lambda: self.now, gowa=gowa)
                else:
                    def expired(end):
                        self.now += 121
                        return True
                    gowa.ready_for = expired
                self.assertNotEqual(self.ack(relay, ref), "alert_quick_resumed")
                self.assertTrue(relay.stop_file.exists())
                self.assertEqual(active_trip(relay.db)[0], trip[0])
                self.assertIsNone(quick_state(relay.db))
            finally:
                relay.db.close()

    def test_unlink_failure_after_database_commit_still_stops(self):
        relay = self.relay(settings())
        _, ref = self.trip(relay)
        with patch.object(type(relay.stop_file), "unlink", side_effect=PermissionError):
            self.assertNotEqual(self.ack(relay, ref), "alert_quick_resumed")
        self.assertTrue(relay.stop_file.exists())
        self.now += 2
        self.assertEqual(self.message(relay), "stopped")
