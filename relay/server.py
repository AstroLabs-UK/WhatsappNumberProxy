"""Webhook receiver. Reachable only on the private Compose network."""
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, same_chat
from .core import Relay
from .gowa import Gowa

log = logging.getLogger("relay")
MAX_BODY = 256 * 1024
MAX_SIGNATURE_AGE = 300


def verified(secret, headers, body, now):
    """GOWA signs '<timestamp>.<raw body>' on every delivery attempt."""
    stamp = headers.get("X-Webhook-Timestamp", "")
    given = headers.get("X-Webhook-Signature-256", "")
    if not (0 < len(stamp) <= 12 and stamp.isascii() and stamp.isdigit()) or abs(now - int(stamp)) > MAX_SIGNATURE_AGE:
        return False
    want = "sha256=" + hmac.new(secret.encode(), stamp.encode() + b"." + body,
                                hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), given.encode("utf-8", "replace"))


def make_server(address, relay, secret):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_GET(self):
            # Readiness is answered to loopback only; it says nothing about WhatsApp.
            if self.path != "/ready" or self.client_address[0] != "127.0.0.1":
                return self.reply(404)
            self.reply(200 if relay.ready() else 503)

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.reply(411)
            if self.path == "/resume-notice":
                # Never callable from the Compose network. Requires a one-shot ticket
                # written to the local state DB by the supported operator start command.
                if self.client_address[0] != "127.0.0.1" or length != 48:
                    return self.reply(404)
                token = self.rfile.read(length)
                if not re.fullmatch(rb"[0-9a-f]{48}", token):
                    return self.reply(404)
                result = same_chat.deliver_resume(relay, token=token.decode("ascii"))
                return self.reply(200, result.encode("ascii"))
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

        def reply(self, code, body=b""):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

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
    config.check_alert_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"))
    config.check_intake_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"))
    config.check_group_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"))
    config.check_group_webhook(cfg, os.environ.get("WHATSAPP_WEBHOOK_IGNORE_JIDS", ""))
    config.check_typing_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"),
                               os.environ.get("WHATSAPP_PRESENCE_ON_CONNECT", "unavailable"))
    secret = config.secret("WEBHOOK_SECRET")
    gowa = Gowa(os.environ.get("GOWA_URL", "http://gowa:3000"), "relay",
                config.secret("GOWA_PASSWORD"))
    relay = Relay(cfg, os.environ.get("RELAY_DATA", "/data"), secret, gowa.send_text,
                  gowa=gowa)
    log.info("starting pairs=%d dry_run=%s stopped=%s media=%s reactions=%s mark_read=%s",
             len(cfg.pairs), cfg.dry_run, relay.stop_file.exists(), cfg.forward_media,
             cfg.forward_reactions, cfg.mark_read_on_reply)
    if relay.intake:
        threading.Thread(target=relay.intake.run, daemon=True, name="message-taking").start()
    if relay.groups:
        log.info("group mentions on: %d allowlisted group(s); replies stay out of groups",
                 len(relay.groups.groups))
    make_server(("0.0.0.0", 8080), relay, secret).serve_forever()


if __name__ == "__main__":
    main()
