# Test report

Command: `python3 -m unittest tests.test_relay tests.test_features tests.test_limits tests.test_transitions`
Result: **86 tests, all passed, on Python 3.12.3.**

**Gap: Python 3.13 was not available, so nothing has been run on it.** To run:

    docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src python:3.13-slim python -m unittest tests.test_relay tests.test_features tests.test_limits tests.test_transitions

## State transitions (15 new tests)
- Restarts: each new text sends once in both directions; redelivery, stopped, uncertain and expired messages do not replay.
- Upgrade: original-release dedupe, echo, repeat and hourly/minute quota are honoured, including window rollover; earlier-patch sends fill the per-minute ledger.
- Fail closed: changed secret, changed or removed pair, format conversion, newer schema, long provider pause.
- Rollback readiness: waits for the quota window, dedupe freshness and provider pause; unreadable state is unsafe; STOP stays set.

A separate one-off check (not in the ZIP) ran the real code of the original release and both earlier patches against one data directory with the new version: upgrade, restart, rollback, re-upgrade. Each passed: 8 eligible texts, 8 sends, no replays.

## Fixed in this pass
The previous build ignored the original release's recent quota, echo and repeat history after an upgrade. No default or maximum live cap changed; provider pauses, backoff and STOP are unchanged.

## Limits of what was shown
- Messages arriving during STOP, a transition hold or a pause are dropped by design. Messages arriving while the relay is down depend on GOWA redelivery, which was not tested.
- Rollback safety relies on running `prepare-rollback` and waiting for `SAFE`; old code cannot enforce it.
- The first upgrade cannot detect a changed secret or chat ID. Restored old `data/` cannot be detected.
- State is timed by the system clock; a large clock jump affects expiry.
- No Docker build, ZimaOS run, live GOWA or WhatsApp traffic. The earlier phone checks are still open.
