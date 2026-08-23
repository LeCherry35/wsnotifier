# Telegram

The sender. `wsnotifier/telegram.py` talks to the Bot API, `wsnotifier/render.py`
turns an event into a post, and `wsnotifier/publish.py` is the only place the two
meet the database.

**Nothing posts automatically yet.** `wsnotifier run` and `wsnotifier live` do not
call any of this — wiring them in, and the operator DM, is `docs/todo.md`. What
exists is the primitive both of them will use, exposed as three commands you run
by hand.

## Setting it up, once

Telegram has no API for creating a bot or a channel, so steps 1–3 are done in the
app.

**1. Create the bot.** Message **@BotFather**, send `/newbot`, answer with a
display name and a username ending in `bot`. It replies with a token like
`8123456789:AAH...` — that is `TELEGRAM_BOT_TOKEN`. Treat it as a password;
`.env` is gitignored and it belongs nowhere else.

**2. Create the channel.** Telegram menu → **New Channel** → **Public**, and
claim a link such as `t.me/wakesurfevents`. `TELEGRAM_CHAT_ID` is that name with
an `@`: `@wakesurfevents`. A private channel works too, addressed by its numeric
`-100...` id instead.

A channel, not a group: channels are broadcast-only, which is what a notifier
wants.

**3. Make the bot an administrator of the channel.** The step that is easy to
miss and reports itself worst — a bot cannot post to a channel it does not
administer, even a public one, and the failure surfaces as a bare 400 on the
send. Channel → its name → **Administrators** → **Add Administrator** → the bot.
Enable **Post Messages**; the rest can stay off.

**4. Put both values in `.env`** (see `.env.example`), then:

```
wsnotifier telegram-check
```

which prints the bot's username, the channel's title, and whether it can post —
so a missed step 3 reads as *"the bot cannot post to @yourchannel"* with the fix
next to it.

## Commands

| Command | What it does |
|---|---|
| `telegram-check` | `getMe` + `getChat` + `getChatMember`. Run first. |
| `post --text "..."` | Send a message. Also reads stdin, so anything can pipe into it. |
| `post-event <uuid>` | Render a stored event and publish it, at most once per channel. |
| `post-livestream` | One post per streamed event, from the last `wsnotifier live`. |

All four take `--chat-id` to override the configured channel — the way to
rehearse against a private test channel before pointing at the real one. `post`
`post-event` and `post-livestream` take `--dry-run`, which prints the message
and touches neither Telegram nor the database.

```
wsnotifier post --text "hello"
echo "from a script" | wsnotifier post
wsnotifier post-event 0f4e... --dry-run
wsnotifier live && wsnotifier post-livestream --dry-run
```

### One event, one post

`post-livestream` sends a separate message per event rather than a digest of
the day. A digest is one post nobody can forward, and `render_summary`'s output
runs past the 4096-character limit as soon as a day has three or four events —
the 2026-08-21 check rendered to 5583. Per-event posts are 300–450 characters.

It publishes only `confirmed`, `scheduled` and `likely` (`render.POSTABLE_STATUSES`).
`none_found` and `unreachable` are the check's honest "nothing to say"; that
belongs in the run summary the operator reads, not in the channel. The agent's
per-event `note` is never published either, for the same reason `render_event`
drops `notes`: it is operator prose, routinely several hundred characters of why
a page could not be read.

## What gets stored

Every send is a `telegram_posts` row (Alembic revisions `de32d4419a59`,
`60b52dcc26cd`):

| Column | |
|---|---|
| `chat_id` | as configured, verbatim |
| `kind` | `text`, `event`, or `livestream` |
| `status` | `sending`, `sent`, `failed` |
| `event_id` | the event, for `kind='event'` and `'livestream'`; null for ad-hoc text |
| `message_id` | Telegram's id — **null until it answers** |
| `body`, `content_hash` | what was sent, and its fingerprint |
| `error` | why a `failed` row failed |
| `created_at`, `sent_at` | |

### The row is written before the message is sent

This is the one design decision worth knowing. The row goes in with
`status='sending'` and is **committed before** the API call, then updated with the
`message_id` afterwards.

Sending first and recording second leaves a window where a message is live in the
channel and unknown to the database. A crash in that window republishes it on the
next run — which is precisely the duplicate the tracking exists to prevent. This
way the worst case is a row stuck at `sending`: a question to answer, not a
duplicate in the channel. It is the same reasoning as opening the `reports` row
up front in `cli.py`.

A failed send **keeps** its row. It is evidence, and it costs nothing.

### Nothing is published twice

A partial unique index, `uq_telegram_posts_event` on `(chat_id, event_id, kind)`
`WHERE event_id IS NOT NULL AND status <> 'failed'`.

Postgres enforces it, not application logic — `publish_event` also checks first,
but the check is a courtesy and the index is the guarantee. Partial on both
counts for a reason: ad-hoc text posts (`event_id IS NULL`) are not deduplicated,
because sending the same text twice is legitimate; and a `failed` row is not a
publication, so it must never block a retry.

`kind` is part of the key because one event earns **two** posts over its life:
the announcement when the research pass finds it, and the livestream notice on
the day it runs. Keyed on `(chat_id, event_id)` alone — as revision
`de32d4419a59` had it — announcing an event would permanently block its
livestream post. What the key still prevents is the case that matters: a
multi-day competition comes back running on two or three consecutive days, and
only the first day's `post-livestream` sends anything.

`publish_event` returns `(row, was_new)` and treats a repeat as a reported no-op
rather than an error, so a pipeline can call it for every event it holds without
first working out which ones are already out.

## Limits worth knowing

- **4096 characters per message**, counted by Telegram in **UTF-16 code units** —
  an emoji is two, so `len()` understates a name like `Centurion I❤️Surf
  Classic`. `telegram.message_length` counts the way Telegram does, and an
  over-long body is refused before the request rather than 400ing at the API.
- **About 20 messages a minute to one channel.** Irrelevant to a single post,
  and the reason the eventual batch publisher needs to pace itself: a run that
  discovers ten events would otherwise fire ten sends back to back.
- **429 carries `parameters.retry_after`**, which the client honours, retrying up
  to `MAX_ATTEMPTS`. A 429 asking for longer than `MAX_RETRY_AFTER` (60s) is not
  waited out — a cron job should fail and let the next tick try. 5xx is retried
  with a short backoff; every other 4xx is not, because a bad token or a chat the
  bot was removed from will fail identically next time.

## Formatting

`parse_mode=HTML`, never MarkdownV2. Event names carry emoji, Cyrillic and
arbitrary punctuation; MarkdownV2 needs about eighteen characters escaped and one
miss is a 400. HTML needs three, and `telegram.escape` does them.

Posts are English — every source in `sources.yaml` publishes in English and
`name_en` is null on every stored event because the names already are.
`CHANNEL_LANGUAGE` stays deferred rather than becoming machinery around a case
that does not exist.

`events.notes` is **never** published. It is the research agent's prose for the
operator — routinely 900+ characters explaining why a field is null — and it is
not channel copy.

A rendered post:

```
🏄 Centurion I❤️Surf Classic

📅 21–22 Aug 2026
📍 Canandaigua, United States
🏆 Pro Tour · World Wake Association (WWA)
🎫 Registration

Source
```

An unsettled date carries its caveat — `(announced)` or `(tentative)` — because
publishing a date as settled when it is not is the mistake this project is built
to avoid.
