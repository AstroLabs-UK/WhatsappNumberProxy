# Test report

Starting commit: d7d3c7d5d8c980405412bc27f0a689fe3a4fd50a (main)

Command: `python -m unittest tests.test_relay`

Result: all tests OK (includes media, reactions, mark-read, and update-check unit tests).

Update behaviour:
- `python -m relay.ctl check-update` compares local VERSION/git SHA to GitHub
- apply requires APPLY_UPDATE=1 on the host; preserves config.json, .env, data/
- no in-container auto-apply (relay is read-only)

No live WhatsApp messages were sent. No push to origin.
