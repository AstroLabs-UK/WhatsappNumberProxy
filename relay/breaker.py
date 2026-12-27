"""Sustained-traffic stop: a latched pause and one alert per trip.

This module latches trips. The same-chat handler owns any opt-in quick resume.
"""
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import tempfile
from contextlib import contextmanager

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
    db.execute("CREATE TABLE IF NOT EXISTS v2_quick_resume (id INTEGER PRIMARY KEY CHECK(id=1), "
               "at REAL NOT NULL, watch_until REAL NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS v2_repeat_trip (trip TEXT PRIMARY KEY)")


@contextmanager
def stop_guard(stop_file):
    """Serialize supported operator STOP changes with quick resume, across processes."""
    with (stop_file.parent / ".stop.lock").open("a+b") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def quick_state(db):
    return db.execute("SELECT at, watch_until FROM v2_quick_resume WHERE id=1").fetchone()


def is_repeat(db, trip):
    return db.execute("SELECT 1 FROM v2_repeat_trip WHERE trip=?", (trip,)).fetchone() is not None


def active_trip(db):
    """(trip, at, pair number, delivery, acknowledged at) while latched, else None."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_trip'").fetchone():
        return None
    return db.execute("SELECT trip, at, pair, delivery, acked_at FROM v2_trip "
                      "WHERE resumed_at IS NULL").fetchone()


def describe(row):
    trip, _, pair, delivery, acked = row
    alert = {"delivered": "delivered", "accepted": "accepted by GOWA (handset delivery unverified)", "not_sent": "FAILED (not sent)",
             "uncertain": "UNKNOWN (may or may not have arrived)",
             "no_notifier": "NOT SENT (no notifier configured)",
             "blocked": "NOT SENT (guard or transport unavailable)",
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
        self.local_stop = None
        self.check()
        self.local_stop = None     # recovery may latch, but never sends a same-chat alert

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
        """Limit in-flight work without mistaking reservations for sent messages."""
        if not self.enabled:
            return False
        with self.lock:
            pair_key = self.hash(pair.id)
            if self._count(pair_key, " AND done=1") >= self.cfg.breaker_forwards:
                self._trip(self.cfg.pairs.index(pair) + 1)
                return True
            since = self.clock() - self.cfg.breaker_window_minutes * 60
            used = self.db.execute("SELECT COUNT(*) FROM v2_traffic WHERE pair=? "
                                   "AND (done=0 OR at>?)", (pair_key, since)).fetchone()[0]
            return used >= self.cfg.breaker_forwards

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
            # Keep STOP for manual stops and rollback. An alert may accompany only
            # a fresh breaker-owned STOP, never one we found already set.
            trip = secrets.token_hex(12)
            if self.cfg.breaker_alert_endpoint is not None:
                with tempfile.NamedTemporaryFile(dir=self.stop_file.parent,
                                                 mode="w", encoding="ascii") as marker:
                    marker.write(trip)
                    marker.flush()
                    os.fsync(marker.fileno())
                    mark = os.fstat(marker.fileno())
                    try:
                        # Publish the complete marker atomically without replacing a hard STOP.
                        os.link(marker.name, self.stop_file)
                        self.local_stop = (trip, mark.st_ino, mark.st_mtime_ns)
                    except FileExistsError:
                        pass
            else:
                self.stop_file.touch(mode=0o600)
            now = self.clock()
            with self.db:
                self.db.execute("INSERT INTO v2_trip VALUES (?,?,?,NULL,'pending',NULL,NULL)",
                                (trip, now, pair_number))
                watch = quick_state(self.db) if self.cfg.breaker_quick_resume_minutes else None
                if watch and now <= watch[1]:
                    self.db.execute("INSERT INTO v2_repeat_trip VALUES (?)", (trip,))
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
