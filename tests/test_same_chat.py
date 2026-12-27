"""Isolated synthetic provider and webhook tests. No real WhatsApp traffic."""
import hashlib
import hmac
import json
import threading
import urllib.error
import urllib.request
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from relay import config, ctl
from relay.breaker import ALERT_TEXT, active_trip
from relay.gowa import Gowa
from relay.server import make_server
from tests.test_features import A, B, C, ACC1, Case
from tests.test_features import pairs_config


def settings(n=2, cap=10, **over):
    data = pairs_config(rate_limit_mode="per_minute", max_per_minute=cap,
                        breaker={"forwards": n, "window_minutes": 5, "same_chat_alert":
                                 {"device_id": "d1", "chat": A}}, **over)
    del data["max_per_hour"]
    return data


class SameChat(Case):
    def setUp(self):
        super().setUp()
        self.status = []
        self.gowa.ready_for = lambda end: self.status.append(end) is None
        self.n = 0

    def message(self, relay, chat=A):
        self.n += 1
        return relay.handle(self.event(chat, f"m{self.n}", f"changing text {self.n}"))

    def state(self, relay):
        return active_trip(relay.db)

    def reaction(self, chat=A, ref="OUT3", emoji="👍", event_id="ack-id", **extra):
        return self.event(chat, event_id, None, "message.reaction", reaction=emoji,
                          reacted_message_id=ref, **extra)

    def test_one_alert_only_at_bound_endpoint_and_no_controls_in_chat(self):
        relay = self.relay(settings())
        self.assertEqual(self.message(relay), "sent")
        self.assertEqual(self.message(relay, B), "sent")
        self.assertEqual(self.status, [relay.cfg.pairs[0].a])
        self.assertEqual(self.gowa.calls[-1], ("text", "d1", A, ALERT_TEXT, None))
        self.assertEqual(self.state(relay)[3], "accepted")
        self.assertEqual(self.message(relay), "breaker_paused")
        self.assertEqual(relay.handle(self.reaction(chat=B)), "reactions_disabled")
        self.assertEqual(relay.handle(self.reaction(ref="OUT2")), "reactions_disabled")
        self.assertEqual(relay.handle(self.reaction(emoji="👎")), "alert_reaction_ignored")
        self.assertEqual(relay.handle(self.reaction(emoji="")), "alert_reaction_ignored")
        self.assertEqual(relay.handle(self.reaction(is_from_me=True)), "own_or_malformed")
        wrong = self.reaction()
        wrong["device_jid"] = "000000000000@s.whatsapp.net"
        self.assertEqual(relay.handle(wrong), "wrong_device")
        self.assertEqual(relay.handle(self.reaction(emoji="👍🏽")), "alert_acknowledged")
        self.assertEqual(relay.handle(self.reaction()), "alert_ack_duplicate")
        self.assertTrue(relay.stop_file.exists())
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_quota").fetchone(), (3,))
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_traffic").fetchone(), (2,))
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_map").fetchone(), (4,))
        relay = self.relay(settings())
        self.assertEqual(relay.handle(self.reaction()), "alert_ack_duplicate")
        self.assertEqual(len(self.gowa.calls), 3)
        path = Path(self.dir.name) / "config.json"
        path.write_text(json.dumps(settings()))
        trip = self.state(relay)[0]
        self.assertFalse(ctl.breaker_resume(path.parent, path, trip, now=self.now))
        self.assertFalse(ctl.breaker_resume(path.parent, path, "wrong", now=self.now, confirm_fixed=True))
        relay._cool(ACC1, "HTTP_429", 120)
        self.assertFalse(ctl.breaker_resume(path.parent, path, trip, now=self.now, confirm_fixed=True))
        self.now += 120
        self.assertTrue(ctl.breaker_resume(path.parent, path, trip, now=self.now, confirm_fixed=True))
        self.assertEqual(self.message(relay), "stopped")
        relay.stop_file.unlink()
        self.assertEqual(self.message(relay), "sent")
        self.assertEqual(len(self.gowa.calls), 4)

    def texts(self):
        return [c for c in self.gowa.calls if c[0] == "text"]

    def alerts(self):
        return [c for c in self.texts() if c[3] == ALERT_TEXT]

    def recover(self, relay):
        """Operator steps after a trip: resume, then start."""
        path = Path(self.dir.name) / "config.json"
        path.write_text(json.dumps(self.data))
        self.assertTrue(ctl.breaker_resume(path.parent, path, self.state(relay)[0],
                                           now=self.now, confirm_fixed=True))
        relay.stop_file.unlink()

    def test_alert_is_the_eleventh_send_when_all_ten_are_used(self):
        relay = self.relay(settings(n=10))
        for i in range(10):
            self.assertEqual(self.message(relay, (A, B)[i % 2]), "sent")
        self.assertEqual(self.state(relay)[3], "accepted")
        self.assertEqual((len(self.texts()), len(self.alerts())), (11, 1))
        for chat in (A, B):
            self.assertEqual(self.message(relay, chat), "breaker_paused")
        self.assertEqual(len(self.gowa.calls), 11)

    def test_ordinary_traffic_cannot_use_the_extra_slot(self):
        relay = self.relay(settings(n=11))
        self.assertEqual([self.message(relay, (A, B)[i % 2]) for i in range(10)], ["sent"] * 10)
        for chat in (A, B):
            self.assertEqual(self.message(relay, chat), "rate_paused")
        self.assertEqual((len(self.texts()), len(self.alerts())), (10, 0))

    def test_alert_never_takes_an_ordinary_slot_even_after_restart(self):
        self.data = settings(n=2)
        relay = self.relay(self.data)
        self.message(relay)
        self.message(relay)
        self.recover(relay)
        relay = self.relay(settings(n=50))
        self.assertEqual([self.message(relay) for _ in range(9)], ["sent"] * 8 + ["rate_paused"])
        self.assertEqual((len(self.texts()), len(self.alerts())), (11, 1))

    def test_slot_is_used_once_a_minute_across_trips(self):
        self.data = settings(n=2)
        relay = self.relay(self.data)
        for expected, wait in (("accepted", 10), ("blocked", 10), ("blocked", 41),
                               ("accepted", 61)):
            self.message(relay)
            self.message(relay)
            self.assertEqual(self.state(relay)[3], expected)
            for _ in range(3):
                relay._deliver_alert()        # a trip never gets a second attempt
            self.recover(relay)
            self.now += wait
            relay = self.relay(self.data)
        self.assertEqual(len(self.alerts()), 2)

    def test_uncertain_and_interrupted_alerts_keep_the_slot(self):
        class Crash(BaseException):
            pass
        for failure in (TimeoutError(), Crash()):
            with self.subTest(failure=type(failure).__name__):
                self.data = settings(n=2)
                relay = self.relay(self.data)
                self.message(relay)
                def ready_for(end, failure=failure):
                    self.gowa.fail["text"] = [failure]
                    return True
                self.gowa.ready_for = ready_for
                if isinstance(failure, Crash):
                    with self.assertRaises(Crash):
                        self.message(relay)
                    self.now += 120           # still counted from the restart
                    relay = self.relay(self.data)
                else:
                    self.message(relay)
                self.assertEqual(self.state(relay)[3], "uncertain")
                self.gowa.ready_for = lambda end: True
                self.recover(relay)
                self.message(relay)
                self.message(relay)
                self.assertEqual(self.state(relay)[3], "blocked")
                self.assertEqual(len(self.alerts()), 1)
                self.recover(relay)
                with relay.db:
                    for table in ("v2_quota", "v2_alert_quota"):
                        relay.db.execute(f"DELETE FROM {table}")
                self.gowa.calls.clear()

    def test_media_reactions_and_receipts_leave_the_slot_free(self):
        relay = self.relay(settings(n=10, forward_media=True, forward_reactions=True,
                                    mark_read_on_reply=True))
        for i, sample in enumerate(("image", "video", "voice", "audio", "document", "sticker")):
            self.assertEqual(relay.handle(self.media(sample, msg=f"x{i}")), "sent")
        self.assertEqual(self.message(relay), "sent")
        for i in range(3):
            self.assertEqual(relay.handle(self.reaction(chat=A, ref="x0", event_id=f"r{i}")), "sent")
        self.assertEqual(self.state(relay)[3], "accepted")
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual((len(self.gowa.named("read")), len(self.gowa.named("download"))), (7, 6))
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_quota").fetchone(), (11,))

    def test_send_in_flight_on_another_pair_does_not_block_the_alert(self):
        data = settings()
        data["pairs"][1]["a"]["account"] = "one"
        data["pairs"][1]["b"]["account"] = "one"
        relay = self.relay(data)
        entered, unblock = threading.Event(), threading.Event()
        base = self.gowa.send_text
        def sender(to, message, *a, **kw):
            if message == "slow":
                entered.set()
                unblock.wait(3)
            return base(to, message, *a, **kw)
        self.gowa.send_text = sender
        event = self.event(C, "slow", "slow")
        event.update(device_id="d1", device_jid=ACC1)
        with ThreadPoolExecutor() as pool:
            other = pool.submit(relay.handle, event)
            self.assertTrue(entered.wait(3))
            self.message(relay)
            self.message(relay)
            self.assertEqual(self.state(relay)[3], "accepted")
            unblock.set()
            self.assertEqual(other.result(3), "sent")
        self.assertEqual(len(self.alerts()), 1)

    def test_concurrent_burst_is_ten_ordinary_and_one_alert(self):
        for _ in range(20):
            relay = self.relay(settings(n=10))
            events = [self.event((A, B)[i % 2], f"c{i}", f"burst text {i}") for i in range(40)]
            with ThreadPoolExecutor(12) as pool:
                list(pool.map(relay.handle, events))
            self.assertEqual((len(self.texts()), len(self.alerts())), (11, 1))
            relay.stop_file.unlink()
            with relay.db:
                for table in ("v2_trip", "v2_traffic", "v2_quota", "v2_alert_quota", "v2_seen",
                              "v2_map"):
                    relay.db.execute(f"DELETE FROM {table}")
            self.gowa.calls.clear()

    def test_provider_cooldown_blocks_even_other_account(self):
        relay = self.relay(settings())
        relay._cool(relay.cfg.pairs[1].a.account_jid, "HTTP_429", 120)
        self.message(relay)
        self.message(relay)
        self.assertEqual(self.state(relay)[3], "blocked")
        self.assertFalse(self.status)
        self.assertEqual(len(self.gowa.calls), 2)

    def test_disconnected_wrong_or_hard_stopped_before_post(self):
        for kind in ("disconnected", "manual"):
            with self.subTest(kind=kind):
                relay = self.relay(settings())
                def ready_for(end):
                    if kind == "manual":
                        relay.stop_file.write_bytes(b"")
                        return True
                    return False
                self.gowa.ready_for = ready_for
                self.message(relay)
                self.message(relay)
                self.assertEqual(self.state(relay)[3], "blocked")
                self.assertEqual(len(self.gowa.calls), 2)
                # Reset only this synthetic test state.
                relay.stop_file.unlink()
                with relay.db:
                    for table in ("v2_trip", "v2_traffic", "v2_quota"):
                        relay.db.execute(f"DELETE FROM {table}")
                self.gowa.calls.clear()

    def test_alert_429_no_retry(self):
        relay = self.relay(settings())
        self.message(relay)
        def ready_for(end):
            self.gowa.fail["text"] = [urllib.error.HTTPError(
                "http://example.invalid/", 429, "limited", {"Retry-After": "100"}, None)]
            return True
        self.gowa.ready_for = ready_for
        self.message(relay)
        self.assertEqual(self.state(relay)[3], "not_sent")
        self.assertEqual(relay._cooling(ACC1), self.now + 100)
        relay = self.relay(settings())
        self.assertEqual(relay._cooling(ACC1), self.now + 100)
        self.assertEqual(len(self.gowa.calls), 3)

    def test_crash_during_alert_send_is_unknown_for_full_window_never_resent(self):
        class Crash(BaseException):
            pass
        relay = self.relay(settings())
        self.message(relay)
        def ready_for(end):
            self.gowa.fail["text"] = [Crash()]
            return True
        self.gowa.ready_for = ready_for
        with self.assertRaises(Crash):
            self.message(relay)
        self.now += 120
        relay = self.relay(settings())
        self.assertEqual(self.state(relay)[3], "uncertain")
        self.assertEqual(relay.db.execute("SELECT MAX(at),MIN(done) FROM v2_quota").fetchone(),
                         (self.now, 1))
        self.assertEqual(len(self.gowa.calls), 3)
        self.assertEqual(relay.handle(self.reaction()), "reactions_disabled")

    def test_concurrent_reservations_do_not_trip_early(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                relay = self.relay(settings())
                self.message(relay)
                entered, unblock = threading.Event(), threading.Event()
                base = self.gowa.send_text
                def sender(to, message, *a, **kw):
                    if message != ALERT_TEXT:
                        entered.set()
                        if not unblock.wait(3):
                            raise AssertionError("worker not released")
                        if failure:
                            raise urllib.error.HTTPError("http://example.invalid/", 400, "refused", None, None)
                    return base(to, message, *a, **kw)
                self.gowa.send_text = sender
                with ThreadPoolExecutor() as pool:
                    one = pool.submit(self.message, relay)
                    self.assertTrue(entered.wait(3))
                    self.assertEqual(self.message(relay), "breaker_capacity")
                    self.assertIsNone(self.state(relay))
                    unblock.set()
                    self.assertEqual(one.result(3), "failed" if failure else "sent")
                self.gowa.send_text = base
                self.assertEqual(self.state(relay) is None, failure)
                self.assertEqual(len(self.gowa.calls), 1 if failure else 3)
                relay.stop_file.unlink(missing_ok=True)
                with relay.db:
                    for table in ("v2_trip", "v2_traffic", "v2_quota"):
                        relay.db.execute(f"DELETE FROM {table}")
                self.gowa.calls.clear()

    def test_signed_webhook_boundary(self):
        import time
        relay = self.relay(settings())
        self.message(relay)
        self.message(relay)
        server = make_server(("127.0.0.1", 0), relay, "t" * 40)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        body = json.dumps(self.reaction()).encode()
        for offset, secret, code in ((0, "bogus", 401), (-400, "t" * 40, 401), (0, "t" * 40, 200)):
            stamp = str(int(time.time()) + offset)
            signature = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
            url = f"http://127.0.0.1:{server.server_port}/webhook"
            req = urllib.request.Request(url, data=body, headers={"X-Webhook-Timestamp": stamp,
                                       "X-Webhook-Signature-256": "sha256=" + signature})
            try:
                with urllib.request.urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, code)
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, code)
                self.assertIsNone(self.state(relay)[4])
        self.assertIsNotNone(self.state(relay)[4])
        self.assertEqual(len(self.gowa.calls), 3)

    def test_configs_require_opt_in_and_existing_exact_endpoint(self):
        self.assertIsNone(config.parse(pairs_config()).breaker_alert_endpoint)
        good = config.parse(settings())
        config.check_alert_events(good, "message,message.reaction")
        with self.assertRaises(ValueError):
            config.check_alert_events(good, "message")
        for field, value in (("device_id", "wrong"), ("chat", "123456789000@s.whatsapp.net")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                data = settings()
                data["breaker"]["same_chat_alert"][field] = value
                config.parse(data)

    def test_start_refuses_a_latched_trip_without_clearing_stop(self):
        relay = self.relay(settings())
        self.message(relay)
        self.message(relay)
        with patch.dict("os.environ", {"RELAY_DATA": self.dir.name}), patch("sys.argv", ["ctl", "start"]):
            with self.assertRaisesRegex(SystemExit, "breaker is still latched"):
                ctl.main()
        self.assertTrue(relay.stop_file.exists())
        self.assertEqual(len(self.gowa.calls), 3)

    def test_steady_subthreshold_and_dry_run_do_not_send_alert(self):
        relay = self.relay(settings(n=3))
        for _ in range(10):
            self.assertEqual(self.message(relay), "sent")
            self.now += 151       # never 3 settlements within the 5 minute window
        self.assertIsNone(self.state(relay))
        self.assertEqual(len(self.gowa.calls), 10)
        relay = self.relay(settings(dry_run=True))
        self.assertEqual([self.message(relay) for _ in range(4)], ["dry_run"] * 4)
        self.assertIsNone(self.state(relay))
        self.assertEqual(len(self.gowa.calls), 10)

    def test_restart_discovery_of_trip_blocks_unattempted_alert(self):
        class Crash(BaseException):
            pass
        relay = self.relay(settings(n=1))
        self.gowa.fail["text"] = [Crash()]
        with self.assertRaises(Crash):
            self.message(relay)
        self.assertIsNone(self.state(relay))
        relay = self.relay(settings(n=1))
        self.assertEqual(self.state(relay)[3], "blocked")
        self.assertEqual(len(self.gowa.calls), 1)
        self.assertFalse(self.status)

    def test_source_status_binds_account_slot_and_readiness(self):
        gowa = Gowa("http://example.invalid", "test", "test")
        end = config.parse(settings()).breaker_alert_endpoint
        fields = dict(device_id="d1", jid=ACC1, is_connected=True, is_logged_in=True)
        for change in ({}, {"device_id": "d2"}, {"jid": A}, {"is_connected": False},
                       {"is_logged_in": False}, {"is_logged_in": "true"}):
            def request(method, path, *, device_id):
                self.assertEqual((method, path, device_id), ("GET", "/devices/d1/status", "d1"))
                return {"code": "SUCCESS", "results": {**fields, **change}}
            gowa.request = request
            self.assertEqual(gowa.ready_for(end), not bool(change))
