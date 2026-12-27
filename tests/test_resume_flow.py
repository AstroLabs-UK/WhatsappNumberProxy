"""Acknowledge, check, resume, start: the operator flow. Synthetic data only."""
import os
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock

from relay import ctl
from tests.test_breaker import Tripped, on
from tests.test_features import A, ACC1


class Flow(Tripped):
    def cli(self, *args):
        """The real operator commands. Returns the exit code."""
        env = {"RELAY_DATA": self.dir.name, "RELAY_CONFIG": str(self.data / "c.json")}
        with mock.patch.dict(os.environ, env), redirect_stdout(StringIO()), \
                mock.patch.object(sys, "argv", ["ctl", *args]):
            try:
                ctl.main()
            except SystemExit as exc:
                return 1 if isinstance(exc.code, str) else exc.code     # as the shell sees it
        return 0

    def setup_trip(self):
        relay = self.trip()
        self.command(ctl.breaker_check)         # writes the config file
        return relay

    def trip_id(self, relay):
        return relay.db.execute("SELECT trip FROM v2_trip WHERE resumed_at IS NULL").fetchone()[0]

    def snapshot(self):
        """Every row in every table, and whether STOP exists."""
        db = sqlite3.connect(self.data / "state.db")
        try:
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            rows = {n: sorted(map(repr, db.execute(f"SELECT * FROM {n}"))) for n in names}
        finally:
            db.close()
        return rows, (self.data / "STOP").exists()

    def assert_refused(self, trip):
        before = self.snapshot()
        self.assertEqual(self.cli("breaker-resume", trip), 1)
        self.assertEqual(self.snapshot(), before)


class Acknowledgement(Flow):
    def test_never_clears_latch_or_stop(self):
        relay = self.setup_trip()
        self.assertEqual([self.ack(relay), self.ack(relay)], ["acknowledged", "duplicate"])
        relay = self.relay()
        self.assertTrue(relay.breaker.latched() and relay.stop_file.exists())
        relay.stop_file.unlink()
        self.assertEqual(self.ack(relay), "duplicate")
        self.assertEqual(self.msg(relay), "breaker_paused")
        self.assertEqual(len(self.gowa.named("text")), 4)


class Refusals(Flow):
    def test_wrong_old_and_missing_confirmation(self):
        relay = self.setup_trip()
        old = self.trip_id(relay)
        self.ack(relay)                         # an acknowledgement is not a go-ahead
        self.assert_refused("00000000")
        before = self.snapshot()
        self.assertNotEqual(self.cli("breaker-resume"), 0)
        self.assertNotEqual(self.cli("breaker-resume", old, "extra"), 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.cli("breaker-resume", old), 0)
        self.assertEqual(self.cli("start"), 0)
        self.bounce(relay, 4)
        self.assert_refused(old)

    def test_cooldown_pending_hold_and_missing_stop(self):
        relay = self.setup_trip()
        trip = self.trip_id(relay)
        relay._cool(ACC1, "HTTP_429", 500)
        with self.subTest("cooldown"):
            self.assert_refused(trip)
        with relay.db:
            relay.db.execute("DELETE FROM v2_cooldown")
            relay.db.execute("UPDATE v2_seen SET status='pending'")
        self.assert_refused(trip)
        with relay.db:
            relay.db.execute("UPDATE v2_seen SET status='sent'")
            relay.db.execute("UPDATE v2_meta SET value=? WHERE name='hold_until'",
                             (str(self.now + 500),))
        self.assert_refused(trip)
        with relay.db:
            relay.db.execute("UPDATE v2_meta SET value='0' WHERE name='hold_until'")
        relay.stop_file.unlink()
        self.assert_refused(trip)

    def test_unreadable_config_or_state(self):
        relay = self.setup_trip()
        trip = self.trip_id(relay)
        good = (self.data / "c.json").read_text()
        (self.data / "c.json").write_text("{")
        self.assert_refused(trip)
        (self.data / "c.json").write_text(good)
        relay.db.close()
        for damaged in (b"not a database" * 200, None):
            if damaged is None:
                (self.data / "state.db").unlink()
            else:
                (self.data / "state.db").write_bytes(damaged)
            self.assertEqual(self.cli("breaker-resume", trip), 1)
            self.assertTrue((self.data / "STOP").exists())
        self.assertFalse((self.data / "state.db").exists())     # not recreated


class Restarts(Flow):
    def test_restart_between_every_step_never_resumes_or_replays(self):
        relay = self.setup_trip()
        trip = self.trip_id(relay)
        held = self.event(A, "held", "arrived while paused")
        self.assertEqual(relay.handle(held), "breaker_paused")
        steps = (lambda: self.ack(self.relay()),
                 lambda: self.cli("breaker-check"),
                 lambda: self.cli("breaker-resume", trip),
                 lambda: self.cli("start"))
        for number, step in enumerate(steps):
            relay = self.relay()
            self.assertEqual(relay.stop_file.exists(), True)
            self.assertEqual(relay.breaker.latched(), number < 3)
            step()
            self.assertEqual(len(self.gowa.named("text")), 4)
        relay = self.relay()
        self.assertEqual(relay.handle(held), "duplicate")
        self.assertEqual(self.msg(relay), "sent")
        self.assertEqual(len(self.gowa.named("text")), 5)
        self.assertEqual(len(self.notifier.sent), 1)


class Between(Flow):
    def test_earlier_pass_is_re_evaluated(self):
        relay = self.setup_trip()
        trip = self.trip_id(relay)
        self.assertEqual(self.cli("breaker-check"), 0)
        relay._cool(ACC1, "HTTP_429", 500)
        self.assert_refused(trip)

    def test_nothing_can_be_written_between_the_final_check_and_the_clear(self):
        relay = self.setup_trip()
        trip = self.trip_id(relay)
        real, blocked = ctl.breaker_check, []

        def check_then_try_to_write(*args, **kwargs):
            result = real(*args, **kwargs)
            other = sqlite3.connect(self.data / "state.db", timeout=0)
            try:
                with other:
                    other.execute("UPDATE v2_meta SET value='9e9' WHERE name='hold_until'")
            except sqlite3.OperationalError:
                blocked.append(True)
            finally:
                other.close()
            return result

        with mock.patch.object(ctl, "breaker_check", check_then_try_to_write):
            self.assertEqual(self.cli("breaker-resume", trip), 0)
        self.assertEqual(blocked, [True])

    def test_hold_arriving_after_resume_blocks_start(self):
        relay = self.setup_trip()
        self.assertEqual(self.cli("breaker-resume", self.trip_id(relay)), 0)
        changed = on()
        changed["pairs"].pop()
        with self.assertLogs("relay", "ERROR"):
            self.relay(changed)                 # restart with a removed pair: hold
        before = self.snapshot()
        self.assertEqual(self.cli("start"), 1)
        self.assertEqual(self.snapshot(), before)
        self.now += 4000
        self.assertEqual(self.msg(self.relay(changed)), "stopped")      # no timed resume

    def test_trip_arriving_after_resume_survives_start(self):
        relay = self.setup_trip()
        self.assertEqual(self.cli("breaker-resume", self.trip_id(relay)), 0)
        relay.breaker._trip(1)
        self.assertEqual(self.cli("start"), 1)        # this build also refuses a latched start
        self.assertTrue(relay.stop_file.exists())
        self.assertEqual(self.msg(self.relay()), "breaker_paused")
        self.assertEqual(len(self.gowa.named("text")), 4)


class ManualStop(Flow):
    def test_resume_keeps_it_and_only_start_removes_it(self):
        for when in ("before", "after"):
            with self.subTest(when):
                self.setUp()
                if when == "before":
                    self.assertEqual(self.cli("stop"), 0)
                    relay = self.relay()
                    self.assertEqual(self.msg(relay), "stopped")
                    self.assertEqual(self.cli("start"), 0)
                relay = self.setup_trip()
                self.assertEqual(self.cli("stop"), 0)
                self.assertEqual(self.cli("breaker-resume", self.trip_id(relay)), 0)
                self.assertTrue(relay.stop_file.exists())
                self.assertEqual(self.msg(relay), "stopped")
                self.assertEqual(self.cli("start"), 0)
                self.assertFalse(relay.stop_file.exists())


if __name__ == "__main__":
    unittest.main()
