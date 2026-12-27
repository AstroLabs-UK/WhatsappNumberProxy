# Quick resume clearing the per-minute count: offline checks

Base: `66c3b81` plus the typing mirror. Off unless `"quick_resume_clears_minute": true` is added to `breaker`. Nothing is installed or enabled by this ZIP.

- 180 tests passed on Python 3.13.18 (175 before, 5 new).
- Tested with fake transport and a controlled clock: off by default; needs a watch of 10 minutes or more; a second batch goes straight after a resume; at most 20 ordinary sends in that minute; dropped messages are not replayed; ten thumbs-ups at once give one resume; a repeat trip stays held with no second clear; no clear on a hard STOP, transition hold, provider cooldown, disconnected link, uncertain send, stale or wrong reaction, restart or a failed STOP removal; a restart after a clear counts the earlier sends again.
- Not tested: a real WhatsApp account or handset, or how WhatsApp treats the larger burst.
