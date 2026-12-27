"""Optional breaker alert and acknowledgement notice, with separate send slots.

Each notice type has its own send slot, separate from ordinary forwarding.
A repeat alert can use a separate opt-in fallback slot.

A manual STOP, used slot, cooldown, unknown link or old trip is a reason
not to send. No deferred notices, alternate account, retry or replay.
"""
import logging
import os
import sqlite3
import threading
import time
import urllib.error

from .breaker import ALERT_TEXT, THUMBS_UP, is_repeat, quick_state, stop_guard

log = logging.getLogger("relay")

REVIEW_ALERT = ("The relay paused after unusually heavy traffic. Thumbs-up this message "
                "to ask for a safety check. This won't automatically restart the relay "
                "or resend anything. If you don't hear back, ask for a check in the app.")
NOTICE_TEXT = ("[WhatsApp relay] Trip {trip}: thumbs-up recorded on the pause alert. "
               "The relay is still paused. Safety review requested.")

QUICK_ALERT = ("The relay paused after unusually heavy traffic. If that was you, thumbs-up "
               "this message to resume once if all safety checks pass. If it pauses again soon, "
               "it will stay paused for review. If it won't resume, ask for a check in the app.")
REPEAT_ALERT = ("The relay paused again after a quick resume. It will stay paused for review. "
                "A thumbs-up won't resume it. If you don't hear back, ask for a check in the app.")
REPEAT_NOTICE = ("[WhatsApp relay] Trip {trip}: relay paused again after a quick resume. "
                 "The relay is still paused. Safety review requested.")


RESUME_TEXT = "The relay has been reset. You can type again."
START_TICKET_AGE = 15
NOTICE_WAIT_SECONDS = 62


def recover(relay):
    # v2_alert_quota marks which v2_quota rows are alerts, for as long as they exist.
    # Count an interrupted alert for a full window after startup. Do not resend.
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_alert_quota (key TEXT PRIMARY KEY)")
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_ack_notice (trip TEXT PRIMARY KEY, "
                     "delivery TEXT NOT NULL, quota_key TEXT NOT NULL UNIQUE)")
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_repeat_alert_quota (key TEXT PRIMARY KEY)")
    relay.db.execute("CREATE TABLE IF NOT EXISTS v2_resume_notice (trip TEXT PRIMARY KEY, "
                     "kind TEXT NOT NULL, delivery TEXT NOT NULL, quota_key TEXT UNIQUE, "
                     "token TEXT UNIQUE, started_at REAL)")
    relay.db.execute("UPDATE v2_resume_notice SET delivery='blocked', token=NULL "
                     "WHERE delivery IN ('start_claimed','waiting')")
    relay.db.execute("UPDATE v2_resume_notice SET delivery='uncertain' WHERE delivery='sending'")
    relay.db.execute("UPDATE v2_quota SET at=? WHERE done=0 AND (key IN "
                     "(SELECT key FROM v2_alert_quota) OR key IN "
                     "(SELECT quota_key FROM v2_ack_notice) OR key IN "
                     "(SELECT quota_key FROM v2_resume_notice))", (relay.clock(),))
    relay.db.execute("UPDATE v2_ack_notice SET delivery='uncertain' WHERE delivery='sending'")
    for table in ("v2_alert_quota", "v2_repeat_alert_quota"):
        relay.db.execute(f"DELETE FROM {table} WHERE key NOT IN (SELECT key FROM v2_quota)")


def _slot_used(relay, pair, jid, now, *, kind="alert"):
    """True if this pair or sending account used the same kind of slot."""
    keys = {
        "alert": "SELECT key FROM v2_alert_quota EXCEPT SELECT key FROM v2_repeat_alert_quota",
        "repeat_alert": "SELECT key FROM v2_repeat_alert_quota",
        "ack": "SELECT quota_key FROM v2_ack_notice",
        "quick": "SELECT quota_key FROM v2_resume_notice WHERE kind='quick'",
        "manual": "SELECT quota_key FROM v2_resume_notice WHERE kind='manual'",
    }[kind]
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
        repeat = is_repeat(relay.db, trip)
        key = relay._hash("same-chat-alert-quota", trip)
        now = relay.clock()
        base_full = _slot_used(relay, pair, end.account_jid, now)
        extra = (base_full and repeat and relay.cfg.breaker_resume_updates
                 and not _slot_used(relay, pair, end.account_jid, now, kind="repeat_alert"))
        allowed = (relay.gowa is not None and _permit(relay, trip) and not _cooling(relay)
                   and (not base_full or extra))
        if not allowed:
            relay.db.execute("UPDATE v2_trip SET delivery='blocked' WHERE trip=?", (trip,))
            log.warning("breaker alert not sent: local guard or alert slot used")
            return
        relay.db.execute("UPDATE v2_trip SET delivery='sending' WHERE trip=?", (trip,))
        relay.db.execute("INSERT INTO v2_alert_quota VALUES (?)", (key,))
        if extra:
            relay.db.execute("INSERT INTO v2_repeat_alert_quota VALUES (?)", (key,))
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
            if repeat:
                text = REPEAT_ALERT
            elif relay.cfg.breaker_quick_resume_minutes:
                text = QUICK_ALERT
            else:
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
        relay.db.execute("DELETE FROM v2_repeat_alert_quota WHERE key=? AND key NOT IN "
                         "(SELECT key FROM v2_quota)", (key,))
        relay.db.execute("UPDATE v2_trip SET delivery=?, ref=? WHERE trip=?",
                         (result, reference, trip))
    if result != "accepted":
        log.warning("breaker alert not confirmed (%s); relay stays paused", result)


def _send_ack_notice(relay, trip, end, key, sent_at, *, repeat=False):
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
            text = (REPEAT_NOTICE if repeat else NOTICE_TEXT).format(trip=trip)
            ref = relay.gowa.send_text(end.chat, text, key, device_id=end.device_id)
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


def _claim_notice(relay, trip, pair, end, now):
    """Caller owns the DB transaction. The old notice slot serves both notice types."""
    key = relay._hash("same-chat-ack-quota", trip)
    allowed = (relay.gowa is not None and _permit(relay, trip) and not _cooling(relay)
               and not _slot_used(relay, pair, end.account_jid, now, kind="ack"))
    if not relay.db.execute("INSERT OR IGNORE INTO v2_ack_notice VALUES (?,?,?)",
                            (trip, "sending" if allowed else "blocked", key)).rowcount:
        return None
    if allowed:
        relay.db.execute("INSERT INTO v2_quota VALUES (?,?,?,?,1,0)",
                         (key, now, relay._hash(pair.id), relay._hash("account", end.account_jid)))
        return key
    return None


def deliver_repeat(relay):
    """Try the review slot once for a fresh repeat trip, independent of the alert slot."""
    end = relay.cfg.breaker_ack_endpoint
    if not end:
        return
    pair = relay.cfg.routes[(end.device_id, end.chat)][0]
    with relay.lock, relay.db:
        row = relay.db.execute("SELECT trip, at FROM v2_trip JOIN v2_repeat_trip USING(trip) "
                               "WHERE resumed_at IS NULL").fetchone()
        if not row:
            return
        trip, at = row
        if ack_notice_status(relay.db, trip) is not None:
            return
        # Claim only once: even a blocked or interrupted attempt isn't re-sent.
        key = _claim_notice(relay, trip, pair, end, relay.clock())
    if key:
        _send_ack_notice(relay, trip, end, key, at, repeat=True)


def resume_notice_status(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_resume_notice'").fetchone():
        return None
    return db.execute("SELECT kind, delivery FROM v2_resume_notice WHERE delivery!='awaiting_start' "
                      "ORDER BY rowid DESC LIMIT 1").fetchone()


def deliver_resume(relay, *, quick_trip=None, token=None):
    """Consume one actual resume. No startup replay and no caller-supplied message or route."""
    if not relay.cfg.breaker_resume_updates or relay.cfg.dry_run:
        return "blocked"
    kind = "quick" if quick_trip else "manual"
    with relay.lock, relay.db:
        now = relay.clock()
        if quick_trip:
            trip = quick_trip
            if not relay.db.execute("INSERT OR IGNORE INTO v2_resume_notice "
                                    "(trip,kind,delivery) VALUES (?,?,'waiting')",
                                    (trip, kind)).rowcount:
                return "blocked"
        else:
            row = relay.db.execute("SELECT trip, started_at FROM v2_resume_notice WHERE "
                                   "delivery='start_claimed' AND token=?", (token,)).fetchone()
            if not row:
                return "blocked"
            trip, started = row
            fresh = 0 <= now - started <= START_TICKET_AGE
            relay.db.execute("UPDATE v2_resume_notice SET delivery=?, token=NULL WHERE trip=?",
                             ("waiting" if fresh else "blocked", trip))
            if not fresh:
                return "blocked"
    return _send_resume(relay, trip, kind, time.monotonic() + NOTICE_WAIT_SECONDS)


def _send_resume(relay, trip, kind, deadline):
    from .core import _never_reached, _provider_throttle

    end = relay.cfg.breaker_alert_endpoint
    pair, _, dst = relay.cfg.routes[(end.device_id, end.chat)]
    key = relay._hash("same-chat-resume-quota", trip, kind)

    def readiness():  # caller holds the two locks; no sends or state changes
        row = relay.db.execute("SELECT delivery FROM v2_resume_notice WHERE trip=?", (trip,)).fetchone()
        if row != ("waiting",):
            return "canceled"
        if (relay.stop_file.exists() or relay.breaker.latched() or relay._held()
                or _cooling(relay) or not relay.gowa or time.monotonic() >= deadline):
            return "blocked"
        latest = relay.db.execute("SELECT trip, resumed_at FROM v2_trip "
                                  "ORDER BY rowid DESC LIMIT 1").fetchone()
        if not latest or latest[0] != trip or latest[1] is None:
            return "blocked"
        now = relay.clock()
        # A quick resume also drops all inbound messages timestamped in its resume second.
        if ((kind == "quick" and int(now) <= int(latest[1]))
                or relay._minute_pause(pair, dst.account_jid, now, quiet=True)):
            return "waiting"
        if _slot_used(relay, pair, end.account_jid, now, kind=kind):
            return "blocked"
        return "ready"

    def finish(result):
        if result == "waiting":
            timer = threading.Timer(1, run_again)
            timer.daemon = True
            timer.start()
        elif result != "canceled":
            with relay.db:
                relay.db.execute("UPDATE v2_resume_notice SET delivery=? WHERE trip=?",
                                 (result, trip))
            log.info("%s resume notice: %s (not retried)", kind, result)
        return "blocked" if result == "canceled" else result

    def run_again():
        try:
            _send_resume(relay, trip, kind, deadline)
        except (OSError, sqlite3.Error):
            log.warning("resume notice abandoned; state unavailable, not retrying")

    with stop_guard(relay.stop_file), relay.lock:
        result = readiness()
        if result != "ready":
            return finish(result)
    try:
        ends = {candidate.device_id: candidate for _, candidate, _ in relay.cfg.routes.values()}
        connected = (set(ends) == set(relay.cfg.accounts) and all(
            relay.gowa.ready_for(candidate) is True for candidate in ends.values()))
    except Exception:
        connected = False
    # Serialize this single bounded POST with ctl STOP and in-process latch/cooldown updates.
    with stop_guard(relay.stop_file), relay.lock:
        result = readiness()
        if not connected and result in ("ready", "waiting"):
            result = "blocked"
        if result != "ready":
            return finish(result)
        with relay.db:
            relay.db.execute("UPDATE v2_resume_notice SET delivery='sending', quota_key=? WHERE trip=?",
                             (key, trip))
            relay._reserve(key, pair, end.account_jid, relay.clock())
        try:
            ref = relay.gowa.send_text(end.chat, RESUME_TEXT, key, device_id=end.device_id)
            result = ("accepted" if isinstance(ref, str) and 0 < len(ref) <= 256
                      and "\0" not in ref else "uncertain")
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
        with relay.db:
            relay._settle(key, "sent" if result == "accepted" else result)
            return finish(result)

def _quick_ready(relay, trip, when, now):
    """Check again after the network probe, with local state serialized."""
    if not _permit(relay, trip) or _cooling(relay) or is_repeat(relay.db, trip):
        return False
    watch = quick_state(relay.db)
    if watch and now <= watch[1]:
        return False
    # Never clear the ledger while any operation is unfinished or recent delivery
    # was uncertain. Keep ordinary quota, mappings, cooldowns and dedupe intact.
    since = when - relay.cfg.breaker_window_minutes * 60
    return (not relay.db.execute("SELECT 1 FROM v2_quota WHERE done=0 LIMIT 1").fetchone()
            and not relay.db.execute("SELECT 1 FROM v2_traffic WHERE done=0 LIMIT 1").fetchone()
            and not any(relay.db.execute(f"SELECT 1 FROM {table} WHERE status='pending' OR "
                                         "(status='uncertain' AND at>=?) LIMIT 1", (since,)).fetchone()
                        for table in ("v2_seen", "v2_reaction")))


def _quick_resume(relay, trip, when, sent_at, reference):
    if not relay.gowa or not relay.cfg.breaker_quick_resume_minutes:
        return False
    with relay.lock:
        if not _quick_ready(relay, trip, when, relay.clock()):
            return False
    try:
        # Probe every configured linked device: the breaker pauses the whole relay.
        ends = {end.device_id: end for _, end, _ in relay.cfg.routes.values()}
        if set(ends) != set(relay.cfg.accounts) or not all(
                relay.gowa.ready_for(end) is True for end in ends.values()):
            return False
        with stop_guard(relay.stop_file), relay.lock:
            with relay.db:
                relay.db.execute("BEGIN IMMEDIATE")
                now = relay.clock()
                if not (-60 <= now - sent_at <= relay.cfg.max_message_age_seconds
                        and _quick_ready(relay, trip, when, now)):
                    return False
                if not relay.db.execute("UPDATE v2_trip SET acked_at=?, resumed_at=? WHERE trip=? "
                                        "AND resumed_at IS NULL AND acked_at IS NULL "
                                        "AND delivery='accepted' AND ref=?",
                                        (now, now, trip, reference)).rowcount:
                    return False
                relay.db.execute("DELETE FROM v2_traffic")
                relay.db.execute("INSERT OR REPLACE INTO v2_quick_resume VALUES (1,?,?)",
                                 (now, now + relay.cfg.breaker_quick_resume_minutes * 60))
            # Commit before removing only this breaker-owned marker. A crash or
            # file failure here leaves STOP in place; it cannot silently unpause.
            if not _permit(relay, trip):
                return False
            relay.stop_file.unlink()
            relay.breaker.local_stop = None
            if relay.cfg.breaker_quick_resume_clears_minute:
                relay.clear_minute()    # still locked: nothing has sent since the resume
    except (OSError, sqlite3.Error):
        log.warning("quick resume could not finish; inspect relay status")
        return False
    except Exception:
        # Readiness failed / unknown. Do not infer the provider is available.
        return False
    log.info("breaker quick resume completed; repeat-trip review window active")
    return True


def acknowledge(relay, payload, msg_id, sent_at, pair, src, dst):
    """Called only after GOWA signature and the existing `_accept` route checks."""
    if src != relay.cfg.breaker_alert_endpoint or relay.cfg.dry_run:
        return None
    target, emoji = payload.get("reacted_message_id"), payload.get("reaction")
    if not isinstance(target, str) or not 0 < len(target) <= 256 or "\0" in target:
        return None
    reference = _ref(relay, src, target)
    with relay.lock:
        active_only = "" if relay.cfg.breaker_quick_resume_minutes else "AND resumed_at IS NULL"
        row = relay.db.execute("SELECT trip, at, acked_at, resumed_at FROM v2_trip WHERE "
                               f"delivery='accepted' AND ref=? {active_only} "
                               "ORDER BY at DESC LIMIT 1", (reference,)).fetchone()
        if not row:
            return None
        trip, when, acked, resumed = row
        if (resumed is not None or sent_at < int(when) or not isinstance(emoji, str)
                or len(emoji) > 4 or not THUMBS_UP.fullmatch(emoji)):
            return "alert_reaction_ignored"
        if acked is not None:
            return "alert_ack_duplicate"
    if _quick_resume(relay, trip, when, sent_at, reference):
        if relay.cfg.breaker_resume_updates:
            try:
                deliver_resume(relay, quick_trip=trip)
            except (OSError, sqlite3.Error):
                log.warning("quick-resume notice not confirmed; not retrying")
        return "alert_quick_resumed"
    with relay.lock, relay.db:
        now = relay.clock()
        if not (-60 <= now - sent_at <= relay.cfg.max_message_age_seconds):
            return "alert_reaction_ignored"
        if not relay.db.execute("UPDATE v2_trip SET acked_at=? WHERE trip=? AND "
                                "resumed_at IS NULL AND acked_at IS NULL",
                                (now, trip)).rowcount:
            return "alert_reaction_ignored"
        if is_repeat(relay.db, trip) or relay.cfg.breaker_ack_endpoint != dst:
            return "alert_acknowledged"
        key = _claim_notice(relay, trip, pair, dst, now)
        if not key:
            return "ack_notice_blocked"
    return _send_ack_notice(relay, trip, dst, key, sent_at)
