"""The GOWA v10.9.0 REST calls the relay needs."""
import base64
import json
import os
import urllib.parse
import urllib.request
from pathlib import Path


class Gowa:
    def __init__(self, base_url, user, password, device_id="relay"):
        self.base, self.device_id = base_url.rstrip("/"), device_id
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method, path, body=None, headers=None, timeout=8, raw=False):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": self.auth, "X-Device-Id": self.device_id,
                     "Content-Type": "application/json", **(headers or {})})
        with self.opener.open(req, timeout=timeout) as res:
            data = res.read(2_000_000)
        return data if raw else json.loads(data)

    def _check_send(self, reply):
        if reply.get("code") != "SUCCESS" or not reply.get("results", {}).get("message_id"):
            raise RuntimeError("GOWA did not confirm the send")
        return reply["results"]["message_id"]

    def send_text(self, jid, text, idempotency_key, reply_message_id=None):
        body = {"phone": jid, "message": text}
        if reply_message_id:
            body["reply_message_id"] = reply_message_id
        reply = self.request("POST", "/send/message", body,
                             {"Idempotency-Key": idempotency_key})
        return self._check_send(reply)

    def _multipart(self, path, fields, files, idempotency_key, timeout):
        boundary = "----RelayBoundary" + base64.urlsafe_b64encode(os.urandom(12)).decode()
        parts = []
        for name, value in fields.items():
            if value is None or value == "":
                continue
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode()
            )
        for name, filename, content_type, data in files:
            header = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode()
            parts.append(header + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        req = urllib.request.Request(
            self.base + path, method="POST", data=body,
            headers={
                "Authorization": self.auth,
                "X-Device-Id": self.device_id,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Idempotency-Key": idempotency_key,
            })
        with self.opener.open(req, timeout=timeout) as res:
            data = res.read(2_000_000)
        return self._check_send(json.loads(data))

    def send_image(self, jid, data, filename, content_type, idempotency_key,
                   caption=None, reply_message_id=None, timeout=60):
        fields = {"phone": jid}
        if caption:
            fields["caption"] = caption
        if reply_message_id:
            fields["reply_message_id"] = reply_message_id
        return self._multipart(
            "/send/image", fields,
            [("image", filename, content_type, data)],
            idempotency_key, timeout)

    def send_video(self, jid, data, filename, content_type, idempotency_key,
                   caption=None, reply_message_id=None, timeout=120):
        fields = {"phone": jid}
        if caption:
            fields["caption"] = caption
        if reply_message_id:
            fields["reply_message_id"] = reply_message_id
        return self._multipart(
            "/send/video", fields,
            [("video", filename, content_type, data)],
            idempotency_key, timeout)

    def send_audio(self, jid, data, filename, content_type, idempotency_key,
                   ptt=False, reply_message_id=None, timeout=60):
        fields = {"phone": jid, "ptt": "true" if ptt else "false"}
        if reply_message_id:
            fields["reply_message_id"] = reply_message_id
        return self._multipart(
            "/send/audio", fields,
            [("audio", filename, content_type, data)],
            idempotency_key, timeout)

    def send_file(self, jid, data, filename, content_type, idempotency_key,
                  caption=None, reply_message_id=None, timeout=60):
        fields = {"phone": jid}
        if caption:
            fields["caption"] = caption
        if reply_message_id:
            fields["reply_message_id"] = reply_message_id
        return self._multipart(
            "/send/file", fields,
            [("file", filename, content_type, data)],
            idempotency_key, timeout)

    def send_sticker(self, jid, data, filename, content_type, idempotency_key,
                     reply_message_id=None, timeout=60):
        fields = {"phone": jid}
        if reply_message_id:
            fields["reply_message_id"] = reply_message_id
        return self._multipart(
            "/send/sticker", fields,
            [("sticker", filename, content_type, data)],
            idempotency_key, timeout)

    def react(self, message_id, phone, emoji, idempotency_key):
        """Empty emoji removes the reaction when the server supports removal."""
        reply = self.request(
            "POST", f"/message/{urllib.parse.quote(message_id, safe='')}/reaction",
            {"phone": phone, "emoji": emoji},
            {"Idempotency-Key": idempotency_key})
        if reply.get("code") != "SUCCESS":
            raise RuntimeError("GOWA did not confirm the reaction")
        return reply

    def mark_read(self, message_id, phone):
        """Mark a message read via the linked account.

        GOWA documents that this marks the given message and earlier messages
        in that chat as read. The receipt is from the linked account only; it
        is not proof that a human or assistant read the message.
        """
        reply = self.request(
            "POST", f"/message/{urllib.parse.quote(message_id, safe='')}/read",
            {"phone": phone})
        if reply.get("code") != "SUCCESS":
            raise RuntimeError("GOWA did not confirm mark-read")
        return reply

    def download_media(self, message_id, phone, dest_path, max_bytes, timeout):
        """Download media via the documented API. Never uses URLs from payloads.

        Writes at most max_bytes to dest_path. Returns (media_type, filename, size).
        """
        q = urllib.parse.urlencode({"phone": phone})
        path = f"/message/{urllib.parse.quote(message_id, safe='')}/download?{q}"
        req = urllib.request.Request(
            self.base + path, method="GET",
            headers={"Authorization": self.auth, "X-Device-Id": self.device_id})
        with self.opener.open(req, timeout=timeout) as res:
            meta = json.loads(res.read(2_000_000))
        if meta.get("code") != "SUCCESS":
            raise RuntimeError("GOWA media download metadata failed")
        results = meta.get("results") or {}
        file_url = results.get("file_url")
        if not isinstance(file_url, str) or not file_url:
            rel = results.get("file_path")
            if not isinstance(rel, str) or not rel:
                raise RuntimeError("GOWA media download missing file location")
            file_url = self.base + "/" + rel.lstrip("/")
        parsed = urllib.parse.urlparse(file_url)
        base_parsed = urllib.parse.urlparse(self.base)
        if parsed.scheme and parsed.netloc and parsed.netloc != base_parsed.netloc:
            raise RuntimeError("refusing media URL outside GOWA base")
        media_type = results.get("media_type") or "unknown"
        filename = results.get("filename") or "media.bin"
        size_hint = results.get("file_size")
        if isinstance(size_hint, int) and size_hint > max_bytes:
            raise RuntimeError("media oversize")

        if file_url.startswith("/"):
            file_url = self.base + file_url
        req2 = urllib.request.Request(
            file_url, method="GET",
            headers={"Authorization": self.auth, "X-Device-Id": self.device_id})
        Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with self.opener.open(req2, timeout=timeout) as res, open(dest_path, "wb") as out:
            while True:
                chunk = res.read(64 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    out.close()
                    try:
                        os.unlink(dest_path)
                    except OSError:
                        pass
                    raise RuntimeError("media oversize")
                out.write(chunk)
        if written == 0:
            try:
                os.unlink(dest_path)
            except OSError:
                pass
            raise RuntimeError("empty media")
        return media_type, filename, written
