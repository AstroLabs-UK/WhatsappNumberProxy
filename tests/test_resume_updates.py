"""Offline resume updates: fake provider, controlled timer, local operator handoff."""
import json
import threading
import urllib.error
from pathlib import Path
from unittest.mock import patch

from relay import config, ctl, same_chat
from relay.breaker import active_trip
from relay.server import make_server
from tests.test_features import A, B, Case, KEY
from tests.test_quick_resume import settings


def enabled(n=2):
    data = settings(n=n)
    data['breaker']['resume_updates'] = True
    return data


class ResumeUpdates(Case):
    def setUp(self):
        super().setUp()
        self.gowa.ready_for = lambda end: True
        self.serial = 0
        self.timers = []
        self.monotonic = 1000
        self.timer_patch = patch.object(same_chat.threading, 'Timer', self.timer)
        self.timer_patch.start()
        self.addCleanup(self.timer_patch.stop)
        clock = patch.object(same_chat.time, 'monotonic', lambda: self.monotonic)
        clock.start()
        self.addCleanup(clock.stop)

    def timer(self, delay, callback):
        self.assertEqual(delay, 1)
        callbacks = self.timers

        class Timer:
            def start(self):
                callbacks.append(callback)
        return Timer()

    def advance(self, seconds=2):
        self.now += seconds
        self.monotonic += seconds
        callbacks, self.timers = self.timers, []
        for callback in callbacks:
            callback()

    def burst(self, relay, count):
        for _ in range(count):
            self.serial += 1
            self.assertEqual(relay.handle(self.event(A, f'line-{self.serial}',
                                                     f'line {self.serial}')), 'sent')
        return f'OUT{self.gowa.n}'

    def ack(self, relay, ref, identifier='ack'):
        return relay.handle(self.reaction(A, ref, '👍', identifier))

    def notices(self):
        return [entry for entry in self.gowa.named('text') if entry[2] == same_chat.RESUME_TEXT]

    def stage(self, relay, data):
        path = Path(self.dir.name) / 'config.json'
        path.write_text(json.dumps(data))
        trip = active_trip(relay.db)[0]
        self.assertTrue(ctl.breaker_resume(path.parent, path, trip, self.now, confirm_fixed=True))
        self.assertTrue(relay.stop_file.exists())
        self.assertEqual(relay.db.execute('SELECT delivery FROM v2_resume_notice WHERE trip=?',
                                          (trip,)).fetchone(), ('awaiting_start',))
        return trip

    def start(self, relay):
        return ctl.start_forwarding(relay.stop_file, self.now)

    def status(self, relay, trip):
        return relay.db.execute('SELECT delivery FROM v2_resume_notice WHERE trip=?',
                                (trip,)).fetchone()[0]

    def test_defaults_and_config_validation(self):
        self.assertFalse(config.parse(settings()).breaker_resume_updates)
        self.assertTrue(config.parse(enabled()).breaker_resume_updates)
        for value in ('true', 1, None, []):
            data = enabled()
            data['breaker']['resume_updates'] = value
            with self.assertRaises(ValueError):
                config.parse(data)
        data = enabled()
        del data['breaker']['quick_resume_minutes']
        with self.assertRaises(ValueError):
            config.parse(data)

    def test_three_reserved_slots_in_one_minute(self):
        data = enabled()
        relay = self.relay(data)
        ref = self.burst(relay, 2)
        self.assertEqual(self.ack(relay, ref), 'alert_quick_resumed')
        self.assertNotEqual(self.ack(relay, ref, 'duplicate'), 'alert_quick_resumed')
        self.advance()
        self.assertEqual(self.notices(), [('d1', A, same_chat.RESUME_TEXT, None)])
        repeated_ref = self.burst(relay, 2)
        trip = active_trip(relay.db)[0]
        self.assertEqual(self.gowa.named('text')[-2:], [
            ('d1', B, same_chat.REPEAT_NOTICE.format(trip=trip), None),
            ('d1', A, same_chat.REPEAT_ALERT, None)])
        self.assertEqual(self.ack(relay, repeated_ref, 'repeat'), 'alert_acknowledged')
        self.assertTrue(relay.stop_file.exists())
        self.stage(relay, data)
        self.assertEqual(len(self.notices()), 1)
        token = self.start(relay)
        self.assertTrue(token)
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'accepted')
        self.assertFalse(relay.stop_file.exists())
        self.assertIsNone(self.start(relay))
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
        self.assertEqual(len(self.notices()), 2)
        self.assertEqual(relay.db.execute('SELECT COUNT(*) FROM v2_traffic').fetchone(), (0,))
        self.assertEqual(relay.db.execute('SELECT COUNT(*) FROM v2_repeat_alert_quota').fetchone(), (1,))
        # Both pause warnings and the resumed notice slots do not spend ordinary quota.
        self.assertFalse(relay._minute_pause(relay.cfg.pairs[0], relay.cfg.accounts['d1'],
                                            self.now, quiet=True))
        self.burst(relay, 2)
        self.assertEqual(active_trip(relay.db)[3], 'blocked')  # third alert cannot use either slot

    def test_notices_and_repeat_alert_come_from_config(self):
        data = enabled()
        data["messages"] = {"quick_alert": "Paused. Thumbs-up to resume once.",
                            "repeat_alert": "Paused again. This one stays paused.",
                            "repeat_notice": "Pause {trip} repeated. Still paused.",
                            "resumed": "Back on. Carry on."}
        relay = self.relay(data)
        ref = self.burst(relay, 2)
        self.assertEqual(self.gowa.named("text")[-1][2], "Paused. Thumbs-up to resume once.")
        self.assertEqual(self.ack(relay, ref), "alert_quick_resumed")
        self.advance()
        self.assertEqual(self.gowa.named("text")[-1], ("d1", A, "Back on. Carry on.", None))
        self.burst(relay, 2)
        repeated = active_trip(relay.db)[0]
        self.assertEqual(self.gowa.named("text")[-2:],
                         [("d1", B, f"Pause {repeated} repeated. Still paused.", None),
                          ("d1", A, "Paused again. This one stays paused.", None)])

    def test_full_minute_waits_then_sends_once_and_keeps_both_caps(self):
        data = enabled(n=10)
        relay = self.relay(data)
        self.burst(relay, 10)
        trip = self.stage(relay, data)
        token = self.start(relay)
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'waiting')
        self.assertEqual(relay.handle(self.event(A, 'eleven', 'another message')), 'rate_paused')
        self.advance(59)
        self.assertEqual(len(self.notices()), 0)
        self.advance(1)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(self.status(relay, trip), 'accepted')
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')

    def test_wait_expires_without_sending(self):
        data = enabled(n=10)
        relay = self.relay(data)
        self.burst(relay, 10)
        trip = self.stage(relay, data)
        self.assertEqual(same_chat.deliver_resume(relay, token=self.start(relay)), 'waiting')
        self.advance(63)
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertFalse(self.notices())
        self.assertEqual(self.timers, [])

    def test_restart_drops_waiting_and_does_not_accept_old_ticket(self):
        data = enabled(n=10)
        relay = self.relay(data)
        self.burst(relay, 10)
        trip = self.stage(relay, data)
        token = self.start(relay)
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'waiting')
        self.timers.clear()  # in-memory timer dies with the process
        relay = self.relay(data)
        self.advance(61)
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
        self.assertFalse(self.notices())

    def test_stop_cancels_pending_even_if_started_again_before_timer(self):
        data = enabled(n=10)
        relay = self.relay(data)
        self.burst(relay, 10)
        trip = self.stage(relay, data)
        self.assertEqual(same_chat.deliver_resume(relay, token=self.start(relay)), 'waiting')
        ctl.stop_forwarding(relay.stop_file)
        self.assertIsNone(self.start(relay))
        self.advance(61)
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertFalse(self.notices())

    def test_cooldown_during_link_probe_prevents_send(self):
        data = enabled()
        relay = self.relay(data)
        self.burst(relay, 2)
        trip = self.stage(relay, data)
        token = self.start(relay)

        def cooling(end):
            relay._cool(end.account_jid, 'HTTP_429', 60)
            return True
        self.gowa.ready_for = cooling
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertFalse(self.notices())

    def test_disconnected_manual_resume_sends_no_notice(self):
        data = enabled()
        relay = self.relay(data)
        self.burst(relay, 2)
        trip = self.stage(relay, data)
        token = self.start(relay)
        self.gowa.ready_for = lambda end: False
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertFalse(self.notices())

    def test_transition_hold_at_resume_blocks_notice(self):
        data = enabled()
        relay = self.relay(data)
        self.burst(relay, 2)
        trip = self.stage(relay, data)
        token = self.start(relay)
        relay.hold_until = self.now + 60
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertFalse(self.notices())

    def test_provider_error_attempted_once_and_cooldown_recorded(self):
        data = enabled()
        relay = self.relay(data)
        self.burst(relay, 2)
        trip = self.stage(relay, data)
        token = self.start(relay)
        error = urllib.error.HTTPError('test', 429, 'rate limited', {'Retry-After': '90'}, None)
        with patch.object(self.gowa, 'send_text', side_effect=error) as send:
            self.assertEqual(same_chat.deliver_resume(relay, token=token), 'not_sent')
            self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
            send.assert_called_once()
        self.assertEqual(relay._cooling(relay.cfg.accounts['d1']), self.now + 90)
        self.assertEqual(self.status(relay, trip), 'not_sent')

    def test_expired_or_unknown_start_ticket_cannot_send(self):
        data = enabled()
        relay = self.relay(data)
        self.burst(relay, 2)
        trip = self.stage(relay, data)
        self.assertEqual(same_chat.deliver_resume(relay, token='f' * 48), 'blocked')
        token = self.start(relay)
        self.advance(16)
        self.assertEqual(same_chat.deliver_resume(relay, token=token), 'blocked')
        self.assertEqual(self.status(relay, trip), 'blocked')
        self.assertFalse(self.notices())

    def test_operator_start_local_roundtrip_uses_one_ticket(self):
        data = enabled()
        relay = self.relay(data)
        self.burst(relay, 2)
        self.stage(relay, data)
        srv = make_server(('127.0.0.1', 0), relay, KEY)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            url = f'http://127.0.0.1:{srv.server_port}/resume-notice'
            self.assertEqual(ctl.request_resume_notice('0' * 48, url), 'blocked')
            token = self.start(relay)
            self.assertEqual(ctl.request_resume_notice(token, url), 'accepted')
            self.assertEqual(ctl.request_resume_notice(token, url), 'blocked')
            self.assertEqual(len(self.notices()), 1)
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join()
