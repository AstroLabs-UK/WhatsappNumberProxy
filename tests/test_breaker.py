"""Sustained-traffic breaker. Synthetic events and a fake notifier only."""
import json
import unittest
import urllib.error
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from relay import config, ctl
from relay.breaker import ALERT_TEXT, NotDelivered, Notifier, ack_signature
from relay.core import Relay
from tests.test_features import A, B, C, D, KEY, Case, pairs_config

SECRET, OPERATOR = "a" * 40, "operator-1"
UP = "\U0001F44D"


class FakeNotifier(Notifier):
    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    def send(self, text):
        self.sent.append(text)
        if self.fail:
            raise self.fail
        return f"alert-{len(self.sent)}"


def on(n=4, w=10, **over):
    return pairs_config(breaker={"forwards": n, "window_minutes": w, "operator": OPERATOR},
                        **over)


class Base(Case):
    n = 0

    def setUp(self):
        super().setUp()
        self.notifier = FakeNotifier()
        self.data = Path(self.dir.name)

    def relay(self, data=None, secret=SECRET):
        relay = Relay(config.parse(data or on()), self.dir.name, KEY, None,
                      clock=lambda: self.now, gowa=self.gowa, sleep=self.sleeps.append,
                      notifier=self.notifier, ack_secret=secret)
        self.opened.append(relay)
        return relay

    def msg(self, relay, chat=A):
        """A new message with changing text, as two auto-replies would produce."""
        self.n += 1
        return relay.handle(self.event(chat, f"m{self.n}", f"automatic reply number {self.n}"))

    def bounce(self, relay, count):
        return [self.msg(relay, A if i % 2 else B) for i in range(count)]

    def ack(self, relay, secret=SECRET, stamp=None, **change):
        event = {"type": "reaction", "action": "added", "emoji": UP,
                 "message_ref": "alert-1", "from": OPERATOR, **change}
        body = json.dumps(event).encode()
        stamp = str(int(self.now if stamp is None else stamp))
        return relay.breaker.acknowledge(body, stamp, ack_signature(secret, stamp, body))

    def command(self, function, *args, data=None):
        path = self.data / "c.json"
        path.write_text(json.dumps(data or on()))
        with redirect_stdout(StringIO()):
            return function(self.data, str(path), *args, now=self.now)

    def resume(self, relay):
        row, failures = self.command(ctl.breaker_check)
        self.assertEqual(failures, [])
        self.assertTrue(self.command(ctl.breaker_resume, row[0]))

    def table(self, relay, name):
        return relay.db.execute(f"SELECT * FROM {name} ORDER BY 1, 2").fetchall()


class Trigger(Base):
    def test_config_is_off_unless_both_values_are_given(self):
        self.assertIsNone(config.parse(pairs_config()).breaker_forwards)
        for bad in (None, {}, {"forwards": 3}, {"window_minutes": 3},
                    {"forwards": 0, "window_minutes": 1}, {"forwards": True, "window_minutes": 1},
                    {"forwards": 3, "window_minutes": 1441},
                    {"forwards": 3, "window_minutes": 1, "extra": 1},
                    {"forwards": 3, "window_minutes": 1, "operator": ""}):
            with self.subTest(bad), self.assertRaises(ValueError):
                config.parse(pairs_config(breaker=bad))

    def test_changing_text_loop_is_only_stopped_with_the_breaker(self):
        data = pairs_config(rate_limit_mode="per_minute", max_per_minute=3)
        del data["max_per_hour"]
        relay = self.relay(data)
        for _ in range(5):
            self.assertEqual(self.bounce(relay, 3), ["sent"] * 3)
            self.now += 60
        self.assertFalse(relay.stop_file.exists())
        relay = self.relay({**data, "breaker": {"forwards": 7, "window_minutes": 10}})
        out = []
        for _ in range(5):
            out += self.bounce(relay, 3)
            self.now += 60
        self.assertEqual((out.count("sent"), set(out[7:])), (7, {"breaker_paused"}))

    def test_nth_is_delivered_then_everything_pauses(self):
        relay = self.relay(on(3))
        self.assertEqual(self.bounce(relay, 2), ["sent"] * 2)
        self.assertFalse(relay.breaker.latched())
        self.assertEqual(self.msg(relay), "sent")
        self.assertTrue(relay.breaker.latched())
        self.assertEqual([self.msg(relay, A), self.msg(relay, C)], ["breaker_paused"] * 2)
        self.assertEqual(len(self.gowa.named("text")), 3)

    def test_window_edge_and_normal_traffic(self):
        relay = self.relay(on(3, 1))
        for _ in range(10):
            self.assertEqual(self.bounce(relay, 2), ["sent"] * 2)
            self.now += 60          # exactly W later, the earlier ones no longer count
        self.assertFalse(relay.breaker.latched())
        self.bounce(relay, 2)
        self.now += 59.9
        self.msg(relay)
        self.assertTrue(relay.breaker.latched())

    def test_counts_are_per_pair_and_include_reactions(self):
        relay = self.relay(on(4, forward_reactions=True))
        self.bounce(relay, 3)
        for chat in (C, D, C):
            self.msg(relay, chat)
        self.assertFalse(relay.breaker.latched())
        target = self.gowa.named("text")[0]       # first forward: B to A, id OUT1
        self.assertEqual(target[1], A)
        self.assertEqual(relay.handle(self.reaction(A, "OUT1", UP, "r1")), "sent")
        self.assertTrue(relay.breaker.latched())
        self.assertEqual(relay.handle(self.reaction(A, "OUT1", "", "r2")), "breaker_paused")
        self.assertEqual(len(self.gowa.named("react")), 1)

    def test_uncertain_counts_and_unsent_does_not(self):
        relay = self.relay(on(2))
        self.gowa.fail["text"] = [RuntimeError()]
        self.assertEqual(self.msg(relay), "uncertain")
        self.assertFalse(relay.breaker.latched())
        relay2 = self.relay(on(2))
        self.gowa.fail["text"] = [urllib.error.HTTPError("x", 400, "no", None, None)]
        self.assertEqual(self.msg(relay2), "failed")
        self.assertFalse(relay2.breaker.latched())
        self.assertEqual(self.msg(relay2), "sent")
        self.assertTrue(relay2.breaker.latched())

    def test_both_directions_with_feature_off_and_on(self):
        for name, data in (("off", pairs_config()), ("on", on(100))):
            with self.subTest(name):
                relay = self.relay(data)
                self.gowa.calls.clear()
                self.assertEqual([self.msg(relay, A), self.msg(relay, B)], ["sent"] * 2)
                self.assertEqual([c[1] for c in self.gowa.named("text")], [B, A])

    def test_other_guards_are_unchanged(self):
        relay = self.relay(on(100))
        self.assertEqual(self.bounce(relay, 2), ["sent"] * 2)
        duplicate = self.event(A, "same", "a sentence long enough to look like an echo")
        relay.handle(duplicate)
        self.assertEqual(relay.handle(duplicate), "duplicate")
        self.assertEqual(relay.handle(self.event(B, "e", duplicate["payload"]["body"])), "echo")
        relay.stop_file.touch()
        self.assertEqual(self.msg(relay), "stopped")
        relay.stop_file.unlink()
        relay._cool(relay.cfg.pairs[0].b.account_jid, "HTTP_429", 100)
        self.assertEqual(self.msg(relay), "provider_paused")
        self.now += 101
        relay = self.relay(on(100, max_per_minute=1))
        self.msg(relay)
        self.assertEqual(self.msg(relay), "rate_limited")
        self.assertFalse(relay.breaker.latched())


class Latch(Base):
    def test_survives_restart_and_start_and_config_removal(self):
        self.bounce(self.relay(), 4)
        held = self.event(A, "held", "while paused")
        relay = self.relay()
        self.assertEqual(relay.handle(held), "breaker_paused")
        relay.stop_file.unlink()                    # what ctl start does
        self.now += 100_000
        relay = self.relay(pairs_config())          # even with the breaker removed
        self.assertTrue(relay.breaker.latched())
        self.assertEqual(self.msg(relay), "breaker_paused")
        self.assertEqual(len(self.gowa.named("text")), 4)
        self.assertEqual(len(self.notifier.sent), 1)

    def test_resume_is_explicit_and_keeps_other_state(self):
        relay = self.relay()
        self.bounce(relay, 4)
        held = self.event(A, "held", "while paused")
        relay.handle(held)
        before = {t: self.table(relay, t) for t in ("v2_seen", "v2_quota", "v2_map")}
        self.assertFalse(self.command(ctl.breaker_resume, "wrong-id"))
        self.assertTrue(relay.breaker.latched())
        self.resume(relay)
        self.assertEqual({t: self.table(relay, t) for t in before}, before)
        self.assertTrue(relay.stop_file.exists())   # start is still a separate step
        self.assertEqual(self.msg(relay), "stopped")
        relay.stop_file.unlink()
        relay = self.relay()
        self.assertEqual(relay.handle(held), "duplicate")
        self.assertEqual(self.bounce(relay, 3), ["sent"] * 3)   # old counts are gone
        self.assertFalse(relay.breaker.latched())
        self.assertEqual(len(self.gowa.named("text")), 7)
        self.msg(relay)
        self.assertEqual(len(self.notifier.sent), 2)            # a new trip, a new alert

    def test_resume_check_fails_closed(self):
        relay = self.relay()
        _, failures = self.command(ctl.breaker_check)
        self.assertIn("the breaker is not tripped", failures)
        self.bounce(relay, 4)
        trip = relay.db.execute("SELECT trip FROM v2_trip").fetchone()[0]
        with relay.db:
            relay.db.execute("UPDATE v2_meta SET value=? WHERE name='hold_until'",
                             (str(self.now + 50),))
        self.assertFalse(self.command(ctl.breaker_resume, trip))
        self.now += 51
        relay.stop_file.unlink()
        self.assertFalse(self.command(ctl.breaker_resume, trip))
        self.assertTrue(relay.breaker.latched())

    def test_crash_on_the_nth_send_trips_on_restart(self):
        class Crash(BaseException):
            pass
        relay = self.relay(on(2))
        self.msg(relay)
        self.gowa.fail["text"] = [Crash()]
        with self.assertRaises(Crash):
            self.msg(relay)
        self.assertTrue(self.relay(on(2)).breaker.latched())
        self.assertEqual(len(self.notifier.sent), 1)

    def test_rollback_readiness_refuses_a_latched_breaker(self):
        self.bounce(self.relay(), 4)
        self.now += 100_000
        self.assertFalse(self.command(ctl.prepare_rollback))


class Tripped(Base):
    def trip(self):
        relay = self.relay()
        self.bounce(relay, 4)
        return relay


class Alert(Tripped):
    def delivery(self, relay):
        return relay.db.execute("SELECT delivery FROM v2_trip").fetchone()[0]

    def test_exact_text_once(self):
        relay = self.trip()
        self.bounce(relay, 5)
        self.bounce(self.relay(), 5)
        self.assertEqual(self.notifier.sent, [ALERT_TEXT])
        self.assertEqual(ALERT_TEXT, (
            "The relay paused after unusually heavy traffic. You can thumbs-up this message "
            "to acknowledge it. That won't restart the relay or resend anything. Resuming "
            "needs a safety check and your separate go-ahead."))

    def test_saved_before_delivery(self):
        test = self

        class Looking(FakeNotifier):
            def send(self, text):
                row = test.opened[-1].db.execute("SELECT delivery FROM v2_trip").fetchone()
                test.assertEqual(row, ("sending",))
                return super().send(text)

        self.notifier = Looking()
        self.trip()
        self.assertEqual(len(self.notifier.sent), 1)

    def test_failures_are_shown_never_retried_and_still_pause(self):
        class Crash(BaseException):
            pass
        for fail, expected, shown in ((NotDelivered(), "not_sent", "FAILED"),
                                      (TimeoutError(), "uncertain", "UNKNOWN"),
                                      (Crash(), "uncertain", "UNKNOWN")):
            with self.subTest(expected):
                self.setUp()
                self.notifier = FakeNotifier(fail)
                try:
                    self.trip()
                except Crash:
                    pass
                relay = self.relay()
                self.assertEqual(self.delivery(relay), expected)
                self.assertEqual(len(self.notifier.sent), 1)
                self.assertEqual(self.msg(relay), "breaker_paused")
                row, _ = self.command(ctl.breaker_check)
                self.assertIn(f"alert={shown}", ctl.describe(row))

    def test_missing_notifier_and_never_attempted_alert(self):
        self.notifier = None
        relay = self.trip()
        self.assertEqual(self.delivery(relay), "no_notifier")
        with relay.db:          # crashed after saving, before any attempt
            relay.db.execute("UPDATE v2_trip SET delivery='pending'")
        self.notifier = FakeNotifier()
        self.relay(), self.relay()
        self.assertEqual(len(self.notifier.sent), 1)


class Acknowledge(Tripped):
    def test_correct_then_repeated_changes_nothing_else(self):
        relay = self.trip()
        before = {t: self.table(relay, t) for t in ("v2_seen", "v2_quota", "v2_traffic")}
        sends = len(self.gowa.calls)
        self.assertEqual(self.ack(relay), "acknowledged")
        self.assertEqual(self.ack(self.relay()), "duplicate")
        self.assertEqual({t: self.table(relay, t) for t in before}, before)
        self.assertEqual((len(self.gowa.calls), len(self.notifier.sent)), (sends, 1))
        self.assertTrue(relay.breaker.latched() and relay.stop_file.exists())

    def test_everything_else_is_rejected(self):
        relay = self.trip()
        for name, change in {
                "person": {"from": "someone-else"}, "message": {"message_ref": "alert-0"},
                "empty ref": {"message_ref": ""}, "emoji": {"emoji": "\u2764"},
                "two emoji": {"emoji": UP + UP}, "removal": {"action": "removed"},
                "not a reaction": {"type": "message"}, "extra": {"resume": "yes"},
                "number": {"emoji": 1}, "forged": {"secret": "f" * 40},
                "webhook secret": {"secret": KEY}, "old": {"stamp": self.now - 301},
                "future": {"stamp": self.now + 301}}.items():
            with self.subTest(name):
                self.assertEqual(self.ack(relay, **change), "rejected")
        self.assertEqual(relay.breaker.acknowledge(b"[]", "x", "y"), "rejected")
        self.assertIsNone(relay.db.execute("SELECT acked_at FROM v2_trip").fetchone()[0])

    def test_disabled_without_its_own_secret_or_operator(self):
        relay = self.trip()
        for secret in (None, "short", KEY):
            self.assertEqual(self.ack(self.relay(secret=secret), secret=secret or SECRET),
                             "rejected")
        data = on()
        del data["breaker"]["operator"]
        self.assertEqual(self.ack(self.relay(data)), "rejected")
        self.assertEqual(self.ack(relay), "acknowledged")

    def test_old_alert_cannot_acknowledge_a_new_trip(self):
        relay = self.trip()
        self.resume(relay)
        self.assertEqual(self.ack(relay), "rejected")
        relay.stop_file.unlink()
        self.bounce(relay, 4)
        self.assertEqual(self.ack(relay), "rejected")
        self.assertEqual(self.ack(relay, message_ref="alert-2"), "acknowledged")


if __name__ == "__main__":
    unittest.main()
