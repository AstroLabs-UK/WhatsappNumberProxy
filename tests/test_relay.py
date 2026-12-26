import copy
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from relay import config
from relay.core import Relay, KIND_IMAGE, KIND_VOICE
from relay.gowa import Gowa
from relay.server import make_server

SPARE, ME, BOT = ("10000000001@s.whatsapp.net", "10000000002@s.whatsapp.net",
                  "10000000003@s.whatsapp.net")
SECRET = "k" * 40
BASE = {"spare_jid": SPARE, "personal_chat_id": ME, "instinct_chat_id": BOT}


def event(source=ME, body="hello", msg_id="A1", at=None, **extra):
    stamp = datetime.fromtimestamp(at or time.time(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"event": "message", "device_id": "relay", "device_jid": SPARE,
            "payload": {"id": msg_id, "chat_id": source, "from": source, "is_from_me": False,
                        "timestamp": stamp, "body": body, **extra}}


def reaction_event(source=ME, target="T1", emoji="👍", msg_id="R1"):
    return {"event": "message.reaction", "device_id": "relay", "device_jid": SPARE,
            "payload": {"id": msg_id, "chat_id": source, "from": source,
                        "message_id": target, "reaction": emoji,
                        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}}


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sent, self.now = [], time.time()
        self.reads, self.reacts, self.downloads = [], [], []
        self.relay = self.make()

    def make(self, send=None, **over):
        cfg = config.parse({**BASE, "dry_run": False, **over})
        return Relay(cfg, self.dir.name, SECRET,
                     send or (lambda to, text, key: self.sent.append((to, text))),
                     clock=lambda: self.now)

    def make_media(self, **over):
        cfg = config.parse({**BASE, "dry_run": False, "forward_media": True, **over})

        class FakeGowa:
            def send_text(self, jid, text, key, reply_message_id=None):
                self_outer.sent.append(("text", jid, text, reply_message_id))
                return "FWD-" + key[:8]

            def send_image(self, jid, data, filename, content_type, key,
                           caption=None, reply_message_id=None, timeout=60):
                self_outer.sent.append(("image", jid, filename, caption, len(data)))
                return "FWD-IMG"

            def send_video(self, jid, data, filename, content_type, key,
                           caption=None, reply_message_id=None, timeout=120):
                self_outer.sent.append(("video", jid, filename, caption, len(data)))
                return "FWD-VID"

            def send_audio(self, jid, data, filename, content_type, key,
                           ptt=False, reply_message_id=None, timeout=60):
                self_outer.sent.append(("audio", jid, filename, ptt, len(data)))
                return "FWD-AUD"

            def send_file(self, jid, data, filename, content_type, key,
                          caption=None, reply_message_id=None, timeout=60):
                self_outer.sent.append(("file", jid, filename, caption, len(data)))
                return "FWD-FILE"

            def send_sticker(self, jid, data, filename, content_type, key,
                             reply_message_id=None, timeout=60):
                self_outer.sent.append(("sticker", jid, filename, len(data)))
                return "FWD-STK"

            def download_media(self, message_id, phone, dest_path, max_bytes, timeout):
                self_outer.downloads.append((message_id, phone, max_bytes))
                if getattr(self_outer, "download_fail", None):
                    raise RuntimeError(self_outer.download_fail)
                data = getattr(self_outer, "media_bytes", b"\xff\xd8\xff" + b"x" * 100)
                if len(data) > max_bytes:
                    raise RuntimeError("media oversize")
                with open(dest_path, "wb") as f:
                    f.write(data)
                return getattr(self_outer, "media_type", "image"), getattr(
                    self_outer, "media_name", "pic.jpg"), len(data)

            def mark_read(self, message_id, phone):
                self_outer.reads.append((message_id, phone))

            def react(self, message_id, phone, emoji, key):
                self_outer.reacts.append((message_id, phone, emoji))

        self_outer = self
        gowa = FakeGowa()
        return Relay(cfg, self.dir.name, SECRET,
                     lambda *a, **k: None, clock=lambda: self.now, gowa=gowa)


class Routing(Case):
    def test_personal_to_instinct(self):
        self.assertEqual(self.relay.handle(event(ME, "  hi\nthere ")), "sent")
        self.assertEqual(self.sent, [(BOT, "  hi\nthere ")])

    def test_instinct_to_personal(self):
        self.assertEqual(self.relay.handle(event(BOT, "answer")), "sent")
        self.assertEqual(self.sent, [(ME, "answer")])

    def test_commands_are_just_text(self):
        self.relay.handle(event(ME, "stop; /start $(rm -rf /)"))
        self.assertEqual(self.sent, [(BOT, "stop; /start $(rm -rf /)")])
        self.assertFalse(self.relay.stop_file.exists())

    def test_blocked(self):
        other, group = "19999999999@s.whatsapp.net", "123456789@g.us"
        cases = {
            "other chat": event(other),
            "group": event(group),
            "spoofed sender": {**event(), "payload": {**event()["payload"], "from": other}},
            "allowed sender in group": {**event(), "payload": {**event()["payload"], "chat_id": group}},
            "spare itself": event(SPARE),
            "from me": event(is_from_me=True),
            "api echo": event(source="api"),
            "image caption": event(image={"url": "x", "caption": "hello"}),
            "location": event(location={}),
            "view once": event(view_once=True),
            "empty": event(body=""),
            "blank": event(body=" \n"),
            "no body": event(body=None),
            "huge": event(body="x" * 4001),
            "history": event(at=self.now - 3600),
            "future": event(at=self.now + 3600),
            "edit": {**event(), "event": "message.edited"},
            "history event": {**event(), "event": "history_sync"},
            "wrong device": {**event(), "device_id": "other"},
            "wrong account": {**event(), "device_jid": other},
            "junk": [],
        }
        for name, item in cases.items():
            with self.subTest(name):
                self.relay.handle(copy.deepcopy(item))
                self.assertEqual(self.sent, [])


class Retries(Case):
    def test_duplicate_across_restart(self):
        first = event()
        self.relay.handle(first)
        self.assertEqual(self.relay.handle(first), "duplicate")
        self.assertEqual(self.make().handle(first), "duplicate")
        self.assertEqual(len(self.sent), 1)

    def test_uncertain_send_is_never_retried(self):
        calls = []
        def timeout(*args):
            calls.append(1)
            raise TimeoutError
        self.assertEqual(self.make(timeout).handle(event()), "uncertain")
        self.assertEqual(self.make(timeout).handle(event()), "duplicate")
        self.assertEqual(len(calls), 1)

    def test_crash_mid_send_is_never_retried(self):
        class Crash(BaseException):
            pass
        def crash(*args):
            raise Crash
        with self.assertRaises(Crash):
            self.make(crash).handle(event())
        self.assertEqual(self.make().handle(event()), "duplicate")
        self.assertEqual(self.sent, [])

    def test_dry_run_is_default_and_sends_nothing(self):
        cfg = config.parse(BASE)
        self.assertTrue(cfg.dry_run)
        relay = Relay(cfg, self.dir.name, SECRET, self.fail, clock=lambda: self.now)
        self.assertEqual(relay.handle(event()), "dry_run")


class Loops(Case):
    def test_long_echo_dropped_short_reply_allowed(self):
        long = "a sentence long enough to look like an echo"
        self.relay.handle(event(ME, long, "1"))
        self.assertEqual(self.relay.handle(event(BOT, long, "2")), "echo")
        self.relay.handle(event(ME, "ok", "3"))
        self.assertEqual(self.relay.handle(event(BOT, "ok", "4")), "sent")

    def test_ping_pong_is_bounded(self):
        for i in range(20):
            self.relay.handle(event(ME if i % 2 else BOT, "away", f"m{i}"))
        self.assertEqual(len(self.sent), 3)

    def test_changing_replies_trip_latched_breaker(self):
        for i in range(20):
            self.relay.handle(event(ME if i % 2 else BOT, f"auto reply {i}", f"m{i}"))
        self.assertEqual(len(self.sent), 5)
        self.now += 7200
        self.assertEqual(self.make().handle(event(ME, "later", "z", at=self.now)), "stopped")

    def test_hourly_limit(self):
        relay = self.make(max_per_hour=3)
        for i in range(4):
            self.now += 120
            relay.handle(event(ME, f"n{i}", f"h{i}", at=self.now))
        self.assertEqual(len(self.sent), 3)
        self.assertTrue(relay.stop_file.exists())

    def test_kill_switch_drops_without_backlog(self):
        self.relay.stop_file.touch()
        self.assertEqual(self.relay.handle(event()), "stopped")
        self.relay.stop_file.unlink()
        self.assertEqual(self.relay.handle(event()), "duplicate")
        self.assertEqual(self.sent, [])


class Privacy(Case):
    def test_no_bodies_or_numbers_in_logs_or_state(self):
        def boom(*args):
            raise RuntimeError(f"{ME} private-body")
        with self.assertLogs("relay", "WARNING") as logs:
            self.make(boom).handle(event(body="private-body"))
        with open(self.dir.name + "/state.db", "rb") as f:
            stored = f.read()
        for secret in ("private-body", ME.split("@")[0], BOT.split("@")[0]):
            self.assertNotIn(secret, "\n".join(logs.output))
            self.assertNotIn(secret.encode(), stored)

    def test_placeholders_refused(self):
        with open("config.example.json") as f:
            with self.assertRaises(ValueError):
                config.parse(json.load(f))


class Media(Case):
    def test_media_off_by_default(self):
        self.assertEqual(self.relay.handle(event(media_type="image", body="")), "not_plain_text")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.downloads, [])

    def test_image_both_directions(self):
        r = self.make_media()
        self.assertEqual(r.handle(event(ME, body="", msg_id="I1", media_type="image",
                                         caption="cap")), "sent")
        self.assertEqual(r.handle(event(BOT, body="", msg_id="I2", media_type="image")), "sent")
        self.assertEqual(len(self.downloads), 2)
        kinds = [s[0] for s in self.sent]
        self.assertEqual(kinds, ["image", "image"])
        self.assertEqual(self.sent[0][1], BOT)
        self.assertEqual(self.sent[1][1], ME)

    def test_voice_note(self):
        r = self.make_media()
        self.media_type = "audio"
        self.media_name = "voice.ogg"
        self.media_bytes = b"OggS" + b"\x00" * 80
        self.assertEqual(r.handle(event(ME, body="", msg_id="V1", media_type="ptt", ptt=True)), "sent")
        self.assertEqual(self.sent[0][0], "audio")
        self.assertTrue(self.sent[0][3])  # ptt

    def test_video(self):
        r = self.make_media()
        self.media_type = "video"
        self.media_name = "clip.mp4"
        self.assertEqual(r.handle(event(ME, body="", msg_id="VD1", media_type="video",
                                         caption="watch")), "sent")
        self.assertEqual(self.sent[0][0], "video")

    def test_document_and_sticker(self):
        r = self.make_media()
        self.media_type = "document"
        self.media_name = "doc.pdf"
        self.assertEqual(r.handle(event(ME, body="", msg_id="D1", media_type="document")), "sent")
        self.media_type = "sticker"
        self.media_name = "s.webp"
        self.assertEqual(r.handle(event(BOT, body="", msg_id="S1", media_type="sticker")), "sent")
        self.assertEqual(self.sent[0][0], "file")
        self.assertEqual(self.sent[1][0], "sticker")

    def test_oversize_media(self):
        r = self.make_media(max_media_bytes=50)
        self.media_bytes = b"x" * 200
        self.assertEqual(r.handle(event(ME, body="", msg_id="BIG", media_type="image")), "uncertain")
        self.assertEqual(self.sent, [])

    def test_invalid_download(self):
        r = self.make_media()
        self.download_fail = "missing"
        self.assertEqual(r.handle(event(ME, body="", msg_id="MISS", media_type="image")), "uncertain")

    def test_dry_run_skips_download_and_send(self):
        r = self.make_media(dry_run=True)
        self.assertEqual(r.handle(event(ME, body="", msg_id="DR1", media_type="image")), "dry_run")
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.sent, [])

    def test_stop_switch_media(self):
        r = self.make_media()
        r.stop_file.touch()
        self.assertEqual(r.handle(event(ME, body="", msg_id="ST1", media_type="image")), "stopped")
        self.assertEqual(self.downloads, [])

    def test_wrong_chat_media(self):
        r = self.make_media()
        other = "19999999999@s.whatsapp.net"
        self.assertEqual(r.handle(event(other, body="", msg_id="W1", media_type="image")),
                         "chat_not_allowed")
        self.assertEqual(self.downloads, [])

    def test_duplicate_media_event(self):
        r = self.make_media()
        e = event(ME, body="", msg_id="DUP1", media_type="image")
        self.assertEqual(r.handle(e), "sent")
        self.assertEqual(r.handle(e), "duplicate")
        self.assertEqual(len(self.downloads), 1)

    def test_view_once_skipped(self):
        r = self.make_media()
        self.assertEqual(r.handle(event(ME, body="", msg_id="VO", media_type="image",
                                         view_once=True)), "view_once")
        self.assertEqual(self.downloads, [])

    def test_text_regression_with_media_enabled(self):
        r = self.make_media()
        self.assertEqual(r.handle(event(ME, "plain text", "T1")), "sent")
        self.assertEqual(self.sent[0][0], "text")
        self.assertEqual(self.sent[0][2], "plain text")


class Reactions(Case):
    def test_reactions_disabled_by_default(self):
        self.assertEqual(self.relay.handle(reaction_event()), "reactions_disabled")

    def test_reaction_requires_id_map(self):
        r = self.make_media(forward_reactions=True)
        # No prior forward → no match
        self.assertEqual(r.handle(reaction_event(ME, target="unknown")), "no_match")
        self.assertEqual(self.reacts, [])

    def test_reaction_with_map(self):
        r = self.make_media(forward_reactions=True)
        # Simulate a prior forward: store id map as core would
        r._store_idmap_both("ORIG1", ME, "FWD1", BOT, self.now)
        self.assertEqual(r.handle(reaction_event(BOT, target="FWD1", emoji="❤️")), "sent")
        self.assertEqual(self.reacts, [("ORIG1", ME, "❤️")])

    def test_reaction_removal(self):
        r = self.make_media(forward_reactions=True)
        r._store_idmap_both("ORIG2", ME, "FWD2", BOT, self.now)
        self.assertEqual(r.handle(reaction_event(BOT, target="FWD2", emoji="")), "sent")
        self.assertEqual(self.reacts[0][2], "")

    def test_reaction_dry_run(self):
        r = self.make_media(forward_reactions=True, dry_run=True)
        r._store_idmap_both("ORIG3", ME, "FWD3", BOT, self.now)
        self.assertEqual(r.handle(reaction_event(BOT, target="FWD3")), "dry_run")
        self.assertEqual(self.reacts, [])

    def test_reaction_duplicate(self):
        r = self.make_media(forward_reactions=True)
        r._store_idmap_both("ORIG4", ME, "FWD4", BOT, self.now)
        e = reaction_event(BOT, target="FWD4", emoji="😀")
        self.assertEqual(r.handle(e), "sent")
        self.assertEqual(r.handle(e), "duplicate")


class MarkRead(Case):
    def test_mark_read_off_by_default(self):
        r = self.make_media()
        self.assertEqual(r.handle(event(ME, "hi", "MR1")), "sent")
        self.assertEqual(self.reads, [])

    def test_mark_read_after_successful_forward(self):
        r = self.make_media(mark_read_on_reply=True)
        self.assertEqual(r.handle(event(ME, "hi", "MR2")), "sent")
        self.assertEqual(self.reads, [("MR2", ME)])

    def test_mark_read_skipped_on_failed_forward(self):
        r = self.make_media(mark_read_on_reply=True)
        def boom(*a, **k):
            raise TimeoutError
        r.gowa.send_text = boom
        self.assertEqual(r.handle(event(ME, "hi", "MR3")), "uncertain")
        self.assertEqual(self.reads, [])

    def test_mark_read_skipped_on_dry_run(self):
        r = self.make_media(mark_read_on_reply=True, dry_run=True)
        self.assertEqual(r.handle(event(ME, "hi", "MR4")), "dry_run")
        self.assertEqual(self.reads, [])

    def test_mark_read_matched_quote(self):
        r = self.make_media(mark_read_on_reply=True)
        r._store_idmap_both("PREV", BOT, "ON_ME", ME, self.now)
        # Reply on ME quoting the forwarded message ON_ME
        self.assertEqual(r.handle(event(ME, "thanks", "MR5", replied_to_id="ON_ME")), "sent")
        self.assertEqual(self.reads, [("MR5", ME)])

    def test_no_mark_on_duplicate(self):
        r = self.make_media(mark_read_on_reply=True)
        e = event(ME, "hi", "MR6")
        r.handle(e)
        self.reads.clear()
        self.assertEqual(r.handle(e), "duplicate")
        self.assertEqual(self.reads, [])


def serve(test, server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}"


class EndToEnd(Case):
    """Signed webhook in, HTTP send to a mock GOWA out."""

    def setUp(self):
        super().setUp()
        self.requests = requests = []

        class MockGowa(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers, body))
                out = json.dumps({"code": "SUCCESS", "results": {"message_id": "X"}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        gowa_url = serve(self, ThreadingHTTPServer(("127.0.0.1", 0), MockGowa))
        relay = self.make(Gowa(gowa_url, "relay", "pw").send_text)
        self.url = serve(self, make_server(("127.0.0.1", 0), relay, SECRET)) + "/webhook"

    def post(self, data, secret=SECRET, stamp=None):
        body = json.dumps(data).encode()
        stamp = str(int(stamp or time.time()))
        signature = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        req = urllib.request.Request(self.url, body, {
            "X-Webhook-Timestamp": stamp, "X-Webhook-Signature-256": "sha256=" + signature})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=5) as res:
                return res.status
        except urllib.error.HTTPError as e:
            return e.code

    def wait(self, count):
        for _ in range(100):
            if len(self.requests) >= count:
                break
            time.sleep(0.02)
        self.assertEqual(len(self.requests), count)

    def test_both_directions_and_retry(self):
        for item in (event(ME, "out", "1"), event(BOT, "back", "2"), event(ME, "out", "1")):
            self.assertEqual(self.post(item), 200)
        self.wait(2)
        self.assertEqual([r[2] for r in self.requests],
                         [{"phone": BOT, "message": "out"}, {"phone": ME, "message": "back"}])
        path, headers, _ = self.requests[0]
        self.assertEqual((path, headers["X-Device-Id"]), ("/send/message", "relay"))
        self.assertTrue(headers["Authorization"].startswith("Basic "))

    def test_bad_or_old_signature(self):
        self.assertEqual(self.post(event(), secret="wrong" * 8), 401)
        self.assertEqual(self.post(event(), stamp=time.time() - 3600), 401)
        self.assertEqual(self.requests, [])



class Update(unittest.TestCase):
    def test_compare_up_to_date(self):
        from relay import update as upd
        fixed = {
            "repo": "AstroLabs-UK/WhatsappNumberProxy",
            "branch": "main",
            "sha": "abc123def",
            "html_url": "https://github.com/x",
            "date": "2026-01-01T00:00:00Z",
            "message": "hi",
        }
        orig = upd.remote_head
        upd.remote_head = lambda **k: fixed
        try:
            info = upd.compare(local="abc123def")
            self.assertEqual(info["status"], "up_to_date")
            info2 = upd.compare(local="deadbeef")
            self.assertEqual(info2["status"], "update_available")
            report = upd.format_report(info2)
            self.assertIn("update_available", report)
            self.assertIn("APPLY_UPDATE=1", report)
        finally:
            upd.remote_head = orig

    def test_apply_requires_flag(self):
        from relay import update as upd
        with self.assertRaises(RuntimeError):
            os.environ.pop("APPLY_UPDATE", None)
            upd.apply_update(project_root=tempfile.mkdtemp(), dry_run=False)

    def test_preserve_names(self):
        from relay import update as upd
        self.assertIn("config.json", upd.PRESERVE_NAMES)
        self.assertIn(".env", upd.PRESERVE_NAMES)
        self.assertIn("data", upd.PRESERVE_NAMES)


if __name__ == "__main__":
    unittest.main()
