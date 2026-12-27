"""Best-effort, one-way text typing. Never forwards messages or stores chat state."""
import logging
import re
import threading
import time
from datetime import datetime

from .config import JID

log = logging.getLogger("relay")
MAX_AGE = 3
TTL = 6
CHECK_INTERVAL = 0.5
START_GAP = 6
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                       r"(?:Z|[+-][0-9]{2}:[0-9]{2})")


class TypingMirror:
    def __init__(self, relay, monotonic=time.monotonic, timer=threading.Timer):
        self.relay = relay
        self.pair, self.src, self.dst = relay.cfg.typing_route
        self.monotonic, self.timer = monotonic, timer
        self.lock = threading.Lock()
        self.last_event = int(relay.clock())  # do not revive a pre-start pulse
        self.next_start = float("-inf")
        self.deadline = None
        self.tick = None

    def _event(self, event):
        src = self.src
        if event.get("device_id") != src.device_id or event.get("device_jid") != src.account_jid:
            return None
        p = event.get("payload")
        if (not isinstance(p, dict) or p.get("is_group") is not False
                or p.get("is_from_me", False) is not False or p.get("media") != ""
                or p.get("state") not in ("paused", "composing")):
            return None
        sender, chat, lid = p.get("from"), p.get("chat_id"), p.get("from_lid")
        if not isinstance(sender, str) or not JID.fullmatch(sender):
            return None
        # GOWA normalizes the sender but can keep the original LID as the chat_id.
        # Accept only its explicit same-event binding, not an inferred alias.
        if not (sender == chat == src.chat or (
                isinstance(lid, str) and JID.fullmatch(lid) and lid.endswith("@lid")
                and sender.endswith("@s.whatsapp.net") and chat == lid
                and src.chat in (sender, lid))):
            return None
        stamp = event.get("timestamp")
        if not isinstance(stamp, str) or not TIMESTAMP.fullmatch(stamp):
            return None
        try:
            now = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
        return now, p["state"]

    def handle(self, event):
        parsed = self._event(event)
        if parsed is None:
            return "typing_ignored"
        if not self.lock.acquire(blocking=False):
            return "typing_busy"    # never pile up behind an API request
        try:
            stamp, state = parsed
            if (not self._fresh(stamp) or stamp < self.last_event
                    or (stamp == self.last_event and state != "paused")):
                return "typing_stale"
            self.last_event = stamp  # same-second pause wins; replay cannot restart it
            if state == "paused":
                return self._clear() if self.deadline is not None else "typing_idle"
            if self.deadline is not None or self.monotonic() < self.next_start:
                return "typing_limited"
            if self.relay.typing_paused(self.pair, self.dst):
                return "typing_blocked"
            # Charge the attempt before IO. A failed request never causes a retry.
            self.next_start = self.monotonic() + START_GAP
            if not self._ready():
                return "typing_unavailable"
            if not self._fresh(stamp) or self.relay.typing_paused(self.pair, self.dst):
                return "typing_blocked"
            self.deadline = self.monotonic() + TTL
            sent = self.relay._send_typing(self.dst, "start")
            self._arm()  # even an unconfirmed start could have reached WhatsApp
            return "typing_started" if sent else "typing_unconfirmed"
        finally:
            self.lock.release()

    def _fresh(self, stamp):
        with self.relay.lock:
            return (-1 <= self.relay.clock() - stamp <= MAX_AGE
                    and not self.relay._pre_resume(stamp))

    def _ready(self):
        try:
            return self.relay.gowa.ready_for(self.dst, timeout=2)
        except Exception:
            return False

    def _arm(self):
        tick = self.timer(CHECK_INTERVAL, lambda: self._check(tick))
        self.tick = tick
        tick.daemon = True
        tick.start()

    def _check(self, tick):
        with self.lock:
            if self.tick is not tick:
                return
            if (self.monotonic() >= self.deadline
                    or self.relay.typing_paused(self.pair, self.dst)):
                self._clear()
            else:
                self._arm()

    def _clear(self):
        self.deadline = None
        if self.tick is not None:
            self.tick.cancel()
            self.tick = None
        # The only traffic allowed under STOP is a one-shot clear for a pulse
        # we attempted. Do not send even a clear during a provider cooldown.
        if (not self.relay._cooling(self.dst.account_jid) and self._ready()
                and not self.relay._cooling(self.dst.account_jid)
                and self.relay._send_typing(self.dst, "stop")):
            return "typing_cleared"
        log.info("typing clear not confirmed; no retry")
        return "typing_clear_unconfirmed"
