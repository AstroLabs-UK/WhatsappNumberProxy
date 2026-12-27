"""Pairs, media, reactions, receipts and recovery, using GOWA v10.9.0 payload shapes.
All identifiers and file bytes are synthetic."""
import base64
import hashlib
import json
import os
import re
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from relay import config, ctl, media
from relay.core import Relay
from relay.gowa import Gowa
from relay.server import make_server
from tests.test_relay import serve

KEY = "k" * 40


def jid(n):
    return f"{20000000000 + n}@s.whatsapp.net"


ACC1, ACC2 = jid(1), jid(2)
A, B, C, D = jid(11), jid(12), jid(13), jid(14)
ENDS = {A: ("d1", ACC1), B: ("d1", ACC1), C: ("d2", ACC2), D: ("d2", ACC2)}


def pairs_config(**over):
    end = lambda account, chat: {"account": account, "chat": chat}
    return {"accounts": {"one": {"device_id": "d1", "jid": ACC1},
                         "two": {"device_id": "d2", "jid": ACC2}},
            "pairs": [{"id": "p1", "a": end("one", A), "b": end("one", B)},
                      {"id": "p2", "a": end("two", C), "b": end("two", D)}],
            "dry_run": False, "max_per_minute": 100, "max_per_hour": 1000, **over}


OGG = b"OggS" + b"\0" * 24 + b"OpusHead" + b"\0" * 40
MP4 = b"\0\0\0\x18ftypisom" + b"\0" * 40
# kind -> (webhook key, mime, bytes, ptt, file name, GOWA endpoint kind)
SAMPLES = {
    "image": ("image", "image/jpeg", b"\xff\xd8\xff" + b"\0" * 40, False, None, "image"),
    "video": ("video", "video/mp4", MP4, False, None, "video"),
    "voice": ("audio", "audio/ogg; codecs=opus", OGG, True, None, "audio"),
    "audio": ("audio", "audio/mpeg", b"ID3" + b"\0" * 40, False, None, "audio"),
    "document": ("document", "application/pdf", b"%PDF-1.7 synthetic", False, "a.pdf", "file"),
    "sticker": ("sticker", "image/webp", b"RIFF\0\0\0\0WEBPVP8 " + b"\0" * 20, False, None,
                "sticker"),
}


class FakeGowa:
    def __init__(self):
        self.calls, self.n = [], 0
        self.files = {}             # message id -> (media type, bytes)
        self.fail = {}              # method -> list of exceptions to raise

    def _do(self, method, *args):
        self.calls.append((method, *args))
        if self.fail.get(method):
            raise self.fail[method].pop(0)
        self.n += 1
        return f"OUT{self.n}"

    def named(self, method):
        return [c[1:] for c in self.calls if c[0] == method]

    def send_text(self, to, text, key, reply=None, device_id=None):
        return self._do("text", device_id, to, text, reply)

    def _media(self, method, to, data, name, mime, device_id, reply, caption=None, ptt=None):
        return self._do(method, device_id, to, data, name, mime, caption, reply, ptt)

    def send_image(self, to, data, name, mime, key, caption=None, reply_message_id=None,
                   device_id=None):
        return self._media("image", to, data, name, mime, device_id, reply_message_id, caption)

    def send_video(self, to, data, name, mime, key, caption=None, reply_message_id=None,
                   device_id=None, gif=False):
        return self._media("video", to, data, name, mime, device_id, reply_message_id, caption)

    def send_audio(self, to, data, name, mime, key, ptt=False, reply_message_id=None,
                   device_id=None):
        return self._media("audio", to, data, name, mime, device_id, reply_message_id, ptt=ptt)

    def send_file(self, to, data, name, mime, key, caption=None, reply_message_id=None,
                  device_id=None):
        return self._media("file", to, data, name, mime, device_id, reply_message_id, caption)

    def send_sticker(self, to, data, name, mime, key, reply_message_id=None, device_id=None):
        return self._media("sticker", to, data, name, mime, device_id, reply_message_id)

    def download_media(self, msg, chat, path, limit, timeout, device_id=None):
        self._do("download", device_id, chat, msg)
        kind, data = self.files[msg]
        Path(path).write_bytes(data)
        return kind

    def react(self, msg, chat, emoji, key, device_id=None):
        self._do("react", device_id, chat, msg, emoji)

    def mark_read(self, msg, chat, device_id=None):
        self._do("read", device_id, chat, msg)


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.now, self.gowa, self.sleeps, self.opened = time.time(), FakeGowa(), [], []
        self.addCleanup(lambda: [r.db.close() for r in self.opened])

    def relay(self, data=None, **over):
        cfg = config.parse(data or pairs_config(**over))
        relay = Relay(cfg, self.dir.name, KEY, None, clock=lambda: self.now, gowa=self.gowa,
                      sleep=self.sleeps.append)
        self.opened.append(relay)
        return relay

    def event(self, chat=A, msg="m1", body="hello", name="message", at=None, **extra):
        device, account = ENDS[chat]
        stamp = datetime.fromtimestamp(at or self.now, timezone.utc).isoformat()
        payload = {"id": msg, "chat_id": chat, "from": chat, "is_from_me": False,
                   "timestamp": stamp, **extra}
        if body is not None:
            payload["body"] = body
        return {"event": name, "device_id": device, "device_jid": account, "payload": payload}

    def media(self, sample, chat=A, msg="m1", caption=None, **extra):
        key, mime, data, ptt, filename, _ = SAMPLES[sample]
        info = {"mime_type": mime, "file_length": len(data),
                "file_sha256": base64.b64encode(hashlib.sha256(data + msg.encode()).digest()).decode()}
        if ptt:
            info["ptt"] = True
        if filename:
            info["file_name"] = filename
        self.gowa.files[msg] = ("audio" if key == "audio" else key, data)
        fields = {key: {"url": "https://attacker.invalid/x"}, "media_info": info, **extra}
        return self.event(chat, msg, caption, **fields)

    def reaction(self, chat, target, emoji, event_id, **kw):
        return self.event(chat, event_id, None, "message.reaction",
                          reacted_message_id=target, reaction=emoji, **kw)

    def temp_files(self):
        return os.listdir(Path(self.dir.name) / "tmp_media")


class Configuration(Case):
    def test_legacy_loads_unchanged(self):
        cfg = config.parse({"spare_jid": ACC1, "personal_chat_id": A, "instinct_chat_id": B})
        self.assertEqual((cfg.legacy, len(cfg.pairs), cfg.dry_run), (True, 1, True))
        self.assertFalse(cfg.forward_media or cfg.forward_reactions or cfg.mark_read_on_reply)

    def test_bad_pairs_refused(self):
        end = lambda chat, account="one": {"account": account, "chat": chat}
        cases = {
            "self": [{"id": "x", "a": end(A), "b": end(A)}],
            "self across accounts": [{"id": "x", "a": end(A), "b": end(A, "two")}],
            "duplicate": [{"id": "x", "a": end(A), "b": end(B)},
                          {"id": "y", "a": end(B), "b": end(A)}],
            "overlap": [{"id": "x", "a": end(A), "b": end(B)},
                        {"id": "y", "a": end(B), "b": end(C)}],
            "same id": [{"id": "x", "a": end(A), "b": end(B)},
                        {"id": "x", "a": end(C), "b": end(D)}],
            "linked account as chat": [{"id": "x", "a": end(A), "b": end(ACC2)}],
            "fan out list": [{"id": "x", "a": end(A), "b": [end(B), end(C)]}],
            "group": [{"id": "x", "a": end(A), "b": end("123456789@g.us")}],
            "broadcast": [{"id": "x", "a": end(A), "b": end("status@broadcast")}],
            "unknown account": [{"id": "x", "a": end(A), "b": end(B, "three")}],
        }
        for name, pairs in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                config.parse(pairs_config(pairs=pairs))
        with self.assertRaises(ValueError):
            config.parse(pairs_config(spare_jid=ACC1))

    def test_examples_are_placeholders_and_fill_in(self):
        with open("config.pairs.example.json") as f:
            text = f.read()
        with self.assertRaises(ValueError):
            config.parse(json.loads(text))
        ids = iter(range(100, 200))
        cfg = config.parse(json.loads(re.sub(r"<[A-Z_]+>(@s\.whatsapp\.net)?",
                                             lambda m: jid(next(ids)), text)))
        self.assertEqual(len(cfg.pairs), 2)

    def test_check_config_is_offline_and_private(self):
        path = Path(self.dir.name) / "c.json"
        path.write_text(json.dumps(pairs_config()))
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(GOWA_PASSWORD="p" * 30, WEBHOOK_SECRET="s" * 30)
        from contextlib import redirect_stdout
        from io import StringIO
        out = StringIO()
        with redirect_stdout(out):
            ctl.check_config(str(path))
        self.assertIn("pairs=2", out.getvalue())
        self.assertNotIn(A.split("@")[0], out.getvalue())
        with self.assertRaises(SystemExit):
            ctl.check_config(str(path) + ".missing")


class Pairs(Case):
    def test_two_pairs_both_ways_with_reused_ids(self):
        relay = self.relay()
        for chat, text in ((A, "a1"), (B, "b1"), (C, "c1"), (D, "d1")):
            self.assertEqual(relay.handle(self.event(chat, "SAME", text)), "sent")
        self.assertEqual([c[:3] for c in self.gowa.named("text")],
                         [("d1", B, "a1"), ("d1", A, "b1"), ("d2", D, "c1"), ("d2", C, "d1")])
        self.assertEqual(relay.handle(self.event(A, "SAME", "a1")), "duplicate")

    def test_bad_webhooks_never_fall_back(self):
        relay = self.relay(forward_reactions=True)
        good = self.event()
        for name, change in {
                "unknown device": {"device_id": "zz"}, "missing device": {"device_id": None},
                "odd device": {"device_id": ["d1"]}, "wrong jid": {"device_jid": ACC2},
                "other account": {"device_id": "d2", "device_jid": ACC2}}.items():
            with self.subTest(name):
                self.assertIn(relay.handle({**good, **change}),
                              ("wrong_device", "chat_not_allowed"))
        for chat in ("x@g.us", jid(99), "status@broadcast", None):
            bad = {**good, "payload": {**good["payload"], "chat_id": chat, "from": chat}}
            self.assertEqual(relay.handle(bad), "chat_not_allowed")
        self.assertEqual(self.gowa.calls, [])

    def test_own_forward_coming_back_is_dropped(self):
        relay = self.relay()
        relay.handle(self.event(A, "m1", "hi"))
        self.assertEqual(relay.handle(self.event(B, "OUT1", "hi")), "echo")

    def test_loop_protection_is_per_pair(self):
        relay = self.relay()
        long = "a sentence long enough to look like an echo"
        relay.handle(self.event(A, "1", long))
        self.assertEqual(relay.handle(self.event(B, "2", long)), "echo")
        self.assertEqual(relay.handle(self.event(D, "3", long)), "sent")
        for i in range(6):
            relay.handle(self.event(A if i % 2 else B, f"p{i}", "away"))
        self.assertEqual(relay.handle(self.event(C, "q", "away")), "sent")

    def test_quotes_both_directions_and_isolation(self):
        relay = self.relay()
        relay.handle(self.event(A, "orig", "question"))                 # B receives OUT1
        relay.handle(self.event(B, "r1", "answer", replied_to_id="OUT1"))
        relay.handle(self.event(A, "r2", "more", replied_to_id="orig"))  # quoting own message
        relay.handle(self.event(C, "r3", "other", replied_to_id="OUT1"))
        self.assertEqual([c[3] for c in self.gowa.named("text")], [None, "orig", "OUT1", None])


class Media(Case):
    def test_every_type_both_directions(self):
        relay = self.relay(forward_media=True)
        for i, sample in enumerate(SAMPLES):
            for chat, dest in ((A, B), (B, A)):
                with self.subTest(sample, dest=dest):
                    msg = f"{sample}-{chat}"
                    caption = "cap" if sample in ("image", "video", "document") else None
                    self.assertEqual(relay.handle(self.media(sample, chat, msg, caption)), "sent")
                    method, device, to, data, name, mime, cap, reply, ptt = self.gowa.calls[-1]
                    self.assertEqual((method, to, cap), (SAMPLES[sample][5], dest, caption))
                    self.assertEqual(data, SAMPLES[sample][2])
                    self.assertEqual(mime, SAMPLES[sample][1].split(";")[0])
                    if method == "audio":
                        self.assertEqual(ptt, sample == "voice")
                    self.assertEqual(self.temp_files(), [])

    def test_downloads_from_source_account_and_sends_from_destination(self):
        data = pairs_config(forward_media=True)
        data["pairs"] = [{"id": "x", "a": {"account": "one", "chat": A},
                          "b": {"account": "two", "chat": C}}]
        relay = self.relay(data)
        relay.handle(self.media("image", A, "m1"))
        self.assertEqual(self.gowa.named("download")[0][0], "d1")
        self.assertEqual(self.gowa.named("image")[0][:2], ("d2", C))

    def test_rejections_never_send_or_become_text(self):
        relay = self.relay(forward_media=True, max_media_bytes=1000)

        def check(name, event, expected="media_rejected"):
            with self.subTest(name):
                self.assertEqual(relay.handle(event), expected)
                self.assertEqual([c for c in self.gowa.calls if c[0] != "download"], [])
                self.assertEqual(self.temp_files(), [])

        e = self.media("image", msg="bytes", caption="cap")
        self.gowa.files["bytes"] = ("image", b"<html>nope</html>")
        check("mismatched bytes", e)
        e = self.media("image", msg="kind")
        self.gowa.files["kind"] = ("video", SAMPLES["image"][2])
        check("stored kind differs", e)
        e = self.media("image", msg="big-actual")
        self.gowa.files["big-actual"] = ("image", b"\xff\xd8\xff" + b"0" * 2000)
        check("actual oversize", e)
        e = self.media("image", msg="big")
        e["payload"]["media_info"]["file_length"] = 10**9
        check("declared oversize", e)
        e = self.media("image", msg="nosize")
        del e["payload"]["media_info"]["file_length"]
        check("size unknown", e)
        e = self.media("image", msg="mime")
        e["payload"]["media_info"]["mime_type"] = "image/heic"
        check("unsupported type", e)
        e = self.media("document", msg="ext")
        e["payload"]["media_info"]["file_name"] = "a.exe"
        check("extension mismatch", e)
        e = self.media("voice", msg="opus")
        self.gowa.files["opus"] = ("audio", b"OggS" + b"\0" * 60)
        check("voice not opus", e)
        e = self.media("image", msg="dl")
        self.gowa.fail["download"] = [RuntimeError("gone")]
        check("download error", e)
        check("view once", self.media("image", msg="vo", view_once=True), "view_once")
        check("disappearing", self.media("image", msg="eph", expiration=86400), "disappearing")
        check("video note", self.event(msg="vn", body=None, video_note={}), "not_plain_text")
        check("two kinds", self.media("image", msg="two", video={}), "unsupported_media")

    def test_off_by_default_and_hostile_file_name(self):
        self.assertEqual(self.relay().handle(self.media("image")), "not_plain_text")
        self.assertEqual(self.gowa.calls, [])
        _, _, name = media.plan("document", "application/pdf", '../../x"\r\nX: y.pdf')
        self.assertNotRegex(name, r'["\r\n/:]')

    def test_temp_file_removed_after_failed_send_and_on_restart(self):
        relay = self.relay(forward_media=True)
        self.gowa.fail["image"] = [TimeoutError()]
        self.assertEqual(relay.handle(self.media("image")), "uncertain")
        self.assertEqual(self.temp_files(), [])
        (Path(self.dir.name) / "tmp_media" / "m_crash").write_bytes(b"x")
        self.relay()
        self.assertEqual(self.temp_files(), [])


class Reactions(Case):
    def setUp(self):
        super().setUp()
        self.r = self.relay(forward_reactions=True)
        self.r.handle(self.event(A, "orig", "hi"))      # B receives OUT1

    def test_add_change_remove_readd_and_duplicates(self):
        steps = [("e1", "👍"), ("e2", "❤️"), ("e3", ""), ("e4", "❤️")]
        for event_id, emoji in steps:
            self.now += 1
            event = self.reaction(B, "OUT1", emoji, event_id)
            self.assertEqual(self.r.handle(event), "sent")
            self.assertEqual(self.r.handle(event), "duplicate")
        self.assertEqual(self.gowa.named("react"),
                         [("d1", A, "orig", e) for _, e in steps])
        self.assertEqual(self.relay(forward_reactions=True).handle(
            self.reaction(B, "OUT1", "❤️", "e4")), "duplicate")

    def test_other_direction(self):
        self.assertEqual(self.r.handle(self.reaction(A, "orig", "👍", "e1")), "sent")
        self.assertEqual(self.gowa.named("react"), [("d1", B, "OUT1", "👍")])

    def test_unmapped_stale_and_isolated(self):
        self.assertEqual(self.r.handle(self.reaction(B, "nope", "👍", "e1")), "no_match")
        self.assertEqual(self.r.handle(self.reaction(C, "OUT1", "👍", "e2")), "no_match")
        event = self.reaction(B, "OUT1", "👍", "e3")
        del event["payload"]["reacted_message_id"]     # the event id is never the target
        self.assertEqual(self.r.handle(event), "no_match")
        self.now += 10
        self.r.handle(self.reaction(B, "OUT1", "", "new"))
        self.assertEqual(self.r.handle(self.reaction(B, "OUT1", "👍", "old", at=self.now - 5)),
                         "stale_reaction")

    def test_off_by_default(self):
        self.assertEqual(self.relay().handle(self.reaction(B, "OUT1", "👍", "x")),
                         "reactions_disabled")


class Receipts(Case):
    def test_quoted_and_unquoted_mark_exact_source(self):
        relay = self.relay(mark_read_on_reply=True)
        relay.handle(self.event(A, "m1"))
        relay.handle(self.event(B, "m2", "yes", replied_to_id="OUT1"))
        relay.handle(self.event(C, "m3", "x", replied_to_id="unknown"))
        self.assertEqual(self.gowa.named("read"),
                         [("d1", A, "m1"), ("d1", B, "m2"), ("d2", C, "m3")])

    def test_opt_outs(self):
        self.relay().handle(self.event(A, "off"))
        data = pairs_config(mark_read_on_reply=True)
        data["pairs"][0]["mark_read"] = False
        self.relay(data).handle(self.event(A, "pair-off", "y"))
        self.assertEqual(self.gowa.named("read"), [])

    def test_no_read_for_failed_uncertain_or_skipped(self):
        relay = self.relay(mark_read_on_reply=True, forward_media=True)
        self.gowa.fail["text"] = [TimeoutError()]
        self.assertEqual(relay.handle(self.event(A, "u", "1")), "uncertain")
        self.gowa.fail["text"] = [urllib.error.HTTPError("x", 400, "no", None, None)]
        self.assertEqual(relay.handle(self.event(A, "f", "2")), "failed")
        self.assertEqual(relay.handle(self.event(A, "s", "")), "empty_or_too_long")
        bad = self.media("image", A, "bad")
        self.gowa.files["bad"] = ("image", b"junk\0")
        relay.handle(bad)
        relay.handle(self.event(A, "u", "1"))
        self.assertEqual(self.gowa.named("read"), [])

    def test_read_failure_keeps_forward_sent(self):
        relay = self.relay(mark_read_on_reply=True)
        self.gowa.fail["read"] = [TimeoutError()]
        self.assertEqual(relay.handle(self.event()), "sent")
        self.assertEqual(len(self.gowa.named("read")), 1)


class Recovery(Case):
    def test_restart_keeps_maps_and_expiry_drops_them(self):
        data = pairs_config(id_map_ttl_seconds=100)
        self.relay(data).handle(self.event(A, "orig"))
        self.relay(data).handle(self.event(B, "r1", "a", replied_to_id="OUT1"))
        self.now += 101
        self.relay(data).handle(self.event(B, "r2", "b", replied_to_id="OUT1"))
        self.assertEqual([c[3] for c in self.gowa.named("text")], [None, "orig", None])
        self.now += 7200
        relay = self.relay(data)
        relay.handle(self.event(A, "later", "c"))
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM v2_seen").fetchone()[0], 1)

    def test_previous_release_state_is_honoured_and_left_intact(self):
        legacy = {"spare_jid": ACC1, "personal_chat_id": A, "instinct_chat_id": B,
                  "dry_run": False}
        probe = self.relay(legacy)
        with probe.db:
            probe.db.execute("CREATE TABLE seen (msg TEXT PRIMARY KEY, at REAL, dest TEXT, "
                             "text TEXT, status TEXT)")
            probe.db.execute("INSERT INTO seen VALUES (?,?,'','','sent')",
                             (probe._hash("old", A), self.now))
            probe.db.execute("CREATE TABLE idmap (src_hash TEXT PRIMARY KEY, fwd_id TEXT, "
                             "chat_hash TEXT, at REAL)")
            probe.db.execute("INSERT INTO idmap VALUES (?,?,'',?)",
                             (probe._hash("oldfwd", B), "oldorig", self.now))
        relay = self.relay(legacy)
        event = {**self.event(A, "old"), "device_id": "relay"}
        self.assertEqual(relay.handle(event), "duplicate")
        relay.handle({**self.event(B, "n", "re", replied_to_id="oldfwd"), "device_id": "relay"})
        self.assertEqual(self.gowa.named("text")[0][3], "oldorig")
        self.assertEqual(relay.db.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 1)

    def test_only_never_connected_requests_are_retried(self):
        relay = self.relay()
        refused = lambda: urllib.error.URLError(ConnectionRefusedError())
        self.gowa.fail["text"] = [refused()]
        self.assertEqual(relay.handle(self.event(A, "1", "a")), "sent")
        self.gowa.fail["text"] = [refused(), refused(), refused()]
        self.assertEqual(relay.handle(self.event(A, "2", "b")), "failed")
        self.gowa.fail["text"] = [ConnectionResetError()]
        self.assertEqual(relay.handle(self.event(A, "3", "c")), "uncertain")
        self.assertEqual(len(self.gowa.named("text")), 6)
        self.assertEqual(self.sleeps, [0.5, 0.5, 1.0])
        self.assertEqual(ctl.problems(Path(self.dir.name)), {"uncertain": 1, "failed": 1})

    def test_interrupted_send_reported_not_replayed(self):
        class Crash(BaseException):
            pass
        self.gowa.fail["text"] = [Crash()]
        with self.assertRaises(Crash):
            self.relay().handle(self.event())
        with self.assertLogs("relay", "WARNING"):
            relay = self.relay()
        self.assertEqual(relay.handle(self.event()), "duplicate")
        self.assertEqual(len(self.gowa.named("text")), 1)

    def test_dry_run_blocks_everything(self):
        live = self.relay()
        live.handle(self.event(A, "orig"))
        self.gowa.calls.clear()
        relay = self.relay(dry_run=True, forward_media=True, forward_reactions=True,
                           mark_read_on_reply=True)
        for event in (self.event(A, "t", "x"), self.media("image", A, "i"),
                      self.reaction(B, "OUT1", "👍", "e")):
            self.assertEqual(relay.handle(event), "dry_run")
        self.assertEqual(self.gowa.calls, [])

    def test_stop_blocks_each_later_step(self):
        flags = dict(forward_media=True, forward_reactions=True, mark_read_on_reply=True)
        relay = self.relay(**flags)
        relay.handle(self.event(A, "orig"))
        self.gowa.calls.clear()
        relay.stop_file.touch()
        for event in (self.event(A, "t", "x"), self.media("image", A, "i"),
                      self.reaction(B, "OUT1", "👍", "e")):
            self.assertEqual(relay.handle(event), "stopped")
        self.assertEqual(self.gowa.calls, [])

        def stop_after(method):
            original = getattr(self.gowa, method)
            def wrapper(*a, **k):
                result = original(*a, **k)
                relay.stop_file.touch()
                return result
            setattr(self.gowa, method, wrapper)
            return original

        relay.stop_file.unlink()
        original = stop_after("download_media")         # no send after download
        self.assertEqual(relay.handle(self.media("image", A, "i2")), "stopped")
        self.assertEqual([c[0] for c in self.gowa.calls], ["download"])
        self.gowa.download_media = original

        relay.stop_file.unlink()
        self.gowa.calls.clear()
        original = stop_after("send_text")              # no read after send
        self.assertEqual(relay.handle(self.event(A, "t2", "z")), "sent")
        self.assertEqual([c[0] for c in self.gowa.calls], ["text"])
        self.gowa.send_text = original

        relay.stop_file.unlink()
        self.gowa.calls.clear()
        self.gowa.fail["text"] = [urllib.error.URLError(ConnectionRefusedError())]
        relay.sleep = lambda s: relay.stop_file.touch()  # no retry after STOP
        self.assertEqual(relay.handle(self.event(A, "t3", "w")), "stopped")
        self.assertEqual(len(self.gowa.calls), 1)

    def test_logs_and_database_stay_private(self):
        relay = self.relay(forward_media=True)
        self.gowa.fail["text"] = [RuntimeError(f"{A} private-body")]
        with self.assertLogs("relay", "WARNING") as logs:
            relay.handle(self.event(body="private-body"))
        stored = (Path(self.dir.name) / "state.db").read_bytes()
        for secret in ("private-body", A.split("@")[0], B.split("@")[0]):
            self.assertNotIn(secret, "\n".join(logs.output))
            self.assertNotIn(secret.encode(), stored)


class Http(Case):
    """The real client and server against a mock GOWA on loopback."""

    def setUp(self):
        super().setUp()
        self.seen = seen = []
        self.file_path = "statics/media/x/2026-01-01/pic.jpg"
        test = self

        class Mock(BaseHTTPRequestHandler):
            def answer(self, data):
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                seen.append((self.path, self.headers["X-Device-Id"], None))
                if self.path.startswith("/statics/"):
                    return self.answer(SAMPLES["image"][2])
                self.answer(json.dumps({"code": "SUCCESS", "results": {
                    "media_type": "image", "file_path": test.file_path,
                    "file_url": "http://attacker.invalid/x", "file_size": 43}}).encode())

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, self.headers["X-Device-Id"], body))
                self.answer(b'{"code":"SUCCESS","results":{"message_id":"X"}}')

            def log_message(self, *args):
                pass

        self.client = Gowa(serve(self, ThreadingHTTPServer(("127.0.0.1", 0), Mock)), "u", "p")
        self.path = str(Path(self.dir.name) / "out")

    def test_download_ignores_urls_and_limits_size(self):
        kind = self.client.download_media("id/1", A, self.path, 1000, 5, device_id="d2")
        self.assertEqual((kind, Path(self.path).read_bytes()), ("image", SAMPLES["image"][2]))
        self.assertEqual([p.split("?")[0] for p, _, _ in self.seen],
                         ["/message/id%2F1/download", "/" + self.file_path])
        self.assertEqual({d for _, d, _ in self.seen}, {"d2"})
        with self.assertRaises(RuntimeError):
            self.client.download_media("1", A, self.path, 10, 5)
        for bad in ("statics/media/../../secret", "http://attacker.invalid/x", "/etc/passwd"):
            self.file_path = bad
            with self.subTest(bad), self.assertRaises(RuntimeError):
                self.client.download_media("1", A, self.path, 1000, 5)

    def test_upload_and_action_requests(self):
        self.client.send_audio(B, OGG, "file.ogg", "audio/ogg", "k", ptt=True,
                               reply_message_id="q", device_id="d2")
        self.client.react("m", B, "", "k")
        self.client.mark_read("m", A)
        path, device, body = self.seen[0]
        self.assertEqual((path, device), ("/send/audio", "d2"))
        for part in (b'name="ptt"\r\n\r\ntrue', b'name="reply_message_id"\r\n\r\nq',
                     b"Content-Type: audio/ogg\r\n", OGG):
            self.assertIn(part, body)
        self.assertEqual([p for p, _, _ in self.seen[1:]],
                         ["/message/m/reaction", "/message/m/read"])
        self.assertEqual(json.loads(self.seen[1][2]), {"phone": B, "emoji": ""})

    def test_readiness(self):
        relay = self.relay()
        url = serve(self, make_server(("127.0.0.1", 0), relay, KEY))
        self.assertTrue(ctl.ready(Path(self.dir.name), url + "/ready"))
        self.assertFalse(ctl.ready(Path(self.dir.name) / "missing", url + "/ready"))
        self.assertFalse(ctl.ready(Path(self.dir.name), "http://127.0.0.1:1/ready"))
        self.assertEqual(self.seen, [])


if __name__ == "__main__":
    unittest.main()
