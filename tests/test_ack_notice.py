"""Synthetic tests for the breaker acknowledgement notice. No real sends."""
import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from relay import config, ctl
from relay.breaker import active_trip
from relay.same_chat import NOTICE_TEXT, REVIEW_ALERT, ack_notice_status
from relay.server import make_server
from tests.test_features import A, B, C, ACC1, ACC2, Case
from tests.test_same_chat import settings


def opted_in(n=2, **over):
    data = settings(n=n, **over)
    data["breaker"]["ack_notice_to"] = {"device_id": "d1", "chat": B}
    return data


class AckNotice(Case):
    def setUp(self):
        super().setUp()
        self.gowa.ready_for = lambda end: True
        self.serial = 0

    def forward(self, relay, chat=A):
        self.serial += 1
        return relay.handle(self.event(chat, f"text-{self.serial}", f"line {self.serial}"))

    def trip(self, relay, n=2, chat=A):
        self.assertEqual([self.forward(relay, chat) for _ in range(n)], ["sent"] * n)
        trip = active_trip(relay.db)
        ref = f"OUT{self.gowa.n}"
        self.assertEqual(trip[3], "accepted")
        self.assertEqual(self.gowa.named("text")[-1], ("d1", A, REVIEW_ALERT, None))
        return trip[0], ref

    def status(self, relay, trip):
        return ack_notice_status(relay.db, trip)

    def ack(self, relay, ref):
        return relay.handle(self.reaction(A, ref, "👍", "ack"))

    def config_path(self, data):
        path = Path(self.dir.name) / "config.json"
        path.write_text(json.dumps(data))
        return path

    def resume(self, relay, data, trip):
        path = self.config_path(data)
        self.assertTrue(ctl.breaker_resume(path.parent, path, trip, self.now, confirm_fixed=True))
        self.assertEqual(self.forward(relay), "stopped")
        relay.stop_file.unlink()

    def test_ten_plus_two_and_parallel_duplicates_never_restart(self):
        data = opted_in(n=10, forward_reactions=True)
        relay = self.relay(data)
        trip, ref = self.trip(relay, n=10)
        with ThreadPoolExecutor(12) as pool:
            results = list(pool.map(lambda i: relay.handle(
                self.reaction(A, ref, "👍🏽", f"ack-{i}")), range(40)))
        self.assertEqual(results.count("ack_notice_accepted"), 1)
        self.assertEqual(results.count("alert_ack_duplicate"), 39)
        self.assertEqual(len(self.gowa.calls), 12)
        self.assertEqual(self.gowa.named("text")[-1],
                         ("d1", B, NOTICE_TEXT.format(trip=trip), None))
        self.assertEqual(self.status(relay, trip), "accepted")
        self.assertTrue(relay.stop_file.exists())
        self.assertEqual(active_trip(relay.db)[4], self.now)
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_traffic").fetchone(), (10,))
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_map").fetchone(), (20,))
        self.assertEqual(self.forward(relay), "breaker_paused")
        self.assertEqual(relay.handle(self.reaction(A, "text-1", "👍", "ordinary")),
                         "breaker_paused")
        self.assertEqual(relay.handle(self.reaction(B, "OUT12", "👍", "notice-react")), "no_match")
        self.assertEqual(self.gowa.named("react"), [])
        self.assertEqual(self.ack(self.relay(data), ref), "alert_ack_duplicate")
        self.assertEqual(len(self.gowa.calls), 12)

    def test_only_exact_signed_route_alert_and_fresh_positive_reaction(self):
        relay = self.relay(opted_in())
        trip, ref = self.trip(relay)
        cases = [self.reaction(B, ref, "👍", "wrong chat"),
                 self.reaction(C, ref, "👍", "wrong device"),
                 self.reaction(A, "OUT1", "👍", "wrong alert"),
                 self.reaction(A, ref, "", "removed"),
                 self.reaction(A, ref, "👍/", "malformed"),
                 self.reaction(A, ref, "👎", "wrong emoji"),
                 self.reaction(A, ref, "👍", "own", is_from_me=True),
                 self.reaction(A, ref, "👍", "old", at=self.now - 10),
                 self.reaction(A, ref, "👍", "stale", at=self.now - 180)]
        cases += [{**self.reaction(A, ref, "👍", "wrong account"), "device_jid": ACC2}]
        for event in cases:
            with self.subTest(event=event["payload"]["id"]):
                self.assertNotEqual(relay.handle(event), "ack_notice_accepted")
                self.assertIsNone(active_trip(relay.db)[4])
                self.assertIsNone(self.status(relay, trip))
        self.assertEqual(len(self.gowa.calls), 3)
        server = make_server(("127.0.0.1", 0), relay, "k" * 40)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        body = json.dumps(self.reaction(A, ref, "👍", "signed")).encode()
        for token, code in (("other", 401), ("k" * 40, 200)):
            stamp = str(int(time.time()))
            signature = hmac.new(token.encode(), stamp.encode() + b"." + body, hashlib.sha256)
            req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/webhook",
                                         data=body, headers={"X-Webhook-Timestamp": stamp,
                                         "X-Webhook-Signature-256": "sha256=" + signature.hexdigest()})
            if code == 401:
                with self.assertRaises(urllib.error.HTTPError) as error:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(error.exception.code, 401)
                self.assertIsNone(self.status(relay, trip))
            else:
                with urllib.request.urlopen(req, timeout=3) as reply:
                    self.assertEqual(reply.status, 200)
        self.assertEqual(self.status(relay, trip), "accepted")
        self.assertEqual(len(self.gowa.calls), 4)

    def test_ordinary_reaction_counts_and_neither_notice_charges_ordinary_quota(self):
        data = opted_in(forward_reactions=True)
        relay = self.relay(data)
        self.assertEqual(self.forward(relay), "sent")
        self.assertEqual(relay.handle(self.reaction(A, "text-1", "👍", "ordinary")), "sent")
        trip = active_trip(relay.db)[0]
        self.assertEqual(self.ack(relay, "OUT3"), "ack_notice_accepted")
        self.resume(relay, data, trip)
        relay = self.relay(opted_in(n=40))
        self.assertEqual([self.forward(relay) for _ in range(9)], ["sent"] * 8 + ["rate_paused"])
        self.assertEqual(len(self.gowa.calls), 12)

    def test_paused_traffic_already_seen_is_never_replayed(self):
        data = opted_in(n=2)
        relay = self.relay(data)
        trip, ref = self.trip(relay)
        dropped = self.event(A, "paused-text", "I arrive while paused")
        self.assertEqual(relay.handle(dropped), "breaker_paused")
        self.assertEqual(self.ack(relay, ref), "ack_notice_accepted")
        self.resume(relay, data, trip)
        self.assertEqual(relay.handle(dropped), "duplicate")
        self.assertEqual(len(self.gowa.calls), 4)

    def test_later_alert_can_send_even_with_ack_slot_used(self):
        data = opted_in()
        relay = self.relay(data)
        trip, ref = self.trip(relay)
        self.now += 45
        self.assertEqual(self.ack(relay, ref), "ack_notice_accepted")
        self.resume(relay, data, trip)
        self.now += 16
        relay = self.relay(data)
        trip2, ref2 = self.trip(relay)
        self.assertEqual(relay.handle(self.reaction(A, ref, "👍", "old-trip")), "reactions_disabled")
        self.assertEqual(self.ack(relay, ref2), "ack_notice_blocked")
        self.assertEqual(self.status(relay, trip2), "blocked")
        self.now += 61
        self.assertEqual(self.ack(relay, ref2), "alert_ack_duplicate")
        self.assertEqual(len(self.gowa.calls), 7)

    def blocked_notice(self, guard):
        data = opted_in()
        relay = self.relay(data)
        trip, ref = self.trip(relay)
        relay = guard(relay, data)
        self.assertEqual(self.ack(relay, ref), "ack_notice_blocked")
        self.assertEqual(self.status(relay, trip), "blocked")
        self.assertIsNotNone(active_trip(relay.db)[4])
        self.assertEqual(self.ack(relay, ref), "alert_ack_duplicate")
        self.assertTrue(relay.stop_file.exists())
        self.assertEqual(len(self.gowa.calls), 3)

    def test_restart_before_reaction_does_not_reauthorise_stop(self):
        self.blocked_notice(lambda relay, data: self.relay(data))

    def test_manual_stop_applied_during_readiness_blocks_post(self):
        def hard_stop(relay, data):
            def ready(end):
                relay.stop_file.write_bytes(b"")
                return True
            self.gowa.ready_for = ready
            return relay
        self.blocked_notice(hard_stop)

    def test_disconnected_destination_blocks_post(self):
        def disconnected(relay, data):
            self.gowa.ready_for = lambda end: False
            return relay
        self.blocked_notice(disconnected)

    def test_transition_hold_blocks_post(self):
        def hold(relay, data):
            relay.hold_until = self.now + 250
            return relay
        self.blocked_notice(hold)

    def test_cooldown_on_other_configured_account_blocks_post(self):
        def cooldown(relay, data):
            relay._cool(ACC2, "HTTP_429", 30)
            return relay
        self.blocked_notice(cooldown)

    def test_429_is_recorded_once_and_never_retried(self):
        relay = self.relay(opted_in())
        trip, ref = self.trip(relay)
        self.gowa.fail["text"] = [urllib.error.HTTPError(
            "http://example.invalid/", 429, "limited", {"Retry-After": "99"}, None)]
        self.assertEqual(self.ack(relay, ref), "ack_notice_not_sent")
        self.assertEqual(self.status(relay, trip), "not_sent")
        self.assertEqual(relay._cooling(ACC1), self.now + 99)
        self.assertEqual(self.ack(relay, ref), "alert_ack_duplicate")
        self.assertEqual(len(self.gowa.calls), 4)
        self.assertEqual(self.sleeps, [])

    def test_timeout_is_uncertain_and_keeps_quota(self):
        relay = self.relay(opted_in())
        trip, ref = self.trip(relay)
        self.gowa.fail["text"] = [TimeoutError()]
        self.assertEqual(self.ack(relay, ref), "ack_notice_uncertain")
        self.assertEqual(self.status(relay, trip), "uncertain")
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_quota").fetchone(), (4,))
        self.assertEqual(self.ack(relay, ref), "alert_ack_duplicate")
        self.assertEqual(len(self.gowa.calls), 4)
        self.assertEqual(self.sleeps, [])

    def test_interrupted_send_blocks_resume_while_pending_and_does_not_replay(self):
        class Crash(BaseException):
            pass
        data = opted_in()
        relay = self.relay(data)
        trip, ref = self.trip(relay)
        self.gowa.fail["text"] = [Crash()]
        with self.assertRaises(Crash):
            self.ack(relay, ref)
        self.assertEqual(self.status(relay, trip), "sending")
        path = self.config_path(data)
        self.assertFalse(ctl.breaker_resume(path.parent, path, trip, self.now, confirm_fixed=True))
        self.now += 10
        relay = self.relay(data)
        self.assertEqual(self.status(relay, trip), "uncertain")
        self.assertEqual(relay.db.execute("SELECT MAX(at), MIN(done) FROM v2_quota").fetchone(),
                         (self.now, 1))
        self.assertEqual(self.ack(relay, ref), "alert_ack_duplicate")
        self.assertEqual(len(self.gowa.calls), 4)

    def test_different_valid_device_uses_only_the_configured_destination(self):
        data = opted_in()
        data["pairs"][0]["b"]["account"] = "two"
        data["breaker"]["ack_notice_to"]["device_id"] = "d2"
        relay = self.relay(data)
        trip, ref = self.trip(relay)
        looked_up = []
        self.gowa.ready_for = lambda end: looked_up.append(end) is None
        self.assertEqual(self.ack(relay, ref), "ack_notice_accepted")
        self.assertEqual(looked_up, [config.Endpoint("d2", ACC2, B)])
        self.assertEqual(self.gowa.named("text")[-1],
                         ("d2", B, NOTICE_TEXT.format(trip=trip), None))

    def test_opt_in_cannot_create_or_retarget_a_route(self):
        self.assertIsNone(config.parse(settings()).breaker_ack_endpoint)
        self.assertEqual(config.parse(opted_in()).breaker_ack_endpoint,
                         config.Endpoint("d1", ACC1, B))
        for target in ({"device_id": "d1", "chat": A}, {"device_id": "d2", "chat": C},
                       {"device_id": "d2", "chat": B}, {"device_id": "d1"}, True):
            with self.subTest(target=target), self.assertRaises(ValueError):
                data = opted_in()
                data["breaker"]["ack_notice_to"] = target
                config.parse(data)
        data = opted_in()
        del data["breaker"]["same_chat_alert"]
        with self.assertRaises(ValueError):
            config.parse(data)
        legacy = {"spare_jid": ACC1, "personal_chat_id": A, "instinct_chat_id": B,
                  "device_id": "d1", "rate_limit_mode": "per_minute", "breaker": opted_in()["breaker"]}
        config.parse(legacy)
        legacy["instinct_chat_id"], legacy["personal_chat_id"] = A, B
        with self.assertRaisesRegex(ValueError, "legacy personal-to-Instinct"):
            config.parse(legacy)
