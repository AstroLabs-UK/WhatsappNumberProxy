"""Decides what may be forwarded. Ordinary traffic is copied, never interpreted.
The opt-in third-party path handles a fixed dialogue with no AI or commands.
Nothing here logs a body, a phone number or a message ID."""
import hashlib
import hmac
import json
import logging
import os
import socket
import sqlite3
import tempfile
import threading
import time
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

from . import media, same_chat
from .groupchat import GroupMentions
from .intake import MessageTaking
from .typing_mirror import TypingMirror
from .breaker import Breaker, quick_state

log = logging.getLogger("relay")

# Fields GOWA v10.9.0 may attach to a plain text message.
TEXT_FIELDS = {
    "id", "chat_id", "chat_lid", "from", "from_lid", "timestamp", "is_from_me",
    "body", "sender_display_name", "from_name", "is_business", "verified_name",
    "verified_level", "replied_to_id", "quoted_body", "replied_to_sender",
    "replied_to_sender_lid", "mentions", "mentions_lid", "mentioned_jids",
    "mentions_everyone", "group_mentions",
    "forwarded", "forwarding_score", "expiration",
}
MEDIA_KEYS = ("image", "video", "audio", "document", "sticker")
MEDIA_EXTRA = {"media_info", "album_id"}

MAX_TEXT = 4000
ECHO_WINDOW = 120
ECHO_MIN_LENGTH = 20
REPEAT_WINDOW = 600
REPEAT_LIMIT = 3
ATTEMPTS = 3
BACKOFF = 0.5
# Live and dry-run history are counted separately, so simulation never uses live quota.
LIVE = "status IN ('pending','sent','uncertain')"
SIMULATED = "status='dry_run'"
SCHEMA = 2
QUOTA_HORIZON = 3600        # longest rolling window any supported version counts
BACKOFF_FIRST = 60          # provider pause without Retry-After; doubles up to the cap
BACKOFF_CAP = 900
RETRY_AFTER_CAP = 86_400


class Halted(Exception):
    """STOP appeared before this step."""


class NotSent(Exception):
    """GOWA definitely did not send."""


class Throttled(Exception):
    """The provider throttled this account. unsent is False when delivery is unknown."""
    def __init__(self, unsent=True):
        super().__init__()
        self.unsent = unsent


def _provider_throttle(exc):
    """(code, retry_after, unsent) for GOWA v10.9.0 throttle replies, else None.
    Only fixed codes are returned: response text is never logged."""
    if not isinstance(exc, urllib.error.HTTPError):
        return None
    try:
        body = exc.read(4096)
    except Exception:
        body = b""
    if exc.code == 429:
        try:
            code = json.loads(body).get("code")
        except (ValueError, AttributeError):
            code = None
        if code not in ("SEND_PACING_LIMITED", "WA_REACHOUT_TIMELOCK"):
            code = "HTTP_429"
        after = (exc.headers.get("Retry-After", "") if exc.headers else "").strip()
        after = int(after) if after.isascii() and after.isdigit() else None
        return code, after, True
    if exc.code >= 500 and (b"server returned error 429" in body or b"rate-overlimit" in body):
        return "WHATSAPP_429", None, False
    return None


def _utc(stamp):
    """Rounded up, so the printed time is never before the pause is over."""
    return datetime.fromtimestamp(int(stamp) + (stamp % 1 > 0), timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _never_reached(exc):
    """True only when the connection was never made, so a retry cannot duplicate."""
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def settled_at(db, max_age):
    """When all history that another version or config could miss has expired:
    rolling quota and echo (an hour), dedupe (message freshness) and provider pauses."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    until = 0.0
    for table in ("v2_seen", "v2_reaction", "seen", "reaction_seen"):
        if table not in tables:
            continue
        newest, counted = db.execute(
            f"SELECT MAX(at), MAX(CASE WHEN status IN ('pending','sent','uncertain','dry_run') "
            f"THEN at END) FROM {table}").fetchone()
        if newest is not None:
            until = max(until, newest + max_age + 60)
        if counted is not None:
            until = max(until, counted + QUOTA_HORIZON)
    if "v2_quota" in tables:
        value = db.execute("SELECT MAX(at) FROM v2_quota WHERE live=1").fetchone()[0]
        if value is not None:
            until = max(until, value + QUOTA_HORIZON)
    if "v2_intake_attempt" in tables:
        value = db.execute("SELECT MAX(at) FROM v2_intake_attempt").fetchone()[0]
        if value is not None:
            until = max(until, value + QUOTA_HORIZON)
    if "v2_group_note" in tables:
        value = db.execute("SELECT MAX(at) FROM v2_group_note").fetchone()[0]
        if value is not None:
            until = max(until, value + QUOTA_HORIZON)
    for table, column in (("v2_cooldown", "until"), ("v2_meta", "value")):
        if table not in tables:
            continue
        where = " WHERE name='hold_until'" if table == "v2_meta" else ""
        value = db.execute(f"SELECT MAX(CAST({column} AS REAL)) FROM {table}{where}").fetchone()[0]
        if value is not None:
            until = max(until, value)
    return until


class Relay:
    def __init__(self, cfg, data_dir, hash_key, send, clock=time.time, gowa=None,
                 sleep=time.sleep, notifier=None, ack_secret=None):
        """send(jid, text, key) is used for text when no Gowa client is given."""
        self.cfg, self.send, self.clock, self.sleep = cfg, send, clock, sleep
        self.gowa = gowa
        self.key = hash_key.encode()
        self.stop_file = Path(data_dir) / "STOP"
        self.media_dir = Path(data_dir) / "tmp_media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        for leftover in self.media_dir.glob("m_*"):     # from a crash mid-transfer
            leftover.unlink(missing_ok=True)
        self.lock = threading.RLock()
        self.reaction_lock = threading.Lock()
        self.media_slots = threading.BoundedSemaphore(2)
        self.db = sqlite3.connect(Path(data_dir) / "state.db", check_same_thread=False)
        self.db.execute("PRAGMA synchronous=FULL")
        # New table names: the previous release's tables stay intact for rollback.
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS v2_seen (msg TEXT PRIMARY KEY, at REAL, "
                "pair TEXT, src TEXT, dest TEXT, text TEXT, status TEXT)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS v2_map (scope TEXT, msg TEXT, other TEXT, "
                "ours INTEGER, at REAL, PRIMARY KEY (scope, msg))")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS v2_reaction (key TEXT PRIMARY KEY, at REAL, "
                "target TEXT, sent_at REAL, status TEXT)")
            # One row per reserved send: feeds the per_minute pair and account caps.
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS v2_quota (key TEXT PRIMARY KEY, at REAL, "
                "pair TEXT, account TEXT, live INTEGER, done INTEGER)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS v2_cooldown (account TEXT PRIMARY KEY, "
                "until REAL, strikes INTEGER)")
            same_chat.recover(self)
            self.db.execute("UPDATE v2_quota SET done=1 WHERE done=0")
            unfinished = sum(self.db.execute(
                f"UPDATE {t} SET status='uncertain' WHERE status='pending'").rowcount
                for t in ("v2_seen", "v2_reaction"))
        if unfinished:
            log.warning("%d send(s) interrupted earlier are uncertain; not replayed", unfinished)
        self.paused = set()         # pairs whose local pause has been logged
        # Set only by a completed quick resume that opted in. Kept in memory, so a
        # restart goes back to counting every send from the last minute.
        self.cleared_keys, self.cleared_at = frozenset(), 0.0
        self.hold_until = self._guard_transition()
        self._backfill_quota()
        self.breaker = Breaker(cfg, self.db, self.lock, clock, self._hash, self.stop_file,
                               notifier, ack_secret, hash_key)
        self.typing = TypingMirror(self) if cfg.typing_route and not cfg.dry_run and gowa else None
        self.intake = (MessageTaking(self) if cfg.intake_route and not cfg.dry_run
                       and gowa is not None else None)
        self.groups = (GroupMentions(self) if cfg.group_route and not cfg.dry_run
                       and gowa is not None else None)
        self._deliver_alert()

    def _deliver_alert(self):
        if self.cfg.breaker_alert_endpoint is not None:
            same_chat.deliver_repeat(self)
            same_chat.deliver(self)
        else:
            self.breaker.deliver()

    # -- helpers ---------------------------------------------------------
    def _hash(self, *parts):
        return hmac.new(self.key, "\0".join(parts).encode("utf-8", "surrogatepass"),
                        hashlib.sha256).hexdigest()

    def _scope(self, pair, src, dst):
        return self._hash("scope", pair.id, src.account_jid, src.chat,
                          dst.account_jid, dst.chat)

    def _purge(self, now):
        ttl = self.cfg.id_map_ttl_seconds
        keep = max(ttl, self.cfg.max_message_age_seconds + 60, 3600)
        with self.db:
            self.db.execute("DELETE FROM v2_map WHERE at < ?", (now - ttl,))
            self.db.execute("DELETE FROM v2_seen WHERE at < ?", (now - keep,))
            self.db.execute("DELETE FROM v2_reaction WHERE at < ?", (now - keep,))
            self.db.execute("DELETE FROM v2_quota WHERE done=1 AND at < ?", (now - 3600,))
            # Strikes are kept a while after a pause so repeated throttles back off further.
            self.db.execute("DELETE FROM v2_cooldown WHERE until < ?", (now - 3600,))

    def _old_table(self, name):
        return self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    def _lookup(self, pair, src, dst, msg_id):
        """The counterpart, on dst, of message msg_id seen on src. None if unknown."""
        with self.lock:
            now = self.clock()
            self._purge(now)
            row = self.db.execute(
                "SELECT other FROM v2_map WHERE scope=? AND msg=?",
                (self._scope(pair, src, dst), self._hash(msg_id))).fetchone()
            if not row and self.cfg.legacy and self._old_table("idmap"):
                row = self.db.execute(
                    "SELECT fwd_id FROM idmap WHERE src_hash=? AND at>=?",
                    (self._hash(msg_id, src.chat), now - self.cfg.id_map_ttl_seconds)).fetchone()
        return row[0] if row else None

    def _remember(self, pair, src, dst, src_id, dst_id):
        now = self.clock()
        with self.lock, self.db:
            for scope, msg, other, ours in (
                    (self._scope(pair, src, dst), src_id, dst_id, 0),
                    (self._scope(pair, dst, src), dst_id, src_id, 1)):
                self.db.execute("INSERT OR REPLACE INTO v2_map VALUES (?,?,?,?,?)",
                                (scope, self._hash(msg), other, ours, now))

    # -- state transitions -----------------------------------------------
    def _guard_transition(self):
        """Fail closed when unexpired state cannot be applied to this configuration."""
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS v2_meta (name TEXT PRIMARY KEY, value TEXT)")
        meta = dict(self.db.execute("SELECT name, value FROM v2_meta"))
        if int(meta.get("schema", SCHEMA)) > SCHEMA:
            raise RuntimeError("state.db was written by a newer version; refusing to start")
        fingerprint = self._hash("fingerprint")
        routes = {self._scope(pair, src, dst) for pair, src, dst in self.cfg.routes.values()}
        now = self.clock()
        reason = None
        if meta.get("key", fingerprint) != fingerprint:
            reason = "WEBHOOK_SECRET changed"
        elif set(json.loads(meta.get("routes", "[]"))) - routes:
            reason = "a pair or endpoint was changed or removed"
        elif not self.cfg.legacy and self._old_table("seen") and self.db.execute(
                "SELECT 1 FROM seen WHERE at>?", (now - QUOTA_HORIZON,)).fetchone():
            reason = "one-pair history cannot be applied to the accounts/pairs format"
        hold = float(meta.get("hold_until", 0))
        if reason:
            settled = settled_at(self.db, self.cfg.max_message_age_seconds)
            if settled > now:
                hold = max(hold, settled)
                self.stop_file.touch(mode=0o600)
                log.error("unsafe transition (%s): STOP engaged, hold_ends=%s", reason, _utc(hold))
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO v2_meta VALUES (?,?)", [
                ("schema", str(SCHEMA)), ("key", fingerprint),
                ("routes", json.dumps(sorted(routes))), ("hold_until", str(hold))])
        return hold

    def _backfill_quota(self):
        """Sends recorded without a ledger row (earlier patch) still use per_minute quota."""
        with self.db:
            for pair, _, dst in self.cfg.routes.values():
                self.db.execute(
                    "INSERT OR IGNORE INTO v2_quota SELECT msg, at, pair, ?, 1, 1 FROM v2_seen "
                    f"WHERE {LIVE} AND dest=? AND at>?",
                    (self._hash("account", dst.account_jid),
                     self._hash("end", pair.id, dst.account_jid, dst.chat), self.clock() - 60))

    def _previous(self, where, *args):
        """Send times in the original release's table (one-pair configs only). It is
        read on every start, so history written during a rollback counts too."""
        if not self.cfg.legacy or self.cfg.dry_run or not self._old_table("seen"):
            return []
        return [row[0] for row in self.db.execute(
            f"SELECT at FROM seen WHERE {LIVE} AND {where}", args)]

    def _held(self):
        if self.clock() < self.hold_until:
            log.warning("transition hold: not forwarded, hold_ends=%s", _utc(self.hold_until))
            return True
        return False

    # -- limits ----------------------------------------------------------
    def _account_no(self, jid):
        return list(self.cfg.accounts.values()).index(jid) + 1

    def _cooling(self, jid):
        """End time of a provider pause on this account, or None."""
        with self.lock:
            row = self.db.execute("SELECT until FROM v2_cooldown WHERE account=?",
                                  (self._hash("account", jid),)).fetchone()
        return row[0] if row and row[0] > self.clock() else None

    def _cool(self, jid, code, retry_after):
        account, now = self._hash("account", jid), self.clock()
        with self.lock, self.db:
            row = self.db.execute("SELECT until, strikes FROM v2_cooldown WHERE account=?",
                                  (account,)).fetchone()
            until, strikes = row or (0, 0)
            strikes += 1
            wait = (min(max(retry_after, 1), RETRY_AFTER_CAP) if retry_after is not None
                    else min(BACKOFF_FIRST * 2 ** min(strikes - 1, 10), BACKOFF_CAP))
            until = max(until, now + wait)
            self.db.execute("INSERT OR REPLACE INTO v2_cooldown VALUES (?,?,?)",
                            (account, until, strikes))
            if self.intake and self.intake.assistant.account_jid == jid:
                self.intake.invalidate(until)
        log.warning("provider throttle: account=#%d code=%s pause_ends=%s",
                    self._account_no(jid), code, _utc(until))

    def _recovered(self, jid):
        with self.lock, self.db:
            self.db.execute("DELETE FROM v2_cooldown WHERE account=? AND until<=?",
                            (self._hash("account", jid), self.clock()))

    def _counted(self):
        return SIMULATED if self.cfg.dry_run else LIVE

    def _minute_pause(self, pair, jid, now, *, quiet=False):
        """per_minute mode: True if the pair cap or the sending account's budget is used."""
        number = self.cfg.pairs.index(pair) + 1
        full = []
        for scope, value, cap in (
                ("pair", self._hash(pair.id), self.cfg.max_per_minute),
                ("account", self._hash("account", jid), self.cfg.account_max_per_minute)):
            # An unfinished send stays counted however long it takes.
            times = sorted(at if done else now for key, at, done in self.db.execute(
                f"SELECT key, at, done FROM v2_quota WHERE {scope}=? AND live=? "
                "AND (done=0 OR at>?) "
                # Breaker notices have separate slots (same_chat).
                "AND key NOT IN (SELECT key FROM v2_alert_quota) "
                "AND NOT EXISTS (SELECT 1 FROM v2_ack_notice WHERE quota_key=v2_quota.key) "
                "AND NOT EXISTS (SELECT 1 FROM v2_resume_notice WHERE quota_key=v2_quota.key)",
                (value, int(not self.cfg.dry_run), now - 60))
                if key not in self.cleared_keys)
            times = sorted(times + self._previous("at>?", max(now - 60, self.cleared_at)))
            if len(times) >= cap:
                full.append((times[len(times) - cap] + 60, scope))
        if quiet:
            return bool(full)
        if full:
            until, scope = max(full)
            self.paused.add(number)
            log.warning("local limit%s: scope=%s pair=#%d account=#%d pause_ends=%s; "
                        "not queued", " (dry run)" if self.cfg.dry_run else "", scope,
                        number, self._account_no(jid), _utc(until))
            return True
        if number in self.paused:
            self.paused.discard(number)
            log.info("local pause over: pair=#%d", number)
        return False

    def clear_minute(self):
        """Stop counting finished sends toward the ordinary per-minute caps. Rows stay
        for the hour, and alert and notice slots are tracked separately. Holds lock."""
        self.cleared_keys = frozenset(
            row[0] for row in self.db.execute("SELECT key FROM v2_quota WHERE done=1"))
        self.cleared_at = self.clock()

    def _reserve(self, key, pair, jid, now):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO v2_quota VALUES (?,?,?,?,?,?)",
                (key, now, self._hash(pair.id), self._hash("account", jid),
                 int(not self.cfg.dry_run), int(self.cfg.dry_run)))

    def _settle(self, key, status):
        """Keep quota for what was or may have been sent; give it back otherwise."""
        if status in ("sent", "uncertain"):
            self.db.execute("UPDATE v2_quota SET at=?, done=1 WHERE key=?", (self.clock(), key))
        else:
            self.db.execute("DELETE FROM v2_quota WHERE key=?", (key,))

    # -- requests --------------------------------------------------------
    def _call(self, fn, jid):
        """Run one GOWA request with bounded backoff for requests that never arrived."""
        for attempt in range(ATTEMPTS):
            if self.stop_file.exists() or self.breaker.latched():
                raise Halted
            if self._cooling(jid):
                raise Throttled
            try:
                return fn()
            except Exception as exc:
                throttle = _provider_throttle(exc)
                if throttle:
                    code, retry_after, unsent = throttle
                    self._cool(jid, code, retry_after)
                    raise Throttled(unsent) from None
                if isinstance(exc, urllib.error.HTTPError) and 400 <= exc.code < 500:
                    raise NotSent from None
                if not _never_reached(exc):
                    raise
                if attempt == ATTEMPTS - 1:
                    raise NotSent from None
                self.sleep(BACKOFF * 2 ** attempt)

    # -- inbound ---------------------------------------------------------
    def _accept(self, event):
        """Bind an event to exactly one account, chat and pair. No fallbacks."""
        c = self.cfg
        device = event.get("device_id")
        if not isinstance(device, str) or device not in c.accounts \
                or event.get("device_jid") != c.accounts[device]:
            return "wrong_device"
        p = event.get("payload")
        if not isinstance(p, dict) or p.get("is_from_me") is not False:
            return "own_or_malformed"
        chat = p.get("chat_id")
        if not isinstance(chat, str) or chat != p.get("from") or (device, chat) not in c.routes:
            return "chat_not_allowed"
        msg_id = p.get("id")
        if not isinstance(msg_id, str) or not 0 < len(msg_id) <= 256:
            return "no_id"
        try:
            sent_at = datetime.fromisoformat(p["timestamp"])
            if sent_at.tzinfo is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return "bad_timestamp"
        if not -60 <= self.clock() - sent_at.timestamp() <= c.max_message_age_seconds:
            return "stale"
        return (p, msg_id, sent_at.timestamp(), *c.routes[(device, chat)])

    def handle(self, event):
        """Process one verified webhook event and return a short outcome code."""
        if not isinstance(event, dict):
            return "not_a_message"
        name = event.get("event")
        if name == "chat_presence":
            return self.typing.handle(event) if self.typing else "typing_disabled"
        if name == "message.reaction":
            if not (self.cfg.forward_reactions or self.cfg.breaker_alert_endpoint):
                return "reactions_disabled"
        elif name != "message":
            return "not_a_message"
        accepted = self._accept(event)
        if isinstance(accepted, str):
            if accepted == "chat_not_allowed" and name == "message":
                # A group chat is never one-to-one: the opt-in paths decide.
                if self.groups:
                    outcome = self.groups.handle(event)
                    if outcome != "group_ignored":
                        return outcome
                if self.intake:
                    return self.intake.handle(event)
            return accepted
        try:
            if name == "message.reaction":
                with self.reaction_lock:
                    outcome = same_chat.acknowledge(self, *accepted)
                    if outcome is not None:
                        return outcome
                    if not self.cfg.forward_reactions:
                        return "reactions_disabled"
                    return self._reaction(*accepted)
            return self._message(*accepted)
        finally:
            self._deliver_alert()

    def _classify(self, p):
        """Returns (kind, text_or_caption) or (None, reason)."""
        if p.get("view_once") or p.get("is_view_once"):
            return None, "view_once"
        body = p.get("body")
        present = [k for k in MEDIA_KEYS if k in p]
        if not present:
            if set(p) - TEXT_FIELDS:
                return None, "not_plain_text"
            if not isinstance(body, str) or not body.strip() or len(body) > MAX_TEXT:
                return None, "empty_or_too_long"
            return "text", body
        if not self.cfg.forward_media:
            return None, "not_plain_text"
        if p.get("expiration"):
            return None, "disappearing"
        if len(present) != 1 or set(p) - TEXT_FIELDS - MEDIA_EXTRA - set(present):
            return None, "unsupported_media"
        if body is not None and (not isinstance(body, str) or len(body) > MAX_TEXT):
            return None, "empty_or_too_long"
        kind = present[0]
        info = p.get("media_info")
        if kind == "audio" and isinstance(info, dict) and info.get("ptt") is True:
            kind = "voice"
        return kind, body if kind in ("image", "video", "document") else None

    def _message(self, p, msg_id, sent_at, pair, src, dst):
        kind, content = self._classify(p)
        if kind is None:
            return content
        info = p.get("media_info") if isinstance(p.get("media_info"), dict) else {}
        if kind == "text":
            digest, length = self._hash("text", content), len(content)
        else:
            fingerprint = info.get("file_sha256")
            digest = self._hash("media", kind, fingerprint if isinstance(fingerprint, str)
                                else msg_id)
            length = ECHO_MIN_LENGTH
        scope = self._scope(pair, src, dst)
        key = self._hash("msg", scope, msg_id)
        src_end = self._hash("end", pair.id, src.account_jid, src.chat)
        dst_end = self._hash("end", pair.id, dst.account_jid, dst.chat)
        with self.lock:
            now = self.clock()
            self._purge(now)
            if self.db.execute("SELECT 1 FROM v2_seen WHERE msg=?", (key,)).fetchone():
                return "duplicate"
            if self.cfg.legacy and self._old_table("seen") and self.db.execute(
                    "SELECT 1 FROM seen WHERE msg=?", (self._hash(msg_id, src.chat),)).fetchone():
                return "duplicate"
            if self.db.execute("SELECT 1 FROM v2_map WHERE scope=? AND msg=? AND ours=1",
                               (scope, self._hash(msg_id))).fetchone():
                return "echo"       # our own forward coming back
            # The original release hashed the bare text and chat.
            old = (self._hash(content if kind == "text" else ""), self._hash(src.chat))
            status = ("pre_resume" if self._pre_resume(sent_at)
                      else self._gate(pair, src_end, dst, digest, length, now, old))
            stored = "dry_run" if status == "pending" and self.cfg.dry_run else status
            if status == "pending":
                self._reserve(key, pair, dst.account_jid, now)
                self.breaker.reserve(key, pair)
            with self.db:
                self.db.execute("INSERT INTO v2_seen VALUES (?,?,?,?,?,?,?)",
                                (key, now, self._hash(pair.id), src_end, dst_end, digest, stored))
        if status != "pending":
            return status
        if self.stop_file.exists():
            return self._finish(key, "stopped")
        if self.cfg.dry_run:
            return "dry_run"

        reply_to = p.get("replied_to_id")
        if isinstance(reply_to, str) and reply_to:
            reply_to = self._lookup(pair, src, dst, reply_to)   # unknown: send unquoted
        else:
            reply_to = None
        try:
            if kind == "text":
                sent_id = self._send_text(dst, content, key, reply_to)
            else:
                sent_id = self._send_media(p, kind, content, info, msg_id, src, dst,
                                           key, reply_to)
        except Halted:
            log.info("STOP active: not forwarded")
            return self._finish(key, "stopped")
        except Throttled as exc:
            if not exc.unsent:
                return self._finish(key, "uncertain")
            self._finish(key, "failed")
            return "provider_throttled"
        except media.Rejected as exc:
            log.warning("media rejected (%s)", exc)
            return self._finish(key, "media_rejected")
        except NotSent:
            log.warning("not sent: GOWA unreachable or refused the request")
            return self._finish(key, "failed")
        except Exception as exc:
            log.warning("send uncertain (%s); not retrying", type(exc).__name__)
            return self._finish(key, "uncertain")

        if sent_id:
            self._remember(pair, src, dst, msg_id, sent_id)
        self._finish(key, "sent")
        self._recovered(dst.account_jid)
        if sent_id:
            self._mark_read(pair, src, msg_id)
        return "sent"

    def _send_text(self, dst, text, key, reply_to):
        if self.gowa is None:
            self._call(lambda: self.send(dst.chat, text, key), dst.account_jid)
            return None
        return self._call(lambda: self.gowa.send_text(
            dst.chat, text, key, reply_to, device_id=dst.device_id), dst.account_jid)

    def _send_media(self, p, kind, caption, info, msg_id, src, dst, key, reply_to):
        if self.gowa is None:
            raise NotSent
        size = info.get("file_length")
        if type(size) is not int or not 0 < size <= self.cfg.max_media_bytes:
            raise media.Rejected("size unknown or over the limit")
        reference = p.get("document")
        filename = info.get("file_name") or (
            reference.get("filename") if isinstance(reference, dict) else None)
        mime, family, name = media.plan(kind, info.get("mime_type"), filename)
        with self.media_slots:
            fd, tmp = tempfile.mkstemp(dir=self.media_dir, prefix="m_")
            os.close(fd)
            try:
                try:
                    stored_type = self._call(lambda: self.gowa.download_media(
                        msg_id, src.chat, tmp, self.cfg.max_media_bytes,
                        self.cfg.media_download_timeout_seconds, device_id=src.device_id),
                        src.account_jid)
                except Throttled:
                    raise Throttled(unsent=True) from None      # nothing sent yet
                except (Halted, NotSent):
                    raise
                except Exception as exc:    # nothing has been sent yet
                    raise media.Rejected(f"download failed: {type(exc).__name__}") from None
                expected = {"voice": {"audio", "ptt"}, "audio": {"audio"}}.get(kind, {kind})
                if stored_type not in expected:
                    raise media.Rejected("stored media kind differs")
                with open(tmp, "rb") as f:
                    data = f.read(self.cfg.max_media_bytes + 1)
                if not data or len(data) > self.cfg.max_media_bytes:
                    raise media.Rejected("empty or over the limit")
                media.verify(data, kind, family)
                extra = {"reply_message_id": reply_to, "device_id": dst.device_id}
                common = (dst.chat, data, name, mime, key)
                if kind == "image":
                    send = lambda: self.gowa.send_image(*common, caption=caption, **extra)
                elif kind == "video":
                    send = lambda: self.gowa.send_video(
                        *common, caption=caption, gif=info.get("gif_playback") is True, **extra)
                elif kind in ("audio", "voice"):
                    send = lambda: self.gowa.send_audio(*common, ptt=kind == "voice", **extra)
                elif kind == "document":
                    send = lambda: self.gowa.send_file(*common, caption=caption, **extra)
                else:
                    send = lambda: self.gowa.send_sticker(*common, **extra)
                return self._call(send, dst.account_jid)
            finally:
                Path(tmp).unlink(missing_ok=True)

    def _mark_read(self, pair, src, msg_id):
        """Only the message just forwarded, on the account and chat it arrived in."""
        if not (self.cfg.mark_read_on_reply and pair.mark_read) or self.cfg.dry_run \
                or self.gowa is None:
            return
        try:
            self._call(lambda: self.gowa.mark_read(msg_id, src.chat, device_id=src.device_id),
                       src.account_jid)
        except (Halted, Throttled):
            pass
        except Exception as exc:
            log.warning("mark_read failed (%s); not retrying", type(exc).__name__)

    def _reaction(self, p, event_id, sent_at, pair, src, dst):
        emoji, target = p.get("reaction"), p.get("reacted_message_id")
        if not isinstance(emoji, str) or len(emoji) > 32 \
                or not isinstance(target, str) or not target:
            return "no_match"
        scope = self._scope(pair, src, dst)
        key = self._hash("reaction", scope, event_id)
        target_key = self._hash("target", scope, target)
        with self.lock:
            now = self.clock()
            self._purge(now)
            if self.db.execute("SELECT 1 FROM v2_reaction WHERE key=?", (key,)).fetchone():
                return "duplicate"
        mapped = self._lookup(pair, src, dst, target)
        if mapped is None:
            return "no_match"
        with self.lock:
            latest = self.db.execute(
                f"SELECT MAX(sent_at) FROM v2_reaction WHERE target=? AND {self._counted()}",
                (target_key,)).fetchone()[0]
            if latest is not None and sent_at < latest:
                return "stale_reaction"     # a late redelivery must not undo a newer one
            status = ("pre_resume" if self._pre_resume(sent_at)
                      else self._reaction_gate(pair, dst, now))
            if status == "pending":
                self._reserve(key, pair, dst.account_jid, now)
                self.breaker.reserve(key, pair)
                if self.cfg.dry_run:
                    status = "dry_run"
            with self.db:
                self.db.execute("INSERT INTO v2_reaction VALUES (?,?,?,?,?)",
                                (key, now, target_key, sent_at, status))
        if status != "pending":
            return status
        outcome = None
        try:
            if self.gowa is None:
                raise NotSent
            self._call(lambda: self.gowa.react(
                mapped, dst.chat, emoji, key, device_id=dst.device_id), dst.account_jid)
            self._recovered(dst.account_jid)
            status = "sent"
        except Halted:
            status = "stopped"
        except NotSent:
            status = "failed"
        except Throttled as exc:
            status = "failed" if exc.unsent else "uncertain"
            outcome = "provider_throttled" if exc.unsent else None
        except Exception as exc:
            log.warning("reaction uncertain (%s); not retrying", type(exc).__name__)
            status = "uncertain"
        with self.lock, self.db:
            self.db.execute("UPDATE v2_reaction SET status=? WHERE key=?", (status, key))
            self._settle(key, status)
            self.breaker.settle(key, status)
        self.breaker.check()
        return outcome or status

    def _pre_resume(self, sent_at):
        # WhatsApp timestamps have second precision. Discard the whole resume
        # second rather than letting a delayed webhook from the pause through.
        state = quick_state(self.db)
        return state and int(sent_at) <= int(state[0])

    def _gate(self, pair, src_end, dst, digest, length, now, old):
        if self._held():
            return "transition_hold"
        if self.breaker.latched():
            log.info("breaker paused: not forwarded")
            return "breaker_paused"
        if self.stop_file.exists():
            log.info("STOP active: not forwarded")
            return "stopped"
        count = lambda sql, *args: self.db.execute(sql, args).fetchone()[0]
        counted, pair_key = self._counted(), self._hash(pair.id)
        # Echo: we recently sent this same content into the chat it now arrives from.
        if length >= ECHO_MIN_LENGTH and (count(
                f"SELECT COUNT(*) FROM v2_seen WHERE {counted} AND pair=? AND dest=? "
                "AND text=? AND at>?", pair_key, src_end, digest, now - ECHO_WINDOW)
                or self._previous("text=? AND dest=? AND at>?", old[0], old[1],
                                  now - ECHO_WINDOW)):
            return "echo"
        # Ping-pong spans both directions of one pair, and never another pair.
        if (count(f"SELECT COUNT(*) FROM v2_seen WHERE {counted} AND pair=? AND text=? "
                 "AND at>?", pair_key, digest, now - REPEAT_WINDOW)
                + len(self._previous("text=? AND at>?", old[0],
                                     now - REPEAT_WINDOW))) >= REPEAT_LIMIT:
            return "repeated_text"
        if not self.cfg.dry_run and self._cooling(dst.account_jid):
            log.info("provider pause: account=#%d pause_ends=%s; not queued",
                     self._account_no(dst.account_jid), _utc(self._cooling(dst.account_jid)))
            return "provider_paused"
        if self.breaker.full(pair):
            return "breaker_paused" if self.breaker.latched() else "breaker_capacity"
        if self.cfg.rate_limit_mode == "per_minute":
            return "rate_paused" if self._minute_pause(pair, dst.account_jid, now) else "pending"
        # hourly mode: global limits with a latched breaker.
        for window, limit in ((60, self.cfg.max_per_minute), (3600, self.cfg.max_per_hour)):
            if count(f"SELECT COUNT(*) FROM v2_seen WHERE {counted} AND at>?",
                     now - window) + len(self._previous("at>?", now - window)) >= limit:
                if self.cfg.dry_run:
                    log.warning("local limit (dry run): live STOP not touched")
                else:
                    self.stop_file.touch(mode=0o600)
                    log.error("local limit reached (%ds window): emergency STOP latched; "
                              "no automatic end, run ctl start", window)
                return "rate_limited"
        return "pending"

    def _send_typing(self, dst, action):
        try:
            self.gowa.send_typing(dst, action)
            return True
        except Exception as exc:
            throttle = _provider_throttle(exc)
            if throttle:
                code, retry_after, _ = throttle
                self._cool(dst.account_jid, code, retry_after)
            return False

    def typing_paused(self, pair, dst):
        # A read-only check: typing may neither trip STOP nor reserve a slot.
        with self.lock:
            now = self.clock()
            if (self.stop_file.exists() or self.breaker.latched() or now < self.hold_until
                    or self._cooling(dst.account_jid)):
                return True
            if self.cfg.rate_limit_mode == "per_minute":
                return self._minute_pause(pair, dst.account_jid, now, quiet=True)
            for window, cap in ((60, self.cfg.max_per_minute), (3600, self.cfg.max_per_hour)):
                since = now - window
                used = self.db.execute(f"SELECT COUNT(*) FROM v2_seen WHERE {LIVE} AND at>?",
                                       (since,)).fetchone()[0]
                if used + len(self._previous("at>?", since)) >= cap:
                    return True
            return False

    def _reaction_gate(self, pair, dst, now):
        if self._held():
            return "transition_hold"
        if self.breaker.latched():
            return "breaker_paused"
        if self.stop_file.exists():
            log.info("STOP active: not forwarded")
            return "stopped"
        if not self.cfg.dry_run and self._cooling(dst.account_jid):
            return "provider_paused"
        if self.breaker.full(pair):
            return "breaker_paused" if self.breaker.latched() else "breaker_capacity"
        if self.cfg.rate_limit_mode == "per_minute":
            return "rate_paused" if self._minute_pause(pair, dst.account_jid, now) else "pending"
        for window, limit in ((60, self.cfg.max_per_minute), (3600, self.cfg.max_per_hour)):
            used = self.db.execute(
                f"SELECT COUNT(*) FROM v2_reaction WHERE {self._counted()} AND at>?",
                (now - window,)).fetchone()[0]
            if used >= limit:
                log.warning("local limit: reaction dropped")
                return "rate_limited"
        return "pending"

    def _finish(self, key, status):
        with self.lock, self.db:
            self.db.execute("UPDATE v2_seen SET status=? WHERE msg=?", (status, key))
            self._settle(key, status)
            self.breaker.settle(key, status)
        self.breaker.check()
        return status

    def ready(self):
        """Local only: the state database can be read and written."""
        try:
            with self.lock:
                self.db.execute("BEGIN IMMEDIATE")
                self.db.execute("SELECT COUNT(*) FROM v2_seen").fetchone()
                self.db.rollback()
            return True
        except sqlite3.Error:
            return False
