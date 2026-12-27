"""Sustained-traffic stop: a latched pause and one alert per trip.

It only ever adds a reason not to forward. It never touches the other quota,
dedupe, echo, hold or cooldown state, and nothing here resumes by itself.
"""
import hashlib
import hmac
import json
import logging
import re
import secrets

log = logging.getLogger("relay")

ALERT_TEXT = ("The relay paused after unusually heavy traffic. You can thumbs-up this "
              "message to acknowledge it. That won't restart the relay or resend anything. "
              "Resuming needs a safety check and your separate go-ahead.")
THUMBS_UP = re.compile("\U0001F44D(\uFE0F|[\U0001F3FB-\U0001F3FF])?")
ACK_FIELDS = {"type", "action", "emoji", "message_ref", "from"}
ACK_MAX_AGE = 300


class NotDelivered(Exception):
    """The notifier knows that nothing was sent."""


class Notifier:
    """A path independent of the relay, GOWA and the forwarding accounts."""

    def send(self, text):
        """Send once, within a time limit. Return a non-empty message reference.
        Raise NotDelivered if definitely unsent; anything else counts as uncertain.
        Implementations must not retry internally."""
        raise NotImplementedError


def ack_signature(secret, stamp, body):
    return "sha256=" + hmac.new(secret.encode(), f"alert-ack.{stamp}.".encode() + body,
                                hashlib.sha256).hexdigest()


def create_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS v2_traffic (key TEXT PRIMARY KEY, at REAL, "
               "pair TEXT, done INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS v2_trip (trip TEXT PRIMARY KEY, at REAL, "
               "pair INTEGER, resumed_at REAL, delivery TEXT, ref TEXT, acked_at REAL)")


def active_trip(db):
    """(trip, at, pair number, delivery, acknowledged at) while latched, else None."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_trip'").fetchone():
        return None
    return db.execute("SELECT trip, at, pair, delivery, acked_at FROM v2_trip "
                      "WHERE resumed_at IS NULL").fetchone()


def describe(row):
    trip, _, pair, delivery, acked = row
    alert = {"delivered": "delivered", "not_sent": "FAILED (not sent)",
             "uncertain": "UNKNOWN (may or may not have arrived)",
             "no_notifier": "NOT SENT (no notifier configured)",
             "pending": "NOT SENT yet", "sending": "in progress"}.get(delivery, "UNKNOWN")
    return (f"breaker: TRIPPED trip={trip} pair=#{pair} alert={alert} "
            f"acknowledged={'yes' if acked else 'no'}")


class Breaker:
    """Used by Relay, which supplies the database, its lock and its keyed hash."""

    def __init__(self, cfg, db, lock, clock, keyed_hash, stop_file, notifier=None,
                 ack_secret=None, webhook_secret=None):
        self.cfg, self.db, self.lock, self.clock = cfg, db, lock, clock
        self.hash, self.stop_file, self.notifier = keyed_hash, stop_file, notifier
        usable = bool(ack_secret) and len(ack_secret) >= 24 and ack_secret != webhook_secret
        self.ack_secret = ack_secret if usable else None
        with lock, db:
            create_tables(db)
            # After a crash, unfinished forwards may have happened: count them.
            db.execute("UPDATE v2_traffic SET done=1 WHERE done=0")
            db.execute("UPDATE v2_trip SET delivery='uncertain' WHERE delivery='sending'")
        self.check()

    @property
    def enabled(self):
        return self.cfg.breaker_forwards is not None and not self.cfg.dry_run

    def latched(self):
        with self.lock:
            return active_trip(self.db) is not None

    def _count(self, pair_key, where=""):
        since = self.clock() - self.cfg.breaker_window_minutes * 60
        return self.db.execute(
            f"SELECT COUNT(*) FROM v2_traffic WHERE pair=? AND at>?{where}",
            (pair_key, since)).fetchone()[0]

    def full(self, pair):
        """Before a forward: N are already counted or in flight, so trip instead."""
        if not self.enabled:
            return False
        with self.lock:
            if self._count(self.hash(pair.id)) \
                    < self.cfg.breaker_forwards:
                return False
            self._trip(self.cfg.pairs.index(pair) + 1)
            return True

    def reserve(self, key, pair):
        if self.enabled:
            with self.lock, self.db:
                self.db.execute("INSERT OR REPLACE INTO v2_traffic VALUES (?,?,?,0)",
                                (key, self.clock(), self.hash(pair.id)))

    def settle(self, key, status):
        """Count what was or may have been forwarded. Call inside a transaction."""
        if status in ("sent", "uncertain"):
            self.db.execute("UPDATE v2_traffic SET at=?, done=1 WHERE key=?",
                            (self.clock(), key))
        else:
            self.db.execute("DELETE FROM v2_traffic WHERE key=?", (key,))

    def check(self):
        """Trip as soon as any pair has N forwards inside the window."""
        if not self.enabled:
            return
        with self.lock:
            since = self.clock() - self.cfg.breaker_window_minutes * 60
            with self.db:
                self.db.execute("DELETE FROM v2_traffic WHERE done=1 AND at<=?", (since,))
            for number, pair in enumerate(self.cfg.pairs, 1):
                if self._count(self.hash(pair.id), " AND done=1") >= self.cfg.breaker_forwards:
                    self._trip(number)

    def _trip(self, pair_number):
        with self.lock:
            if active_trip(self.db):
                return
            # STOP as well, so that a version without this breaker stays paused.
            self.stop_file.touch(mode=0o600)
            with self.db:       # the alert is saved before any delivery attempt
                self.db.execute("INSERT INTO v2_trip VALUES (?,?,?,NULL,'pending',NULL,NULL)",
                                (secrets.token_hex(4), self.clock(), pair_number))
        log.error("sustained-traffic breaker tripped: pair=#%d; paused until "
                  "breaker-resume and start", pair_number)

    def deliver(self):
        """At most one attempt per trip, made outside the lock. Never retried."""
        with self.lock, self.db:
            row = self.db.execute("SELECT trip FROM v2_trip WHERE delivery='pending' "
                                  "AND resumed_at IS NULL").fetchone()
            if not row:
                return
            claim = "sending" if self.notifier else "no_notifier"
            if not self.db.execute(
                    "UPDATE v2_trip SET delivery=? WHERE trip=? AND delivery='pending'",
                    (claim, row[0])).rowcount:
                return
        reference = None
        if self.notifier is None:
            result = "no_notifier"
        else:
            try:
                reference = self.notifier.send(ALERT_TEXT)
                result = ("delivered" if isinstance(reference, str) and reference
                          else "uncertain")
            except NotDelivered:
                result = "not_sent"
            except Exception:       # type and text may quote a destination: not logged
                result = "uncertain"
        with self.lock, self.db:
            self.db.execute("UPDATE v2_trip SET delivery=?, ref=? WHERE trip=?",
                            (result, self.hash("alert", reference)
                             if result == "delivered" else None, row[0]))
        if result != "delivered":
            log.error("breaker alert not confirmed (%s); relay stays paused", result)

    def acknowledge(self, body, stamp, signature):
        """Record a thumbs-up on the active alert. Changes nothing else."""
        operator = self.cfg.breaker_operator
        if not (self.ack_secret and operator and isinstance(body, bytes) and len(body) <= 4096
                and isinstance(stamp, str) and stamp.isascii() and stamp.isdigit()
                and len(stamp) <= 12 and isinstance(signature, str)
                and abs(self.clock() - int(stamp)) <= ACK_MAX_AGE):
            return "rejected"
        if not hmac.compare_digest(ack_signature(self.ack_secret, stamp, body).encode(),
                                   signature.encode("utf-8", "replace")):
            return "rejected"
        try:
            event = json.loads(body)
            if set(event) != ACK_FIELDS or not all(isinstance(v, str) for v in event.values()):
                return "rejected"
            wanted = (event["type"] == "reaction" and event["action"] == "added"
                      and THUMBS_UP.fullmatch(event["emoji"])
                      and hmac.compare_digest(event["from"].encode(), operator.encode())
                      and event["message_ref"])
            reference = self.hash("alert", event["message_ref"]) if wanted else None
        except (ValueError, TypeError, RecursionError):
            return "rejected"
        if not reference:
            return "rejected"
        with self.lock, self.db:
            row = self.db.execute("SELECT trip, ref, acked_at FROM v2_trip "
                                  "WHERE resumed_at IS NULL").fetchone()
            if not row or row[1] != reference:
                return "rejected"
            if row[2] is not None:
                return "duplicate"
            self.db.execute("UPDATE v2_trip SET acked_at=? WHERE trip=?", (self.clock(), row[0]))
        return "acknowledged"
