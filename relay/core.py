"""Decides what may be forwarded. Message content is only ever copied, never
interpreted. Nothing here logs a body, a phone number or a message ID."""
import hashlib
import hmac
import logging
import mimetypes
import os
import sqlite3
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("relay")

# Fields GOWA v10.9.0 may attach to a plain text message.
TEXT_FIELDS = {
    "id", "chat_id", "chat_lid", "from", "from_lid", "timestamp", "is_from_me",
    "body", "sender_display_name", "from_name", "is_business", "verified_name",
    "verified_level", "replied_to_id", "quoted_body", "replied_to_sender",
    "replied_to_sender_lid", "mentions", "mentions_lid", "mentioned_jids",
    "forwarded", "forwarding_score", "expiration",
}

# Additional fields allowed when media forwarding is enabled.
MEDIA_FIELDS = TEXT_FIELDS | {
    "media_type", "caption", "filename", "mimetype", "file_length",
    "seconds", "ptt", "is_ptt", "view_once", "is_view_once",
    "width", "height", "page_count", "file_sha256", "file_enc_sha256",
    "media_key", "direct_path", "jpeg_thumbnail", "thumbnail",
    "image", "video", "audio", "document", "sticker",
}

MAX_TEXT = 4000
ECHO_WINDOW = 120
ECHO_MIN_LENGTH = 20
REPEAT_WINDOW = 600
REPEAT_LIMIT = 3

# Kind classification for outbound sends.
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_VIDEO = "video"
KIND_AUDIO = "audio"
KIND_VOICE = "voice"
KIND_DOCUMENT = "document"
KIND_STICKER = "sticker"

SUPPORTED_MEDIA = {KIND_IMAGE, KIND_VIDEO, KIND_AUDIO, KIND_VOICE, KIND_DOCUMENT, KIND_STICKER}


class Relay:
    def __init__(self, cfg, data_dir, hash_key, send, clock=time.time, gowa=None):
        """send is the text-send callable kept for backward compatibility.

        When gowa is provided, media/reaction/read use the Gowa client methods.
        """
        self.cfg, self.send, self.clock = cfg, send, clock
        self.gowa = gowa
        self.key = hash_key.encode()
        self.stop_file = Path(data_dir) / "STOP"
        self.media_dir = Path(data_dir) / "tmp_media"
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(Path(data_dir) / "state.db", check_same_thread=False)
        self.db.execute("PRAGMA synchronous=FULL")
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS seen (msg TEXT PRIMARY KEY, at REAL, "
                "dest TEXT, text TEXT, status TEXT)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS idmap ("
                "src_hash TEXT PRIMARY KEY, "
                "fwd_id TEXT NOT NULL, "
                "chat_hash TEXT NOT NULL, "
                "at REAL NOT NULL)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS reaction_seen ("
                "key TEXT PRIMARY KEY, at REAL, status TEXT)")

    def _hash(self, value):
        return hmac.new(self.key, value.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()

    def _purge_idmap(self, now):
        ttl = self.cfg.id_map_ttl_seconds
        with self.db:
            self.db.execute("DELETE FROM idmap WHERE at < ?", (now - ttl,))

    def _store_idmap(self, source_msg_id, source_chat, forwarded_id, now):
        self._purge_idmap(now)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO idmap VALUES (?,?,?,?)",
                (self._hash(source_msg_id + "\0" + source_chat),
                 forwarded_id, self._hash(source_chat), now))

    def _lookup_forwarded_id(self, original_msg_id, original_chat, now):
        """Map an original message id in a chat to the id we forwarded outbound."""
        self._purge_idmap(now)
        row = self.db.execute(
            "SELECT fwd_id FROM idmap WHERE src_hash=?",
            (self._hash(original_msg_id + "\0" + original_chat),)).fetchone()
        return row[0] if row else None

    def _lookup_original_for_reply(self, replied_to_id, source_chat, dest_chat, now):
        """Given a reply in source_chat to replied_to_id, find the id on dest side.

        Replies quote a message that was previously forwarded *into* source_chat
        from dest_chat. We stored src (dest original) -> fwd (id in source).
        Here we need the reverse: forwarded id in source -> original in dest.
        """
        self._purge_idmap(now)
        # Search by forwarded id and chat hash of the source (where the quote lives).
        row = self.db.execute(
            "SELECT src_hash FROM idmap WHERE fwd_id=? AND chat_hash=?",
            (replied_to_id, self._hash(source_chat))).fetchone()
        if not row:
            return None
        # We cannot recover the original msg id from the hash. Store reverse map too.
        return None

    def _store_idmap_both(self, source_msg_id, source_chat, forwarded_id, dest_chat, now):
        """Store forward mapping and a reverse lookup key for quotes/reactions."""
        self._purge_idmap(now)
        src_hash = self._hash(source_msg_id + "\0" + source_chat)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO idmap VALUES (?,?,?,?)",
                (src_hash, forwarded_id, self._hash(source_chat), now))
            # Reverse: hash of (forwarded_id in dest? no - the forwarded message
            # lands in dest_chat; when someone there replies, replied_to_id is
            # the forwarded_id and chat is dest_chat.
            # For reactions/quotes from the other side we also need:
            # hash(forwarded_id + dest_chat) -> source_msg_id stored as fwd_id field.
            rev_hash = self._hash(forwarded_id + "\0" + dest_chat)
            self.db.execute(
                "INSERT OR REPLACE INTO idmap VALUES (?,?,?,?)",
                (rev_hash, source_msg_id, self._hash(dest_chat), now))

    def _resolve_quote_target(self, replied_to_id, source_chat, now):
        """Return the message id to use as reply_message_id on the destination,
        or None if there is no verified mapping."""
        if not isinstance(replied_to_id, str) or not replied_to_id:
            return None
        self._purge_idmap(now)
        # The message being quoted was previously received in source_chat and
        # forwarded to the other side; its original id is what we need on dest
        # only if we are quoting something that originated on dest.
        # Practical approach: when we forwarded A (in chat X) to chat Y as B,
        # we stored hash(A|X)->B and hash(B|Y)->A.
        # A reply in Y quoting B should reply to A in X: lookup hash(B|Y) -> A.
        row = self.db.execute(
            "SELECT fwd_id FROM idmap WHERE src_hash=?",
            (self._hash(replied_to_id + "\0" + source_chat),)).fetchone()
        return row[0] if row else None

    def _detect_kind(self, p):
        """Classify payload. Returns (kind, caption_or_text) or (None, reason)."""
        if p.get("view_once") is True or p.get("is_view_once") is True:
            return None, "view_once"
        body = p.get("body")
        caption = p.get("caption") if isinstance(p.get("caption"), str) else None

        media_type = p.get("media_type")
        if isinstance(media_type, str):
            mt = media_type.lower()
            if mt in ("image", "photo"):
                return KIND_IMAGE, caption
            if mt in ("video",):
                return KIND_VIDEO, caption
            if mt in ("sticker",):
                return KIND_STICKER, None
            if mt in ("document", "file"):
                return KIND_DOCUMENT, caption
            if mt in ("audio", "ptt", "voice"):
                ptt = p.get("ptt") is True or p.get("is_ptt") is True or mt in ("ptt", "voice")
                return (KIND_VOICE if ptt else KIND_AUDIO), None

        # Nested objects used by some webhook shapes.
        if isinstance(p.get("image"), dict):
            return KIND_IMAGE, caption or (p["image"].get("caption") if isinstance(p["image"].get("caption"), str) else None)
        if isinstance(p.get("video"), dict):
            return KIND_VIDEO, caption or (p["video"].get("caption") if isinstance(p["video"].get("caption"), str) else None)
        if isinstance(p.get("sticker"), dict):
            return KIND_STICKER, None
        if isinstance(p.get("document"), dict):
            return KIND_DOCUMENT, caption
        if isinstance(p.get("audio"), dict):
            aud = p["audio"]
            ptt = aud.get("ptt") is True or aud.get("is_ptt") is True or p.get("ptt") is True
            return (KIND_VOICE if ptt else KIND_AUDIO), None

        if isinstance(body, str) and body.strip() and len(body) <= MAX_TEXT:
            return KIND_TEXT, body
        if body is None and not any(k in p for k in ("image", "video", "audio", "document", "sticker", "media_type")):
            return None, "empty_or_too_long"
        if isinstance(body, str) and len(body) > MAX_TEXT:
            return None, "empty_or_too_long"
        return None, "not_plain_text"

    def _route(self, event):
        """Return (dest, msg_id, kind, content, reply_to) or (reason, None, None, None, None)."""
        c = self.cfg
        if not isinstance(event, dict) or event.get("event") != "message":
            return "not_a_message", None, None, None, None
        if event.get("device_id") != c.device_id or event.get("device_jid") != c.spare_jid:
            return "wrong_device", None, None, None, None
        p = event.get("payload")
        if not isinstance(p, dict) or p.get("is_from_me") is not False:
            return "own_or_malformed", None, None, None, None
        routes = {c.personal_chat_id: c.instinct_chat_id,
                  c.instinct_chat_id: c.personal_chat_id}
        chat, sender = p.get("chat_id"), p.get("from")
        if not isinstance(chat, str) or chat != sender or chat not in routes:
            return "chat_not_allowed", None, None, None, None

        allowed_fields = MEDIA_FIELDS if c.forward_media else TEXT_FIELDS
        extra = set(p) - allowed_fields
        if extra and not c.forward_media:
            return "not_plain_text", None, None, None, None
        # When media is enabled, still refuse unknown structural types we cannot send.
        kind, content = self._detect_kind(p)
        if kind is None:
            return content, None, None, None, None
        if kind != KIND_TEXT and not c.forward_media:
            return "not_plain_text", None, None, None, None
        if kind in SUPPORTED_MEDIA and kind not in (
                KIND_IMAGE, KIND_VIDEO, KIND_VOICE):
            # documents, stickers, non-PTT audio: allowed by GOWA; still opt-in via forward_media
            pass

        msg_id = p.get("id")
        if not isinstance(msg_id, str) or not msg_id:
            return "no_id", None, None, None, None
        try:
            sent_at = datetime.fromisoformat(p["timestamp"])
            if sent_at.tzinfo is None:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            return "bad_timestamp", None, None, None, None
        age = self.clock() - sent_at.timestamp()
        if not -60 <= age <= c.max_message_age_seconds:
            return "stale", None, None, None, None

        reply_to = p.get("replied_to_id") if isinstance(p.get("replied_to_id"), str) else None
        return routes[chat], msg_id, kind, content, reply_to

    def handle(self, event):
        """Process one verified webhook event and return a short outcome code."""
        if isinstance(event, dict) and event.get("event") == "message.reaction":
            return self._handle_reaction(event)

        dest, msg_id, kind, content, reply_to = self._route(event)
        if msg_id is None:
            return dest
        source = event["payload"]["chat_id"]
        # Digest for text-like rate limiting; media uses kind+id.
        if kind == KIND_TEXT:
            digest = self._hash(content)
            length = len(content)
        else:
            digest = self._hash(kind + "\0" + msg_id)
            length = 0
        key, now = self._hash(msg_id + "\0" + source), self.clock()
        with self.lock:
            if self.db.execute("SELECT 1 FROM seen WHERE msg=?", (key,)).fetchone():
                return "duplicate"
            status = self._gate(source, digest, length, now)
            with self.db:
                self.db.execute("INSERT INTO seen VALUES (?,?,?,?,?)",
                                (key, now, self._hash(dest), digest, status))
        if status != "pending":
            return status
        if self.stop_file.exists():
            return self._finish(key, "stopped")
        if self.cfg.dry_run:
            return self._finish(key, "dry_run")

        mapped_reply = None
        if reply_to:
            mapped_reply = self._resolve_quote_target(reply_to, source, now)
            # Skip unreliable quote rather than sending an unquoted message as a "reply".
            # Still forward the content without reply_message_id when no map exists.

        try:
            forwarded_id = self._deliver(dest, source, msg_id, kind, content, mapped_reply, key)
        except Exception as exc:
            log.warning("send uncertain (%s); not retrying", type(exc).__name__)
            return self._finish(key, "uncertain")

        if forwarded_id:
            self._store_idmap_both(msg_id, source, forwarded_id, dest, now)

        # Opt-in mark-read: only the original message we actually answered, verified ID match.
        if (self.cfg.mark_read_on_reply and kind == KIND_TEXT and reply_to
                and mapped_reply is not None and forwarded_id):
            # Mark the original inbound message (msg_id in source) after successful reply forward.
            # We mark the message we received and forwarded, not an inferred chat-wide read.
            try:
                if self.gowa is not None:
                    self.gowa.mark_read(msg_id, source)
            except Exception as exc:
                log.warning("mark_read failed (%s); left unread", type(exc).__name__)
        elif self.cfg.mark_read_on_reply and not reply_to:
            # Successful non-reply forward: mark the inbound message itself when configured.
            try:
                if self.gowa is not None and forwarded_id:
                    self.gowa.mark_read(msg_id, source)
            except Exception as exc:
                log.warning("mark_read failed (%s); left unread", type(exc).__name__)

        return self._finish(key, "sent")

    def _deliver(self, dest, source, msg_id, kind, content, reply_message_id, idem_key):
        """Send one message. Returns GOWA message_id or None."""
        if kind == KIND_TEXT:
            if self.gowa is not None:
                return self.gowa.send_text(dest, content, idem_key, reply_message_id)
            self.send(dest, content, idem_key)
            return "local"

        if self.gowa is None:
            raise RuntimeError("media requires gowa client")

        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=str(self.media_dir), prefix="m_")
            os.close(fd)
            media_type, filename, size = self.gowa.download_media(
                msg_id, source, tmp,
                self.cfg.max_media_bytes,
                self.cfg.media_download_timeout_seconds)
            with open(tmp, "rb") as f:
                data = f.read()
            if len(data) > self.cfg.max_media_bytes:
                raise RuntimeError("media oversize")
            ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            # Prefer GOWA media_type for routing.
            send_kind = kind
            if media_type:
                mt = str(media_type).lower()
                if mt in ("image", "photo"):
                    send_kind = KIND_IMAGE
                elif mt == "video":
                    send_kind = KIND_VIDEO
                elif mt in ("audio", "ptt", "voice"):
                    send_kind = KIND_VOICE if kind == KIND_VOICE else KIND_AUDIO
                elif mt in ("document", "file"):
                    send_kind = KIND_DOCUMENT
                elif mt == "sticker":
                    send_kind = KIND_STICKER

            if send_kind == KIND_IMAGE:
                return self.gowa.send_image(
                    dest, data, filename, ctype, idem_key,
                    caption=content, reply_message_id=reply_message_id)
            if send_kind == KIND_VIDEO:
                return self.gowa.send_video(
                    dest, data, filename, ctype, idem_key,
                    caption=content, reply_message_id=reply_message_id)
            if send_kind == KIND_VOICE:
                return self.gowa.send_audio(
                    dest, data, filename, ctype or "audio/ogg; codecs=opus",
                    idem_key, ptt=True, reply_message_id=reply_message_id)
            if send_kind == KIND_AUDIO:
                return self.gowa.send_audio(
                    dest, data, filename, ctype, idem_key,
                    ptt=False, reply_message_id=reply_message_id)
            if send_kind == KIND_DOCUMENT:
                return self.gowa.send_file(
                    dest, data, filename, ctype, idem_key,
                    caption=content, reply_message_id=reply_message_id)
            if send_kind == KIND_STICKER:
                return self.gowa.send_sticker(
                    dest, data, filename, ctype or "image/webp", idem_key,
                    reply_message_id=reply_message_id)
            raise RuntimeError("unsupported media kind")
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _handle_reaction(self, event):
        c = self.cfg
        if not c.forward_reactions:
            return "reactions_disabled"
        if event.get("device_id") != c.device_id or event.get("device_jid") != c.spare_jid:
            return "wrong_device"
        p = event.get("payload")
        if not isinstance(p, dict):
            return "own_or_malformed"
        # Common shapes: message_id + reaction/emoji + from/chat_id
        chat = p.get("chat_id") or p.get("from")
        sender = p.get("from")
        routes = {c.personal_chat_id: c.instinct_chat_id,
                  c.instinct_chat_id: c.personal_chat_id}
        if not isinstance(chat, str) or chat not in routes:
            return "chat_not_allowed"
        if isinstance(sender, str) and sender != chat:
            # Group-like; refuse.
            return "chat_not_allowed"
        target_id = p.get("message_id") or p.get("id") or p.get("reacted_message_id")
        emoji = p.get("reaction") if "reaction" in p else p.get("emoji")
        if not isinstance(target_id, str) or not target_id:
            return "no_match"
        if emoji is None:
            return "no_match"
        if not isinstance(emoji, str):
            return "no_match"
        # Empty string = removal.
        now = self.clock()
        dest = routes[chat]
        mapped = self._resolve_quote_target(target_id, chat, now)
        if mapped is None:
            return "no_match"
        rkey = self._hash("rxn\0" + target_id + "\0" + chat + "\0" + emoji)
        with self.lock:
            if self.db.execute("SELECT 1 FROM reaction_seen WHERE key=?", (rkey,)).fetchone():
                return "duplicate"
            with self.db:
                self.db.execute("INSERT INTO reaction_seen VALUES (?,?,?)",
                                (rkey, now, "pending"))
        if self.stop_file.exists():
            return "stopped"
        if c.dry_run:
            with self.db:
                self.db.execute("UPDATE reaction_seen SET status=? WHERE key=?", ("dry_run", rkey))
            return "dry_run"
        if self.gowa is None:
            return "uncertain"
        try:
            self.gowa.react(mapped, dest, emoji, rkey)
        except Exception as exc:
            log.warning("reaction uncertain (%s); not retrying", type(exc).__name__)
            with self.db:
                self.db.execute("UPDATE reaction_seen SET status=? WHERE key=?", ("uncertain", rkey))
            return "uncertain"
        with self.db:
            self.db.execute("UPDATE reaction_seen SET status=? WHERE key=?", ("sent", rkey))
        return "sent"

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
                self.stop_file.touch(mode=0o600)
                log.error("rate limit reached; kill switch engaged")
                return "rate_limited"
        return "pending"

    def _finish(self, key, status):
        with self.lock, self.db:
            self.db.execute("UPDATE seen SET status=? WHERE msg=?", (status, key))
        return status
