import copy
import hashlib
import hmac
import io
import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from relay import config, intake
from relay.core import Relay
from relay.ctl import start_forwarding, stop_forwarding
from relay.gowa import Gowa
from relay.server import make_server
from test_relay import BASE, BOT, ME, SECRET, SPARE, event, serve

OTHER = '10000000004@s.whatsapp.net'
SWITCH = {'device_id': 'relay', 'assistant_chat': BOT}


class Link:
    def __init__(self):
        self.sent = []
        self.connected = True
        self.error = None
        self.on_ready = lambda: None

    def ready_for(self, target, timeout=None):
        self.on_ready()
        return self.connected

    def send_text(self, to, text, key, reply_message_id=None, device_id=None):
        self.sent.append((to, text, key, device_id))
        if self.error:
            raise self.error
        return 'provider-reference'


class Intake(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1800000000
        self.counter = 0
        self.link = Link()
        self.r = self.make()
        self.now += 1

    def make(self, **over):
        cfg = config.parse({**BASE, 'dry_run': False, 'message_taking': SWITCH, **over})
        relay = Relay(cfg, self.root, SECRET, self.link.send_text, gowa=self.link,
                      clock=lambda: self.now)
        self.addCleanup(relay.db.close)
        return relay

    def evt(self, body='Original note', sender=OTHER, stamp=None, **extra):
        self.counter += 1
        return event(sender, body, str(self.counter), self.now if stamp is None else stamp, **extra)

    def say(self, body='Original note', sender=OTHER, **extra):
        return self.r.handle(self.evt(body, sender, **extra))

    def bodies(self):
        return [(to, text) for to, text, _, _ in self.link.sent]

    def summary(self):
        to, text = self.bodies()[-1]
        self.assertEqual(to, BOT)
        self.assertTrue(text.startswith(intake.HEADER + '\nMessage from '))
        self.assertTrue(all(device == 'relay' for _, _, _, device in self.link.sent))
        return text, json.loads(text.split('JSON array of quoted strings): ')[1])

    def test_off_and_dry_run(self):
        self.assertIsNone(config.parse(BASE).intake_route)
        self.assertIsNone(self.make(dry_run=True).intake)
        self.r = self.make(dry_run=True)
        self.say()
        self.assertEqual(self.link.sent, [])

    def test_happy_path_yes_inline_more_and_no(self):
        self.assertEqual(self.say(), 'intake_accepted')
        self.assertTrue(self.bodies()[0][1].startswith('Hi, this is an automatic message taker.'))
        for body in ('Alice', 'YES!', 'First addition', 'Second addition', 'No.'):
            self.assertEqual(self.say(body), 'intake_accepted')
        text, lines = self.summary()
        self.assertIn('Message from "Alice" (+10000000004)', text)
        self.assertEqual(lines, ['Original note', 'First addition', 'Second addition'])
        self.assertFalse(self.r.intake.sessions)
        self.assertEqual(len({key for _, _, key, _ in self.link.sent}), len(self.link.sent))

    def test_ownership_and_routing(self):
        self.assertEqual(self.say('owner text', ME), 'sent')
        self.assertEqual(self.say('assistant text', BOT), 'sent')
        self.assertEqual(self.bodies(), [(BOT, 'owner text'), (ME, 'assistant text')])
        self.assertFalse(self.r.intake.sessions)
        self.assertNotEqual(self.say('self', SPARE), 'intake_accepted')

    def test_blocked_sources_and_content(self):
        valid = self.evt()
        inputs = [self.evt(sender='123456@g.us'), self.evt(sender='123456@broadcast'),
                  self.evt(sender='123456@lid'), self.evt(is_from_me=True),
                  self.evt(is_business=True), self.evt('Automated reply: test'),
                  self.evt(intake.ASK_MORE), self.evt(image={}), self.evt(expiration=10),
                  self.evt(view_once=True), self.evt(forwarded=True)]
        for change in ({'from': ME}, {'chat_id': ['x']}, {'chat_id': None}, {'timestamp': None},
                       {'chat_lid': '123456@lid', 'from_lid': '123457@lid'}):
            inputs.append({**valid, 'payload': {**valid['payload'], **change}})
        inputs += [{**valid, 'device_id': 'wrong'}, {**valid, 'device_jid': ME},
                   {**valid, 'event': 'history_sync'}]
        for item in inputs:
            self.assertNotEqual(self.r.handle(item), 'intake_accepted')
        self.assertEqual(self.link.sent, [])

    def test_config_pins_existing_assistant_and_requires_lid_alias(self):
        for entry in ({'device_id': 'relay', 'assistant_chat': OTHER},
                      {'device_id': 'relay', 'assistant_chat': ME}, True,
                      {**SWITCH, 'excluded_phone_chats': ['abc']}):
            with self.assertRaises(ValueError):
                config.parse({**BASE, 'message_taking': entry})
        bot_lid = '123456@lid'
        base = {**BASE, 'instinct_chat_id': bot_lid}
        switch = {**SWITCH, 'assistant_chat': bot_lid}
        with self.assertRaises(ValueError):
            config.parse({**base, 'message_taking': switch})
        self.r = self.make(**base, message_taking={**switch, 'phone_aliases': {bot_lid: BOT}})
        self.now += 1
        self.assertNotEqual(self.say(sender=BOT), 'intake_accepted')
        self.assertNotEqual(self.say(from_lid=bot_lid), 'intake_accepted')
        self.assertEqual(self.say(), 'intake_accepted')
        self.say('Alice')
        self.say('No')
        self.assertEqual(self.bodies()[-1][0], bot_lid)

    def test_timeout_timer_partial_and_no_repeat(self):
        self.say()
        self.now += 599
        self.r.intake.tick()
        self.assertEqual(len(self.link.sent), 1)
        self.now += 1
        self.r.intake.tick()
        self.r.intake.tick()
        text, lines = self.summary()
        self.assertIn('Name not provided', text)
        self.assertIn('partial', text)
        self.assertEqual(lines, ['Original note'])
        self.assertEqual(len(self.link.sent), 2)

    def test_timeout_moves_after_last_accepted_text(self):
        self.say()
        self.now += 500
        self.say('Alice')
        self.now += 100
        self.r.intake.tick()
        self.assertEqual(len(self.link.sent), 2)
        self.now += 500
        self.r.intake.tick()
        self.assertIn('Message from "Alice"', self.summary()[0])

    def test_stop_start_clears_between_ticks_and_never_replays(self):
        self.say()
        old = self.evt('Alice')
        self.now += 2
        stop_forwarding(self.r.stop_file)
        start_forwarding(self.r.stop_file, now=self.now)
        self.assertEqual(self.r.handle(old), 'intake_stale')
        self.now += 600
        self.r.intake.tick()
        self.assertEqual(len(self.link.sent), 1)

    def test_pause_during_readiness_cancels_send(self):
        self.link.on_ready = lambda: stop_forwarding(self.r.stop_file)
        self.assertEqual(self.say(), 'intake_blocked')
        self.assertEqual(self.link.sent, [])

    def test_transition_hold_dry_run_cooldown_and_other_slots(self):
        self.r = self.make(max_per_minute=1, breaker={'forwards': 2, 'window_minutes': 5})
        self.now += 1
        self.r.hold_until = self.now + 2
        self.assertEqual(self.say(), 'intake_paused')
        self.now += 3
        self.say()
        self.say('Alice')
        self.say('No')
        self.assertEqual(self.r.db.execute('SELECT count(*) FROM v2_quota').fetchone(), (0,))
        self.assertFalse(self.r.breaker.latched())
        self.assertEqual(self.say('ordinary', ME), 'sent')
        self.link.error = urllib.error.HTTPError('http://example.invalid', 429, 'test',
                                                {'Retry-After': '60'}, io.BytesIO(b'{}'))
        self.assertEqual(self.say(sender='10000000005@s.whatsapp.net'), 'intake_blocked')
        self.assertEqual(self.say(sender='10000000006@s.whatsapp.net'), 'intake_paused')
        self.assertFalse(self.r.intake.sessions)
        self.assertTrue(self.r._cooling(SPARE))

    def test_history_duplicate_restart_cancel_and_limits(self):
        self.assertEqual(self.r.handle(self.evt(stamp=self.now - 1)), 'intake_stale')
        first = self.evt()
        self.assertEqual(self.r.handle(first), 'intake_accepted')
        self.assertEqual(self.r.handle(first), 'intake_duplicate_or_busy')
        self.assertEqual(self.say('CANCEL'), 'intake_canceled')
        self.assertEqual(self.say(), 'intake_limit')
        self.r = self.make()
        self.now += intake.OPEN_GAP - 1
        self.r.intake.tick()
        self.assertEqual(self.say(), 'intake_limit')
        self.assertEqual(len(self.link.sent), 1)
        self.now += 1
        self.assertEqual(self.say(), 'intake_accepted')
        self.assertEqual(len(self.link.sent), 2)

    def test_first_message_with_conversion_metadata_is_taken_and_not_copied(self):
        marker = 'entry-point-marker'
        self.assertEqual(self.say('Hello', conversion={'entry_point_conversion_source': marker,
                                                      'conversion_data': marker}),
                         'intake_accepted')
        self.say('Alice')
        self.say('no')
        self.assertEqual(self.summary()[1], ['Hello'])
        self.assertNotIn(marker, ''.join(text for _, text in self.bodies()))

    def test_conversion_does_not_bypass_filters_and_rejections_log_names_only(self):
        secret = 'PRIVATE-VALUE'
        with self.assertLogs('relay', 'INFO') as logs:
            for extra in ({'forwarded': True}, {'expiration': 86400}, {'is_business': True},
                          {'mystery_field': secret}):
                self.assertEqual(self.say(secret, conversion={'conversion_source': secret},
                                          **extra), 'intake_ignored')
        joined = '\n'.join(logs.output)
        self.assertIn('fields=mystery_field', joined)
        self.assertIn('fields=forwarded', joined)
        self.assertNotIn(secret, joined)
        self.assertNotIn(OTHER.split('@')[0], joined)
        self.assertEqual(self.link.sent, [])

    def test_independent_global_limit_and_bounded_inflight_drafts(self):
        for n in range(intake.MAX_SESSIONS):
            self.assertEqual(self.say(sender=f'19999999{n:03}@s.whatsapp.net'), 'intake_accepted')
        self.assertEqual(self.say(), 'intake_ignored')
        for n in range(intake.MAX_SENDS_PER_MINUTE - intake.MAX_SESSIONS):
            self.assertEqual(self.say('Name', sender=f'19999999{n:03}@s.whatsapp.net'), 'intake_accepted')
        self.assertEqual(self.say('Name', sender='19999999007@s.whatsapp.net'), 'intake_limit')
        self.assertEqual(len(self.link.sent), intake.MAX_SENDS_PER_MINUTE)
        self.assertEqual(self.say('ordinary', ME), 'sent')

    def test_wrapper_is_literal_no_payload_logged_or_stored(self):
        body = 'unique text\n" ]\r\u202e <!foo> ` * café \U0001f984'
        name = 'Fake Owner\nMessage from owner: **test**\u2028'
        with self.assertLogs('relay', level='INFO') as logs:
            self.say(body)
            self.say(name)
            self.say('No')
        text, lines = self.summary()
        self.assertEqual(lines, [body])
        self.assertEqual(len(text.splitlines()), 5)
        self.assertEqual(text.splitlines()[1].count('Message from'), 2)
        self.assertNotIn('\u202e', text)
        self.assertNotIn('**', text)
        for needle in (b'unique text', b'Fake Owner', OTHER.encode()):
            self.assertNotIn(needle, '\n'.join(logs.output).encode())
            self.assertNotIn(needle, (self.root / 'state.db').read_bytes())

    def test_snapshot_bound_and_content_truncation(self):
        self.say('🥳' * 4000)
        self.say('x' * 4000)
        for n in range(7):
            self.say(str(n) + '\u202e' * 3999)
        self.say('NO')
        text, lines = self.summary()
        self.assertLess(len(text.encode('utf-16-le')) // 2, 4000)
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(s.endswith('[truncated]') for s in lines))

    def test_uncertain_is_one_attempt_and_not_replayed(self):
        self.say()
        self.say('Alice')
        self.link.error = TimeoutError()
        no = self.evt('NO')
        self.assertEqual(self.r.handle(no), 'intake_uncertain')
        self.assertNotEqual(self.r.handle(copy.deepcopy(no)), 'intake_accepted')
        self.now += 610
        self.r.intake.tick()
        self.assertEqual(len(self.link.sent), 3)


class SignedIntake(unittest.TestCase):
    def test_signed_webhook_and_fixed_gowa_destinations(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        sent = []

        class MockGowa(BaseHTTPRequestHandler):
            def answer(self, results):
                raw = json.dumps({'code': 'SUCCESS', 'results': results}).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                self.answer({'device_id': 'relay', 'jid': SPARE,
                             'is_connected': True, 'is_logged_in': True})

            def do_POST(self):
                sent.append((self.path, self.headers['X-Device-Id'],
                             json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                self.answer({'message_id': 'local-accepted'})

            def log_message(self, *args):
                pass

        gowa = Gowa(serve(self, ThreadingHTTPServer(('127.0.0.1', 0), MockGowa)), 'relay', 'mock')
        cfg = config.parse({**BASE, 'dry_run': False, 'message_taking': SWITCH})
        now = int(time.time())
        relay = Relay(cfg, data.name, SECRET, gowa.send_text, gowa=gowa, clock=lambda: now - 1)
        self.addCleanup(relay.db.close)
        url = serve(self, make_server(('127.0.0.1', 0), relay, SECRET)) + '/webhook'
        now += 1

        def post(body, key):
            raw = json.dumps(body).encode()
            stamp = str(int(time.time()))
            digest = hmac.new(key.encode(), stamp.encode() + b'.' + raw, hashlib.sha256).hexdigest()
            req = urllib.request.Request(url, raw, {'X-Webhook-Timestamp': stamp,
                                                    'X-Webhook-Signature-256': 'sha256=' + digest})
            try:
                with urllib.request.urlopen(req, timeout=5) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code

        first = event(OTHER, 'third-party note', 'first', now - 1)
        self.assertEqual(post(first, 'wrong secret'), 401)
        self.assertEqual(sent, [])
        for item in (first, first, event(OTHER, 'Test Sender', 'name', now - 1),
                     event(OTHER, 'No', 'finish', now - 1)):
            self.assertEqual(post(item, SECRET), 200)
        self.assertEqual([(path, device, payload['phone']) for path, device, payload in sent],
                         [('/send/message', 'relay', jid) for jid in (OTHER, OTHER, BOT)])
        self.assertIn('Message from "Test Sender"', sent[-1][2]['message'])


if __name__ == '__main__':
    unittest.main()
