"""Operator commands: stop | start | status | chats | check-update | update"""
import os
import sys
from pathlib import Path

from .gowa import Gowa


def main():
    command = sys.argv[1] if len(sys.argv) >= 2 else ""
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
    elif command == "check-update":
        from . import update as upd
        root = os.environ.get("UPDATE_ROOT", os.getcwd())
        try:
            info = upd.compare(project_root=root)
        except Exception as exc:
            print(f"check-update failed ({type(exc).__name__})", file=sys.stderr)
            sys.exit(1)
        print(upd.format_report(info))
        sys.exit(0 if info["status"] in ("up_to_date", "unknown") else 2)
    elif command == "update":
        from . import update as upd
        root = os.environ.get("UPDATE_ROOT", os.getcwd())
        dry = os.environ.get("APPLY_UPDATE") != "1"
        try:
            result = upd.apply_update(project_root=root, dry_run=dry)
        except Exception as exc:
            print(f"update failed ({type(exc).__name__}: {exc})", file=sys.stderr)
            sys.exit(1)
        if result["status"] == "dry_run":
            print(f"dry-run: would replace {len(result['files'])} files from {result['sha'][:12]}")
            for name in result["files"][:40]:
                print(f"  {name}")
            if len(result["files"]) > 40:
                print(f"  ... and {len(result['files']) - 40} more")
            print("Re-run with APPLY_UPDATE=1 to apply on the host (not inside the read-only container).")
            return
        print(f"applied {result['sha']} to {result['root']}")
        for step in result["next"]:
            print(f"next: {step}")
        return
    elif command != "status":
        sys.exit(__doc__)
    print("STOPPED" if stop_file.exists() else "running")


if __name__ == "__main__":
    main()
