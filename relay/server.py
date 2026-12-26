"""Webhook receiver. Reachable only on the private Compose network."""
import hashlib
import hmac
import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config
from .core import Relay
from .gowa import Gowa

log = logging.getLogger("relay")
MAX_BODY = 256 * 1024
MAX_SIGNATURE_AGE = 300


def verified(secret, headers, body, now):
    """GOWA signs '<timestamp>.<raw body>' on every delivery attempt."""
    stamp = headers.get("X-Webhook-Timestamp", "")
    given = headers.get("X-Webhook-Signature-256", "")
    if not (stamp.isascii() and stamp.isdigit()) or abs(now - int(stamp)) > MAX_SIGNATURE_AGE:
        return False
    want = "sha256=" + hmac.new(secret.encode(), stamp.encode() + b"." + body,
                                hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), given.encode("utf-8", "replace"))


def make_server(address, relay, secret):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.reply(411)
            if self.path != "/webhook" or not 0 < length <= MAX_BODY:
                return self.reply(404 if self.path != "/webhook" else 413)
            body = self.rfile.read(length)
            if not verified(secret, self.headers, body, time.time()):
                log.warning("rejected webhook: bad or expired signature")
                return self.reply(401)
            try:
                event = json.loads(body)
            except (ValueError, RecursionError):
                return self.reply(400)
            try:
                outcome = relay.handle(event)
            except Exception as exc:     # type only: messages could quote content
                log.error("processing failed (%s)", type(exc).__name__)
                return self.reply(500)
            log.info("outcome=%s", outcome)
            self.reply(200)

        def reply(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            log.warning("connection error")

    return Server(address, Handler)


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = config.load(os.environ.get("RELAY_CONFIG", "/config/config.json"))
    secret = config.secret("WEBHOOK_SECRET")
    gowa = Gowa(os.environ.get("GOWA_URL", "http://gowa:3000"), "relay",
                config.secret("GOWA_PASSWORD"), cfg.device_id)
    # send_text wrapper preserves the old callable signature for tests and dry paths.
    def send_text(jid, text, key):
        return gowa.send_text(jid, text, key)

    relay = Relay(cfg, os.environ.get("RELAY_DATA", "/data"), secret, send_text, gowa=gowa)
    log.info("starting dry_run=%s stopped=%s media=%s reactions=%s mark_read=%s",
             cfg.dry_run, relay.stop_file.exists(), cfg.forward_media,
             cfg.forward_reactions, cfg.mark_read_on_reply)
    make_server(("0.0.0.0", 8080), relay, secret).serve_forever()


if __name__ == "__main__":
    main()
