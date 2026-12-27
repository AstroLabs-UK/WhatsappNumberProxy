# Typing mirror: offline checks

Base: `66c3b81068930a33f1cea570770d3cf7b81db767` (quick resume). Existing message limits, breaker settings and reaction settings stay as they are. Nothing is installed or enabled by this ZIP.

- 175 tests passed on Python 3.13.18, including the 160 existing tests and 15 typing tests.
- The typing tests used synthetic events, a controlled clock and fake transport, plus one localhost HTTP test from the signed webhook to the authenticated GOWA API shape. No contact or production service received test traffic.
- Tested: off by default, dry run, exact source and destination, a bound LID, group/audio/other-chat rejection, expiry without a pause webhook, same-second pause and replay handling, bounded calls under parallel traffic, STOP and breaker, provider cooldown, a transition hold, the ordinary minute limit, and stale events across quick resume. The typing path wrote no message, reaction, mapping, quota or breaker traffic rows.

The [pinned GOWA webhook docs](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/cc9fb54a997902514c3cbfd9b6b0332e3a919100/docs/webhook-payload.md#chat-presence-events) describe requiring an online session to receive typing. The [pinned API](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/cc9fb54a997902514c3cbfd9b6b0332e3a919100/docs/openapi.yaml) supports a chat-specific start and stop. Neither proves that the assistant sends the signal, that a real linked session gets the event, or that a handset shows and clears it.

To verify later, with permission for the proxy account to show online, use a supervised test on the intended linked account. Watch for a matching event and for the indicator and clear on the phone. Use a known typing-capable test contact on an isolated test route if needed to check the path separately. Do not change the production route to troubleshoot. If the assistant emits no event, keep the feature off. See the README for opt-in and rollback.
