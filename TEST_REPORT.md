# Test report

Command: `python3 -m unittest tests.test_relay tests.test_features tests.test_limits`
Result: **71 tests, all passed, on Python 3.12.3.**

**Python 3.13 was not available, so the suite has not been run on it.** To run it:

    docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src python:3.13-slim python -m unittest tests.test_relay tests.test_features tests.test_limits

No Docker build, deployment, live GOWA or WhatsApp traffic.

## Accounting bug
Reproduced on the previous patch with synthetic events (cap 40): 35 live sends, 5 dry runs, then the next live message was refused and STOP latched. After the fix it sends. Dry runs had also counted toward live reaction limits and repeat protection; both are fixed.

## Added coverage (19 tests)
Mixed dry/live accounting; mode validation and legacy defaults; per-pair and per-account limits and isolation; window rollover; restart; quota release and retention; reactions; provider Retry-After, bounded fallback backoff, WhatsApp 429 inside a 500, download/reaction throttles; connection retry; STOP; redacted log text. The 52 earlier tests pass unchanged.

## Behaviour to know
- `hourly` stays the default. `per_minute` has no hourly cap and no latched breaker.
- Over-limit and provider-paused messages are dropped, not queued.
- Provider pauses are new in both modes. Throttle shapes come from the pinned GOWA source and were tested only with mocks.
- A STOP already latched by dry runs stays until `python -m relay.ctl start`.

## Needs a phone or live check
The earlier list (media rendering, quotes, reactions, receipts, `@lid`, ZimaOS upgrade/rollback) is still open. Watch the logs when first raising the minute cap. Do not provoke a real provider throttle to test it.
