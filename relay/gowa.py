"""The few GOWA v10.9.0 REST calls the relay needs."""
import base64
import json
import urllib.request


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

    def send_text(self, jid, text, idempotency_key):
        reply = self.request("POST", "/send/message", {"phone": jid, "message": text},
                             {"Idempotency-Key": idempotency_key})
        if reply.get("code") != "SUCCESS" or not reply.get("results", {}).get("message_id"):
            raise RuntimeError("GOWA did not confirm the send")
