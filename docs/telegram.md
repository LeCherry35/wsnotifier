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

| Command | When | Keyed on |
| --- | --- | --- |
| `post-month` | Mon 00:01 UTC, pinned | the week's Monday |
| `post-week` | right after it | the week's Monday |
| `post-today` | `--refresh` every 15 min; sent at midnight at the venue | the event |
| `post-digest` | by hand | nothing (repeatable) |
| `post-event`, `post-new` | by hand; nothing schedules them | the event |
| `post-timecodes` | by hand, as a comment | the broadcast |

Commands and flags: `docs/commands.md`. Hours: `docs/schedule.md`.

**Every post is sent without a notification** (`publish._deliver`), chapter
comments included. Alerts to the operator are not posts and keep their sound.

### The roundups

- Too long for one message → split into parts, never truncated. Each part is its
  own row (`telegram_posts.part`). If a part fails, the rest are not sent.
- **`post-month` deletes nothing on schedule**: Telegram refuses after 48 hours
  (`docs/limitations.md`). What it does depends on the channel's last post
  (`publish.plan_month`), the newest row that is `sent` or kept for its comments;
  posts written by hand and pin notices are not in the database and do not count.

  | Last post | What happens |
  | --- | --- |
  | a roundup with as many parts | edited in place, still pinned |
  | the same, text unchanged | stays; only the row's `post_day` moves to this Monday |
  | the same, but deleted by hand | its row becomes `superseded`; a new one is sent and pinned |
  | the same, any other refusal | nothing is posted, exit 1 |
  | anything else | a new one is sent and pinned; the old one is unpinned and left as it was, its row still `sent` |

  The edit is sent even when the text is the same: the answer is the only way to
  learn the post is still there. `post_day` moves so that a second run the same
  Monday, after `post-week` has posted below, does not send a duplicate. An empty
  window changes nothing.
- Pin and unpin run only if the whole roundup was sent. `PIN_DIGEST` (or
  `--pin`/`--no-pin`) gates the pin, not the unpin. A missing pin right fails
  only the pin, and the old pin stays. Only messages the bot pinned and recorded
  are ever unpinned.
- `post-digest` does not pin unless given `--pin`: the pin belongs to Monday's.

### The day-of post

One live message per event for the whole run. Its day is the date at the venue
(`publish.local_day`; UTC for an event with no `timezone`): it is sent at
midnight there and sent again at each midnight after. How it changes over the
day: `docs/schedule.md` § *What the post says about a stream*.

**Links.** A research-found `judges_url` beats the platform's (iwwfed-ea.net,
`docs/iwwf.md`); the platform's start list beats a research-found one.
`📊 Current results` links to the iwwfed-ea.net timetable: there is no per-day
page.

### Streams

- Only `event_stream` links are shown; `channel` and `announcement` never reach
  a post.
- **Every link in a post comes from `event_streams`**, today's included, so a
  row fixed by hand (SQL, `stream-forget`) shows on the next `--refresh`.
- Each link is filed under a day when the check is stored (`streams.file_links`);
  the order of evidence is there and in `docs/commands.md` § *stream-times*.
  Yesterday's video becomes a replay, never today's line.
- **A title's `Day N` is the broadcaster's count, not the run's.** CWSA's
  `DAY1`-`DAY4` covered days 2-5 of five (2026-10-06), and the IWWF Worlds'
  `Day 1` went out on day 4. `stream-times` puts each on the day it aired. For
  the same reason earlier days are labelled by date, not `Day N`.
- **Placeholder starts are ignored** (`streams.placeholder_starts`). YouTube
  invents start times for batch-scheduled premieres (CWSA, 2026-10-07).
- **LIVE NOW is only on the YouTube Data API's word** (`render.is_live`):
  `stream-times` stamps `live_seen_at` each half hour, and the post trusts a
  stamp under 45 minutes old with no `ended_at`. So it clears by itself when the
  reads stop (no key, spent quota). A broadcast read `live` with 0 viewers is
  read twice more, 5 minutes apart; 0 at all three clears its stamp
  (`streams.empty_broadcasts`). YouTube keeps a broadcast the organiser never
  ended `live` for hours: Lake Biwa DAY2 put LIVE NOW on DAY3's post
  (2026-11-07). A hidden viewer count proves nothing and is trusted as before.
  A change of it is an edit, never a re-send.
- **Parts vs mirrors**: starts within `PARALLEL_WINDOW` (15 min) are mirrors,
  otherwise parts (`render.runs_alongside`). Mirrors are numbered, never named
  by platform.

**After the run** (`render.run_is_over`) the post becomes the record. It is
always an edit, so nobody is notified about a finished competition.
`/@handle/live` aliases are dropped: they would point at whatever that channel
streams next. Podiums are shown for Open and Pro finals only
(`render.PODIUM_DIVISIONS`).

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
place of the flag.

## What gets stored

Every send is a `telegram_posts` row (`models.py`).

**The row is committed before the send**, as `sending`, then updated with the
`message_id`. A crash in between leaves a row stuck at `sending` rather than a
message the database does not know about, which would be re-sent. A failed send
keeps its row as `failed`.

**Nothing is published twice.** Four partial unique indexes, all ignoring
`failed` and `superseded` rows:

| Index | Guards |
| --- | --- |
| `uq_telegram_posts_event` | one announcement per event |
| `uq_telegram_posts_event_daily` | one day-of post per event for the whole run |
| `uq_telegram_posts_period` | one roundup per week |
| `uq_telegram_posts_stream` | one chapter list per broadcast |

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
