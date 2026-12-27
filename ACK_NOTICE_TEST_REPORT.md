# Breaker acknowledgement notice: offline test report

Base: `2c827142ced51cbd8203f260a33fd1d5ec6c1b29` from `AstroLabs-UK/WhatsappNumberProxy`.
Python 3.13.18: 152 tests passed (137 existing and 15 new). Webhook signature tests
use localhost. Device, sender, route and message data are synthetic. No WhatsApp
messages were sent. The live server, settings and GitHub were not changed.

- Ten ordinary forwards, one alert, one review notice; 39 concurrent repeat
  reactions yield no extra send. The latch and STOP remain. Normal reactions
  still count, and neither reserved slot reduces normal quota.
- The notice accepts only the verified reaction event for the bound operator chat,
  device and account, on the active alert reference. Wrong, stale, unsigned,
  removed and duplicate reactions do not send. No arbitrary destination.
- The alert and acknowledgement notice have independent minute slots. Hard STOP
  (even during readiness), transition hold, provider cooldown, disconnected
  destination and restart before the reaction all fail closed.
- A provider throttle records the cooldown. Timeouts and interrupted attempts
  remain unconfirmed and count against the slot; nothing retries. A recorded
  send in flight blocks clearing the breaker. Traffic seen while paused is not
  replayed.

The new `breaker.ack_notice_to` setting is absent by default. This package has
no live configuration. Before any authorised cutover, verify the exact GitHub
commit, the current alert/operator and assistant endpoints, the webhook
subscription, and the stopped relay and rollback plan. Preserve current `.env`,
`config.json` except for the new opt-in field, the SQLite state, and pairing
volumes. Rebuild/recreate only the relay service. Check config, readiness and
state before starting; keep the production threshold and ordinary caps as they
were. Obtain separate permission for one supervised end-to-end trip, check both
receipts, then restore and verify the production settings before reopening.

GOWA acceptance is not delivery confirmation or proof that the assistant reacted.
The WhatsApp notice carries a generated trip ID only as a pointer to independent
server evidence. If the notice doesn't arrive or the safety check is inconclusive,
use the app to coordinate review; the relay stays paused.
