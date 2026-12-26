"""Decides what may be forwarded. Message text is only ever copied, never
interpreted. Nothing here logs a body, a phone number or a message ID."""
import hashlib
import hmac
import logging
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("relay")

# Fields GOWA v10.9.0 can attach to a plain text message. Anything else (media,
# location, contact, buttons, view_once, API echo, ...) is refused.
TEXT_FIELDS = {
    "id", "chat_id", "chat_lid", "from", "from_lid", "timestamp", "is_from_me",
    "body", "sender_display_name", "from_name", "is_business", "verified_name",
    "verified_level", "replied_to_id", "quoted_body", "replied_to_sender",
    "replied_to_sender_lid", "mentions", "mentions_lid", "mentioned_jids",
    "forwarded", "forwarding_score", "expiration",
}
MAX_TEXT = 4000
ECHO_WINDOW = 120       # a long text bouncing straight back
ECHO_MIN_LENGTH = 20    # short replies ("ok", "yes") are legitimate
REPEAT_WINDOW = 600     # the same text, any direction
REPEAT_LIMIT = 3


class Relay:
    def __init__(self, cfg, data_dir, hash_key, send, clock=time.time):
        self.cfg, self.send, self.clock = cfg, send, clock
        self.key = hash_key.encode()
        self.stop_file = Path(data_dir) / "STOP"
        self.lock = threading.Lock()
        self.db = sqlite3.connect(Path(data_dir) / "state.db", check_same_thread=False)
        self.db.execute("PRAGMA synchronous=FULL")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS seen (msg TEXT PRIMARY KEY, at REAL, "
                "dest TEXT, text TEXT, status TEXT)")

    def _hash(self, value):
        return hmac.new(self.key, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()

    def _route(self, event):
        """Return (destination, message_id, text) or (reason, None, None)."""
        c = self.cfg
        if not isinstance(event, dict) or event.get("event") != "message":
            return "not_a_message", None, None
        if event.get("device_id") != c.device_id or event.get("device_jid") != c.spare_jid:
            return "wrong_device", None, None
        p = event.get("payload")
        if not isinstance(p, dict) or p.get("is_from_me") is not False:
            return "own_or_malformed", None, None
        routes = {c.personal_chat_id: c.instinct_chat_id,
                  c.instinct_chat_id: c.personal_chat_id}
        chat, sender = p.get("chat_id"), p.get("from")
        if not isinstance(chat, str) or chat != sender or chat not in routes:
            return "chat_not_allowed", None, None
        if set(p) - TEXT_FIELDS:
            return "not_plain_text", None, None
        msg_id, text = p.get("id"), p.get("body")
        if not isinstance(msg_id, str) or not msg_id:
            return "no_id", None, None
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
            return "empty_or_too_long", None, None
        try:
            sent_at = datetime.fromisoformat(p["timestamp"])
            if sent_at.tzinfo is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return "bad_timestamp", None, None
        age = self.clock() - sent_at.timestamp()
        if not -60 <= age <= c.max_message_age_seconds:
            return "stale", None, None   # history or offline backlog
        return routes[chat], msg_id, text

    def handle(self, event):
        """Process one verified webhook event and return a short outcome code."""
        dest, msg_id, text = self._route(event)
        if msg_id is None:
            return dest
        source = event["payload"]["chat_id"]
        key, digest, now = self._hash(msg_id + "\0" + source), self._hash(text), self.clock()
        with self.lock:
            if self.db.execute("SELECT 1 FROM seen WHERE msg=?", (key,)).fetchone():
                return "duplicate"
            status = self._gate(source, digest, len(text), now)
            # Recorded before sending: a crash from here on can never resend.
            with self.db:
                self.db.execute("INSERT INTO seen VALUES (?,?,?,?,?)",
                                (key, now, self._hash(dest), digest, status))
        if status != "pending":
            return status
        if self.stop_file.exists():
            return self._finish(key, "stopped")
        if self.cfg.dry_run:
            return self._finish(key, "dry_run")
        try:
            self.send(dest, text, key)
        except Exception as exc:            # the outcome is unknown: never retry
            log.warning("send uncertain (%s); not retrying", type(exc).__name__)
            return self._finish(key, "uncertain")
        return self._finish(key, "sent")

    def _gate(self, source, digest, length, now):
        if self.stop_file.exists():
            return "stopped"
        count = lambda sql, *args: self.db.execute(sql, args).fetchone()[0]
        attempted = "status IN ('pending','sent','uncertain','dry_run')"
        if length >= ECHO_MIN_LENGTH and count(
                f"SELECT COUNT(*) FROM seen WHERE {attempted} AND dest=? AND text=? AND at>?",
                self._hash(source), digest, now - ECHO_WINDOW):
            return "echo"
        if count(f"SELECT COUNT(*) FROM seen WHERE {attempted} AND text=? AND at>?",
                 digest, now - REPEAT_WINDOW) >= REPEAT_LIMIT:
            return "repeated_text"
        for window, limit in ((60, self.cfg.max_per_minute), (3600, self.cfg.max_per_hour)):
            if count(f"SELECT COUNT(*) FROM seen WHERE {attempted} AND at>?", now - window) >= limit:
                self.stop_file.touch(mode=0o600)     # latched until a person restarts it
                log.error("rate limit reached; kill switch engaged")
                return "rate_limited"
        return "pending"

    def _finish(self, key, status):
        with self.lock, self.db:
            self.db.execute("UPDATE seen SET status=? WHERE msg=?", (status, key))
        return status
