# The ops service, and stream review

`ops` is the one service that takes a request and changes the database.
There are two other ways in, and neither does that: `mcp` answers agents and
can only read, and `app` runs cron jobs and accepts no requests. The first
operation `ops` carries is **stream review**: the chat bot's Verify, Decline,
Skip and Undo buttons.

## Stream review

The live lane can store a link that is wrong in a way no prompt rules out. On
2026-10-25 it filed three `WakeBoard, Area A` videos under the Hong Kong
Wakefest, and the feed review passed them (post 126). So a person checks every
link it stores.

`event_streams.review_state` is one of `pending`, `verified` or `declined`.
`reviewed_at` records when it last changed by hand.

| When | What happens |
| --- | --- |
| A `live` / `live-due` run stores a new link, or fills a placeholder with its first URL | The row is `pending` and the post still links it, because a live link matters on the day. Once the run commits, the chat bot's users get **📺 N new stream link(s)**: every pending link, the new ones first and marked 🆕 NEW, and a **Manage** button. |
| Manage, or **📺 Manage streams** beside New dialog (shown while links are pending), or `/streams` | A card for the newest pending link: event, dates, place, day, title, URL. The buttons are ✅ Verify, ❌ Decline, ⏭ Skip and 🆕 New dialog. |
| Verify / Decline | `ops` sets the state. The same message turns into the next older pending link, with **↩ Undo** for the one just reviewed. |
| Skip | The next older link. Nothing is written. |
| New dialog | The card closes, and the next message starts a fresh conversation with the agent. |
| Next tick (`stream-reviews`, every 15 min, before `live-due`) | A declined link that was the day's only link re-opens today's search. Every event reviewed in the last 24 h has its post re-rendered: a declined link drops out, and an undone one comes back. |

**A declined row is kept, not deleted.** If it were deleted, the lane would
report it again and it would come back. Everything that drives the work leaves
it out:
- the posts;
- the watches (`open_today` does not count it as the day's link);
- the lane's `known_streams`;
- transcripts and timecodes.

`livestream.drop_declined` also removes it from the agent's answer **right
after validation**, before the day's file or the tables are written. Without
that, a re-reported declined link would close the re-opened watch. So would a
carried answer from before the decline. The row stays readable through MCP
(`event_streams_list` with `review_state=declined`) for the record.

**Undo** on the card goes one step back. For anything older:

```bash
docker compose --profile cron exec -T app wsnotifier stream-review <stream_id> pending   # or verified / declined
```

The same rules apply as for the buttons: Verify and Decline act on a pending
link, and `pending` takes a reviewed one back. The next tick edits the post.
The existing rows started out `verified` (migration `b5e8c3a1d742`).

## The boundary

```
Telegram ─► bot ──(ops network, bearer token)──► ops ──(database network, wsn_ops)──► db
              │                                                                       ▲
              └─ Claude ─► MCP (wsn_ro, read-only) ───────────────────────────────────┘
app (cron) ──(database network, owner)──────────────────────────────────────────────┘
```

- **The model never presses a button.** `bot.py` routes `streams:*` and `new`
  presses with plain code, never through Claude, and they do not count against
  the hourly cap. Claude in that container still has only the read-only MCP
  tools.
- **The bot cannot reach `db` at all.** It is on `default` (Telegram) and `ops`
  only. Only `app`, `mcp` and `ops` are on `database`.
- **`ops` holds only what it needs**:
  - `WSN_OPS_DATABASE_URL`, as `wsn_ops`;
  - the SHA-256 of its token.

  No owner URL, no publisher token, no Claude token. It sits on internal
  networks only, with a read-only root filesystem and no published port.
- **`wsn_ops` (`docker/ops-role.sql`) may**:
  - `SELECT` on `events` and `event_streams`;
  - `UPDATE (review_state, reviewed_at)` on `event_streams`.

  Nothing else. It has **no default privileges**, so a table added later stays
  out of reach. `tests/test_ops.py` runs the file and checks the refusals.
- `db` is also on `db-host`, an ordinary bridge that nobody else joins. It
  exists only to publish `127.0.0.1:5433`, because a container on internal
  networks alone cannot publish a port. The cost is an outbound route from
  `db`.

## Setting it up

1. Create the role. Re-run this after adding an operation:

   ```bash
   docker compose exec -T db psql -U wsn -d wsnotifier \
     -v pw="$WSN_OPS_DB_PASSWORD" -f - < docker/ops-role.sql
   ```

2. Add the settings to `.env`:

   ```bash
   WSN_OPS_DB_PASSWORD=...                     # used once, by the command above
   WSN_OPS_DATABASE_URL=postgresql+psycopg://wsn_ops:<password>@db:5432/wsnotifier
   WSN_OPS_TOKEN=$(openssl rand -hex 32)       # the bot's copy
   WSN_OPS_TOKEN_SHA256=$(printf %s "$WSN_OPS_TOKEN" | sha256sum | cut -d' ' -f1)
   ```

3. Start it with the bot: `docker compose --profile bot up -d --build ops bot`.

4. Check it:

   ```bash
   docker compose ps ops                                  # healthy
   docker compose exec bot python -c "import socket; socket.create_connection(('db', 5432), 3)"   # must fail
   ```

The notice goes to the same chat as every alert: the chat bot's users,
`WSN_BOT_ALLOWED_USER_IDS`. `ALERT_CHAT_ID` is gone, and a leftover value is
ignored with a warning.

## Adding an operation

1. Add a route in `wsnotifier/ops.py`. Put the database work in a module that
   both `ops` and a CLI fallback can call, the way `stream_review.py` is called
   by both.
2. Add the exact GRANT to `docker/ops-role.sql`, with a comment saying which
   operation needs it, then re-run the file.
3. If a button drives it, add the routing in `bot.handle_press`. Plain code
   only: the model must never reach `ops`.
4. Extend `tests/test_ops.py`, including the role test's list of refusals.
