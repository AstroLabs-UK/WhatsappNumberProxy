# WhatsApp Number Proxy

A self-hosted relay that forwards messages both ways between two WhatsApp chats via a spare WhatsApp number. Stack: Docker Compose, [GOWA](https://github.com/aldinokemal/go-whatsapp-web-multidevice) (pinned) and a small Python service.

## How it works

The spare account is the middleman. GOWA pairs with it as a linked device and passes incoming events to the relay. The relay checks who sent each message and sends a new message to the other chat using the spare account:

- **Personal chat → target chat:** message the spare number from your personal account; the spare account sends the same content to the target chat.
- **Target chat → personal chat:** when the target account replies to the spare number, the spare account sends the reply to your personal chat.

The recipient sees the spare number as the sender. The relay uses ordinary WhatsApp messages and does not merge chat histories.

## Features

| Feature | Default | Notes |
|--------|---------|--------|
| Two-way plain text | on | Existing behaviour |
| Caption photos | off (`forward_media`) | Via `POST /send/image` after documented download |
| Native voice notes (PTT) | off (`forward_media`) | Via `POST /send/audio` with `ptt=true`; confirm playback on a phone |
| Videos | off (`forward_media`) | Via `POST /send/video` |
| Documents / stickers / non-PTT audio | off (`forward_media`) | Supported by pinned GOWA; same download path |
| Quoted replies | when ID map exists | Expiring original↔forwarded ID map; unmatched quotes send unquoted |
| Emoji reactions (add/change/remove) | off (`forward_reactions`) | Requires `message.reaction` in GOWA webhook events and a verified ID map |
| Mark original message read after successful forward | off (`mark_read_on_reply`) | Opt-in; uses linked account only |

**Not supported (skipped, never converted to text):** groups, history sync, view-once, disappearing messages, calls, presence, exposed ports.

### Read receipts (important)

GOWA exposes `POST /message/{message_id}/read`. When `mark_read_on_reply` is true and a forward succeeds, the relay marks **only** the inbound message ID it just processed in an approved chat (verified ID, not timing). 

GOWA’s docs state that this API marks that message **and earlier messages in the same chat** as read. Any receipt is from the **linked (spare) account**, not proof that a human or assistant read the message. Respect WhatsApp’s read-receipt privacy settings. If the setting is off, the ID cannot be verified, or the call fails, the message is left unread.

### Media safety

- Media is fetched only through GOWA’s documented `GET /message/{id}/download` (plus authenticated statics under the GOWA base URL). URLs inside message payloads are never used.
- Size and download time are bounded (`max_media_bytes`, `media_download_timeout_seconds`).
- Temporary files are removed on success or failure.
- Dry run does not download, send, or mark anything read.
- Content, identifiers and secrets stay out of logs.

## Intended setup

1. Run the relay and the pinned GOWA release with Docker Compose. Keep the API and webhook on a private network and the pairing UI on localhost.
2. Pair a spare WhatsApp account you control by scanning GOWA’s QR code. Configure the linked device and the two approved one-to-one chats locally.
3. Start in dry-run mode. Test both directions with accounts you control, and check that unapproved chats and duplicate events do not trigger a send. Enable live forwarding only after those checks pass.
4. To stop forwarding, use the kill switch (`python -m relay.ctl stop`) or stop the relay service. If you are retiring the setup, remove GOWA from the spare account’s Linked Devices in WhatsApp.

### Enabling media or reactions

In `config.json` (existing keys remain valid; new keys default to false if omitted):

```json
{
  "forward_media": true,
  "forward_reactions": true,
  "mark_read_on_reply": false,
  "max_media_bytes": 15000000,
  "media_download_timeout_seconds": 30,
  "id_map_ttl_seconds": 86400
}
```

For reactions, also set GOWA’s webhook events to include reactions, e.g. in `compose.yaml`:

```yaml
WHATSAPP_WEBHOOK_EVENTS: "message,message.reaction"
```

Then recreate the GOWA container so the env change applies.

## Capability matrix (pinned GOWA v10.9.0)

| Direction / type | Works in unit tests | Needs receiving-phone test | Unsupported |
|------------------|---------------------|----------------------------|-------------|
| Text both ways | yes | optional regression | — |
| Image + caption | download/send mocked | visual quality, caption | — |
| Voice note (PTT) | mocked send with ptt | native bubble / autoplay | — |
| Video | mocked | playback, size limits | — |
| Document / sticker / audio file | mocked | client rendering | — |
| Quoted reply | ID map unit-tested | quote UI on phone | no map → unquoted |
| Reaction add/remove | mocked when mapped | emoji display | no map → skipped |
| Mark read | mocked opt-in | blue ticks / privacy | whole-chat inference never used |
| View-once / groups / history / calls | — | — | skipped |

## Testing (no live WhatsApp required for unit tests)

```bash
python -m unittest tests.test_relay -v
```

### Manual two-chat playback (accounts you control)

1. Keep `dry_run: true`. Send text both ways; confirm outcomes in relay logs (`outcome=dry_run`) and that GOWA never receives a send.
2. Set `dry_run: false` for text only. Confirm single delivery each way and that duplicates do not resend.
3. Enable `forward_media`. Send a photo with caption, a voice note, and a short video from each phone. Confirm the other chat receives them.
4. Quote a previously forwarded message and reply; confirm the quote appears when the ID map still holds.
5. With `forward_reactions: true` and webhook events updated, react and remove a reaction on a mapped message.
6. With `mark_read_on_reply: true`, confirm only after a successful forward; leave it false if you do not want linked-account receipts. Remember GOWA may mark earlier messages in that chat as well.

## ZimaOS upgrade and rollback

**Upgrade**

1. Copy the new project files onto the host (or extract `WhatsAppNumberProxy-media.zip`), preserving your existing `config.json`, `.env`, and `data/` volume.
2. Diff `compose.yaml` against your running file; keep your secrets and volume paths.
3. Rebuild and recreate only the relay first:  
   `docker compose build relay && docker compose up -d relay`
4. Confirm `python -m unittest` (or the same tests inside a one-off container) and a dry-run text probe.
5. If you change GOWA webhook events or image, recreate GOWA after backup of its volumes:  
   `docker compose up -d gowa`

**Rollback**

1. Restore the previous relay image/tag or the previous project tree.
2. Restore `config.json` if you enabled media flags and want them off again.
3. `docker compose up -d relay` (and GOWA if you changed it).
4. Session data in GOWA volumes is left untouched if volumes were not deleted.

## Safety and limits

- Forward only from the two approved one-to-one chats. Ignore groups, view-once, history and messages sent by the spare account.
- Verify webhook signatures, check the exact device, chat and sender, and deduplicate events across restarts. Rate-limit outbound messages and do not automatically retry a send if delivery is uncertain.
- Keep session files, phone numbers and secrets out of Git. Do not log message bodies or phone numbers. Treat message text as data, never as commands.
- Use the relay only with accounts you control or chats whose participants have agreed to forwarding. GOWA is unofficial; WhatsApp may restrict its use or change how linked devices work.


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

There is **no** in-process auto-apply loop. If you want periodic checks, add a host cron that runs `check-update` and notifies you; only apply after review. Local media and multi-route work not yet merged upstream will be overwritten by an apply from GitHub—commit or back up those changes first.

## Licence

**All Rights Reserved.** This applies to the original WhatsApp Number Proxy code only.

### Third-party licence

GOWA is licensed under the [MIT licence](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/813fde0425d4c5268e85eda0b45a61ecafcc15d1/LICENCE.txt). If you redistribute copies or substantial portions of GOWA, include its copyright notice and licence text. That licence applies to GOWA and does not set the licence for this repository.
