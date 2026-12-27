"""Offline tests. All identities and webhook deliveries are synthetic."""
import hashlib
import hmac
import io
import json
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

from relay import config
from relay.breaker import active_trip
from relay.gowa import Gowa
from relay.server import make_server
from tests.test_features import A, ACC1, B, C, KEY, Case, pairs_config, serve


def settings(**over):
    return {"spare_jid": ACC1, "device_id": "d1", "personal_chat_id": A,
            "instinct_chat_id": B, "dry_run": False,
            "typing_from": {"device_id": "d1", "chat": B}, **over}


class Tick:
    def __init__(self, delay, fn):
        self.delay, self.fn, self.cancelled = delay, fn, False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


class Typing(Case):
    def setUp(self):
        super().setUp()
        self.gowa.ready_for = Mock(return_value=True)
        self.gowa.send_typing = Mock()

    def build(self, **over):
        relay = self.relay(settings(**over))
        if relay.typing:
            relay.typing.timer = Tick
            relay.typing.monotonic = lambda: self.now
        self.now += 2
        return relay

    def presence(self, state="composing", at=None, **inner):
        at = self.now if at is None else at
        return {"event": "chat_presence", "device_id": "d1", "device_jid": ACC1,
                "timestamp": datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "payload": {"chat_id": B, "from": B, "is_group": False,
                            "state": state, "media": "", **inner}}

    def actions(self):
        return [(c.args[0].chat, c.args[1]) for c in self.gowa.send_typing.call_args_list]

    def test_opt_in_and_dry_run(self):
        data = settings()
        del data["typing_from"]
        self.assertEqual(self.relay(data).handle(self.presence()), "typing_disabled")
        self.assertEqual(self.build(dry_run=True).handle(self.presence()), "typing_disabled")
        self.assertEqual(self.actions(), [])

    def test_config_exact_source_and_online_requirements(self):
        for source in (True, None, {}, {"device_id": "d1", "chat": A},
                       {"device_id": "d2", "chat": B}, {"device_id": [], "chat": B}):
            with self.subTest(source=source), self.assertRaises(ValueError):
                config.parse(settings(typing_from=source))
        with self.assertRaises(ValueError):
            config.parse(pairs_config(typing_from=settings()["typing_from"]))
        cfg = config.parse(settings())
        with self.assertRaisesRegex(ValueError, "chat_presence"):
            config.check_typing_events(cfg, "message,message.reaction", "available")
        with self.assertRaisesRegex(ValueError, "available"):
            config.check_typing_events(cfg, "message,chat_presence", "unavailable")
        config.check_typing_events(cfg, "message,message.reaction,chat_presence", "available")

    def test_one_way_identity_and_text_only(self):
        relay = self.build()
        for bad in (self.presence(chat_id=A, **{"from": A}), self.presence(chat_id=C),
                    self.presence(media="audio"), self.presence(is_group=True),
                    self.presence(is_from_me=True), self.presence("available"),
                    self.presence(chat_id="20000000002@lid"),
                    {**self.presence(), "device_jid": A}, {**self.presence(), "device_id": "d2"},
                    {**self.presence(), "timestamp": "bad"}):
            self.assertEqual(relay.handle(bad), "typing_ignored")
        self.assertEqual(self.actions(), [])
        lid = "12345678912345@lid"
        self.assertEqual(relay.handle(self.presence(chat_id=lid, from_lid=lid)), "typing_started")
        self.assertEqual(self.actions(), [(A, "start")])

    def test_pause_wins_same_second_and_prevents_replay(self):
        relay = self.build()
        event, stop = self.presence(), self.presence("paused")
        self.assertEqual(relay.handle(event), "typing_started")
        tick = relay.typing.tick
        self.assertEqual(relay.handle(stop), "typing_cleared")
        self.assertTrue(tick.cancelled)
        tick.fn()   # cancelled callbacks must not clear a later pulse
        self.assertEqual(relay.handle(event), "typing_stale")
        self.assertEqual(relay.handle(stop), "typing_idle")
        self.assertEqual(self.actions(), [(A, "start"), (A, "stop")])

    def test_no_refresh_on_duplicate_and_expiry_without_stop_webhook(self):
        relay = self.build()
        self.assertEqual(relay.handle(self.presence()), "typing_started")
        deadline = relay.typing.deadline
        self.now += 3
        self.assertEqual(relay.handle(self.presence()), "typing_limited")
        relay.typing.tick.fn()
        self.assertEqual(relay.typing.deadline, deadline)
        self.now += 3
        relay.typing.tick.fn()
        self.assertEqual(self.actions(), [(A, "start"), (A, "stop")])
        self.assertIsNone(relay.typing.tick)

    def test_flapping_and_parallel_attempts_are_bounded(self):
        relay = self.build()
        start = self.presence()
        with ThreadPoolExecutor(8) as pool:
            self.assertEqual(list(pool.map(relay.handle, [start] * 30)).count("typing_started"), 1)
        self.assertEqual(relay.handle(self.presence("paused")), "typing_cleared")
        for _ in range(5):
            self.now += 1
            self.assertEqual(relay.handle(self.presence()), "typing_limited")
        self.now += 1
        self.assertEqual(relay.handle(self.presence()), "typing_started")
        self.assertEqual(self.actions(), [(A, "start"), (A, "stop"), (A, "start")])

    def test_stale_future_and_already_paused_events_are_dropped(self):
        relay = self.build()
        self.assertEqual(relay.handle(self.presence(at=self.now + 4)), "typing_stale")
        self.assertEqual(relay.handle(self.presence(at=self.now - 4)), "typing_stale")
        self.assertEqual(relay.handle(self.presence(at=self.now - 2)), "typing_stale")
        relay.stop_file.touch()
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")
        relay.stop_file.unlink()
        self.assertEqual(relay.handle(self.presence()), "typing_stale")
        self.now += 2
        relay.hold_until = self.now + 30
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")
        self.assertEqual(self.actions(), [])

    def test_safety_rechecked_after_status_probe(self):
        relay = self.build()

        def stops(*args, **kwargs):
            relay.stop_file.touch()
            return True

        self.gowa.ready_for.side_effect = stops
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")
        self.assertEqual(self.actions(), [])

    def test_clear_during_stop_but_never_start(self):
        relay = self.build()
        self.assertEqual(relay.handle(self.presence()), "typing_started")
        relay.stop_file.touch()
        self.now += 1
        relay.typing.tick.fn()
        self.now += 6
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")
        self.assertEqual(self.actions(), [(A, "start"), (A, "stop")])

    def test_typing_does_not_count_or_trip_and_breaker_blocks_typing(self):
        relay = self.build(breaker={"forwards": 1, "window_minutes": 5})
        self.assertEqual(relay.handle(self.presence()), "typing_started")
        for table in ("v2_traffic", "v2_quota", "v2_seen", "v2_map", "v2_reaction"):
            self.assertEqual(relay.db.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
        self.assertIsNone(active_trip(relay.db))
        self.assertEqual(relay.handle(self.event()), "sent")
        self.assertIsNotNone(active_trip(relay.db))
        relay.typing.tick.fn()
        self.now += 7
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")

    def test_minute_cap_blocks_without_touching_stop_or_alerts(self):
        relay = self.build(rate_limit_mode="per_minute", max_per_minute=1)
        self.assertEqual(relay.handle(self.event()), "sent")
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")
        self.assertFalse(relay.stop_file.exists())
        self.assertEqual(relay.paused, set())
        self.assertEqual(self.actions(), [])

    def test_throttled_start_obeys_cooldown_even_for_cleanup(self):
        relay = self.build()
        self.gowa.send_typing.side_effect = urllib.error.HTTPError(
            "http://local/", 429, "limited", {"Retry-After": "60"}, io.BytesIO(b"{}"))
        self.assertEqual(relay.handle(self.presence()), "typing_unconfirmed")
        relay.typing.tick.fn()
        self.now += 10
        self.assertEqual(relay.handle(self.presence()), "typing_blocked")
        self.assertEqual(self.actions(), [(A, "start")])

    def test_uncertain_start_has_one_expiry_attempt_without_retry(self):
        relay = self.build()
        self.gowa.send_typing.side_effect = TimeoutError
        self.assertEqual(relay.handle(self.presence()), "typing_unconfirmed")
        self.now += 6
        relay.typing.tick.fn()
        self.assertEqual(self.actions(), [(A, "start"), (A, "stop")])
        self.assertIsNone(relay.typing.tick)

    def test_old_route_event_does_not_survive_quick_resume(self):
        relay = self.build()
        with relay.db:
            relay.db.execute("INSERT INTO v2_quick_resume VALUES (1, ?, ?)",
                             (self.now, self.now + 600))
        self.assertEqual(relay.handle(self.presence()), "typing_stale")
        self.assertEqual(self.actions(), [])

    def test_signed_http_to_pinned_api_shape(self):
        relay = self.build()
        calls = []

        class FakeAPI(BaseHTTPRequestHandler):
            def reply(self, result):
                body = json.dumps({"code": "SUCCESS", "results": result}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                calls.append((self.path, self.headers["X-Device-Id"]))
                self.reply({"device_id": "d1", "jid": ACC1,
                            "is_connected": True, "is_logged_in": True})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers["X-Device-Id"], body))
                self.reply({})

            def log_message(self, *args):
                pass

        relay.gowa = Gowa(serve(self, ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)),
                          "test", "test")
        url = serve(self, make_server(("127.0.0.1", 0), relay, KEY)) + "/webhook"
        body = json.dumps(self.presence()).encode()
        stamp = str(int(self.now))
        sig = hmac.new(KEY.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        for proof, status in (("bad", 401), (sig, 200)):
            req = urllib.request.Request(url, body, {"X-Webhook-Timestamp": stamp,
                                         "X-Webhook-Signature-256": "sha256=" + proof})
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    self.assertEqual(response.status, status)
            except urllib.error.HTTPError as err:
                self.assertEqual(err.code, status)
                self.assertEqual(calls, [])
        self.assertEqual(calls, [("/devices/d1/status", "d1"),
                                 ("/send/chat-presence", "d1", {"phone": A, "action": "start"})])
