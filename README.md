# WhatsApp Number Proxy

A self-hosted relay designed to forward text messages both ways between two WhatsApp chats via a spare WhatsApp number. The planned stack is Docker Compose, [GOWA](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/main/README.md) and a small Python service.

**Status: planned.** This README describes the intended setup and behaviour, not a tested release.

## How it works

The spare account is the middleman. GOWA pairs with it as a linked device and passes incoming messages to the relay. The relay checks who sent each message and sends a new message to the other chat using the spare account:

- **Personal chat → target chat:** text the spare number from your personal account; the spare account sends the same text to the target chat.
- **Target chat → personal chat:** when the target account replies to the spare number, the spare account sends the reply to your personal chat.

The recipient sees the spare number as the sender. The relay uses ordinary WhatsApp messages and doesn't merge chat histories.

## Intended setup

1. Run the relay and a pinned GOWA release with Docker Compose. Keep the API and webhook on a private network and the pairing UI on localhost.
2. Pair a spare WhatsApp account you control by scanning GOWA's QR code. Configure the linked device and the two approved one-to-one chats locally.
3. Start in dry-run mode. Test both directions with accounts you control, and check that unapproved chats and duplicate events don't trigger a send. Enable live forwarding only after those checks pass.
4. To stop forwarding, use the planned kill switch or stop the relay service. If you're retiring the setup, remove GOWA from the spare account's Linked Devices in WhatsApp.

## Safety and limits

- Forward new, non-empty text from the two approved one-to-one chats only. Ignore groups, media, message history and messages sent by the spare account.
- Verify webhook signatures, check the exact device, chat and sender, and deduplicate events across restarts. Rate-limit outbound messages and don't automatically retry a send if delivery is uncertain.
- Keep session files, phone numbers and secrets out of Git. Don't log message bodies or phone numbers. Treat message text as data, never as commands.
- Use the relay only with accounts you control or chats whose participants have agreed to forwarding. GOWA is unofficial; WhatsApp may restrict its use or change how linked devices work.

## Licence

**All Rights Reserved.** This applies to the original WhatsApp Number Proxy code only.

### Third-party licence

GOWA is licensed under the [MIT licence](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/813fde0425d4c5268e85eda0b45a61ecafcc15d1/LICENCE.txt). If you redistribute copies or substantial portions of GOWA, include its copyright notice and licence text. That licence applies to GOWA and does not set the licence for this repository.
