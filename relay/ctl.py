"""Operator commands: stop | start | status | check-config [path] | ready |
prepare-rollback | breaker-check |
breaker-resume <trip> | chats [device_id] | groups [device_id] | check-update | update"""
import os
import secrets
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

from . import config, same_chat
from .breaker import active_trip, describe, is_repeat, quick_state, stop_guard
from .core import settled_at
from .gowa import Gowa


def check_config(path):
    """Offline: reads the file and environment only. Prints no identifiers."""
    try:
        cfg = config.load(path)
        config.check_alert_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"))
        config.check_intake_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"))
        config.check_group_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"))
        config.check_group_webhook(cfg, os.environ.get("WHATSAPP_WEBHOOK_IGNORE_JIDS", ""))
        config.check_typing_events(cfg, os.environ.get("WEBHOOK_EVENTS", "message"),
                                   os.environ.get("WHATSAPP_PRESENCE_ON_CONNECT", "unavailable"))
        for name in ("GOWA_PASSWORD", "WEBHOOK_SECRET"):
            config.secret(name)
    except (OSError, ValueError, TypeError) as exc:
        detail = exc.strerror if isinstance(exc, OSError) else str(exc)
        sys.exit(f"config INVALID: {detail}")
    print("breaker=off" if cfg.breaker_forwards is None else
          f"breaker={cfg.breaker_forwards} forwards in {cfg.breaker_window_minutes}m, "
          f"operator {'set' if cfg.breaker_operator else 'not set'}")
    print(f"config OK: pairs={len(cfg.pairs)} accounts={len(cfg.accounts)} "
          f"rate_mode={cfg.rate_limit_mode} per_minute={cfg.max_per_minute} "
          + (f"account_per_minute={cfg.account_max_per_minute} "
             if cfg.rate_limit_mode == "per_minute" else f"per_hour={cfg.max_per_hour} ") +
          f"dry_run={cfg.dry_run} media={cfg.forward_media} "
          f"reactions={cfg.forward_reactions} mark_read={cfg.mark_read_on_reply}")
    if cfg.breaker_alert_endpoint:
        print("same-chat alert configured, with 1 extra send a minute for the alert only; "
              "handset delivery is not guaranteed")
    if cfg.breaker_resume_updates:
        print("resume updates on: separate repeat-alert, quick-resume and manual-resume slots")
    if cfg.breaker_quick_resume_minutes:
        print(f"quick resume on: one thumbs-up resume, then repeat trips held for review "
              f"for {cfg.breaker_quick_resume_minutes}m")
        if cfg.breaker_quick_resume_clears_minute:
            print("quick resume also clears the per-minute count: up to "
                  f"{2 * cfg.account_max_per_minute} ordinary sends can fall in one minute")
    elif cfg.breaker_ack_endpoint:
        print("acknowledgement notice configured, with a separate extra send a minute; "
              "the reaction never resumes forwarding")
    if cfg.typing_route:
        print("typing mirror configured for one direction; handset support unverified")
    if cfg.intake_route:
        print("message taking configured; third-party transport and assistant handling need a live test")
    if cfg.group_route:
        print(f"group mentions configured for {len(cfg.group_route[1])} group(s); "
              "the relay adds the group header, and nothing is ever sent into a group")
    replaced = sorted(name for name in config.MESSAGE_TEXT
                      if getattr(cfg.messages, name) != config.MESSAGE_TEXT[name])
    if replaced:
        print(f"custom wording: {len(replaced)} automated message(s) replaced in config "
              f"({', '.join(replaced)}); the third-party note marking is unchanged")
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
    stop_file = data_dir / "STOP"
    with stop_guard(stop_file):
        stop_file.write_bytes(b"")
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
    try:
        db = _database(data_dir)
        try:
            latched = active_trip(db)
        finally:
            db.close()
    except sqlite3.Error:
        latched = True
    if latched:
        print("NOT SAFE: the traffic breaker is tripped and older versions ignore it. "
              "Run breaker-check and breaker-resume first. STOP is set.")
        return False
    if until > now:
        print(f"NOT SAFE for another {int(until - now) + 1}s. STOP is set; keep the relay "
              "stopped and run this again.")
        return False
    print("SAFE to switch versions. STOP is still set.")
    return True


def breaker_check(data_dir, config_path, now=None):
    """Read-only safety check before a resume. Returns (trip row, list of problems)."""
    now = time.time() if now is None else now
    failures = []
    cfg = None
    try:
        cfg = config.load(config_path)
    except (OSError, ValueError, TypeError):
        failures.append("config is invalid")
    try:
        db = _database(data_dir)
        try:
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                failures.append("state database is damaged")
            row = active_trip(db)
            hold = db.execute("SELECT value FROM v2_meta WHERE name='hold_until'").fetchone()
            if hold and float(hold[0]) > now:
                failures.append("a transition hold is active")
            if row and row[3] == "sending":
                failures.append("the breaker alert may still be in flight")
            if row and same_chat.ack_notice_status(db, row[0]) == "sending":
                failures.append("the acknowledgement notice may still be in flight")
            if db.execute("SELECT 1 FROM v2_cooldown WHERE until>?", (now,)).fetchone():
                failures.append("a provider cooldown is active")
            if any(db.execute(f"SELECT 1 FROM {table} WHERE status='pending'").fetchone()
                   for table in ("v2_seen", "v2_reaction")):
                failures.append("a send is unfinished; wait, or restart the relay")
        finally:
            db.close()
    except (sqlite3.Error, ValueError):
        return None, failures + ["state could not be read"]
    if row is None:
        failures.append("the breaker is not tripped")
    if not (data_dir / "STOP").exists():
        failures.append("STOP is not set; run stop first")
    return row, failures


def breaker_resume(data_dir, config_path, trip, now=None, *, confirm_fixed=False):
    """Clear one named trip and its traffic counts. STOP and all other state stay."""
    now = time.time() if now is None else now
    try:
        # mode=rw never creates a missing database.
        db = sqlite3.connect(f"{(data_dir / 'state.db').resolve().as_uri()}?mode=rw",
                             uri=True, isolation_level=None)
        try:
            # The write lock is held from the final check to the commit, so no hold,
            # cooldown, send or trip can be recorded in between.
            db.execute("BEGIN IMMEDIATE")
            row, failures = breaker_check(data_dir, config_path, now)
            cfg = config.load(config_path) if not failures else None
            if cfg and cfg.breaker_alert_endpoint and not confirm_fixed:
                failures.append("explicit confirmation required after the loop cause is fixed")
            if failures or row[0] != trip:
                for failure in failures or ["that is not the current trip id"]:
                    print(f"refused: {failure}")
                return False
            db.execute("UPDATE v2_trip SET resumed_at=? WHERE trip=?", (now, trip))
            db.execute("DELETE FROM v2_traffic")
            if cfg.breaker_resume_updates and not cfg.dry_run:
                db.execute("UPDATE v2_resume_notice SET delivery='blocked', token=NULL WHERE "
                           "delivery IN ('awaiting_start','start_claimed','waiting')")
                db.execute("INSERT INTO v2_resume_notice (trip,kind,delivery) "
                           "VALUES (?,'manual','awaiting_start')", (trip,))
            db.execute("COMMIT")
        finally:
            db.close()          # rolls back anything not committed
    except (OSError, ValueError, TypeError, sqlite3.Error):
        print("refused: state or config could not be read, or is busy")
        return False
    print("breaker cleared. STOP is still set: run start when you are ready.")
    return True


def hold_ends(data_dir):
    """End of a recorded transition hold, or 0."""
    try:
        db = _database(data_dir)
        try:
            row = db.execute("SELECT value FROM v2_meta WHERE name='hold_until'").fetchone()
        finally:
            db.close()
        return float(row[0]) if row else 0.0
    except (sqlite3.Error, ValueError):
        return 0.0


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


def show_ack_notice(data_dir, trip):
    try:
        with closing(_database(data_dir)) as db:
            state = same_chat.ack_notice_status(db, trip)
            repeat = (db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_repeat_trip'").fetchone()
                      and is_repeat(db, trip))
            if repeat:
                print("repeat trip: thumbs-up cannot resume; manual review required")
            if state:
                print(("repeat-trip review notice: " if repeat else "acknowledgement notice: ") + {
                    "accepted": "accepted by GOWA (recipient delivery unverified)",
                    "blocked": "not sent (guard or transport unavailable)",
                    "not_sent": "not sent (provider refused or unreachable)",
                    "sending": "in progress", "uncertain": "delivery unknown (will not retry)",
                }.get(state, "delivery unknown"))
    except sqlite3.Error:
        print("acknowledgement notice: status unavailable")


NOTICE_STATUS = {
    "accepted": "accepted by GOWA (handset delivery unverified)",
    "waiting": "waiting for an ordinary slot, for up to about a minute; check status",
    "blocked": "not sent; safety, freshness, link or slot check did not pass",
    "not_sent": "not sent; provider refused or was unreachable",
    "uncertain": "delivery unknown; not retried",
    "sending": "in progress; not retried",
    "start_claimed": "start handoff not confirmed; check status; not retried",
}


def _open_rw(data_dir):
    return sqlite3.connect(f"{(data_dir / 'state.db').resolve().as_uri()}?mode=rw", uri=True)


def _resume_table_exists(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='v2_resume_notice'").fetchone()


def stop_forwarding(stop_file):
    with stop_guard(stop_file):
        stop_file.write_bytes(b"")  # hard STOP, never a breaker notification permit
        if (stop_file.parent / "state.db").exists():
            try:
                with closing(_open_rw(stop_file.parent)) as db, db:
                    if _resume_table_exists(db):
                        db.execute("UPDATE v2_resume_notice SET delivery='blocked', token=NULL "
                                   "WHERE delivery IN ('awaiting_start','start_claimed','waiting')")
            except sqlite3.Error:
                print("STOP set; resume notice status unavailable.")


def start_forwarding(stop_file, now=None):
    """Unlink STOP as before, claiming only a manual trip staged by breaker-resume."""
    now = time.time() if now is None else now
    with stop_guard(stop_file):
        if hold_ends(stop_file.parent) > now:
            sys.exit("refused: a transition hold is active; STOP left as it was. "
                     "Check status and run start after the hold ends.")
        if not (stop_file.parent / "state.db").exists():
            stop_file.unlink(missing_ok=True)
            return None
        try:
            with closing(_open_rw(stop_file.parent)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if active_trip(db):
                    sys.exit("refused: breaker is still latched; STOP unchanged")
                token = None
                if _resume_table_exists(db):
                    if stop_file.exists():
                        token = secrets.token_hex(24)
                        claimed = db.execute("UPDATE v2_resume_notice SET delivery='start_claimed', "
                                             "token=?, started_at=? WHERE delivery='awaiting_start' "
                                             "AND trip=(SELECT trip FROM v2_trip ORDER BY rowid DESC LIMIT 1)",
                                             (token, now)).rowcount
                        if not claimed:
                            token = None
                    db.execute("UPDATE v2_resume_notice SET delivery='blocked', token=NULL "
                               "WHERE delivery='awaiting_start'")
                if stop_file.exists() and db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='v2_intake_attempt'").fetchone():
                    db.execute("INSERT OR REPLACE INTO v2_meta VALUES ('intake_resume_at',?)",
                               (str(now),))
                stop_file.unlink(missing_ok=True)
                return token
        except (sqlite3.Error, OSError):
            # If the unlink succeeded but commit failed, the handoff never dispatches.
            sys.exit("start could not confirm state; check status before relying on forwarding")


def request_resume_notice(token, url="http://127.0.0.1:8080/resume-notice"):
    """Single local request after start. A failed response is not proof of no send."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=token.encode("ascii"), method="POST")
    try:
        with opener.open(req, timeout=20) as response:
            result = response.read(48).decode("ascii")
            return result if result in NOTICE_STATUS else "uncertain"
    except (OSError, UnicodeError):
        return "uncertain"

def main():
    command = sys.argv[1] if len(sys.argv) >= 2 else ""
    stop_file = Path(os.environ.get("RELAY_DATA", "/data")) / "STOP"
    if command == "stop":
        stop_forwarding(stop_file)
    elif command == "start":
        token = start_forwarding(stop_file)
        if token:
            result = request_resume_notice(token)
            print("manual resume notice: " + NOTICE_STATUS[result])
    elif command == "check-config":
        check_config(sys.argv[2] if len(sys.argv) > 2
                     else os.environ.get("RELAY_CONFIG", "/config/config.json"))
        return
    elif command == "prepare-rollback":
        path = os.environ.get("RELAY_CONFIG", "/config/config.json")
        sys.exit(0 if prepare_rollback(stop_file.parent, path) else 1)
    elif command in ("breaker-check", "breaker-resume"):
        path = os.environ.get("RELAY_CONFIG", "/config/config.json")
        if command == "breaker-resume":
            if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] != "--confirm-fixed"):
                sys.exit("usage: breaker-resume <trip id from breaker-check> [--confirm-fixed]")
            sys.exit(0 if breaker_resume(stop_file.parent, path, sys.argv[2],
                                      confirm_fixed=len(sys.argv) == 4) else 1)
        row, failures = breaker_check(stop_file.parent, path)
        if row:
            print(describe(row))
            show_ack_notice(stop_file.parent, row[0])
        for failure in failures:
            print(f"FAIL: {failure}")
        if not failures:
            print(f"PASS. Fix the cause of the loop, then run: breaker-resume {row[0]} --confirm-fixed")
        sys.exit(1 if failures else 0)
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
    elif command == "groups":
        # Prints group identifiers to your terminal only, for filling in config.json.
        gowa = Gowa(os.environ.get("GOWA_URL", "http://gowa:3000"), "relay",
                    os.environ["GOWA_PASSWORD"],
                    sys.argv[2] if len(sys.argv) > 2 else "relay")
        device = gowa.request("GET", "/devices/" + urllib.parse.quote(gowa.device_id, safe=""))["results"]
        print("linked account:", device.get("jid"))
        for group in gowa.request("GET", "/user/my/groups?limit=100")["results"].get("data", []):
            print(f'{group.get("jid")!s:40} {group.get("name")!r}')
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
    if command in ("status", "start"):
        try:
            db = _database(stop_file.parent)
            try:
                row = active_trip(db)
            finally:
                db.close()
        except sqlite3.Error:
            row = None
        if row:
            print(describe(row))
            show_ack_notice(stop_file.parent, row[0])
            print("nothing forwards until breaker-resume, then start")
    if command == "status":
        try:
            with closing(_database(stop_file.parent)) as db:
                notice = same_chat.resume_notice_status(db)
                if notice:
                    kind, delivery = notice
                    print(f"{kind} resume notice: " + NOTICE_STATUS.get(delivery, "unknown"))
                watch = quick_state(db)
                if watch and watch[1] >= time.time():
                    print(f"quick resume used: repeat-trip watch has {int(watch[1] - time.time()) + 1}s left")
        except sqlite3.Error:
            pass   # pre-quick-resume database, or the existing state check reports the problem
        totals = problems(stop_file.parent)
        if totals is not None:
            print(f"uncertain={totals['uncertain']} failed={totals['failed']} (not replayed)")


if __name__ == "__main__":
    main()
