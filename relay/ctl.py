"""Operator commands: stop | start | status | check-config [path] | ready |
prepare-rollback | chats [device_id] | check-update | update"""
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import config
from .core import settled_at
from .gowa import Gowa


def check_config(path):
    """Offline: reads the file and environment only. Prints no identifiers."""
    try:
        cfg = config.load(path)
        for name in ("GOWA_PASSWORD", "WEBHOOK_SECRET"):
            config.secret(name)
    except (OSError, ValueError, TypeError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        sys.exit(f"config INVALID: {detail}")
    print(f"config OK: pairs={len(cfg.pairs)} accounts={len(cfg.accounts)} "
          f"rate_mode={cfg.rate_limit_mode} per_minute={cfg.max_per_minute} "
          + (f"account_per_minute={cfg.account_max_per_minute} "
             if cfg.rate_limit_mode == "per_minute" else f"per_hour={cfg.max_per_hour} ") +
          f"dry_run={cfg.dry_run} media={cfg.forward_media} "
          f"reactions={cfg.forward_reactions} mark_read={cfg.mark_read_on_reply}")
    if cfg.forward_reactions:
        print("reactions also need WEBHOOK_EVENTS=message,message.reaction for gowa")


def _database(data_dir):
    return sqlite3.connect(f"{(data_dir / 'state.db').resolve().as_uri()}?mode=ro", uri=True)


def ready(data_dir, url="http://127.0.0.1:8080/ready"):
    """The relay answers locally and its state database passes a quick check."""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=3) as res:
            ok = res.status == 200
        db = _database(data_dir)
        try:
            ok = ok and db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        ok = False
    return ok


def prepare_rollback(data_dir, config_path, now=None):
    """Engage STOP and report whether an older version could safely take over.
    Older versions cannot read all newer state, so it must have expired first."""
    (data_dir / "STOP").touch(mode=0o600)
    now = time.time() if now is None else now
    try:
        max_age = config.load(config_path).max_message_age_seconds
        db = _database(data_dir)
        try:
            until = settled_at(db, max_age)
        finally:
            db.close()
    except (OSError, ValueError, TypeError, sqlite3.Error):
        print("NOT SAFE: config or state could not be read. STOP is set.")
        return False
    if until > now:
        print(f"NOT SAFE for another {int(until - now) + 1}s. STOP is set; keep the relay "
              "stopped and run this again.")
        return False
    print("SAFE to switch versions. STOP is still set.")
    return True


def problems(data_dir):
    """Counts of sends that need a human look. They are never replayed."""
    totals = {"uncertain": 0, "failed": 0}
    try:
        db = _database(data_dir)
        try:
            for table in ("v2_seen", "v2_reaction"):
                for status, count in db.execute(
                        f"SELECT status, COUNT(*) FROM {table} GROUP BY status"):
                    if status in totals:
                        totals[status] += count
        finally:
            db.close()
    except sqlite3.Error:
        return None
    return totals


def main():
    command = sys.argv[1] if len(sys.argv) >= 2 else ""
    stop_file = Path(os.environ.get("RELAY_DATA", "/data")) / "STOP"
    if command == "stop":
        stop_file.touch(mode=0o600)
    elif command == "start":
        stop_file.unlink(missing_ok=True)
    elif command == "check-config":
        check_config(sys.argv[2] if len(sys.argv) > 2
                     else os.environ.get("RELAY_CONFIG", "/config/config.json"))
        return
    elif command == "prepare-rollback":
        path = os.environ.get("RELAY_CONFIG", "/config/config.json")
        sys.exit(0 if prepare_rollback(stop_file.parent, path) else 1)
    elif command == "ready":
        ok = ready(stop_file.parent)
        print("ready" if ok else "NOT ready")
        sys.exit(0 if ok else 1)
    elif command == "chats":
        # Prints identifiers to your terminal only, for filling in config.json.
        gowa = Gowa(os.environ.get("GOWA_URL", "http://gowa:3000"), "relay",
                    os.environ["GOWA_PASSWORD"],
                    sys.argv[2] if len(sys.argv) > 2 else "relay")
        device = gowa.request("GET", "/devices/" + urllib.parse.quote(gowa.device_id, safe=""))["results"]
        print("linked account:", device.get("jid"))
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
    if command in ("status", "start"):
        hold = 0.0
        try:
            db = _database(stop_file.parent)
            try:
                row = db.execute("SELECT value FROM v2_meta WHERE name='hold_until'").fetchone()
                hold = float(row[0]) if row else 0.0
            finally:
                db.close()
        except sqlite3.Error:
            pass
        if hold > time.time():
            print(f"transition hold: nothing forwards for another {int(hold - time.time()) + 1}s")
    if command == "status":
        totals = problems(stop_file.parent)
        if totals is not None:
            print(f"uncertain={totals['uncertain']} failed={totals['failed']} (not replayed)")


if __name__ == "__main__":
    main()
