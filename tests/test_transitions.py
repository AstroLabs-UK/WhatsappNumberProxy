"""Restarts, upgrade, rollback readiness and unsafe changes, with synthetic state."""
import hashlib
import hmac
import sqlite3
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json

from relay import ctl
from tests.test_features import A, B, C, D, ACC1, KEY, Case, jid, pairs_config

LEGACY = {"spare_jid": ACC1, "personal_chat_id": A, "instinct_chat_id": B, "dry_run": False}
LONG = "a sentence long enough to be treated as an echo"


def old_hash(value):
    return hmac.new(KEY.encode(), value.encode(), hashlib.sha256).hexdigest()


class Base(Case):
    n = 0

    def msg(self, relay, chat=A, msg=None, body=None, **extra):
        self.n += 1
        event = self.event(chat, msg or f"n{self.n}", body or f"text {self.n}", **extra)
        if relay.cfg.legacy:
            event["device_id"] = "relay"
        return relay.handle(event)

    def old_state(self, rows):
        """rows: (id, source, dest, text, age_seconds, status) in the original schema."""
        db = sqlite3.connect(Path(self.dir.name) / "state.db")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS seen (msg TEXT PRIMARY KEY, at REAL, "
                       "dest TEXT, text TEXT, status TEXT)")
            for msg, source, dest, text, age, status in rows:
                db.execute("INSERT INTO seen VALUES (?,?,?,?,?)", (
                    old_hash(f"{msg}\0{source}"), self.now - age, old_hash(dest),
                    old_hash(text), status))
        db.close()

    def sent_texts(self):
        return [c[2] for c in self.gowa.named("text")]

    @property
    def stop(self):
        return Path(self.dir.name) / "STOP"


class Restart(Base):
    def test_each_new_text_once_in_both_directions(self):
        events = []
        for i in range(6):
            chat = A if i % 2 else B
            event = self.event(chat, f"m{i}", f"body {i}")
            events.append(event)
            relay = self.relay()
            self.assertEqual(relay.handle(event), "sent")
            self.assertEqual(self.relay().handle(event), "duplicate")
        self.assertEqual(self.sent_texts(), [f"body {i}" for i in range(6)])
        relay = self.relay()
        self.assertEqual({relay.handle(e) for e in events}, {"duplicate"})

    def test_stopped_uncertain_and_expired_are_never_replayed(self):
        relay = self.relay()
        self.gowa.fail["text"] = [TimeoutError()]
        uncertain, stopped = self.event(A, "u", "one"), self.event(B, "s", "two")
        self.assertEqual(relay.handle(uncertain), "uncertain")
        self.stop.touch()
        self.assertEqual(relay.handle(stopped), "stopped")
        self.stop.unlink()
        relay = self.relay()
        self.assertEqual([relay.handle(uncertain), relay.handle(stopped)], ["duplicate"] * 2)
        self.now += 7200
        relay = self.relay()
        self.assertEqual([relay.handle(uncertain), relay.handle(stopped)], ["stale"] * 2)
        self.assertEqual(len(self.gowa.named("text")), 1)
        self.assertEqual([self.msg(relay, A), self.msg(relay, B)], ["sent"] * 2)


class Upgrade(Base):
    def test_old_dedupe_echo_and_repeat_survive_both_directions(self):
        self.old_state([("done", A, B, LONG, 10, "sent"), ("maybe", B, A, "x", 10, "pending"),
                        ("r1", A, B, "ok", 30, "sent"), ("r2", B, A, "ok", 30, "sent"),
                        ("r3", A, B, "ok", 30, "uncertain")])
        relay = self.relay({**LEGACY, "max_per_minute": 20})
        self.assertEqual(self.msg(relay, A, "done", LONG), "duplicate")
        self.assertEqual(self.msg(relay, B, "maybe", "x"), "duplicate")
        self.assertEqual(self.msg(relay, B, body=LONG), "echo")
        self.assertEqual(self.msg(relay, A, body="ok"), "repeated_text")
        self.assertEqual([self.msg(relay, A), self.msg(relay, B)], ["sent"] * 2)
        self.assertFalse(self.stop.exists())

    def test_old_hourly_quota_is_kept_and_rolls_over(self):
        self.old_state([(f"o{i}", A, B, f"t{i}", 3000 - i, "sent") for i in range(39)]
                       + [(f"d{i}", A, B, f"d{i}", 100, "dry_run") for i in range(9)])
        relay = self.relay({**LEGACY, "max_per_minute": 100})
        self.assertEqual(self.msg(relay, A), "sent")        # the 40th; dry runs ignored
        self.assertEqual(self.msg(relay, B), "rate_limited")
        self.assertTrue(self.stop.exists())
        self.stop.unlink()                                  # operator: ctl start
        self.now += 700                                     # all old rows are past an hour
        relay = self.relay({**LEGACY, "max_per_minute": 100})
        self.assertEqual([self.msg(relay, A), self.msg(relay, B)], ["sent"] * 2)
        self.assertFalse(self.stop.exists())

    def test_old_sends_count_toward_the_minute_cap(self):
        self.old_state([(f"o{i}", A, B, f"t{i}", 20, "sent") for i in range(5)])
        relay = self.relay({**LEGACY, "rate_limit_mode": "per_minute"})
        self.assertEqual(self.msg(relay, A), "rate_paused")
        self.now += 40
        self.assertEqual(self.msg(relay, B), "sent")

    def test_earlier_patch_sends_are_backfilled_into_the_ledger(self):
        data = pairs_config(max_per_minute=2)
        relay = self.relay(data)
        self.msg(relay, A), self.msg(relay, B)
        with relay.db:                      # the earlier patch had neither table
            relay.db.execute("DROP TABLE v2_quota")
            relay.db.execute("DROP TABLE v2_meta")
        del data["max_per_hour"]
        data.update(rate_limit_mode="per_minute", account_max_per_minute=10)
        relay = self.relay(data)
        self.assertEqual(self.msg(relay, A), "rate_paused")
        self.assertEqual(self.msg(relay, C), "sent")


class Unsafe(Base):
    def assert_held(self, data):
        with self.assertLogs("relay", "ERROR") as logs:
            relay = self.relay(data)
        self.assertIn("unsafe transition", logs.output[0])
        self.assertTrue(self.stop.exists())
        self.stop.unlink()                  # ctl start cannot shorten the hold
        self.assertEqual(self.msg(relay, A), "transition_hold")
        self.assertEqual(self.gowa.named("text")[1:], [])
        return relay

    def test_changed_secret_route_or_format_holds_then_recovers(self):
        changed = pairs_config()
        changed["pairs"][1]["b"]["chat"] = jid(50)
        for name, data in (("route", changed),):
            with self.subTest(name):
                self.msg(self.relay(), A)
                self.assert_held(data)
                self.assertEqual(self.msg(self.relay(data), B), "transition_hold")
                self.now += 3601
                relay = self.relay(data)
                self.assertEqual([self.msg(relay, A), self.msg(relay, B)], ["sent"] * 2)

    def test_changed_secret_holds(self):
        first = self.relay()
        self.msg(first, A)
        with first.db:
            first.db.execute("UPDATE v2_meta SET value='other' WHERE name='key'")
        self.assert_held(pairs_config())

    def test_format_conversion_with_recent_history_holds(self):
        self.old_state([("o", A, B, "t", 10, "sent")])
        with self.assertLogs("relay", "ERROR"):
            relay = self.relay()
        self.stop.unlink()
        self.assertEqual(self.msg(relay, C), "transition_hold")

    def test_hold_covers_a_long_provider_pause(self):
        relay = self.relay()
        self.msg(relay, A)
        relay._cool(ACC1, "HTTP_429", 20_000)
        changed = pairs_config()
        changed["pairs"].pop(0)
        with self.assertLogs("relay", "ERROR"):
            self.assertEqual(round(self.relay(changed).hold_until - self.now), 20_000)

    def test_adding_a_pair_or_changing_expired_state_is_not_held(self):
        data = pairs_config()
        small = {**data, "pairs": data["pairs"][:1]}
        self.msg(self.relay(small), A)
        self.assertEqual(self.msg(self.relay(data), C), "sent")
        self.now += 3601
        self.assertEqual(self.msg(self.relay(small), B), "sent")
        self.assertFalse(self.stop.exists())

    def test_newer_schema_refuses_to_start(self):
        first = self.relay()
        with first.db:
            first.db.execute("UPDATE v2_meta SET value='99' WHERE name='schema'")
        with self.assertRaises(RuntimeError):
            self.relay()


class Rollback(Base):
    def prepare(self):
        path = Path(self.dir.name) / "c.json"
        path.write_text(json.dumps(pairs_config()))
        with redirect_stdout(StringIO()):
            return ctl.prepare_rollback(Path(self.dir.name), str(path), now=self.now)

    def test_waits_for_quota_window_and_keeps_stop(self):
        self.msg(self.relay(), A)
        self.assertFalse(self.prepare())
        self.assertTrue(self.stop.exists())
        self.now += 3599
        self.assertFalse(self.prepare())
        self.now += 1
        self.assertTrue(self.prepare())
        self.assertTrue(self.stop.exists())

    def test_waits_for_provider_pause_and_dedupe(self):
        relay = self.relay()
        relay._cool(ACC1, "HTTP_429", 500)
        self.assertFalse(self.prepare())
        self.now += 501
        self.assertTrue(self.prepare())
        self.msg(self.relay(), A)           # recorded as stopped: dedupe only
        self.now += 179
        self.assertFalse(self.prepare())
        self.now += 1
        self.assertTrue(self.prepare())

    def test_unreadable_state_is_not_safe(self):
        (Path(self.dir.name) / "state.db").write_bytes(b"not a database" * 100)
        self.assertFalse(self.prepare())
        self.assertTrue(self.stop.exists())


if __name__ == "__main__":
    unittest.main()
