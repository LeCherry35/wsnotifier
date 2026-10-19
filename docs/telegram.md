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
| `post-month` | Mon 00:01 UTC | everything on the water in the next `DIGEST_DAYS` (30), pinned | the week's Monday |
| `post-week` | right after it | everything on the water Mon–Sun | the week's Monday |
| `post-today` | `--refresh` every 15 min; sent at midnight at the venue | one post per event, for its whole run | the event |
| `post-digest` | by hand | same as `post-month`, from today | nothing (repeatable) |
| `post-event`, `post-new` | by hand | a one-event announcement | the event |
| `post-timecodes` | by hand | a broadcast's chapters, as a comment | the broadcast |

Commands and flags: `docs/commands.md`. Hours: `docs/schedule.md`.

**Every post is sent without a notification** (`publish._deliver`), chapter
comments included. Alerts to the operator are not posts and keep their sound.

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

One live message per event for the whole run, carrying `Day 2 of 3` (`— final
day` on the last). Its day is the date at the venue (`publish.local_day`; UTC
for an event with no `timezone`): it is sent at midnight there and sent again
at each midnight after. How it changes over the day: `docs/schedule.md` § *What
the post says about a stream*.

```
🏄 <a …><b>Centurion I❤️Surf Classic</b></a>

▶️ Day 2 of 2 — final day
📅 21–22 Aug 2026
🇺🇸 United States, Canandaigua · UTC-4
🏆 Pro Tour · World Wake Association (WWA)
🚤 Nautique G23
📋 <a …>Start list</a> — 48 riders, 6 countries
⚖️ <a …>Judges</a>
📊 <a …>Current results</a>

▶️ <a …>Dia 2 - Centurion I❤️Surf Classic</a> (Day 2 - Centurion I❤️Surf Classic) (<a …>feed 2</a>)
▶️ <a …>Dia 2 - parte 2</a> (Day 2 - part 2)

📼 <b>Earlier days</b>
▶️ 21.08 — <a …>replay</a>
```

**Description.** Shared with the other posts (`render._event_lines`). The
heading links to the source page (no `Source` line). The place line leads with
the country's flag (📍 if it does not resolve; the announcement always has 📍)
and, in the day-of and final posts, ends with the venue's UTC offset on that
day (`render.utc_offset_label`; nothing for an event with no `timezone`).
In every post the level line leads with 🌍 for an international or world
event, 🏆 otherwise. `🚤` is `events.towboats`, shown only when known.

**Links.**
- Registration is dropped. The start list and judges come from
  `events.participants_url`/`judges_url`, or, for an event with an IWWF code,
  from iwwfed-ea.net (`docs/iwwf.md`), which also gives rider and country counts
  (both or neither). A research-found `judges_url` beats the platform's; the
  platform's start list beats a research-found one.
- `🥇 Full results` appears once iwwfed-ea.net has the combined results file.
- `📊 Current results` (from day 2) links to the iwwfed-ea.net timetable, where
  every heat ridden so far has its results; there is no per-day page.
- An event with no IWWF code shows only what research found.

**Streams.**
- Only `event_stream` links are shown. `channel` and `announcement` links never
  reach a post, and a day without a broadcast link shows no stream section.
- **Every link in a post comes from `event_streams`**, today's included, so a
  row fixed by hand (SQL, `stream-forget`) shows on the next `--refresh`.
- Each link is filed under a day when the check is stored (`streams.file_links`):
  when it actually began (`started_at`, from the YouTube Data API), else its
  `starts_at` in the event's timezone, else a `Day N` in its title counted from
  a broadcast that has aired, else its `day_number` (`docs/commands.md` §
  *stream-times*). Yesterday's video becomes a replay, never today's line.
- **A title's `Day N` is the broadcaster's count, not the run's.** CWSA's
  `DAY1`-`DAY4` covered days 2-5 of five (2026-10-06), and the IWWF Worlds'
  `Day 1` went out on day 4. `stream-times` puts each on the day it aired.
- **Placeholder starts are ignored** (`streams.placeholder_starts`): a video
  still `upcoming` 2h past its start, a start before the day its title names, or
  two `Day N` titles scheduled for one date. YouTube invents these for
  batch-scheduled premieres (CWSA, 2026-10-07). The link is dated by its title
  or `day_number` and its time is not stored. The `live` log names every row
  moved to another day.
- **Each of today's broadcasts is one line, named by its own title**
  (`event_streams.title`, from the check), with the English in brackets
  (`title_en`) when the title is not English. No title → `Watch`. No start
  time.
- **`🔴 LIVE NOW · ` opens the first line while a broadcast is on air**, and that
  part's line starts with `🔴` instead of `▶️` (`render.is_live`). Only on the
  YouTube Data API's word: `stream-times` stamps `live_seen_at` each half hour
  it reads `live`, and the post repeats it while that stamp is under 45 minutes
  old and the row has no `ended_at`. So it appears and goes within about half
  an hour of the fact, and it goes by itself when the reads stop (no key, spent
  quota). A change of it is an edit, never a re-send. Never on a final post.
- **Parts vs mirrors** are told apart by the start times (`render.runs_alongside`):
  starts within `PARALLEL_WINDOW` (15 min) of each other are mirrors; otherwise
  they are parts. A link with no known start is its own line.
  - Parts are separate lines, in start order, not numbered.
  - Mirrors go in brackets on the day's first line, numbered and never named by
    platform: `(feed 2, feed 3)`, at most three.
- Earlier days sit under `📼 Earlier days`, one line per day:
  `▶️ 12.10 — part 1 (feed 2), part 2`. The bracket hangs off part 1. The label
  is the date (`DD.MM`), not `Day N`: the broadcaster counts its days from its
  first stream, so its `Day 1` is often not the run's.

**After the run** (`render.run_is_over`: the venue's date is past the last day,
or, on the last day, once the IWWF results file is out),
the post becomes the record: `🏁 Finished — 3 days`, no today section, and
`📼 All days` with one line per day, labelled by date like the earlier days,
leaving out days without a broadcast. `/@handle/live` aliases are dropped because
they would point at whatever that channel streams next. It is always an edit, so
nobody is notified about a finished competition.

It drops `📊` and adds `🏆 Podiums` for **Open and Pro** finals only
(`render.PODIUM_DIVISIONS`; CWSA's `Professional` counts as Pro): the division, then one medal per line (`🥇 Edwards
Anthony 🇬🇧`), a blank line between finals. It fills in as finals are scored.
A rider from a banned country gets 🏳️ for the flag (below).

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
  deletes its thread, and the day-of post is re-sent on each new day and when a
  roundup lands below it, as is any post sent with `--force`. Each re-send
  retires the old chapter comments and posts them again under the new post
  (`publish.carry_timecodes`). If the new thread cannot be found, the post still
  goes out and its `error` column reads `chapters not carried: …`; a plain
  `post-timecodes` sends them once the thread is known.
- **A post readers commented under is not deleted.** The Bot API cannot be asked
  whether a post has comments, so every `post-today` reads the update queue
  first (`publish.collect_comments`) and counts the group messages in each
  post's thread on its row (`reader_comments`; the bot's own chapter lists never
  arrive as updates). When a day-of post is replaced and that count is above
  zero, the old message stays in the channel as it read: its row is
  `superseded` with `kept_at` set, and it is never edited again. `review-feed`
  does not report it, and `retire-banned` still removes it. A comment written
  before this was deployed, or deleted by its author, is not known to the bot.

## Countries the channel will not promote

`BANNED_COUNTRIES`, comma-separated, empty by default. Matched with variants
folded (`Russia` also holds `Russian Federation`, `RU`, `RUS`; the aliases are
in `wsnotifier/countries.py`).

| | |
| --- | --- |
| `post-event`, `post-timecodes` | refused with an error (they take an event id directly) |
| `post-new`, `post-today`, `post-week`, `post-month`, `post-digest` | skip banned events and log the count |
| `research`, `ingest`, `export`, `live`, `live-due`, `iwwfea` | unaffected: the events are still found, stored and checked |

Changing the setting does not touch posts already sent; run `retire-banned`
once afterwards.

The ban is on where an event is held, not on who rides in it. A medallist from
a banned country keeps the podium line, with 🏳️ (`countries.NEUTRAL_FLAG`) in
place of the flag; the IOC code is matched by `countries.ioc_is_banned`.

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
| `reader_comments` | reader comments the bot has seen under it; only zero or not is relied on |
| `kept_at` | when it was replaced and its message left up for those comments |
| `body`, `content_hash` | what was sent, and its fingerprint |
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
- **An edit keeps the message's place**, and an edit that changes nothing is
  refused (`telegram.NOT_MODIFIED`, treated as success).
- **429** is retried after `retry_after`, up to `MAX_ATTEMPTS`, unless it asks
  for more than `MAX_RETRY_AFTER` (60s). 5xx is retried with backoff; other 4xx
  are not.

## Formatting

- `parse_mode=HTML`, not MarkdownV2: HTML needs three characters escaped
  (`telegram.escape`), MarkdownV2 about eighteen.
- English only. Every stored event name already is.
- `events.notes` is never published.
