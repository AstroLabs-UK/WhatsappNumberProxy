"""Operator commands: stop | start | status | chats"""
import os
import sys
from pathlib import Path

from .gowa import Gowa


def main():
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    stop_file = Path(os.environ.get("RELAY_DATA", "/data")) / "STOP"
    if command == "stop":
        stop_file.touch(mode=0o600)
    elif command == "start":
        stop_file.unlink(missing_ok=True)
    elif command == "chats":
        # Prints identifiers to your terminal only, for filling in config.json.
        gowa = Gowa(os.environ.get("GOWA_URL", "http://gowa:3000"), "relay",
                    os.environ["GOWA_PASSWORD"])
        device = gowa.request("GET", "/devices/relay")["results"]
        print("spare account:", device.get("jid"))
        for chat in gowa.request("GET", "/chats?limit=50")["results"]["data"]:
            print(f'{chat["jid"]!s:40} {chat["name"]!r}')
        return
    elif command != "status":
        sys.exit(__doc__)
    print("STOPPED" if stop_file.exists() else "running")


if __name__ == "__main__":
    main()
