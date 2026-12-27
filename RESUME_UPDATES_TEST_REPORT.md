# Resume updates: offline checks

Base: `e196ea0c66da5f4a5ce7d5be0c5f0384cf503dd7`. Opt in with `"resume_updates": true` in `breaker`. There are no changes to ordinary pair or account limits, the 40-in-5 threshold, or the existing quick-resume and minute-clear settings. No live configuration, data, or credentials are in the archive.

All 192 tests passed using Python 3.13.18, including 12 new tests. The new tests used synthetic traffic, a controlled clock and timer, fake GOWA, and a localhost-only test of the operator start handoff. They covered the second warning and both resume notes inside one minute, a blocked third warning, incorrect or expired handoff tickets, ordinary quota exhaustion and recovery, deadline, STOP, hold, provider cooldown, disconnected devices, rejected provider sends, duplicate handling and restart without replay.

Manual resume still requires checking the cause, `breaker-resume <trip> --confirm-fixed`, and `start`. If ordinary quota is still exhausted, the running relay may wait up to about a minute before its one send attempt; `ctl status` shows the recorded result. If the process stops during the wait, it drops the notice. A later start does not resend it.

Real linked devices, WhatsApp provider pacing, and handset delivery were not tested. One local success confirms only provider acceptance, not delivery. Before relying on this feature, use a supervised live test with explicit permission, and restore any temporary breaker threshold after the test.
