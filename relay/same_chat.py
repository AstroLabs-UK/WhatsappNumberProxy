"""Optional breaker-only notification, with its own send slot.

The slot is one extra send a minute on top of the pair and account caps. Only
the alert can use it, and the alert never uses an ordinary slot.

A manual STOP, used alert slot, cooldown, unknown link or old trip is a reason
not to send. No deferred notices, alternate account, retry or replay.
"""
import logging
import os
import urllib.error

from .breaker import ALERT_TEXT, THUMBS_UP

log = logging.getLogger("relay")


def recover(relay):
    # v2_alert_quota marks which v2_quota rows are alerts, for as long as they exist.
    # Count an interrupted alert for a full window after startup. Do not resend.
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_alert_quota (key TEXT PRIMARY KEY)")
    relay.db.execute("UPDATE v2_quota SET at=? WHERE done=0 AND key IN "
                     "(SELECT key FROM v2_alert_quota)", (relay.clock(),))
    relay.db.execute("DELETE FROM v2_alert_quota WHERE key NOT IN "
                     "(SELECT key FROM v2_quota)")


def _slot_used(relay, pair, jid, now):
    """True if this pair or account had an alert in the last minute."""
    return relay.db.execute(
        "SELECT 1 FROM v2_quota WHERE key IN (SELECT key FROM v2_alert_quota) "
        "AND (pair=? OR account=?) AND (done=0 OR at>?)",
        (relay._hash(pair.id), relay._hash("account", jid), now - 60)).fetchone() is not None


def _permit(relay, trip):
    """Only the STOP this process just created, and never an independent hold."""
    marker = relay.breaker.local_stop
    if not marker or marker[0] != trip or relay._held() or relay.cfg.dry_run:
        return False
    try:
        with relay.stop_file.open(encoding="ascii") as stop:
            stat = os.fstat(stop.fileno())
            return ((stat.st_ino, stat.st_mtime_ns) == marker[1:]
                    and stop.read(64) == trip)
    except (OSError, ValueError):
        return False


def _cooling(relay):
    return any(relay._cooling(jid) for jid in relay.cfg.accounts.values())


def _ref(relay, end, message_id):
    return relay._hash("same-chat-alert", end.device_id, end.account_jid, end.chat, message_id)


def deliver(relay):
    from .core import _never_reached, _provider_throttle

    end = relay.cfg.breaker_alert_endpoint
    pair = relay.cfg.routes[(end.device_id, end.chat)][0]
    with relay.lock, relay.db:
        row = relay.db.execute("SELECT trip FROM v2_trip WHERE resumed_at IS NULL "
                               "AND delivery='pending'").fetchone()
        if not row:
            return
        trip, = row
        key = relay._hash("same-chat-alert-quota", trip)
        now = relay.clock()
        allowed = (relay.gowa is not None and _permit(relay, trip) and not _cooling(relay)
                   and not _slot_used(relay, pair, end.account_jid, now))
        if not allowed:
            relay.db.execute("UPDATE v2_trip SET delivery='blocked' WHERE trip=?", (trip,))
            log.warning("breaker alert not sent: local guard or alert slot used")
            return
        relay.db.execute("UPDATE v2_trip SET delivery='sending' WHERE trip=?", (trip,))
        relay.db.execute("INSERT INTO v2_alert_quota VALUES (?)", (key,))
        relay.db.execute("INSERT INTO v2_quota VALUES (?,?,?,?,1,0)",
                         (key, now, relay._hash(pair.id), relay._hash("account", end.account_jid)))
    result, reference = "blocked", None
    try:
        connected = relay.gowa.ready_for(end)
    except Exception:
        connected = False
    with relay.lock:
        permitted = connected and _permit(relay, trip) and not _cooling(relay)
    if permitted:
        try:
            sent_id = relay.gowa.send_text(end.chat, ALERT_TEXT, key, device_id=end.device_id)
            if isinstance(sent_id, str) and 0 < len(sent_id) <= 256 and "\0" not in sent_id:
                result, reference = "accepted", _ref(relay, end, sent_id)
            else:
                result = "uncertain"
        except Exception as exc:
            throttle = _provider_throttle(exc)
            if throttle:
                code, retry_after, unsent = throttle
                relay._cool(end.account_jid, code, retry_after)
                result = "not_sent" if unsent else "uncertain"
            elif _never_reached(exc) or (isinstance(exc, urllib.error.HTTPError)
                                          and 400 <= exc.code < 500):
                result = "not_sent"
            else:
                result = "uncertain"
    with relay.lock, relay.db:
        relay._settle(key, "sent" if result == "accepted" else result)
        relay.db.execute("DELETE FROM v2_alert_quota WHERE key=? AND key NOT IN "
                         "(SELECT key FROM v2_quota)", (key,))
        relay.db.execute("UPDATE v2_trip SET delivery=?, ref=? WHERE trip=?",
                         (result, reference, trip))
    if result != "accepted":
        log.warning("breaker alert not confirmed (%s); relay stays paused", result)


def acknowledge(relay, payload, msg_id, sent_at, pair, src, dst):
    """Called only after GOWA signature and the existing `_accept` route checks."""
    if src != relay.cfg.breaker_alert_endpoint or relay.cfg.dry_run:
        return None
    target, emoji = payload.get("reacted_message_id"), payload.get("reaction")
    if not isinstance(target, str) or not 0 < len(target) <= 256 or "\0" in target:
        return None
    with relay.lock, relay.db:
        row = relay.db.execute("SELECT trip, at, acked_at FROM v2_trip WHERE "
                               "resumed_at IS NULL AND delivery='accepted' AND ref=?",
                               (_ref(relay, src, target),)).fetchone()
        if not row:
            return None
        trip, when, acked = row
        if (sent_at < int(when) or not isinstance(emoji, str) or len(emoji) > 4
                or not THUMBS_UP.fullmatch(emoji)):
            return "alert_reaction_ignored"
        if acked is not None:
            return "alert_ack_duplicate"
        relay.db.execute("UPDATE v2_trip SET acked_at=? WHERE trip=?", (relay.clock(), trip))
        return "alert_acknowledged"
