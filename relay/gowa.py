"""The GOWA v10.9.0 REST calls the relay needs."""
import base64
import json
import os
import time
import urllib.parse
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Credentials and media requests never leave the configured GOWA host."""
    def redirect_request(self, *args, **kwargs):
        return None


class Gowa:
    def __init__(self, base_url, user, password, device_id="relay"):
        self.base, self.device_id = base_url.rstrip("/"), device_id
        self.auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect)

    def request(self, method, path, body=None, headers=None, timeout=8, raw=False,
                device_id=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": self.auth, "X-Device-Id": device_id or self.device_id,
                     "Content-Type": "application/json", **(headers or {})})
        with self.opener.open(req, timeout=timeout) as res:
            data = res.read(2_000_000)
        return data if raw else json.loads(data)

    def _check_send(self, reply):
        if reply.get("code") != "SUCCESS" or not reply.get("results", {}).get("message_id"):
            raise RuntimeError("GOWA did not confirm the send")
        return reply["results"]["message_id"]

    def ready_for(self, endpoint, timeout=None):
        path = "/devices/" + urllib.parse.quote(endpoint.device_id, safe="") + "/status"
        options = {} if timeout is None else {"timeout": timeout}
        result = self.request("GET", path, device_id=endpoint.device_id, **options)
        status = result.get("results") or {}
        return (result.get("code") == "SUCCESS"
                and status.get("device_id") == endpoint.device_id
                and status.get("jid") == endpoint.account_jid
                and status.get("is_connected") is True
                and status.get("is_logged_in") is True)

    def send_typing(self, endpoint, action):
        reply = self.request("POST", "/send/chat-presence",
                             {"phone": endpoint.chat, "action": action},
                             timeout=2, device_id=endpoint.device_id)
        if reply.get("code") != "SUCCESS":
            raise RuntimeError("GOWA did not confirm chat presence")

    def send_text(self, jid, text, idempotency_key, reply_message_id=None, device_id=None):
        body = {"phone": jid, "message": text}
        if reply_message_id:
            body["reply_message_id"] = reply_message_id
        return self._check_send(self.request(
            "POST", "/send/message", body, {"Idempotency-Key": idempotency_key},
            device_id=device_id))

    def _upload(self, path, part, jid, data, filename, content_type, idempotency_key,
                timeout, device_id, fields):
        boundary = "----RelayBoundary" + base64.urlsafe_b64encode(os.urandom(18)).decode()
        chunks = []
        for name, value in {"phone": jid, **fields}.items():
            if value:
                chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; '
                              f'name="{name}"\r\n\r\n{value}\r\n'.encode())
        chunks += [f'--{boundary}\r\nContent-Disposition: form-data; name="{part}"; '
                   f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'.encode(),
                   data, f"\r\n--{boundary}--\r\n".encode()]
        req = urllib.request.Request(
            self.base + path, method="POST", data=b"".join(chunks),
            headers={"Authorization": self.auth,
                     "X-Device-Id": device_id or self.device_id,
                     "Content-Type": f"multipart/form-data; boundary={boundary}",
                     "Idempotency-Key": idempotency_key})
        with self.opener.open(req, timeout=timeout) as res:
            return self._check_send(json.loads(res.read(2_000_000)))

    def send_image(self, jid, data, filename, content_type, key, caption=None,
                   reply_message_id=None, device_id=None):
        return self._upload("/send/image", "image", jid, data, filename, content_type, key,
                            60, device_id,
                            {"caption": caption, "reply_message_id": reply_message_id})

    def send_video(self, jid, data, filename, content_type, key, caption=None,
                   reply_message_id=None, device_id=None, gif=False):
        return self._upload("/send/video", "video", jid, data, filename, content_type, key,
                            120, device_id,
                            {"caption": caption, "reply_message_id": reply_message_id,
                             "gif_playback": "true" if gif else None})

    def send_audio(self, jid, data, filename, content_type, key, ptt=False,
                   reply_message_id=None, device_id=None):
        return self._upload("/send/audio", "audio", jid, data, filename, content_type, key,
                            60, device_id,
                            {"ptt": "true" if ptt else "false",
                             "reply_message_id": reply_message_id})

    def send_file(self, jid, data, filename, content_type, key, caption=None,
                  reply_message_id=None, device_id=None):
        return self._upload("/send/file", "file", jid, data, filename, content_type, key,
                            60, device_id,
                            {"caption": caption, "reply_message_id": reply_message_id})

    def send_sticker(self, jid, data, filename, content_type, key,
                     reply_message_id=None, device_id=None):
        return self._upload("/send/sticker", "sticker", jid, data, filename, content_type, key,
                            60, device_id, {"reply_message_id": reply_message_id})

    def react(self, message_id, phone, emoji, idempotency_key, device_id=None):
        """An empty emoji removes the reaction."""
        reply = self.request(
            "POST", f"/message/{urllib.parse.quote(message_id, safe='')}/reaction",
            {"phone": phone, "emoji": emoji}, {"Idempotency-Key": idempotency_key},
            device_id=device_id)
        if reply.get("code") != "SUCCESS":
            raise RuntimeError("GOWA did not confirm the reaction")

    def mark_read(self, message_id, phone, device_id=None):
        """Sends a read receipt naming this one message ID. GOWA downgrades it to
        "read-self" when the linked account has read receipts turned off."""
        reply = self.request(
            "POST", f"/message/{urllib.parse.quote(message_id, safe='')}/read",
            {"phone": phone}, device_id=device_id)
        if reply.get("code") != "SUCCESS":
            raise RuntimeError("GOWA did not confirm mark-read")

    def download_media(self, message_id, phone, dest_path, max_bytes, timeout,
                       device_id=None):
        """Download through GOWA's API into dest_path and return GOWA's media type.

        Only the statics path is used, joined to the configured base URL. URLs
        from webhooks and from the response's file_url are never followed.
        """
        deadline = time.monotonic() + timeout
        query = urllib.parse.urlencode({"phone": phone})
        meta = self.request(
            "GET", f"/message/{urllib.parse.quote(message_id, safe='')}/download?{query}",
            timeout=timeout, device_id=device_id)
        if meta.get("code") != "SUCCESS":
            raise RuntimeError("GOWA media download failed")
        results = meta.get("results") or {}
        path = results.get("file_path")
        if (not isinstance(path, str) or not path.startswith("statics/media/")
                or "\\" in path or any(part in ("", ".", "..") for part in path.split("/"))):
            raise RuntimeError("GOWA returned an unexpected media path")
        size = results.get("file_size")
        if isinstance(size, int) and size > max_bytes:
            raise RuntimeError("media oversize")
        req = urllib.request.Request(
            self.base + "/" + urllib.parse.quote(path), method="GET",
            headers={"Authorization": self.auth,
                     "X-Device-Id": device_id or self.device_id})
        written = 0
        remaining = max(0.1, deadline - time.monotonic())
        with self.opener.open(req, timeout=remaining) as res, open(dest_path, "wb") as out:
            while chunk := res.read1(64 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise RuntimeError("media oversize")
                if time.monotonic() > deadline:
                    raise TimeoutError("media download too slow")
                out.write(chunk)
        return results.get("media_type")
