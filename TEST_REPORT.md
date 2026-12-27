# Sustained-traffic breaker: report

## What was run
Python **3.12.3**: `python3 -m unittest tests.test_relay tests.test_features tests.test_limits tests.test_transitions tests.test_breaker`: **107 tests passed** (86 existing, unchanged, and 21 new). Also a one-off check that the previous ZIP's code rejects the `breaker` key and stays stopped with STOP set.

**Python 3.13 was not available and nothing was run on it.** To run:

    docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD":/src:ro -w /src python:3.13-slim python -m unittest tests.test_relay tests.test_features tests.test_limits tests.test_transitions tests.test_breaker

Synthetic data and fake transports only. No Docker build, deployment, real messages or alerts.

## Choices to check
- A trip on one pair pauses the whole relay.
- The Nth forward is delivered, then the pause starts. It may not get a read receipt.
- Sent and uncertain forwards count; refused, failed and dry-run ones do not.
- Resume takes `breaker-resume <trip id>` and then `start`.
- Thumbs-up includes skin-tone variants.

## False pauses
A busy human chat, a burst of reactions or a large photo album can reach N. Every pair then stops, and messages sent meanwhile are lost.

## Loops it will not catch
- Fewer than N forwards in every W-minute window: the loop runs indefinitely.
- N set higher than your other limits allow in W minutes: the breaker never trips. With a per-minute cap C, about C × W forwards is the most one pair can reach, so choose N no higher than that.
- It limits damage rather than detecting loops: up to N forwards go out first, and again after each resume if the cause remains.

## Still needed for real use
**Notifier** (none included; status says so): implement `Notifier.send` over a channel independent of the relay, GOWA and both accounts; enforce a time limit; no internal retries; raise `NotDelivered` only when certain; return a stable message reference; pass it to `Relay` in `server.py`. A slow call holds one webhook request.

**Thumbs-up adapter** (no HTTP route or Compose wiring included): verify the channel's own events, translate to the JSON fields `type, action, emoji, message_ref, from`, sign with a new secret using `ack_signature`, and call `breaker.acknowledge`. It also needs that secret passed as `ack_secret`, and `breaker.operator` in config. An uncertain delivery has no reference, so it cannot be acknowledged.

## Rollback
Older code rejects the `breaker` config key: remove it or restore the old `config.json`. Older code ignores the latch but honours STOP, so do not run `start` there while the cause remains. Preferably run `breaker-check`, `breaker-resume`, then `prepare-rollback` and wait for `SAFE` (it refuses while tripped). Keep `data/`.
