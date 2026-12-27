"""Optional breaker alert and acknowledgement notice, with separate send slots.

Each type has one extra send a minute on top of the pair and account caps.
Neither uses an ordinary slot or starts the relay.

A manual STOP, used slot, cooldown, unknown link or old trip is a reason
not to send. No deferred notices, alternate account, retry or replay.
"""
import logging
import os
import urllib.error

from .breaker import ALERT_TEXT, THUMBS_UP

log = logging.getLogger("relay")

REVIEW_ALERT = ("The relay paused after unusually heavy traffic. Thumbs-up this message "
                "to ask for a safety check. This won't automatically restart the relay "
                "or resend anything. If you don't hear back, ask for a check in the app.")
NOTICE_TEXT = ("[WhatsApp relay] Trip {trip}: thumbs-up recorded on the pause alert. "
               "The relay is still paused. Safety review requested.")


def recover(relay):
    # v2_alert_quota marks which v2_quota rows are alerts, for as long as they exist.
    # Count an interrupted alert for a full window after startup. Do not resend.
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_alert_quota (key TEXT PRIMARY KEY)")
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_ack_notice (trip TEXT PRIMARY KEY, "
                     "delivery TEXT NOT NULL, quota_key TEXT NOT NULL UNIQUE)")
    relay.db.execute("UPDATE v2_quota SET at=? WHERE done=0 AND (key IN "
                     "(SELECT key FROM v2_alert_quota) OR key IN "
                     "(SELECT quota_key FROM v2_ack_notice))", (relay.clock(),))
    relay.db.execute("UPDATE v2_ack_notice SET delivery='uncertain' WHERE delivery='sending'")
    relay.db.execute("DELETE FROM v2_alert_quota WHERE key NOT IN "
                     "(SELECT key FROM v2_quota)")


def _slot_used(relay, pair, jid, now, *, ack=False):
    """True if this pair or sending account used the same kind of slot."""
    keys = "SELECT quota_key FROM v2_ack_notice" if ack else "SELECT key FROM v2_alert_quota"
    return relay.db.execute(
        f"SELECT 1 FROM v2_quota WHERE key IN ({keys}) "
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
            text = REVIEW_ALERT if relay.cfg.breaker_ack_endpoint else ALERT_TEXT
            sent_id = relay.gowa.send_text(end.chat, text, key, device_id=end.device_id)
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


def _send_ack_notice(relay, trip, end, key, sent_at):
    """Finish the synchronous, already recorded attempt; never replay on startup."""
    from .core import _never_reached, _provider_throttle

    result = "blocked"
    posting = False
    try:
        connected = relay.gowa.ready_for(end)
        with relay.lock:
            permitted = (connected and _permit(relay, trip) and not _cooling(relay)
                         and relay.clock() - sent_at <= relay.cfg.max_message_age_seconds
                         and relay.db.execute("SELECT 1 FROM v2_trip WHERE trip=? "
                                              "AND resumed_at IS NULL", (trip,)).fetchone())
        if permitted:
            posting = True
            ref = relay.gowa.send_text(end.chat, NOTICE_TEXT.format(trip=trip), key,
                                       device_id=end.device_id)
            result = ("accepted" if isinstance(ref, str) and 0 < len(ref) <= 256
                      and "\0" not in ref else "uncertain")
    except Exception as exc:
        throttle = _provider_throttle(exc)
        if throttle:
            code, retry_after, unsent = throttle
            relay._cool(end.account_jid, code, retry_after)
            result = "not_sent" if not posting or unsent else "uncertain"
        elif posting:
            refused = isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500
            result = "not_sent" if _never_reached(exc) or refused else "uncertain"
    with relay.lock, relay.db:
        relay._settle(key, "sent" if result == "accepted" else result)
        relay.db.execute("UPDATE v2_ack_notice SET delivery=? WHERE trip=?", (result, trip))
    return f"ack_notice_{result}"


def ack_notice_status(db, trip):
    """Read-only, including for databases from before acknowledgement notices."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_ack_notice'").fetchone():
        return None
    row = db.execute("SELECT delivery FROM v2_ack_notice WHERE trip=?", (trip,)).fetchone()
    return row[0] if row else None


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
        now = relay.clock()
        # Claim against the live trip, atomically with the one-shot notice record.
        # An external operator can clear the latch before this write, not during it.
        if not relay.db.execute("UPDATE v2_trip SET acked_at=? WHERE trip=? AND "
                                "resumed_at IS NULL AND acked_at IS NULL",
                                (now, trip)).rowcount:
            return "alert_reaction_ignored"
        if relay.cfg.breaker_ack_endpoint != dst:
            return "alert_acknowledged"
        key = relay._hash("same-chat-ack-quota", trip)
        allowed = (relay.gowa is not None and _permit(relay, trip) and not _cooling(relay)
                   and not _slot_used(relay, pair, dst.account_jid, now, ack=True))
        relay.db.execute("INSERT INTO v2_ack_notice VALUES (?,?,?)",
                         (trip, "sending" if allowed else "blocked", key))
        if not allowed:
            return "ack_notice_blocked"
        relay.db.execute("INSERT INTO v2_quota VALUES (?,?,?,?,1,0)",
                         (key, now, relay._hash(pair.id), relay._hash("account", dst.account_jid)))
    return _send_ack_notice(relay, trip, dst, key, sent_at)
