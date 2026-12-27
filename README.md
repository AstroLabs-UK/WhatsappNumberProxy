# WhatsApp Number Proxy

A self-hosted relay that forwards messages both ways between two WhatsApp chats via a spare WhatsApp number. Stack: Docker Compose, [GOWA](https://github.com/aldinokemal/go-whatsapp-web-multidevice) (pinned) and a small Python service.

## How it works

The spare account is the middleman. GOWA pairs with it as a linked device and passes incoming events to the relay. The relay checks who sent each message and sends a new message to the other chat using the spare account:

- **Personal chat → target chat:** message the spare number from your personal account; the spare account sends the same content to the target chat.
- **Target chat → personal chat:** when the target account replies to the spare number, the spare account sends the reply to your personal chat.

The recipient sees the spare number as the sender. The relay uses ordinary WhatsApp messages and does not merge chat histories.

## Features (all new ones are off by default)

| Feature | Switch | Notes |
|---|---|---|
| Two-way text and quoted replies | on | A quote with no known mapping is sent unquoted |
| Several isolated pairs | `accounts` + `pairs` | See `config.pairs.example.json`. Legacy one-pair config needs no edits |
| Photo, video, voice note, audio, document, sticker | `forward_media` | See accepted formats below |
| Reactions: add, change, remove | `forward_reactions` + `WEBHOOK_EVENTS` | Only for messages the relay forwarded or received and mapped |
| One-way typing indicator (experimental) | `typing_from` + opt-in online status | Text typing only, on one existing pair |
| Read receipt on the source message | `mark_read_on_reply` | After any successful forward, quoted or not (the key name is historical) |

**Never forwarded:** groups, broadcasts, calls, contact online/offline status, history, view-once, disappearing media, video notes, locations, contacts, polls, edits and deletions. Plain text in a disappearing chat is still forwarded, as before.

### Pairs

Each endpoint is a linked account plus a one-to-one chat and belongs to one pair only. Self-pairs, overlaps and using a linked account as a chat are rejected. There is no fan-out or multi-hop routing. A pair may span two linked accounts. Pair each extra account with `python3 pair.py <device_id>` (with `compose.pair.yaml` active) and list chats with `python -m relay.ctl chats <device_id>`. Use the same ID form (phone or `@lid`) that the webhook reports; the relay cannot tell offline that two forms are the same person. Changing or renaming a pair resets its state; see Safe state transitions.

Echo and repeat protection are per pair. How sending limits apply depends on the mode below.

### Rate limits

**`"rate_limit_mode": "hourly"` (default, and every existing config).** `max_per_minute` (5) and `max_per_hour` (40) are shared by all pairs. Reaching either latches the global STOP until you run `ctl start`. Reactions have their own count and are dropped without latching STOP.

**`"rate_limit_mode": "per_minute"` (opt-in).** Rolling 60-second windows, no hourly cap and no latch:

| Key | Meaning | Default | Allowed |
|---|---|---|---|
| `max_per_minute` | each pair, both directions | 5 | 1–20 |
| `account_max_per_minute` | each sending linked account, across its pairs | 10 | `max_per_minute` to 30 |

Messages and reactions share these budgets. Remove `max_per_hour` when selecting this mode:

    "rate_limit_mode": "per_minute",
    "max_per_minute": 10,
    "account_max_per_minute": 20

A pair at its cap pauses while other pairs carry on, as far as the account budget allows. **Over-limit messages are dropped, not queued or replayed.** The ceilings are this relay's guardrails, not a WhatsApp allowance: 30 a minute sustained is 1,800 an hour, and a loop whose text keeps changing continues at the cap until you STOP it. Raise limits gradually.

Dry runs are counted only against other dry runs, in both modes, and never latch STOP. A STOP latched by an earlier version stays until `ctl start`. Switching back to `hourly` counts the last hour's sends, so wait an hour first or it may latch at once.

**Provider throttles** apply in both modes. A 429 from GOWA (send pacing or WhatsApp's reach-out restriction), or a recognised WhatsApp rate-limit error, pauses that linked account for `Retry-After` (at most 24 hours), or else 60 seconds doubling to 15 minutes. The pause survives restarts. Messages arriving during it are dropped. The throttled request is not retried.

**Logs** use numbers in config order, never identifiers. Times are UTC.

| Log starts with | Meaning |
|---|---|
| `local limit: scope=pair` or `scope=account` | Your per-minute cap; `pause_ends` is the earliest time a slot frees |
| `local limit reached (...)` | Hourly mode; STOP is latched |
| `provider throttle:` / `provider pause:` | GOWA or WhatsApp; `pause_ends` shown |
| `STOP active` | Emergency stop; only `ctl start` ends it |

`local pause over` is logged when that pair's next message is accepted.

### Reactions

Set `"forward_reactions": true`, add `WEBHOOK_EVENTS=message,message.reaction` to `.env`, then run `docker compose up -d --no-build`. Leave raw events, outgoing events, auto-read and auto-download off.

### Typing indicator (experimental)

Off by default. The proxy can mirror incoming text typing from one existing
endpoint to its counterpart. In a legacy setup that means Instinct to personal
only. The relay never fakes a typing signal based on a forwarded message.
Supported on a single linked account. No groups, other contacts, or recording
indicators are mirrored, and this feature sends no messages or read receipts.

**Before enabling:** [GOWA's docs](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/cc9fb54a997902514c3cbfd9b6b0332e3a919100/docs/webhook-payload.md#chat-presence-events)
say the linked session must be marked available to receive typing events.
That can make the proxy number appear online to other people according to its
WhatsApp privacy settings, even while forwarding is paused. Only opt in if that
is acceptable. Confirm GOWA has only the intended proxy account linked before
enabling: this GOWA setting applies to every linked slot on that instance.
Offline tests do not prove that Instinct emits typing for the
proxy chat, that WhatsApp delivers those events to the linked session, or that
an indicator or clear reaches the handset. Test all three before relying on it.

After checking the exact existing source endpoint, add a top-level entry to
`config.json` (example IDs only):

```json
"typing_from": {"device_id": "relay", "chat": "20000000012@s.whatsapp.net"}
```

In `.env` add `chat_presence` to the existing `WEBHOOK_EVENTS` list (for example,
`WEBHOOK_EVENTS=message,message.reaction,chat_presence` when reactions are already
subscribed). Set `WHATSAPP_PRESENCE_ON_CONNECT=available`. Keep presence pulse,
raw webhooks, outgoing webhooks and auto-read off. Keep the existing webhook
secret and private network. Run `check-config` against the staged environment
before a supervised GOWA and relay restart. If there is a device-specific
webhook filter, it must also allow `chat_presence` on the existing signed path.

The relay drops stale, duplicate, out-of-order and mismatched updates. If GOWA
provides a LID and a normalized phone JID for the same sender, the relay checks
that pairing in the signed event. It never guesses the match. Only one pulse is
active at a time. There is at most one start attempt every six seconds per
running relay and at most one clear attempt per start. The clear is attempted on
an incoming pause, a forwarding pause or expiry (six seconds from the local
start attempt, plus the timer check). New starts are blocked during STOP, breaker
latch, transition hold, message limit or provider cooldown. The clear can run
during STOP because it only removes our signal. If GOWA is unreachable, the
relay crashes, or the provider has throttled the account, clearing depends on
WhatsApp's own expiry. The handset timing is not verified. Typing doesn't use
message slots or count toward a breaker trip. It is never queued, replayed or
retried. No chat-presence payload or typing state is stored by the relay.

To turn this off, remove `typing_from` and `chat_presence`, restore
`WHATSAPP_PRESENCE_ON_CONNECT=unavailable` (or remove the override) and recreate
both services when it is safe to restart them. No pairing or data reset is
needed. Remove `typing_from` before rolling back to a version that predates it.

### Media

Bytes, declared MIME type and any document extension must agree, otherwise nothing is sent. Accepted: JPEG/PNG photos; MP4/MKV/AVI video; Ogg Opus voice notes; Ogg, MP3, M4A, AAC, AMR, WAV, FLAC audio; WebP stickers; and as documents PDF, ZIP, Office/OpenDocument, TXT, CSV and the image, video and audio types above. `max_media_bytes` (default 15 MB) and `media_download_timeout_seconds` apply. The relay only reads GOWA's `statics/media/` path and never follows a URL from a message. GOWA may re-encode voice and stickers.

The relay deletes its temporary files. **GOWA keeps its own copy of each downloaded file** in the `gowa_statics` volume. To clear copies older than an hour:

    docker compose exec gowa find /app/statics/media -type f -mmin +60 -delete

### Read receipts

The pinned GOWA passes exactly the one message ID to WhatsApp, on the account and chat where it arrived. With read receipts disabled in WhatsApp privacy settings it sends a self-only receipt. A pair can opt out with `"mark_read": false`. Failed, skipped, dry-run and uncertain forwards are never marked. A receipt means the relay forwarded the message, not that anyone saw it. Check on a phone how WhatsApp displays earlier messages.

### Delivery, STOP and checks

- Only requests that never reached GOWA (connection refused or name lookup failed) are retried, up to three attempts. Timeouts and server errors are recorded as uncertain and never replayed. `python -m relay.ctl status` shows the counts.
- STOP and dry run block sends, retries, downloads, reactions, receipts and typing starts. A request already in flight cannot be recalled. A typing clear may still run during STOP.
- `python -m relay.ctl check-config` validates config and secrets offline. `python -m relay.ctl ready` checks only the local relay and state database, not WhatsApp.
- Mappings and dedupe survive restarts and expire after `id_map_ttl_seconds` (dedupe is kept at least an hour).

## Testing

    python -m unittest discover -s tests

## Sustained-traffic breaker (off unless configured)

A loop whose text keeps changing passes dedupe and echo checks, and a per-minute cap only slows it. The breaker pauses the **whole relay** once any one pair reaches N forwards (messages and reactions, both directions) in a rolling W minutes. Both values are yours to choose; there is no default:

    "breaker": {"forwards": <N>, "window_minutes": <W>}

The Nth sent or uncertain forward trips the breaker. In-flight sends temporarily use breaker capacity, but do not trip the breaker merely because they were reserved. New events arriving at that capacity are dropped, not queued, even if a reservation later fails. Dry runs are not counted. A trip is saved to disk, sets STOP and survives restarts. No messages that arrived during a pause are replayed.

**Experimental same-chat alert (off unless opted in).** For `per_minute`
mode only, `breaker.same_chat_alert` may name a single existing route endpoint
with `device_id` and `chat`. It cannot add a route. Verify that this is the
operator's own one-to-one chat on the same linked account used today; the
receiver will accept no alternate ID, device or conversation. Leave the
ordinary `forward_reactions` switch unchanged. Subscribe GOWA to `message` and
`message.reaction` in `WEBHOOK_EVENTS`; keep the existing webhook authentication
and network restrictions. Do not enable on production before verifying the
actual handset and reaction event in a supervised test.

On a fresh local breaker trip the relay may send one fixed notice with no chat
content through the existing GOWA link. The notice has its own slot: one send
a minute on top of the pair and account limits, usable by nothing else, and it
takes no ordinary slot. With limits of 10 that is at most 11 a minute. Each
trip gets one attempt. A second user-facing alert within a minute is suppressed;
with quick resume enabled, the repeat-trip review notice uses its own slot.
If the session is not connected and logged in to the expected account, or a
provider cooldown, transition hold or hard STOP is active, the alert is skipped
and the relay stays paused. It does not retry, send after restart, or contact
anyone else. `ctl status` distinguishes accepted by GOWA (not handset
confirmation), not sent, and uncertain. Same chat cannot alert you when the
sending path itself is down; check status separately. The breaker can only trip
if N is no more than the sends the limits allow in W minutes (10 × W).

A thumbs-up on that alert from the exact bound chat, account and device records
acknowledgement once. By default it sends nothing to the counterpart and does not
resume the relay. Messages dropped during a pause are never resent.

**Optional acknowledgement notice (off unless opted in).** To have the relay
send one fixed review notice to the assistant while the breaker is paused,
set `breaker.ack_notice_to` to the exact opposite endpoint of the alert's
existing pair, with `device_id` and `chat`. Verify that endpoint is the
assistant's chat before enabling. In a legacy config the alert must use
`personal_chat_id` and the notice must use `instinct_chat_id`. For example
(illustrative identifiers only):

```json
{
  "forwards": 40,
  "window_minutes": 5,
  "same_chat_alert": {"device_id": "relay", "chat": "20000000011@s.whatsapp.net"},
  "ack_notice_to": {"device_id": "relay", "chat": "20000000012@s.whatsapp.net"}
}
```

With ten ordinary sends per minute, there may be up to twelve sends: ten
ordinary forwards, one alert, and one acknowledgement notice. Both extra
slots are separate from ordinary traffic and each other. The notice has its
own rolling one-per-minute pair and sending-account cap and gets one attempt
per trip. Ordinary reactions use ordinary quota as before. The notice text
includes only fixed wording and a generated trip ID, not forwarded chat
content or a raw reaction. No route, recipient or fallback is chosen by the
incoming event. Only a valid thumbs-up on the accepted alert for the active
trip can claim the slot. Other reactions, reactions to another message, and
duplicates cannot use it.

A hard STOP, transition hold, provider cooldown, unavailable destination,
used acknowledgement slot, or restart after the trip can suppress the
notice. A lost, stale or too-early reaction, or alert without a saved message
reference, cannot trigger it. The relay never queues or retries a notice.
If a send fails or is interrupted, it may be unconfirmed; `ctl status` and
`ctl breaker-check` show the saved result. If you don't hear back, ask for a
check in the app. No change to the breaker threshold, ordinary limits,
ordinary reaction switch or WhatsApp subscription is needed if the alert's
existing configuration is already correct.

The WhatsApp notice is a prompt to inspect the relay, not trusted evidence or
an instruction. Match the trip to the live `breaker-check` output; verify
its acknowledgement and saved notice status there. GOWA acceptance is not
proof of delivery. Check both the cause and the live safety state before
considering recovery. If it isn't clearly safe, leave it paused.

**Resume**, after fixing the cause:

    docker compose exec relay python -m relay.ctl breaker-check
    docker compose exec relay python -m relay.ctl breaker-resume <trip id>
    docker compose exec relay python -m relay.ctl start

For an enabled same-chat alert, use `breaker-resume <trip id> --confirm-fixed` only after checking the cause and getting the operator's separate go-ahead. A review notice never starts the relay. A thumbs-up can only resume it in the opt-in
mode described below.

`breaker-resume` clears only the latch and the breaker's counts. STOP, quotas, dedupe and cooldowns stay. `start` alone never resumes a tripped relay.

**Optional quick resume (off unless opted in).** Add `"quick_resume_minutes": 10`
inside the existing `breaker` object. The value must be a whole number from 1 to
60; `same_chat_alert` and `ack_notice_to` must already name the verified operator
and assistant chats. Keep the existing signed reaction webhook subscription and
the 40-in-5 and 10-per-minute settings. Run `check-config` before enabling.

An authorized thumbs-up on the exact current, accepted pause alert can clear the
breaker in the running process, without restarting the service. Any separate
STOP, transition hold, provider cooldown, disconnected or unconfirmed linked
account, pending send or recent uncertain send prevents quick resume. An alert
created by a previous process cannot quick-resume the relay; ask for a check in
the app if that happens. If the quick-resume safety checks fail, the existing
acknowledgement notice may still ask the assistant to check. Use `ctl stop` for
manual stops so it cannot race the automatic removal of the breaker-owned marker.

By default only the traffic breaker counts reset. The ordinary quotas, alert
slots, dedupe and mappings remain. A full ordinary minute can still drop traffic
until slots free (see the option below). Delayed webhooks from the pause (including the resume second, since
WhatsApp timestamps have second precision) are not forwarded. Nothing is replayed.

A second breaker trip during the stored watch window, measured from quick
resume, remains paused even after the watch window expires or the process
restarts. It independently attempts one fixed review notice to the assistant
(no reaction needed), using the existing acknowledgement notice slot. It also
attempts a user-facing repeat alert. Either send can be blocked by a used slot,
a provider cooldown, a hard STOP, unavailable transport, or a restart during the
attempt. There are no retries or deferred sends. At 10/min a fresh 40-forward
trip needs at least 3 minutes, so a one-minute watch would miss it. A failed or
unconfirmed notification does not clear the second pause. `ctl breaker-check`
shows whether this is a repeat trip and the review notice result. If no alert or
follow-up comes through, use the app to request a check.

**Optional: clear the per-minute count too (off unless opted in).** Add
`"quick_resume_clears_minute": true` next to `quick_resume_minutes`, which must
then be at least 10. A completed quick resume (your thumbs-up on the current
alert) also stops counting earlier ordinary sends toward the pair and account
per-minute caps. So with caps of 10, **up to 20 ordinary messages can go in one
minute**, plus the separate alert or notice. That is a bigger burst for WhatsApp
to judge. It happens at most once per watch window.

Nothing else clears the count: not a repeat trip, an old or duplicate reaction,
a restart, STOP, a transition hold or a provider cooldown. The alert and notice
slots, hourly send history, dedupe and repeated-text protection are unchanged,
and dropped messages are not replayed. A restart within a minute of a quick
resume counts those earlier sends again, which is the stricter side.

A repeat trip can be reached sooner because sends are not held back first. With
40-in-5 and 10 a minute it still needs at least 3 minutes. If the breaker
threshold is 10 or less, a repeat trip can happen within seconds; its in-chat
alert may then be blocked by the one-a-minute alert slot, while the review
notice has its own slot.

To turn it off, remove the line. Remove it before going back to an older
version, which rejects unknown `breaker` keys.

**Optional: repeat warning and messages after resume.** Add `"resume_updates": true`
inside `breaker`, alongside the existing `quick_resume_minutes` and bound alert
and review routes. It is off by default. The option reserves three independent
one-send-per-minute slots per pair and per sending account:

- A fallback just for a repeat-trip warning when the normal alert slot is used.
  The repeat trip still stays paused for review. Its review notice uses its old slot.
- One for the fixed message "The relay has been reset. You can type again."
  after a successful thumbs-up resume.
- One for the same fixed message after an approved `breaker-resume` followed by
  `ctl start`. Clearing the latch alone sends nothing. Starting after an ordinary
  STOP sends nothing. The two resume notices cannot use each other's slots.

Both resume notices go to `same_chat_alert`, never to the review endpoint. If
ordinary forwarding is still at its cap, the running relay waits up to about a
minute for a slot before trying the single notice. It checks the bound link again,
and cancels if stopped, tripped again, held, cooled down, or no longer safe. A
stop followed by another start does not bring a canceled notice back. No notice
is retried after a send attempt or replayed after restart. `ctl start` reports
the manual handoff outcome, and `ctl status` shows the latest recorded result.
Provider acceptance does not confirm handset delivery. Use the app to check if
no notice arrives.

Ordinary pair and account limits, breaker thresholds and existing settings do
not change. If `quick_resume_clears_minute` is enabled, its existing burst
allowance still applies; the new slots add only these fixed messages. Remove
`resume_updates` before rolling back to a version that does not know that key;
follow the safe rollback procedure below.

Remove `quick_resume_minutes` (and `quick_resume_clears_minute` and `resume_updates`) to go back to acknowledgement-only behavior.
Changing or disabling this setting does not clear a latched trip. Keep `data/`
and the existing config/route secrets on upgrade. Test both trips under supervision
before relying on quick resume on a real handset.

**Rollback.** To return to the alert-only release, remove `ack_notice_to` and keep the existing alert configuration; stop and follow the safe rollback procedure below. Older versions without the sustained-traffic breaker reject the `breaker` key, so remove it (or restore the old `config.json`). They ignore the latch and only honour STOP. Resume the breaker before `prepare-rollback`, which refuses while it is tripped.

## Safe state transitions

Quota, dedupe, echo history, mappings, provider pauses and the STOP file live in `data/`. Never delete it or restore it from a backup: an older copy forgets recent sends. If you must, run `ctl stop` first and wait at least an hour, and longer than any provider pause, before `ctl start`.

The relay sets STOP and holds all forwarding when recent state no longer fits: `WEBHOOK_SECRET` changed, a pair or endpoint was changed or removed, or one-pair config was converted to `accounts`/`pairs`. It logs `unsafe transition ... hold_ends=`. `ctl start` removes STOP but cannot shorten the hold. **Recovery:** restore the previous config or secret if the change was accidental, wait until the hold ends (usually an hour), check `ctl status`, then `ctl start`. Adding a new pair is safe. State from a newer schema stops the relay from starting; go back to the newer version.

The first upgrade cannot detect a changed secret or chat ID, because earlier versions did not record them. Do not change either while upgrading.

## ZimaOS upgrade

Supported from the original release and the earlier media patch. Run in your existing project directory over SSH. The project name `wa-relay` keeps the same pairing volumes. Never use `docker compose down -v`.

    docker compose exec relay python -m relay.ctl stop
    sleep 180
    docker compose stop
    mkdir -m 700 ../wa-backup && cp -a . ../wa-backup/          # contains secrets
    docker compose run --rm --no-deps -T --entrypoint tar gowa czf - -C /app/storages . > ../wa-backup/gowa-storages.tgz
    mkdir ../wa-new && unzip WhatsAppNumberProxy-media.zip -d ../wa-new   # adjust the ZIP path
    diff -u compose.yaml ../wa-new/WhatsappNumberProxy-main/compose.yaml   # keep any local edits
    cp -a ../wa-new/WhatsappNumberProxy-main/. .
    docker compose build relay
    docker compose run --rm --no-deps relay python -m relay.ctl check-config
    docker compose up -d --no-build
    docker compose exec relay python -m relay.ctl ready
    docker compose exec relay python -m relay.ctl status

STOP is still set. When ready, run `docker compose exec relay python -m relay.ctl start`. Messages that arrived while stopped are not replayed.

## Rollback

Older versions cannot read the newer quota, dedupe and provider-pause records, so those must expire first. Run this while the **new** version is still installed:

    docker compose stop relay
    docker compose run --rm --no-deps relay python -m relay.ctl prepare-rollback

It sets STOP and prints `NOT SAFE for another Ns` until everything has expired: an hour after the last send, longer during a provider pause. Run it again after that. **Continue only after it prints `SAFE`:**

    docker compose stop
    cp -a ../wa-backup/compose.yaml ../wa-backup/compose.pair.yaml ../wa-backup/Dockerfile ../wa-backup/pair.py ../wa-backup/config.json .
    rm -rf relay && cp -a ../wa-backup/relay .
    docker compose build relay
    docker compose up -d --no-build
    docker compose exec relay python -m relay.ctl start

Keep the current `data/` and both volumes. The restored `config.json` must have the same chats and `.env` the same secret. The original release supports one pair only, and still counts dry runs against its live limits.

## Checking for upstream updates

Updates are **opt-in and host-side**. The relay container is read-only and never rewrites its own image or your secrets.

```bash
# Compare local VERSION (or git HEAD) to GitHub main
python -m relay.ctl check-update

# Preview files that would be replaced
python -m relay.ctl update

# Apply on the Docker host only (keeps config.json, .env, data/)
APPLY_UPDATE=1 python -m relay.ctl update
docker compose build relay && docker compose up -d relay
```

Or use the helper from the project directory:

```bash
./scripts/check-and-update.sh              # check only
APPLY_UPDATE=1 ./scripts/check-and-update.sh # apply + rebuild relay
```

Environment knobs (optional):

| Variable | Default | Purpose |
|----------|---------|---------|
| `UPDATE_REPO` | `AstroLabs-UK/WhatsappNumberProxy` | GitHub `owner/name` |
| `UPDATE_BRANCH` | `main` | Branch to track |
| `UPDATE_ROOT` | current directory | Project root to compare/apply |
| `GITHUB_TOKEN` | unset | Optional API token for higher rate limits |
| `APPLY_UPDATE` | unset | Must be `1` to apply |

There is **no** in-process auto-apply loop. If you want periodic checks, add a host cron that runs `check-update` and notifies you; only apply after review. **Do not apply an upstream update until these pair, media and receipt changes are merged there:** they will be overwritten by an apply from GitHub—commit or back up those changes first.

## Licence

**All Rights Reserved.** This applies to the original WhatsApp Number Proxy code only.

### Third-party licence

GOWA is licensed under the [MIT licence](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/813fde0425d4c5268e85eda0b45a61ecafcc15d1/LICENCE.txt). If you redistribute copies or substantial portions of GOWA, include its copyright notice and licence text. That licence applies to GOWA and does not set the licence for this repository.
