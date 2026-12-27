"""Quota accounting, per_minute mode and provider pauses. Synthetic events only."""
import io
import json
import unittest
import urllib.error
from email.message import Message
from pathlib import Path

from relay import config
from tests.test_features import A, B, C, D, ACC1, Case, pairs_config

LEGACY = {"spare_jid": ACC1, "personal_chat_id": A, "instinct_chat_id": B}


def throttle(status=429, code="SEND_PACING_LIMITED", after=None, message=""):
    headers = Message()
    if after is not None:
        headers["Retry-After"] = str(after)
    body = json.dumps({"code": code, "message": message or "private-detail"}).encode()
    return urllib.error.HTTPError("http://gowa", status, "no", headers, io.BytesIO(body))


def minute(**over):
    data = pairs_config(rate_limit_mode="per_minute", **over)
    del data["max_per_hour"]
    data["max_per_minute"] = over.get("max_per_minute", 3)
    data.setdefault("account_max_per_minute", 10)
    return data


class Base(Case):
    n = 0

    def send(self, relay, chat=A, legacy=False):
        self.n += 1
        event = self.event(chat, f"q{self.n}", f"text {self.n}")
        if legacy:
            event["device_id"] = "relay"
        return relay.handle(event)

    @property
    def stop(self):
        return Path(self.dir.name) / "STOP"


class Accounting(Base):
    def legacy(self, dry):
        return self.relay({**LEGACY, "dry_run": dry, "max_per_minute": 100, "max_per_hour": 40})

    def run_events(self, relay, count):
        out = []
        for _ in range(count):
            self.now += 2
            out.append(self.send(relay, legacy=True))
        return out

    def test_dry_runs_never_use_live_quota(self):
        self.assertEqual(self.run_events(self.legacy(False), 35), ["sent"] * 35)
        self.assertEqual(self.run_events(self.legacy(True), 5), ["dry_run"] * 5)
        self.assertEqual(self.run_events(self.legacy(False), 5), ["sent"] * 5)
        self.assertFalse(self.stop.exists())
        with self.assertLogs("relay", "ERROR") as logs:
            self.assertEqual(self.run_events(self.legacy(False), 1), ["rate_limited"])
        self.assertIn("STOP latched", logs.output[0])
        self.assertTrue(self.stop.exists())

    def test_dry_run_limit_simulates_without_latching(self):
        out = self.run_events(self.legacy(True), 41)
        self.assertEqual((out.count("dry_run"), out[-1]), (40, "rate_limited"))
        self.assertFalse(self.stop.exists())
        self.assertEqual(self.run_events(self.legacy(False), 1), ["sent"])

    def test_dry_repeats_and_reactions_do_not_block_live(self):
        flags = dict(forward_reactions=True, max_per_minute=2, max_per_hour=2)
        live = self.relay(**flags)
        live.handle(self.event(A, "orig", "hi"))
        self.now += 4000
        dry = self.relay(dry_run=True, **flags)
        for i in range(2):
            dry.handle(self.reaction(B, "OUT1", "👍", f"d{i}"))
        for i in range(3):
            dry.handle(self.event(C, f"d{i}", "ok"))
        self.now += 61
        live = self.relay(**{**flags, "max_per_hour": 10})
        self.assertEqual(live.handle(self.event(C, "l", "ok")), "sent")
        self.assertEqual(live.handle(self.reaction(B, "OUT1", "👍", "l1")), "sent")


class Modes(Base):
    def test_legacy_default_is_unchanged(self):
        cfg = config.parse(LEGACY)
        self.assertEqual((cfg.rate_limit_mode, cfg.max_per_minute, cfg.max_per_hour),
                         ("hourly", 5, 40))
        relay = self.relay({**LEGACY, "dry_run": False})
        out = [self.send(relay, legacy=True) for _ in range(6)]
        self.assertEqual(out, ["sent"] * 5 + ["rate_limited"])
        self.assertTrue(self.stop.exists())

    def test_validation(self):
        cfg = config.parse({**LEGACY, "rate_limit_mode": "per_minute"})
        self.assertEqual((cfg.max_per_minute, cfg.account_max_per_minute), (5, 10))
        config.parse({**LEGACY, "rate_limit_mode": "per_minute", "max_per_minute": 20,
                      "account_max_per_minute": 30})
        for bad in ({"rate_limit_mode": "minute"}, {"rate_limit_mode": None},
                    {"account_max_per_minute": 20},
                    *({"rate_limit_mode": "per_minute", **x} for x in (
                        {"max_per_hour": 40}, {"max_per_minute": 21},
                        {"max_per_minute": 0}, {"max_per_minute": 11},
                        {"account_max_per_minute": 31}, {"account_max_per_minute": True},
                        {"max_per_minute": 8, "account_max_per_minute": 7}))):
            with self.subTest(bad), self.assertRaises(ValueError):
                config.parse({**LEGACY, **bad})

    def test_pair_pause_isolation_and_rollover(self):
        relay = self.relay(minute())
        start = self.now = 1_800_000_000.0
        for chat in (A, B, A):
            self.assertEqual(self.send(relay, chat), "sent")
        with self.assertLogs("relay", "WARNING") as logs:
            self.assertEqual(self.send(relay, B), "rate_paused")
        self.assertIn("scope=pair pair=#1 account=#1 pause_ends=2027-01-15T08:01:00Z",
                      logs.output[0])
        for secret in (A.split("@")[0], B.split("@")[0], "p1", "text "):
            self.assertNotIn(secret, logs.output[0].split("local limit")[1])
        self.assertEqual(self.send(relay, C), "sent")
        self.now = start + 59.9
        self.assertEqual(self.send(relay), "rate_paused")
        self.now = start + 60
        with self.assertLogs("relay", "INFO") as logs:
            self.assertEqual(self.send(relay), "sent")
        self.assertIn("local pause over: pair=#1", logs.output[0])
        self.assertFalse(self.stop.exists())

    def test_window_rolls_one_slot_at_a_time(self):
        relay = self.relay(minute())
        for _ in range(3):
            self.assertEqual(self.send(relay), "sent")
            self.now += 10
        self.now += 30                  # exactly 60 s after the first send only
        self.assertEqual([self.send(relay), self.send(relay)], ["sent", "rate_paused"])

    def test_no_hourly_cap_in_per_minute_mode(self):
        relay = self.relay(minute())
        for _ in range(25):
            self.assertEqual([self.send(relay) for _ in range(3)], ["sent"] * 3)
            self.now += 60

    def test_account_budget_is_shared_only_within_the_account(self):
        data = minute(account_max_per_minute=4)
        data["pairs"].append({"id": "p3", "a": {"account": "one", "chat": "30000000001@lid"},
                              "b": {"account": "one", "chat": "30000000002@lid"}})
        relay = self.relay(data)
        for _ in range(3):
            self.send(relay, A)

        def third(msg):
            chat = "30000000001@lid"
            event = self.event(A, msg, msg)
            event["payload"].update(chat_id=chat, **{"from": chat})
            return relay.handle(event)

        self.assertEqual(third("x"), "sent")
        with self.assertLogs("relay", "WARNING") as logs:
            self.assertEqual(third("y"), "rate_paused")
        self.assertIn("scope=account", logs.output[0])
        self.assertEqual(self.send(relay, C), "sent")

    def test_restart_keeps_budget_and_dry_run_is_separate(self):
        live, dry = minute(), minute(dry_run=True)
        relay = self.relay(dry)
        self.assertEqual([self.send(relay) for _ in range(4)], ["dry_run"] * 3 + ["rate_paused"])
        relay = self.relay(live)
        self.assertEqual([self.send(relay) for _ in range(2)], ["sent"] * 2)
        relay = self.relay(live)
        self.assertEqual([self.send(relay) for _ in range(2)], ["sent", "rate_paused"])

    def test_unsent_gives_quota_back_and_uncertain_keeps_it(self):
        relay = self.relay(minute(max_per_minute=1))
        self.gowa.fail["text"] = [throttle(400, "BAD_REQUEST")]
        self.assertEqual(self.send(relay), "failed")
        self.gowa.fail["text"] = [TimeoutError()]
        self.assertEqual(self.send(relay), "uncertain")
        self.assertEqual(self.send(relay), "rate_paused")

    def test_reactions_share_the_pair_budget(self):
        relay = self.relay(minute(max_per_minute=2, forward_reactions=True))
        relay.handle(self.event(A, "orig"))
        self.assertEqual(relay.handle(self.reaction(B, "OUT1", "👍", "r1")), "sent")
        self.assertEqual(relay.handle(self.reaction(B, "OUT1", "", "r2")), "rate_paused")
        self.assertEqual(self.send(relay, C), "sent")

    def test_manual_stop_is_global(self):
        relay = self.relay(minute())
        self.stop.touch()
        with self.assertLogs("relay", "INFO") as logs:
            self.assertEqual([self.send(relay, A), self.send(relay, C)], ["stopped"] * 2)
        self.assertIn("STOP active", logs.output[0])
        self.assertEqual(self.gowa.calls, [])


class Provider(Base):
    def test_retry_after_pauses_only_that_account_across_restart(self):
        data = minute(mark_read_on_reply=True)
        relay = self.relay(data)
        self.gowa.fail["text"] = [throttle(after=120)]
        with self.assertLogs("relay", "WARNING") as logs:
            self.assertEqual(self.send(relay), "provider_throttled")
        self.assertRegex(logs.output[0], r"provider throttle: account=#1 "
                                         r"code=SEND_PACING_LIMITED pause_ends=\d{4}-")
        self.assertNotIn("private-detail", "".join(logs.output))
        self.assertEqual(len(self.gowa.named("text")), 1)       # not retried
        self.assertEqual(self.gowa.named("read"), [])
        self.assertEqual(self.send(relay, C), "sent")
        relay = self.relay(data)
        self.now += 119
        self.assertEqual(self.send(relay), "provider_paused")
        self.now += 1
        self.assertEqual(self.send(relay), "sent")

    def test_fallback_backoff_doubles_is_bounded_and_resets(self):
        relay = self.relay(minute())
        waits = []
        for _ in range(7):
            self.gowa.fail["text"] = [throttle(code="WA_REACHOUT_TIMELOCK")]
            self.assertEqual(self.send(relay), "provider_throttled")
            waits.append(round(relay._cooling(ACC1) - self.now))
            self.now += waits[-1]
        self.assertEqual(waits, [60, 120, 240, 480, 900, 900, 900])
        self.assertEqual(self.send(relay), "sent")
        self.gowa.fail["text"] = [throttle()]
        self.send(relay)
        self.assertEqual(round(relay._cooling(ACC1) - self.now), 60)

    def test_huge_retry_after_is_capped(self):
        relay = self.relay(minute())
        self.gowa.fail["text"] = [throttle(after=10**12)]
        self.send(relay)
        self.assertEqual(round(relay._cooling(ACC1) - self.now), 86_400)

    def test_whatsapp_rate_limit_in_a_500_is_uncertain_and_paused(self):
        relay = self.relay(minute())
        self.gowa.fail["text"] = [throttle(500, "INTERNAL_SERVER_ERROR",
                                           message="server returned error 429")]
        self.assertEqual(self.send(relay), "uncertain")
        self.assertEqual(self.send(relay), "provider_paused")
        self.assertEqual(len(self.gowa.named("text")), 1)

    def test_download_and_reaction_throttles(self):
        relay = self.relay(minute(forward_media=True, forward_reactions=True))
        relay.handle(self.event(A, "orig"))
        self.gowa.fail["react"] = [throttle(after=30)]
        self.assertEqual(relay.handle(self.reaction(B, "OUT1", "👍", "r1")),
                         "provider_throttled")
        self.now += 30
        self.gowa.fail["download"] = [throttle(after=30)]
        self.assertEqual(relay.handle(self.media("image", A, "i")), "provider_throttled")
        self.assertEqual(self.gowa.named("image"), [])
        self.assertEqual(self.temp_files(), [])

    def test_connection_backoff_still_applies_and_stop_wins(self):
        relay = self.relay(minute())
        self.gowa.fail["text"] = [urllib.error.URLError(ConnectionRefusedError())]
        self.assertEqual(self.send(relay), "sent")
        self.assertEqual(self.sleeps, [0.5])
        self.gowa.fail["text"] = [throttle(after=60)]
        self.send(relay)
        self.stop.touch()
        self.assertEqual(self.send(relay), "stopped")


if __name__ == "__main__":
    unittest.main()
