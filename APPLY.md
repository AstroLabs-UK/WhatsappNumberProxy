# Applying this build

Everything here is offline-tested. Nothing has been installed on the server, and
the live relay has not been restarted or changed.

## Two ways in

**Patch an existing clone (recommended).** From a clean clone of
`AstroLabs-UK/WhatsappNumberProxy` on `main`:

    git checkout -b group-mentions
    git am group-mentions.patch
    python3.13 -m unittest discover -s tests

**Or use this tree as the repo.** It is the whole project at `main` plus the
change, with `.git` left out:

    git init -b group-mentions
    git add -A
    git commit -m "Add opt-in group mention notes"

## Then, on the server (needs your go-ahead first)

1. Update the code in the relay's project directory.
2. Add `group_mentions` to the private `config.json`:

       "group_mentions": {
         "device_id": "relay",
         "assistant_chat": "<the assistant chat JID already used by the pair>",
         "groups": {"<GROUP_ID>@g.us": "Family"}
       }

   `docker compose exec relay python -m relay.ctl groups` lists the groups the
   linked account is in, with names, so the IDs can be copied in.
3. In `.env`, set `WHATSAPP_WEBHOOK_IGNORE_JIDS=` (empty). While it contains
   `@g.us`, GOWA drops every group event before the relay sees it. The relay
   refuses to start with group notes on and `@g.us` still ignored.
4. `docker compose exec relay python -m relay.ctl check-config` must print
   `config OK` and the group line.
5. Recreate the relay and GOWA so both pick up the new code and env.
6. Live test with a number you control: mention the spare number in one listed
   group and confirm the note arrives, then mention it in an unlisted group and
   confirm nothing arrives.

## Turning it off

Remove `group_mentions`, run `check-config`, recreate the relay. To stop group
traffic reaching the relay at all, set `WHATSAPP_WEBHOOK_IGNORE_JIDS=@g.us` again
and recreate GOWA as well.
