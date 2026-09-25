# Telegram

The channel publisher. `telegram.py` talks to the Bot API, `render.py` turns
events into posts, and `publish.py` is the only place those two meet the
database. The chat bot that *answers* questions is unrelated: `docs/bot.md`.

## Setting it up, once

1. **Bot.** Message @BotFather, `/newbot`. The token is `TELEGRAM_BOT_TOKEN`.
2. **Channel.** New Channel → Public, e.g. `t.me/wakesurfevents`.
   `TELEGRAM_CHAT_ID` is `@wakesurfevents`; a private channel uses its `-100…` id.
3. **Make the bot a channel administrator** with **Post Messages**, plus **Edit
   Messages** so `post-month` can pin (in a channel, pinning is part of Edit
   Messages; `can_pin_messages` only applies to groups). Without admin rights
   every send fails with a bare 400.
4. **For chapter comments**: link a discussion group to the channel and add the
   bot to it, as an administrator or with privacy mode off.
5. Put both values in `.env` and run `wsnotifier telegram-check`, which prints
   `can post` and `can pin`.

## The posts

| Command | When | What | Keyed on |
| --- | --- | --- | --- |
| `post-month` | Mon 08:00 | everything on the water in the next `DIGEST_DAYS` (30), pinned | the week's Monday |
| `post-week` | Mon 08:10 | everything on the water Mon–Sun | the week's Monday |
| `post-today` | daily 07:02, `--refresh` every 15 min | one post per event, for its whole run | the event |
| `post-digest` | by hand | same as `post-month`, from today | nothing (repeatable) |
| `post-event`, `post-new` | by hand | a one-event announcement | the event |
| `post-timecodes` | by hand | a broadcast's chapters, as a comment | the broadcast |

Commands and flags: `docs/commands.md`. Hours: `docs/schedule.md`.

### The roundups

- One line per event, soonest first, each with its own date. The event name
  links to its source page.
- The name is led by the host country's flag (`countries.flag`; none if the
  name does not resolve). For an international or world event the weekly adds
  🌍 after the flag; the month-ahead roundup instead leads `body · level` with
  🌍, or 🏆 for any other level.
- An event already under way is included, marked `(already running)`.
- An unsettled date carries `(announced)` or `(tentative)`.
- Only the month-ahead roundup carries a **Register** link, where the source
  published one.
- Too long for one message → split into `(1/2)`, `(2/2)`, never truncated. Each
  part is its own row (`telegram_posts.part`). If a part fails, the rest are not
  sent.
- `post-month` pins its roundup, then **deletes** every older one
  (`publish.supersede`), so the channel holds exactly one. Pin and delete run
  only if the whole roundup was sent. `PIN_DIGEST` (or `--pin`/`--no-pin`)
  gates the pin, not the delete. A missing pin right fails only the pin. Only
  messages the bot sent and recorded are ever unpinned or deleted.
- `post-digest` does not pin unless given `--pin`: the pin belongs to Monday's.

### The day-of post

One message per event for the whole run, carrying `Day 2 of 3` (`— final day`
on the last). How it changes over the day: `docs/schedule.md` § *The broadcast
lifecycle*.

```
🏄 <a …><b>Centurion I❤️Surf Classic</b></a>

▶️ Day 2 of 2 — final day
📅 21–22 Aug 2026
🇺🇸 United States, Canandaigua
🏆 Pro Tour · World Wake Association (WWA)
🚤 Nautique G23
📋 <a …>Start list</a> — 48 riders, 6 countries
⚖️ <a …>Judges</a>
📊 <a …>Day 1 results</a>

🔴 <b>LIVE NOW</b>
▶️ <a …>LIVE: Day 2</a> (also on <a …>Facebook</a>)

📼 <b>Earlier days</b>
▶️ Day 1 — <a …>replay</a>
```

**Description.** Shared with the other posts (`render._event_lines`). The
heading links to the source page (no `Source` line). The place line leads with
the country's flag (📍 if it does not resolve; the announcement always has 📍).
In every post the level line leads with 🌍 for an international or world
event, 🏆 otherwise. `🚤` is `events.towboats`, shown only when known.

**Links.**
- Registration is dropped. The start list and judges come from
  `events.participants_url`/`judges_url`, or, for an event with an IWWF code,
  from iwwfed-ea.net (`docs/iwwf.md`), which also gives rider and country counts
  (both or neither). A research-found `judges_url` beats the platform's; the
  platform's start list beats a research-found one.
- `🥇 Full results` appears once iwwfed-ea.net has the combined results file.
- `📊 Day N results` (from day 2) links to the iwwfed-ea.net timetable, where
  the previous day's heats have their results; there is no per-day page.
- An event with no IWWF code shows only what research found.

**Streams.**
- Only `event_stream` links are shown. `channel` and `announcement` links never
  reach a post, and a day without a broadcast link shows no stream section.
- Every link is filed under a day of the run by `render.link_day`, using its
  `starts_at` in the event's timezone, else its `day_number`, else a `Day N` in
  its title. Yesterday's video becomes a replay, never today's headline.
- Today's links come from `livestream-output.json` when the check has a
  postable answer (`render.POSTABLE_STATUSES`), replacing today's stored rows.
  Otherwise, and for every earlier day, they come from `event_streams`. A
  missing or broken output file costs only the stream section.
- **Parts vs mirrors** are told apart by the clock (`render.runs_alongside`):
  starts within `PARALLEL_WINDOW` (15 min) of each other, or overlapping, are
  mirrors; otherwise they are parts.
  - Parts are separate lines, `— part 1 of 4`, each labelled from its own row
    (replay, live title, or upcoming). Numbered only when every part has a known
    start (`render.starts_are_known`); a single part is not numbered.
  - Mirrors go in parentheses on the day's first link: `(also on Facebook,
    Twitch)`, at most three. A mirror on the same platform as that link is
    numbered instead: `(also: feed 2)`, or mixed `(also on Facebook, feed 3)`.
  - A link with no known start is its own unnumbered line.
- A broadcast in phase `missed` is removed.
- Earlier days sit under `📼 Earlier days`, one line per day:
  `▶️ Day 2 — part 1, part 2 (also: feed 3)`. The parenthesis hangs off part 1.

**After the run** (`render.run_is_over`), the post becomes the record: `🏁
Finished — 3 days`, no stream headline, and `📼 All days` with one line per day,
including `no stream found` days. `/@handle/live` aliases are dropped because
they would point at whatever that channel streams next. It is always an edit, so
nobody is notified about a finished competition.

It drops `📊` and adds `🏆 Podiums` for **Open and Pro** finals only
(`render.PODIUM_DIVISIONS`): the division, then one medal per line (`🥇 Edwards
Anthony 🇬🇧`), a blank line between finals. It fills in as finals are scored.

### The announcement

What `post-event` and `post-new` send. Nothing schedules them.

```
🏄 Centurion I❤️Surf Classic

📅 21–22 Aug 2026
📍 Canandaigua, United States
🏆 Pro Tour · World Wake Association (WWA)
🎫 Registration — closes 1 Aug 2026

Source
```

## Chapter comments

A comment is a message in the channel's linked discussion group, replying to the
copy Telegram auto-forwards there. The Bot API never returns that copy's id: it
arrives once as a `getUpdates` update and expires after 24 hours. So every
event and day-of send is followed by a short drain that stores it on the row
(`discussion_chat_id`, `discussion_message_id`).

- Nothing else may poll `getUpdates` on `TELEGRAM_BOT_TOKEN`, and no webhook may
  be set (both give 409). The chat bot uses its own token for this reason.
- `TELEGRAM_COMMENTS=false` skips the drain, for a channel with no group.
- `post-timecodes` comments under the day-of post, else the announcement. With
  no stored thread it fails rather than replying in the channel; fix with
  `link-discussion` (drains again; works the same day) or `link-discussion
  --message-id N` (the trailing number of a link to the thread's first message).
- **A replaced post takes its chapters with it.** Deleting a channel post
  deletes its thread, and the day-of post is re-sent on each new day and on
  going live, as is any post sent with `--force`. Each re-send retires the old
  chapter comments and posts them again under the new post
  (`publish.carry_timecodes`). If the new thread cannot be found, the post still
  goes out and its `error` column reads `chapters not carried: …`; a plain
  `post-timecodes` sends them once the thread is known.

## Countries the channel will not promote

`BANNED_COUNTRIES`, comma-separated, empty by default. Matched with variants
folded (`Russia` also holds `Russian Federation`, `RU`, `RUS`; the aliases are
in `wsnotifier/countries.py`).

| | |
| --- | --- |
| `post-event`, `post-timecodes` | refused with an error (they take an event id directly) |
| `post-new`, `post-today`, `post-week`, `post-month`, `post-digest` | skip banned events and log the count |
| `research`, `ingest`, `export`, `live`, `live-due`, `live-state` | unaffected: the events are still found, stored and checked |

Changing the setting does not touch posts already sent; run `retire-banned`
once afterwards.

## What gets stored

Every send is a `telegram_posts` row.

| Column | |
| --- | --- |
| `chat_id` | as configured; the discussion group's id for `timecodes` |
| `kind` | `text`, `event`, `daily`, `weekly`, `monthly`, `digest`, `timecodes` (`livestream` is history) |
| `status` | `sending`, `sent`, `failed`, `superseded` |
| `event_id` | for `event`, `daily`, `timecodes` |
| `stream_id` | the broadcast, for `timecodes` |
| `post_day` | the day a `daily` post is showing; the Monday for `weekly`/`monthly` |
| `part` | which message of a split post, from 1 |
| `message_id` | Telegram's id, null until it answers |
| `discussion_chat_id`, `discussion_message_id` | where this post's comments live |
| `body`, `content_hash` | what was sent, and its fingerprint |
| `stream_phase` | the broadcast phase a `daily` post is showing |
| `error` | why a send failed, or `chapters not carried: …` |
| `pinned_at` | when the bot pinned it |

**The row is committed before the send**, as `sending`, then updated with the
`message_id`. A crash in between leaves a row stuck at `sending` rather than a
message the database does not know about, which would be re-sent. A failed send
keeps its row as `failed`.

**Nothing is published twice.** Four partial unique indexes, all ignoring
`failed` and `superseded` rows:

| Index | Key | Guards |
| --- | --- | --- |
| `uq_telegram_posts_event` | `(chat_id, event_id, kind)`, `post_day` null | one announcement per event |
| `uq_telegram_posts_event_daily` | `(chat_id, event_id, kind)`, `post_day` set | one day-of post per event for the whole run |
| `uq_telegram_posts_period` | `(chat_id, kind, post_day, part)`, no event | one roundup per week |
| `uq_telegram_posts_stream` | `(chat_id, stream_id, kind, part)` | one chapter list per broadcast |

`post --text` and `post-digest` fall outside all four and can repeat.

## Limits

- **4096 UTF-16 code units per message** (an emoji is two).
  `telegram.message_length` counts the way Telegram does; an over-long body is
  refused before the request.
- **About 20 messages a minute per channel.** `post-today` does not pace its
  sends yet.
- **An edit notifies nobody**, and an edit that changes nothing is refused
  (`telegram.NOT_MODIFIED`, treated as success).
- **429** is retried after `retry_after`, up to `MAX_ATTEMPTS`, unless it asks
  for more than `MAX_RETRY_AFTER` (60s). 5xx is retried with backoff; other 4xx
  are not.

## Formatting

- `parse_mode=HTML`, not MarkdownV2: HTML needs three characters escaped
  (`telegram.escape`), MarkdownV2 about eighteen.
- English only. Every stored event name already is.
- `events.notes` is never published.
