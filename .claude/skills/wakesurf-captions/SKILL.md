---
name: wakesurf-captions
description: Operator skill, run interactively on the laptop - never by the pipeline. For one event, fetch its YouTube broadcasts' captions locally, upload them to the server's upload-only account and print the exact server commands that chapter and post them. Invoke as /wakesurf-captions <event name or id>.
allowed-tools: Read, Bash(.venv/Scripts/wsnotifier transcripts *), mcp__wsdb__events_get, mcp__wsdb__events_list, mcp__wsdb__event_streams_list, mcp__wsdb__telegram_posts_list
---

# Wakesurf captions, laptop half

The server cannot fetch YouTube captions (`docs/deploy.md` § *Captions come
from a laptop*), so this machine fetches them and uploads them.

**Your only access to the server is one `scp` per run, to
`$WSN_CAPTIONS_SSH:/transcripts/`.** Never run `ssh`, `sftp`, or `scp` to any
other host or path, and never run anything on the server. If something there
looks wrong, say so and stop; the operator handles the server. `scp` is not in
`allowed-tools` on purpose: the one command that leaves this machine is the one
the operator approves by hand.

1. **Upload target.** Read `WSN_CAPTIONS_SSH` from `.env` in the repo root (only
   that line; the file holds secrets). Missing: stop and point to `docs/deploy.md`
   § *The upload-only account*.
2. **Event.** Look it up with `wsdb`: `events_get` for an id, `events_list(q=…)`
   for a name. That is the production database; the local one lags, so do not
   use the CLI for lookups. Several matches: list them (name, dates, id) and
   stop.
3. **Broadcasts.** `event_streams_list(event_id=…)`. Keep rows whose `url` is a
   YouTube video. Show day, url, `starts_at`. None: say so and stop.
4. **Fetch.** From the repo root, with the Bash tool:
   `.venv/Scripts/wsnotifier transcripts URL…` with every kept URL (named URLs
   touch no database). Each logs `wrote transcripts/<id>.txt` or `no captions`;
   the latter is normal, not an error. Nothing written: say so and stop.
5. **Upload** only the files just written, in one command:
   `scp transcripts/<id>.txt … $WSN_CAPTIONS_SSH:/transcripts/`. A failure:
   quote it and stop.
6. **Already posted?** `telegram_posts_list(event_id=…, kind="timecodes")`. A
   broadcast whose `stream_id` has a `sent` or `sending` row needs `--force`. If
   the call is refused (`timecodes` not an allowed kind), the MCP image is
   stale: say so and mark `--force` as "add if re-posting".
7. **Hand over.** Commands for the operator to run in the clone on the server,
   one per broadcast that got captions, every value filled in:

   ```
   docker compose --profile cron exec app wsnotifier timecodes EVENT_ID --day N --url URL --post
   ```

   Always pass `--url`: a day with a mirror or a restart has several rows, and
   `timecodes` refuses to pick one. Append `--force` per step 6. Then add:
   - posting failed but chapters were stored → `post-timecodes EVENT_ID --day N
     --url URL` in place of `timecodes … --post`;
   - `timecodes` logs "no transcript" → the file did not arrive.

   Close with one line: how many broadcasts, how many had captions, how many
   were uploaded.
