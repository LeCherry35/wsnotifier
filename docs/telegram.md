# Telegram

**This page is the channel publisher - the bot that posts.** There is a second,
unrelated bot that *answers*: a private chat over the read-only MCP server,
`docs/bot.md`. They share no token and no process on purpose, and nothing on this
page applies to it.

The sender. `wsnotifier/telegram.py` talks to the Bot API, `wsnotifier/render.py`
turns events into posts, and `wsnotifier/publish.py` is the only place the two
meet the database.

The channel carries **three** kinds of post — two Monday roundups, one of the
week and one of the next thirty days, and one post per event that runs, moved
through its run and left as a record of it. See The three posts below.

**All three are scheduled.** The `app` container runs `post-month` every Monday
at 08:00, `post-week` ten minutes later at 08:10, and `post-today` daily at
07:02 — `docker/crontab` is the schedule and `docker/README.md` the operating
guide. The day-of one is chained to the check with `&&` rather than given a line
of its own: it reads `livestream-output.json`, and a `post-today` that ran after
a failed check would publish yesterday's stream links.

A second, quarter-hourly line runs `live-due ; live-state && post-today
--refresh`: the retry ladder re-asking about the events that had no stream link
at 07:02 (`docs/skills.md`), then the broadcast lifecycle asking the streams it
already knows about whether they have started or ended, then the posts being
moved to match.
Neither pipeline calls this module in-process; the
cron calls the commands, which is why they all had to be idempotent first.

The operator DM is still unbuilt: `send_text` exists, the formatter and the
call site do not.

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
Enable **Post Messages**, and **Edit Messages** if you want `post-month` to
pin its roundup (see Pinning below); the rest can stay off.

**4. Put both values in `.env`** (see `.env.example`), then:

```
wsnotifier telegram-check
```

which prints the bot's username, the channel's title, and whether it can post
and pin —
so a missed step 3 reads as *"the bot cannot post to @yourchannel"* with the fix
next to it.

## Commands

The three the channel is built around:

| Command | What it does |
|---|---|
| `post-month` | One roundup of everything on the water in the next `DIGEST_DAYS`. Pinned, and it takes the previous one down. Mondays. |
| `post-week` | One roundup of every event running this week. Mondays. |
| `post-today` | One post per event running, moved through its run and left as the record of it. |

`post-digest` is `post-month`'s hand-run twin: the same post over the same
rolling window, keyed on nothing, pinned only if you ask. Nothing schedules it;
see below for why the two are deduplicated differently.

And the ones you run by hand:

| Command | What it does |
|---|---|
| `telegram-check` | `getMe` + `getChat` + `getChatMember`. Run first. |
| `post --text "..."` | Send a message. Also reads stdin, so anything can pipe into it. |
| `post-event <uuid>` | Render a stored event and publish it, at most once per channel. |
| `post-new` | Publish every event first seen within `POST_RECENT_HOURS`. |
| `retire-banned` | Delete the live posts about countries `BANNED_COUNTRIES` now excludes. Run once after changing the setting. |
| `post-timecodes <uuid>` | Send one broadcast's stored chapters as a comment under that event's post. |
| `link-discussion <uuid>` | Record where one post's comments live, when the capture at send time missed it. |

All of them take `--chat-id` to override the configured channel — the way to
rehearse against a private test channel before pointing at the real one. Every
command except `telegram-check` takes `--dry-run`, which prints the message and
touches neither Telegram nor the database.

```
wsnotifier post --text "hello"
echo "from a script" | wsnotifier post
wsnotifier post-event 0f4e... --dry-run
wsnotifier post-month --dry-run
wsnotifier post-month --week 2026-09-07 --dry-run
wsnotifier post-digest --days 60 --dry-run
wsnotifier live && wsnotifier post-today --dry-run
```

### Comments, and the id that is only offered once

A Telegram comment is not a reply in the channel: it is a message in the
channel's **linked discussion group**, replying to the copy Telegram
auto-forwards there. `post-timecodes` sends chapter lists that way, so the
channel keeps one message per event and the chapters sit under it.

The Bot API never returns that copy's id. It arrives once, as an update carrying
`is_automatic_forward`, and leaves the update queue after 24 hours — so every
event and day-of send is followed by a short `getUpdates` drain that catches it
and stores it on the row (`discussion_chat_id`, `discussion_message_id`). A
chapter list posted a week later reads the column.

For that to work:

- the channel must have a linked discussion group;
- the bot must be **in the group**, and either an administrator there or with
  privacy mode disabled, or Telegram never shows it the forward;
- nothing else may poll `getUpdates` on `TELEGRAM_BOT_TOKEN`, and no webhook may
  be set on it — both make the drain a 409. The chat bot in `bot.py` runs on a
  second token for this reason.

Set `TELEGRAM_COMMENTS=false` for a channel with no discussion group: the drain
can only time out there and costs every post a few seconds.

A post with no stored thread cannot be commented on, and `post-timecodes` says
so rather than falling back to a reply. That is what `link-discussion` is for:

```
wsnotifier link-discussion 0f4e...                     # drain and look
wsnotifier link-discussion 0f4e... --message-id 4242   # take it by hand
```

The first form works for a post sent earlier the same day. For an older one,
open its comments in Telegram, copy a link to the **first** message of the
thread, and pass the trailing number.

## Countries the channel will not promote

`BANNED_COUNTRIES` is a comma-separated list of countries whose competitions
never reach the channel. Empty by default; today it holds Russia, because the
channel does not promote sport held in a state waging a war of aggression
against Ukraine.

Names are matched case-insensitively and variants are folded together, so
`Russia` also holds an event stored as `Russian Federation`, `RU` or `RUS`.
Nothing normalises `events.country` on the way in — the agent writes the name in
English — so one pass spelling it differently from the last must not be a way
back into the channel. The alias table is `wsnotifier/countries.py`; add a group
there when a ban needs one.

**A publishing rule and nothing else.** Research still finds these events, ingest
still stores them, `export` still lists them in `known-events.json` — which is
what stops the agent re-emitting them as new every run — and the day-of check
still gathers their stream links. Lifting the ban is one edit to `.env`.

| | |
| --- | --- |
| `post-event` | refused, naming the country: it takes an event id from an operator and reaches no selection. `publish_day` carries the same guard |
| `post-new`, `post-today`, `post-week`, `post-month`, `post-digest` | select through the ban, and log what they held back |
| `research`, `ingest`, `export`, `live`, `live-due`, `live-state` | untouched, on purpose |

`live-state` is the omission that looks like an oversight and is not: it sends
nothing, it probes stream URLs and stamps `live_at` / `ended_at`. Filtering there
would stop collecting the very links the ban leaves alone.

Changing the setting does not touch what is already in the channel —
`retire-banned` does that, once, afterwards.

## The three posts

The channel carries three scheduled kinds of post, and nothing else. Each one
answers a different question, so an event a reader cares about reaches them
three ways over its life.

| | When | What | Keyed on |
|---|---|---|---|
| `post-month` | Mondays, 08:00 | everything on the water in the next 30 days | the week's Monday |
| `post-week` | Mondays, 08:10 | everything on the water Mon–Sun | the week's Monday |
| `post-today` | daily, 07:02 | one post per event running, moved through its run | the event |
| `post-today --refresh` | every 15 min | moves only the posts whose text changed — editing in place, except into `live` | the event |
| `post-digest --days N` | not scheduled | everything on the water in the next N days | nothing — repeatable |

```
wsnotifier post-month               # the pinned roundup of the next 30 days
wsnotifier post-week                # Monday's "this week"
wsnotifier live && wsnotifier post-today
```

All four scheduled rows are the container's (`docker/crontab`, and
`docs/schedule.md` for the whole picture). Because each is keyed on the period
or the day it covers, a tick that fires twice — a restart, a retry, an operator
running one by hand the same morning — posts once.

**Both roundups go out every Monday**, the month ahead at 08:00 and the week ten
minutes later. Telegram appends, so the one sent last sits at the bottom: the
long view goes first, the same reason it is the one that gets pinned.

`post-event` and `post-new` still exist and still work, but nothing schedules
them: announce-on-discovery was retired in favour of the three above. They are
the way to publish one event by hand.

### `post-month` — the pinned roundup, and `post-digest` — the same by hand

The longest view. One window, rendered by one function, sent two ways that are
deduplicated differently.

`post-month` is the scheduled one: everything on the water inside the next
`DIGEST_DAYS` (30), counted from this Monday, keyed on that Monday and pinned.
`--week 2026-09-07` renders any other week, which is how to read next Monday's
post today — it renders the window *that* Monday sees, not this one's.

```
🏄 Coming up: next 30 days · 12 events
```

`post-digest --days N` is the same post asked for by hand, from today, keyed on
nothing.

**It used to be a calendar month**, 1st to last day, pinned on the 1st — and the
window was the problem, not the machinery. A roundup pinned on the 1st is
describing five days by the 25th; *the next 30 days* is worth the same whichever
Monday a reader finds it on. `render_month`, `select_month_events` and the
calendar arithmetic that made *August 2026* mean August went with it.

The row kept `kind='monthly'`, which is what made the changeover free: the live
calendar-month post was a `monthly` row whose `post_day` was some month's 1st, so
the first Monday run retired it and pinned its replacement — no migration, and
nothing for an operator to do.

Both are flat lists, one line per event, soonest first — this is the month
ahead:

```
 • 29–30 Aug 2026 — CWSA Asian Championship — Han River, Seoul, South Korea · Continental · CWSA
 • 5–6 Sep 2026 — Annecy Cup — Lac d'Annecy, Doussard, France · Local · CWSA · Register
 • 5–6 Sep 2026 — Campionati Assoluti Wakesurf 2026 — Cervia, Ravenna, Italy · National · IWWF
```

**Every line carries its own date.** These used to group by date under a bold
header, and a header with one event under it spent two lines saying what one
says.

Each event's name is the link to its source page, which is what keeps an entry
to one line. The day-of post names an event the same way now; only the
announcement still spends a line on `Source`.

**Registration is a second link on the line, and only in the month ahead.** That
roundup is the long view, read to decide what to enter, and an entry a reader
has to open the source page to act on is an entry they mostly do not act on. It
appears only where the source published a URL, which on the stored events is a
minority. The weekly roundup drops it: by Monday the week's entries have largely
closed. The *deadline* stays behind on the announcement either way — a date per
entry turns a scannable list back into a wall.

**An event already running still appears, and says so.** Day two of a
championship is very much "on now" to someone reading the channel, but filing it
under a window it started before, without a word, misreports when it began — so
its own line carries `(already running)` after the date, in both roundups.

**A date carries its caveat.** `5–6 Sep 2026` and `5–6 Sep 2026 (announced)`
read differently on the line, for the same reason `render_event` prints it:
publishing an unsettled date as though it were settled is the one mistake this
project is built to avoid.

**Split, never truncated.** A window too big for 4096 units becomes as many
messages as it takes, each titled `(2/3)`, and the tally on the first — the unit
the packer moves is one event's line, so nothing is ever cut in half. A roundup
that quietly drops the back half of the month is worse than two posts. Each part
is its own row, numbered by `telegram_posts.part` — which is in the period
index's key, because without it part 2 collides with part 1 and the roundup most
worth splitting is the one that cannot be sent.

**The two forms are deduplicated differently**, and the difference is the
question each answers.

`post-month` is keyed on the week's Monday: the row carries `kind='monthly'` and
`post_day`, so `uq_telegram_posts_period` — the same index that keys the weekly
roundup — refuses a second one. *This Monday's next 30 days* asked for twice is
one post, which is what makes the Monday cron safe to fire twice. `--force`
deletes this week's roundup and sends it again, for when the window's events have
moved enough to be worth reissuing.

`post-digest --days N` is keyed on nothing: the row carries neither an `event_id`
nor a `post_day`, which puts it outside all three unique indexes. *The next 30
days* asked for on a Wednesday is legitimately another post, because the answer
has changed. That is why nothing schedules this form — the operator running it is
what decides one goes out — and why it does not pin by default even when
`PIN_DIGEST` is on: the pin belongs to Monday's roundup, and taking it would
unpin that one.

Either way the same event appears in every roundup that covers it and again on
each of its days; that is the point of a roundup, and why it is not deduplicated
against the per-event posts.

If a part fails, the batch **stops** rather than skipping ahead: a digest with a
hole in the middle still reads as a complete one. The command says how many
parts made it before re-running is safe.

### `post-week` — the Monday roundup

Everything **running** between Monday and Sunday, not only what starts then. A
championship that began last Friday and runs to Tuesday is part of this week for
anyone reading, so it is included with `(already running)` on its own line —
including it silently would misreport when it started.

Keyed on the week's Monday, so a cron that fires twice, or a retry after a
failed run, sends nothing the second time. `--week 2026-09-07` renders any other
week, which is how to rehearse next Monday's post today; `--force` replaces a
week's roundup that has already gone out.

It splits across messages exactly as the month-ahead roundup does, and is not
pinned — that one owns the pin. It carries **no registration links**: the week
has already started, and the month ahead is where those live.

### `post-today` — one post per event, moved through the run

A three-day championship is **one message**, carrying `Day 2 of 3` (and
`— final day` on the last) and moving with the run. The body describes the whole
event, so a reader meeting it on its final day still gets the picture rather than
a fragment.

It used to be a post per day: three messages, each showing one day, each
forgetting the two before it, and a reader following the competition scrolling
past all three to find out what was on today.

**The links are not the announcement's**, because the day changes what is worth
linking to. Registration is dropped: entries closed, and a live entry form on
the morning of the event is at best noise. In its place go
`events.participants_url` and `events.judges_url` — the start list and the
judging panel, which is what a start list is for. Both go up in the days before
an event, so this is the first post that can carry them at all, and both are
null on most events, in which case the lines are simply absent rather than
saying "not published yet".

**And on most events they were null for good**, because a research pass runs
months before an entry list exists and never came back for one. So where the
competition has an IWWF code, the links are built from it instead — the scoring
software the jury is actually using, read fresh by `live-state` every quarter
hour (`docs/iwwf.md`). That is a stronger claim than a URL somebody found in
July, and it arrives with something to say:

```
📋 <a …>Start list</a> — 48 riders, 6 countries
⚖️ <a …>Judges</a>
```

Both counts or neither. `iwwfea.roster` fills the two columns together or leaves
both null, so "48 riders" with the countries quietly missing would mean something
had gone wrong rather than that everyone came from the same place — and a
single-country national championship is the commonest event in the catalogue, so
`1 country` is worth saying out loud. A page that could not be read degrades to
the bare link, never to `0 riders`. The counts move during a run, downwards, as
riders withdraw; that is an edit like any other and pings nobody.

`events.judges_url` still outranks the platform's panel where a research pass
found one — that is a page loaded for *this* event. The start list goes the other
way, because the platform's is the list the jury is riding off today.

**An event with no IWWF code renders exactly as it did before any of this**, and
that is most of them: the code is read off the EMS page an event was found on, so
a competition discovered on an organizer's own site has none. The coverage limit
is `docs/iwwf.md` § *Where the code comes from*.

**🥇 Full results, once the competition is over.** The scoring software writes a
combined results file when the last division is scored, and `live-state` HEADs
for it — so the line appears on the evidence of the file existing, not on the
calendar reaching the last day. It joins the same block, which means it is
carried by the finished post too:

```
🏁 Finished — 2 days
📅 5–6 Sep 2026
📍 BreakWater Club, Ukraine

📋 <a …>Start list</a> — 61 riders, 1 country
🥇 <a …>Full results</a>
```

It reaches the channel as an **edit**, like every other correction and for the
same reason the end of a run does: nothing about a competition that is over may
put a notification in the channel. Nothing in `update_day` knows what
iwwfed-ea.net is — a results link is just another change to the body, and a
change that is neither a crossing into `live` nor a new day is a silent
`editMessageText`.

Results published more than `STREAM_SETTLE_DAYS + 1` days after the last day
reach nothing at all — `docs/commands.md` § `live-state`.

`post_day` is no longer part of the key — it records which day the one message is
currently showing, and `uq_telegram_posts_event_daily` is what makes a second
message for a running event impossible. A second pass is a reported no-op, so a
cron can run this on every tick. `--day 2026-09-02` renders another date, and
never rewinds a post to it.

**A post can be corrected later the same day.** Most events have no stream link
at 07:02, and the retry ladder keeps looking (`docs/schedule.md`). When a
later check finds one, `post-today --refresh` notices that this event's post no
longer renders to the `content_hash` stored when it was sent, and moves it. Every
other post that day is left alone, because nothing about it changed. The channel
gains a right post rather than a second one.

**And it keeps moving as the broadcast does.** The post walks four phases a day —
scheduled, starting in an hour, live, finished (`docs/schedule.md`) — and outlives
all of them, for every day of the run. Only the last two show anything: the first
two are expectations rather than observations. Announcing each by deleting and
re-sending would put a dozen messages in the channel for a three-day
championship, ping a dozen times, and break every link shared to the previous
eleven. So a change is an
`editMessageText`: the message keeps its id, its position and its shared links,
and Telegram notifies nobody.

There are two exceptions, and both are moments a reader wants to be told about:
the crossing into `live`, and the run reaching a **new day**. Both delete and
re-send, and the channel still holds exactly one message for the event.
`telegram_posts.stream_phase` and `post_day` record what the live message is
showing, which is what makes those crossings rather than states — otherwise every
tick of a two-hour broadcast would repost.

**The days already run stay in the message**, under `📼 Earlier days`, one line
per day with every part of it linked. They survive nowhere else: the check's
output file is overwritten every morning, so `event_streams` is the archive and
the post reads all of it rather than only today's rows.

**And when the competition is over, the post becomes the record of it.** The
day counter, the stream headline and "the days already run" are all answers to
*what is on today*, and a competition that finished last week has no today. So
the counter becomes `🏁 Finished — 3 days`, the headline section goes entirely,
and `📼 Earlier days` becomes `📼 All days` — **every** day of the run, day 1
first, including the last:

```
🏄 <a …><b>2026 CWSA European Championship</b></a>

🏁 Finished — 3 days
📅 12–14 Sep 2026
📍 Wakepark Kyiv, Ukraine
🏆 Continental · CWSA
🚤 Nautique G23

📼 <b>All days</b>
▶️ Day 1 — <a …>replay</a>
▶️ Day 2 — no stream found
▶️ Day 3 — <a …>part 1</a>, <a …>part 2</a>
```

A day nobody found a stream for is listed too, rather than dropped the way the
running post drops it: a reader counting three days and finding two lines cannot
tell a gap in the coverage from a gap in the list. An event nobody streamed at
all still gets the treatment. The description stays, because somebody opening
the post from a search in December has to be able to tell what the competition
was.

`render.run_is_over` is the whole of the rule: the reader has reached the last
day, every stored broadcast has an `ended_at`, and either the last day put out a
broadcast of its own that is over — usually minutes after the final — or the
calendar has passed the last day. That second branch is what keeps a final day
with no stream of its own from reading *Finished* at breakfast while the
competition is still on the water; the next morning's tick reaches it
(`docs/schedule.md`). Nothing in it depends on the clock beyond that one
threshold, so once the post is final its `content_hash` never moves again and
every later tick is `unchanged`.

**It reaches the channel as an edit**, like every other correction: nothing about
a run ending can trigger a re-send, because a competition that is over must not
put a notification in the channel. A `/@handle/live` alias does not survive into
it either — it resolves to whatever is on the channel *now*, so by the following
week it points at somebody else's competition, and that day reads `no stream
found` instead.

**A day that went out in several parts is several lines, numbered, each saying
what it is doing.** A feed that drops and restarts is several videos and YouTube
titles them all alike — the CWSA North American final of 2026-08-29 went out as
four identically-titled broadcasts — so four bare links tell a reader nothing
about which to open. Each part is labelled from *its own* stored row: the ones
that have finished offer the recording, the one on air keeps the channel's title,
and one that has not started yet is not offered as a replay just because its
neighbours are.

```
🔴 <b>LIVE NOW</b>
▶️ <a …>Watch the replay</a> — part 1 of 4
▶️ <a …>Watch the replay</a> — part 2 of 4
▶️ <a …>LIVE: 2026 CWSA North American Championship</a> — part 3 of 4
▶️ <a …>LIVE: 2026 CWSA North American Championship</a> — part 4 of 4
```

A single-part day is not numbered: `part 1 of 1` reads like a counter that lost
its second half. Once the day is past it collapses to one archive line,
`▶️ Day 2 — part 1, part 2, part 3, part 4`.

**Numbering is a claim about sequence, and gets made only on evidence.** A day is
numbered when every broadcast in it states when it began or was due, and
otherwise the links are printed with nothing over them
(`render.starts_are_known`). Half a day's hours is not an order: an unknown start
sorts last, so where only some of a day is timed, "earliest first" becomes "the
timed one first" — which is how the 2026 Chinese Taipei day-3 post put its
afternoon session above its morning one.

Order and numbering are read from the same place, the stored row ahead of the
link (`render.broadcast_order`). They were not, and that cost the same post the
same mistake twice: `live-state` filled the morning's missing hour, which turned
the numbering back on over a sequence still sorted from the check's links alone.

**A broadcast that never started does not get a line.** A channel that streams to
its default key instead of binding to the scheduled video leaves that video dark
behind a *"will begin in a few moments"* slate for good — it loads, its title is
right, its hour is right, and nothing but the clock can tell it from a stream
about to begin. The 2026 Chinese Taipei day-3 post carried two of them and
nothing else. Past `STREAM_MISSED_AFTER_HOURS` with no sign of life
`render.is_missed` takes the link out, and a day with nothing left prints no
stream section at all. It is the one case where the section *shrinks* as the day
goes on, and it should: the links were plausible until they demonstrably led
nowhere.

**But only once something has actually looked.** "No sign of life" used to mean
no `live_at`, and a null `live_at` is what a stream nobody could reach leaves
behind as surely as one that never began — `youtube.probe_page` answers None for
a timeout, a 404, an interstitial and a moved page shape alike. On 2026-09-09 the
Nautique Masters day-1 post deleted a link to a broadcast that was on air, off a
row whose URL was right and which nothing had written to all day.
`event_streams.last_probed_at` records when a probe last *read* the page, and
`render.phase_of` will not pass this verdict without a read from at or after the
deadline it is judging. A day the ticker went blind on keeps its links and reads
as a day whose streams have not started yet, which is all anybody here knows.

Nothing is said in their place — `missed` is still the only phase the renderer
concludes rather than reads, though it now concludes it from something that was
read rather than from an absence. Meanwhile `live-state` looks on the channel for
whatever went out instead (docs/schedule.md), and the link it finds appears the
way any other change does.

**A day carried in two places at once is not a day in two parts.** It is the
other case the check reports — `collector-brief.md`: *"A day on YouTube and
mirrored on Facebook is two links; a feed that dropped and restarted is four"* —
and this used to label a mirror `part 2 of 2`, telling a reader to watch both
halves of something with no halves. The other places go in parentheses on the
day's first link, named by the platform they run on, because that is a choice
rather than a sequence:

```
🔴 <b>LIVE NOW</b>
▶️ <a …>LIVE: Day 2</a> — part 1 of 2 (also on <a …>Facebook</a>, <a …>Twitch</a>)
▶️ <a …>LIVE: Day 2</a> — part 2 of 2
```

Nothing stored says which case a day is, so **it is read off the clock: parts
follow one another, mirrors run together** (`render.runs_alongside`). Two starts
inside `PARALLEL_WINDOW` — fifteen minutes — are one start, and so is a
broadcast that began before its neighbour had ended. The window is sized against
the case it must tell apart: the CWSA restarts were forty minutes apart at the
closest, and a simulcast reaches its second platform within a few.

**A start nobody knows proves nothing, so it keeps its own line and loses its
number.** Folding it into a parenthesis would hide coverage on a guess, and
numbering it would order the day on one. That is most mornings — nothing has
gone live yet at 07:02, and the check's commonest find is a `/@handle/live`
alias with no time on it. The reading sharpens as `live-state` stamps `starts_at`
from the page and then `live_at` and `ended_at`, so the archive and the final
post are where it is most reliable.

Mirrors are named from the check's `platform`, or from the URL's host, since
an `event_streams` row keeps a URL and an hour and nothing else. A host the
vocabulary has no word for is named as itself — `also on live.iwwf.sport` —
because *also on other* says nothing. Two mirrors resolving to one name are
numbered apart, and at most three are named.

**The stored rows take the same shape.** A day the check could not resolve
renders off `event_streams` alone, and a reader cannot tell which of the two
produced the post — so those rows are numbered and parenthesised identically.

**It absorbed the livestream notice.** When the day's `wsnotifier live` has run,
`post-today` reads `livestream-output.json` and folds the stream section into
each event's post — headline and links, the same ones the standalone
`post-livestream` used to send. That command is gone: two messages about one
competition on one day is one too many.

The check's answer *replaces* today's stored rows rather than joining them: both
describe the same day, this check looked more recently, and printing both invites
the reader to pick the wrong one. Earlier days come from the rows alone, which is
what they were stored for.

**Every link is dated at the venue before any of it is printed.** On 2026-08-30
the CWSA European Championship's day-2 post carried day 1's video and called it
live: the check reported both days' broadcasts, and `stream_link_order` prefers
the earliest start — which across days is yesterday. Nothing was wrong with the
ordering; it had never been asked which day it was ranking. `render.link_day` asks
now, by three witnesses in order: the broadcast's `starts_at` converted into
`events.timezone`, then the link's own `day_number`, then an explicit `Day N` in
its title. Yesterday's video is not dropped — it is a real broadcast of this
competition — it moves to the replay section where it is correct. Tomorrow's,
which the check now reports too, is stored and shown by neither: `render_day`
stops at today, and `render_final` gathers the whole run at the end.

**Only `event_stream` links reach the channel, and a day without one shows
nothing.** A `channel` link is where a stream is *expected* to appear and an
`announcement` is somebody saying it will happen; neither is a place to watch
this competition today, and a reader offered one has been handed an errand rather
than a stream. `_stream_links` used to append both after the day's own links, on
the theory that they were worth having when the stream was thin — but nothing
tested for thin, so the Chinese Taipei day-3 post carried two YouTube channels
beneath two working video links. The section is now the day's broadcasts or it is
absent: no headline over an empty list.

`POSTABLE_STATUSES` still gates whether a check's links may be read at all
(`render.py`, a whitelist on purpose — a status added to the check later stays
out until someone decides it belongs), which is a separate question from what
gets printed. A `likely` check passes that gate and still posts nothing, having
found no broadcast by definition. `too_early`, `none_found` and `unreachable`
fall back to this day's stored rows and are left in the run summary for the
operator. The post is worth sending either way; unlike the old notice, this post
is not about the stream.

Storing is a wider question than posting, and no longer shares that whitelist.
Every `event_stream` link becomes a row whatever the day's verdict, because the
status answers for the day the check was asked about while a link is a fact about
a broadcast (`streams.record_check`). Only the placeholder row — an hour and no
link — still needs a postable status.

Reading the file is best-effort. A missing or unparseable
`livestream-output.json` costs the posts their stream section and nothing else.

### Pinning, and taking the last one down

`post-month` pins its roundup and **deletes** the one it replaces, so the channel
holds exactly one month-ahead roundup and it is at the top. Deleting rather than
only unpinning, because every older one is still titled *Coming up: next 30 days*
and wrong about it. `publish.supersede` does it — the call `--force` uses — and
treats "message to delete not found" as the outcome it wanted.

**Send, pin, then delete.** That is `pin_post`'s own rule one step out: Telegram
allows several pinned messages at once, so this order never leaves the channel
with nothing at the top, and a failure part way through leaves one roundup too
many rather than none. Pin and delete are both gated on a roundup that sent
*whole* — an incomplete post at the top is worse than last week's complete one —
but only the pin is gated on `PIN_DIGEST`, so turning it off still leaves one
roundup at a time. `--pin` / `--no-pin` override it for a single run.

**Every stale roundup goes, not only last week's**: a week the container was down
leaves two behind. One that will not delete is reported and does not stop the
sweep, because the new roundup is live and pinned by then.

**This needs a second administrator right.** Pinning in a *channel* rides on
**Edit Messages** (`can_edit_messages`) — `can_pin_messages` is the supergroup
right and does nothing here. `telegram-check` reports both:

```
can post     yes
can pin      no
```

Without it the digest still posts; only the pin fails, and it says so. Pinning
is deliberately non-fatal for that reason — the message is already live in the
channel by the time the pin runs, the same reasoning that makes the IWWF
prefetch non-fatal in `cli.py`.

One more detail worth knowing, and it governs the deletion as much as the pin:
**this only ever touches messages it sent itself.** `telegram_posts.pinned_at`
records the pin and only rows carrying it are unpinned; only rows of the right
`kind` and `chat_id` are retired. A message an operator pinned or posted by hand
is invisible to both and stays where they put it — which is also why the first
run pins without unpinning or deleting anything.

The pin is silent (`disable_notification`) — the post itself has just notified
every subscriber, and doing it twice for one roundup is noise.

## What gets stored

Every send is a `telegram_posts` row (Alembic revisions `de32d4419a59`,
`60b52dcc26cd`, `8c41f2b7d0e5`, `b7d3e91a4c26`, `c92f5a17be40`, `d15c8ba3f072`,
`a71f4c0e93b2`):

| Column | |
|---|---|
| `chat_id` | as configured, verbatim |
| `kind` | `text`, `event`, `digest`, `weekly`, `monthly`, `daily` (`livestream` is history) |
| `status` | `sending`, `sent`, `failed`, `superseded` |
| `event_id` | the event, for `kind='event'` and `'daily'`; null for ad-hoc text and for roundups |
| `post_day` | the day the post is *about*: today for `daily`, the Monday for `weekly` and `monthly` |
| `part` | which message of a split roundup this is, from 1; 1 for everything else |
| `message_id` | Telegram's id — **null until it answers** |
| `body`, `content_hash` | what was sent, and its fingerprint |
| `stream_phase` | which broadcast phase a day-of post is showing; null for every other kind |
| `error` | why a `failed` row failed |
| `pinned_at` | when the bot pinned this message; null once it is not |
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

Three partial unique indexes, because the three posts are deduplicated
differently. Postgres enforces them, not application logic — `publish_event` and
friends check first, but the check is a courtesy and the index is the guarantee.

| Index | Key | Guards |
|---|---|---|
| `uq_telegram_posts_event` | `(chat_id, event_id, kind)` where `post_day IS NULL` | one announcement per event, for good |
| `uq_telegram_posts_event_day` | `(chat_id, event_id, kind, post_day)` | one day-of post per event per day |
| `uq_telegram_posts_period` | `(chat_id, kind, post_day, part)` where `event_id IS NULL` | one roundup per period, however many messages it took |

All three ignore `failed` and `superseded` rows: a failure is not a publication
and must never block a retry, and a superseded row describes a message that has
since been deleted.

**`post_day IS NULL` on the first one is what keeps the other two possible.**
Without it, a three-day championship would be refused its second day — the
announcement row would already hold the `(chat, event, kind)` slot. With it, the
announcement and the run's daily posts live in separate indexes and cannot mask
each other.

Two things stay deliberately outside all three. Ad-hoc `post --text` (`event_id
IS NULL`, `post_day IS NULL`) is unconstrained, because sending the same text
twice is legitimate. So is the hand-run `post-digest`, for the same reason: a
roundup of what is coming up is repeatable, and next Monday's covers an
overlapping set of events.

`publish_event`, `publish_day`, `publish_week` and `publish_month` all return
`(row, was_new)`
and treat a repeat as a reported no-op rather than an error, so a cron can call
them unconditionally without first working out what is already out.

## Limits worth knowing

- **4096 characters per message**, counted by Telegram in **UTF-16 code units** —
  an emoji is two, so `len()` understates a name like `Centurion I❤️Surf
  Classic`. `telegram.message_length` counts the way Telegram does, and an
  over-long body is refused before the request rather than 400ing at the API.
- **About 20 messages a minute to one channel.** Irrelevant to a roundup, which
  is one or two messages, but `post-today` sends one per event running and does
  **not** pace itself yet: a busy August day with ten events fires ten sends back
  to back. Pacing them is still to do.
- **An edit notifies nobody.** That is what makes it right for three of the four
  broadcast phase changes and wrong for the fourth: `editMessageText` keeps the
  message's id and position and says nothing, so the crossing into `live` deletes
  and re-sends instead. Telegram also refuses an edit that would change nothing
  (`telegram.NOT_MODIFIED`), which `update_day` treats as success.
- **429 carries `parameters.retry_after`**, which the client honours, retrying up
  to `MAX_ATTEMPTS`. A 429 asking for longer than `MAX_RETRY_AFTER` (60s) is not
  waited out — a cron job should fail and let the next tick try. 5xx is retried
  with a short backoff; every other 4xx is not, because a bad token or a chat the
  bot was removed from will fail identically next time.

## Formatting

`parse_mode=HTML`, never MarkdownV2. Event names carry emoji, Cyrillic and
arbitrary punctuation; MarkdownV2 needs about eighteen characters escaped and one
miss is a 400. HTML needs three, and `telegram.escape` does them.

Posts are English — every platform in the `resources` table publishes in
English and `name_en` is null on every stored event because the names already
are. `CHANNEL_LANGUAGE` stays deferred rather than becoming machinery around a
case that does not exist.

`events.notes` is **never** published. It is the research agent's prose for the
operator — routinely 900+ characters explaining why a field is null — and it is
not channel copy.

A rendered announcement — the body `post-event` sends:

```
🏄 Centurion I❤️Surf Classic

📅 21–22 Aug 2026
📍 Canandaigua, United States
🏆 Pro Tour · World Wake Association (WWA)
🎫 Registration — closes 1 Aug 2026
📺 Live stream

Source
```

`post-today` sends the same description under its day counter, with its own
links — registration out, start list and judging panel in — and two things
the announcement does not carry:

```
🏄 <a …>Centurion I❤️Surf Classic</a>

▶️ Day 1 of 2
📅 21–22 Aug 2026
📍 Canandaigua, United States
🏆 Pro Tour · World Wake Association (WWA)
🚤 Nautique G23
📋 Start list
⚖️ Judges
📺 Live stream
```

**The heading is the link, and there is no `Source` line.** The roundups have
always named an event that way; this post has the better reason for it: it
grows an archive of every day already run, so the foot of the message is the
part under pressure. `publish._preview_url` was already previewing that same
URL. An event with no `source_url` falls back to a plain bold title.

**And it names the boat** — `events.towboats`, maker plus model, no line at all
where the source names none. The announcement does not carry it: months out the
answer is routinely still *To Be Advised*. Rows written before the column hold
the boat as prose inside `notes`, which is never published, so they show no `🚤`
until a research pass next reads their page (`docs/skills.md`).

The three templates share `render._event_lines` — what the competition is and
where — and nothing below it. That split is deliberate: the description must
never drift between posts, and the links must be free to. The boat sits just
outside it, being the one description line the three do not agree on.

An unsettled date carries its caveat — `(announced)` or `(tentative)` — because
publishing a date as settled when it is not is the mistake this project is built
to avoid.
