# Group mention notes: offline test report

Scope of the ZIP that adds `group_mentions`. Offline only: nothing here proves
handset delivery, GOWA's group payload on a live device, or how another
assistant treats the note.

## What was run

    python3.13 -m unittest discover -s tests

240 tests pass: the 223 that existed before this change and 17 new ones in
`tests/test_groups.py`.

## What the new tests cover

| Area | Covered |
|---|---|
| Off by default | No `group_mentions` key means no group path at all; dry run builds nothing and sends nothing |
| Note shape | Fixed header first, configured group label and group JID, sender name and number, quoted JSON array of the text |
| Mention required | No mention, a mention of someone else, `@all`, a malformed mention list, and the older `mentioned_jids` field name |
| Allowlist | Other groups, broadcast chats and direct chats are ignored |
| Own and non-text | Own messages, media, view-once, disappearing, empty and over-long text, malformed IDs, wrong device, non-message events |
| Forging the header | A message containing either relay header or a relay prompt is dropped; hostile punctuation stays escaped inside the quoted string and the header appears exactly once |
| Duplicates and staleness | The same message ID twice sends one note; a stale message is ignored |
| Pauses | STOP blocks a note; a provider 429 pauses without a retry |
| Limits | Per sender 60 s gap, 6 per sender an hour, 6 per group an hour, 3 a minute, 12 an hour, and that notes never spend ordinary quota |
| LIDs | A LID sender is labelled as a LID; a mention that arrives only as a configured `account_lids` value still counts |
| Config | Bad device, non-assistant endpoint, empty or oversized groups, non-group JIDs, blank, control-character and marking-bearing labels, duplicate or oversized `account_lids`, unknown keys |
| Startup checks | Group notes need `message` webhook events and a `WHATSAPP_WEBHOOK_IGNORE_JIDS` without `@g.us` |
| End to end | A signed group webhook reaches the mock GOWA once, on the assistant chat, with the header; a repeat delivery sends nothing |
| Privacy | No message body, phone number or group ID in the logs or the state database |

## What only a live test can show

- that GOWA v10.9.0 on this device reports a group message with `chat_id` set to
  the group JID and `from` set to the sender;
- that a handset mention of the spare number appears in `mentions` (or in
  `mentions_lid` for a LID account);
- that the note lands on the assistant side exactly as shown in
  [the design note](docs/GROUP_MENTIONS.md);
- that no read receipt appears in the group.
