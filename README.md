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
| Read receipt on the source message | `mark_read_on_reply` | After any successful forward, quoted or not (the key name is historical) |

**Never forwarded:** groups, broadcasts, calls, presence, history, view-once, disappearing media, video notes, locations, contacts, polls, edits and deletions. Plain text in a disappearing chat is still forwarded, as before.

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

### Media

Bytes, declared MIME type and any document extension must agree, otherwise nothing is sent. Accepted: JPEG/PNG photos; MP4/MKV/AVI video; Ogg Opus voice notes; Ogg, MP3, M4A, AAC, AMR, WAV, FLAC audio; WebP stickers; and as documents PDF, ZIP, Office/OpenDocument, TXT, CSV and the image, video and audio types above. `max_media_bytes` (default 15 MB) and `media_download_timeout_seconds` apply. The relay only reads GOWA's `statics/media/` path and never follows a URL from a message. GOWA may re-encode voice and stickers.

The relay deletes its temporary files. **GOWA keeps its own copy of each downloaded file** in the `gowa_statics` volume. To clear copies older than an hour:

    docker compose exec gowa find /app/statics/media -type f -mmin +60 -delete

### Read receipts

The pinned GOWA passes exactly the one message ID to WhatsApp, on the account and chat where it arrived. With read receipts disabled in WhatsApp privacy settings it sends a self-only receipt. A pair can opt out with `"mark_read": false`. Failed, skipped, dry-run and uncertain forwards are never marked. A receipt means the relay forwarded the message, not that anyone saw it. Check on a phone how WhatsApp displays earlier messages.

### Delivery, STOP and checks

- Only requests that never reached GOWA (connection refused or name lookup failed) are retried, up to three attempts. Timeouts and server errors are recorded as uncertain and never replayed. `python -m relay.ctl status` shows the counts.
- STOP and dry run block sends, retries, downloads, reactions and receipts. A request already in flight cannot be recalled.
- `python -m relay.ctl check-config` validates config and secrets offline. `python -m relay.ctl ready` checks only the local relay and state database, not WhatsApp.
- Mappings and dedupe survive restarts and expire after `id_map_ttl_seconds` (dedupe is kept at least an hour).

## Testing

    python -m unittest tests.test_relay tests.test_features tests.test_limits tests.test_transitions tests.test_breaker

## Sustained-traffic breaker (off unless configured)

A loop whose text keeps changing passes dedupe and echo checks, and a per-minute cap only slows it. The breaker pauses the **whole relay** once any one pair reaches N forwards (messages and reactions, both directions) in a rolling W minutes. Both values are yours to choose; there is no default:

    "breaker": {"forwards": <N>, "window_minutes": <W>}

The Nth forward is delivered; nothing after it is. Dry runs are not counted. A trip is saved to disk, sets STOP and survives restarts. Messages arriving while paused are dropped, never queued or replayed.

**Alert.** One per trip. No notifier or thumbs-up adapter is included, so status shows `NOT SENT (no notifier configured)`; watch `ctl status` or the log.

**Resume**, after fixing the cause:

    docker compose exec relay python -m relay.ctl breaker-check
    docker compose exec relay python -m relay.ctl breaker-resume <trip id>
    docker compose exec relay python -m relay.ctl start

`breaker-resume` clears only the latch and the breaker's counts. STOP, quotas, dedupe and cooldowns stay. `start` alone never resumes a tripped relay.

**Rollback.** Older versions reject the `breaker` key, so remove it (or restore the old `config.json`). They ignore the latch and only honour STOP. Resume the breaker before `prepare-rollback`, which refuses while it is tripped.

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
