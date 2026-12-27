"""Quick resume clearing the per-minute count. Fake transport, clock and identities."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from relay import config
from relay.breaker import active_trip, is_repeat
from tests.test_features import A, B, Case
from tests.test_quick_resume import settings


def clearing(n=10, cap=10, minutes=10, **over):
    data = settings(n=n, minutes=minutes, cap=cap, **over)
    data["breaker"]["quick_resume_clears_minute"] = True
    return data


class MinuteClear(Case):
    def setUp(self):
        super().setUp()
        self.gowa.ready_for = lambda end: True
        self.serial = 0

    def send(self, relay, chat=A):
        self.serial += 1
        return relay.handle(self.event(chat, f"m-{self.serial}", f"test line {self.serial}"))

    def burst(self, relay, size, chat=A):
        self.assertEqual([self.send(relay, chat) for _ in range(size)], ["sent"] * size)

    def trip(self, relay, size):
        self.burst(relay, size)
        self.assertIsNotNone(active_trip(relay.db))
        return f"OUT{self.gowa.n}"

    def ack(self, relay, ref, identifier="ack", **extra):
        return relay.handle(self.reaction(A, ref, "\N{THUMBS UP SIGN}", identifier, **extra))

    def full(self, relay):
        pair = relay.cfg.pairs[0]
        with relay.lock:
            return relay._minute_pause(pair, pair.a.account_jid, self.now, quiet=True)

    def test_off_by_default_and_config_limits(self):
        self.assertFalse(config.parse(settings()).breaker_quick_resume_clears_minute)
        self.assertTrue(config.parse(clearing()).breaker_quick_resume_clears_minute)
        for bad in (1, "true", None):
            data = clearing()
            data["breaker"]["quick_resume_clears_minute"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                config.parse(data)
        with self.assertRaises(ValueError):
            config.parse(clearing(minutes=9))
        data = clearing()
        del data["breaker"]["quick_resume_minutes"]
        with self.assertRaises(ValueError):
            config.parse(data)
        relay = self.relay(settings(n=10, cap=10))
        self.assertEqual(self.ack(relay, self.trip(relay, 10)), "alert_quick_resumed")
        self.now += 2
        self.assertEqual(self.send(relay), "rate_paused")

    def test_second_batch_goes_at_once_and_repeat_stays_held_with_no_second_clear(self):
        relay = self.relay(clearing())
        ref = self.trip(relay, 10)
        self.assertEqual(self.send(relay), "breaker_paused")
        self.assertEqual(self.ack(relay, ref), "alert_quick_resumed")
        self.assertFalse(self.full(relay))
        self.now += 2
        calls = len(self.gowa.calls)
        second = self.trip(relay, 10)               # both directions share the account
        trip = active_trip(relay.db)
        self.assertTrue(is_repeat(relay.db, trip[0]))
        self.assertEqual(trip[3], "blocked")        # alert slot unchanged: one a minute
        self.assertEqual(len(self.gowa.calls), calls + 11)   # ten forwards, one notice
        self.assertTrue(self.full(relay))
        for event in (ref, second):
            self.assertNotEqual(self.ack(relay, event, "again-" + event), "alert_quick_resumed")
        self.assertTrue(self.full(relay))
        self.assertTrue(relay.stop_file.exists())

    def test_at_most_twenty_in_the_minute_and_nothing_replayed(self):
        relay = self.relay(clearing(n=40))
        for _ in range(3):
            self.burst(relay, 10)
            self.now += 61
        ref = self.trip(relay, 10)
        dropped = self.event(A, "while-paused", "held back")
        self.assertEqual(relay.handle(dropped), "breaker_paused")
        calls = len(self.gowa.calls)
        with ThreadPoolExecutor(5) as pool:
            results = list(pool.map(lambda i: self.ack(relay, ref, f"a{i}"), range(10)))
        self.assertEqual(results.count("alert_quick_resumed"), 1)
        self.assertEqual(len(self.gowa.calls), calls)
        self.now += 2
        self.assertEqual(relay.handle(dropped), "duplicate")
        self.burst(relay, 5)
        self.burst(relay, 5, B)
        self.assertEqual(self.send(relay), "rate_paused")
        self.assertEqual(self.ack(relay, ref, "late"), "alert_reaction_ignored")
        self.assertEqual(self.send(relay), "rate_paused")
        self.assertEqual(relay.db.execute("SELECT count(*) FROM v2_seen WHERE status='sent'")
                         .fetchone(), (50,))

    def test_no_clear_when_resume_is_refused(self):
        for guard in ("hard-stop", "hold", "cooldown", "disconnected", "uncertain", "stale",
                      "wrong-target", "restart", "unlink"):
            with self.subTest(guard=guard):
                self.check_refused(guard)

    def check_refused(self, guard):
        import tempfile
        from relay.core import Relay
        from tests.test_features import FakeGowa, KEY
        with tempfile.TemporaryDirectory() as temp:
            gowa = FakeGowa()
            gowa.ready_for = lambda end: True
            cfg = config.parse(clearing(n=2, cap=2))
            build = lambda: Relay(cfg, temp, KEY, None, clock=lambda: self.now, gowa=gowa)
            relay = build()
            try:
                self.burst(relay, 2)
                ref = f"OUT{gowa.n}"
                self.assertTrue(self.full(relay))
                extra = {}
                if guard == "hard-stop":
                    relay.stop_file.write_bytes(b"")
                elif guard == "hold":
                    relay.hold_until = self.now + 10
                elif guard == "cooldown":
                    relay._cool(relay.cfg.accounts["d1"], "SEND_PACING_LIMITED", 60)
                elif guard == "disconnected":
                    gowa.ready_for = lambda end: False
                elif guard == "uncertain":
                    with relay.db:
                        relay.db.execute("UPDATE v2_seen SET status='uncertain'")
                elif guard == "stale":
                    extra = {"at": self.now - 121}
                elif guard == "wrong-target":
                    ref = "OUT1"
                elif guard == "restart":
                    relay.db.close()
                    relay = build()
                if guard == "unlink":
                    with patch.object(type(relay.stop_file), "unlink", side_effect=PermissionError):
                        result = self.ack(relay, ref, **extra)
                else:
                    result = self.ack(relay, ref, **extra)
                self.assertNotEqual(result, "alert_quick_resumed")
                self.assertTrue(self.full(relay))
                self.assertEqual(relay.cleared_keys, frozenset())
            finally:
                relay.db.close()

    def test_restart_after_a_clear_counts_the_earlier_sends_again(self):
        data = clearing(n=2, cap=2)
        relay = self.relay(data)
        self.assertEqual(self.ack(relay, self.trip(relay, 2)), "alert_quick_resumed")
        self.assertFalse(self.full(relay))
        relay.db.close()
        self.opened.remove(relay)
        self.assertEqual(self.full(self.relay(data)), True)
