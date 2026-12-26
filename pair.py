#!/usr/bin/env python3
"""Run on the Docker host, with compose.pair.yaml active. Saves a QR image."""
import os
import re
import sys
import urllib.parse
from pathlib import Path

from relay.gowa import Gowa

env = dict(line.split("=", 1) for line in Path(".env").read_text().splitlines()
           if "=" in line and not line.startswith("#"))
device = sys.argv[1] if len(sys.argv) > 1 else "relay"   # one run per linked account
if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", device):
    sys.exit("device id must be letters, digits, '-' or '_'")
gowa = Gowa("http://127.0.0.1:3000", "relay", env["GOWA_PASSWORD"], device)

ids = [d.get("id") for d in gowa.request("GET", "/devices")["results"]["data"] or []]
if device not in ids:
    gowa.request("POST", "/devices", {"device_id": device})
result = gowa.request("GET", f"/devices/{device}/login", timeout=60)["results"]
path = urllib.parse.urlsplit(result["qr_link"]).path
png = gowa.request("GET", path, raw=True)
fd = os.open("pair-qr.png", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "wb") as f:
    f.write(png)
print(f"Open pair-qr.png now; it expires in about {result['qr_duration']} seconds.")
print("Scan it from that linked account: WhatsApp > Linked devices > Link a device.")
print("Then delete pair-qr.png.")
