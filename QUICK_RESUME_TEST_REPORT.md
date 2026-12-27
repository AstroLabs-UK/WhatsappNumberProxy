# Quick resume offline verification

Base: `af122b30d5e2820d2c80b8a5f19ef00a23629e65` (the acknowledgement-notice release).

- At 40 forwards in 5 minutes and the unchanged 10/min limit, a valid thumbs-up clears the first breaker without restarting the process. With an additional 40 forwards after a simulated service restart, the second trip stays latched and attempts both fixed notifications. Thumbs-up cannot clear it, even after the review window ends.
- At a deliberately lower threshold, a repeat inside the alert's minute still sends the review notice while the occupied user-alert slot blocks its alert. Occupying the review-notice slot does not block the alert. Neither alters ordinary quota.
- Wrong chat/alert/device, stale or duplicate reactions, own events, removal, manual STOP, transition hold, provider cooldown, disconnect, unfinished/uncertain sends and restart after the original trip cannot quick-resume. A STOP file removal error fails closed. Messages from the pause are dropped and aren't replayed.
- Existing acknowledgement-only tests still pass. No data, deployment config, credentials or real chat IDs are included in this package.

Run with Python 3.13 (the Docker image's Python): `python -m unittest discover -s tests`.

The suite uses synthetic events and fake GOWA. It does not verify real-handset delivery, provider availability or whether GOWA will accept two actual notifications in real conditions. Acceptance is not handset delivery. Typing mirroring is not included.
