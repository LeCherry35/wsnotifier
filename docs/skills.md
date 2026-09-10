# Skills

Four skills live in `.claude/skills/`. Each is one headless `claude -p` call in
the middle of a pipeline: Python writes the input files, the skill writes one
JSON file, Python validates it and does everything else.

| Skill | Run by | Reads | Writes |
| --- | --- | --- | --- |
| `wakesurf-event-research` | `wsnotifier research` | `registry.json`, `known-events.json`, `iwwf-prefetch.json` | `research-output.json` |
| `wakesurf-livestream-check` | `wsnotifier live`, `live-due` | `todays-events.json`, `platforms.json` | `livestream-output.json` |
| `wakesurf-resource-research` | `wsnotifier source` | `resource-targets.json`, `known-resources.json` | `resource-output.json` |
| `wakesurf-timecodes` | `wsnotifier timecodes` | `transcript.txt`, `entrants.json` | `timecodes-output.json` |

`docs/commands.md` is the commands. This file is what each agent is asked and
what it must return.

The first three are orchestrators that fan out to subagents and reach the open
web; `wakesurf-timecodes` does neither, so "all three" below means them.

## What all three share

- **Arguments are positional and absolute.** `agent.py` builds each prompt and
  passes every path through `_agent_path()`. A file of the same name elsewhere
  in the repo would be a fixture — fixtures are named `*.sample.json` so none
  exists.
- **No clock, no database, no choice of workload.** The export decides what to
  work on; the skill answers the list it is given and may not add to it.
- **One JSON object out.** No prose, no fences, no trailing text. The stdout
  summary is for the cron log and is never parsed.
- **Validated twice.** `jsonschema` against the skill's
  `reference/schema.json`, then cross-checks against the input files, which the
  schema never sees. Any failure ends the run.

## `wakesurf-event-research`

Finds upcoming wakesurf competitions and says which are new, which moved, and
which are unchanged.

**Arguments** — registry, known events, output, lookahead days, IWWF prefetch,
findings directory.

**Returns** — `new_events`, `changed_events`, `verified_unchanged`, `report`.
`changed_events` carries only the fields that moved, not whole records.

**It no longer carries a stream URL or a start time.** Both were fields on an
event, and both are really facts about one *day* of one: a three-day
championship is three broadcasts starting at three different hours. They live in
`event_streams` now, written by the day-of check — which is also the only pass
that could know, since this one runs weekly and months ahead.

An orchestrator: it splits the registry into lanes, gives each to a subagent
that fetches and extracts into its own findings file, then does what no subagent
can — merge across lanes, match against `known-events.json`, write the contract
file. It reads no source page itself, and is allowed `Task` so it can fan out.

**Scope is the rule that matters.** Wakesurf only — not wakeboard, wakeskate,
waterski, kneeboard or foil. A multi-discipline event counts only if the source
names a wakesurf division, and then `categories` holds only that division.

A record also carries `towboats` — the boat or boats pulling the event, maker
plus model, and `[]` where the source names none or says `To Be Advised`. Rows
written before the column carry it as prose in `notes`, which is where it went.

Ingest applies three guards the schema cannot express, all on `changed_events`;
`docs/commands.md` § `ingest` has them.

## `wakesurf-livestream-check`

For each competition handed over: is it being streamed, and where.

**Arguments** — today's events, platforms, output, findings directory.

**Returns** — `checked`, one entry per event, and `report`.

An orchestrator, like the other two: **one lane per event**. Each lane is a
subagent that gets one event record whole, works it against
`reference/collector-brief.md`, and writes its own findings file; the
orchestrator merges them into the contract file, checks the day numbers, and
unions the platform notes. It reads no event page itself, and is allowed `Task`
so it can fan out. A lane that writes no file is not a dropped event — the
orchestrator re-runs it once and then files it `unreachable`, because a missing
id fails the whole run and would cost the day's other events their answers.

### It answers for one day, and reports every day it finds

An event is exported with `day_number`, `stream_day`, `total_days` and
`known_streams`, and every `checked` entry echoes `day_number` back. That is what
the whole per-day table rests on: a skill that could not tell the days apart
would file day 1's link as day 2's, or hand back day 1's unchanged. Now that
`channel_streams` and `youtube_search` both carry real timestamps, the day is
mostly settled by `starts_at` rather than by a day number read out of a title.

`stream_status` is the answer for that one day. **`links` is not.** The channel
listing carries the whole run — day 3's premiere is on it, `state: upcoming`, on
the morning of day 1 — so the skill reports every broadcast it finds, on any day
and any platform, each link carrying its own `day_number` and `starts_at`. A day
mirrored on Facebook is two links; a feed that dropped and restarted is four.

`known_streams` is every day already stored, not just today's. Day 1's URL is
the best lead there is on day 2, because it names the channel; it is not day 2's
answer, and the skill has to hold both thoughts.

### A ladder, not a search

A lane works six rungs in order, and rungs 2 and 3 cost it nothing because the
pipeline fetched them before it started. It reads what a rung gave it before
spending the next, and stops descending once the day is answered — but keeps
reporting, because every broadcast any rung showed it belongs in `links`
whatever day it falls on.

1. **This day's stored URL** — `known_streams`, loaded to see whether it still
   works.
2. **The channel the registry names** — `stream_channel_url` read into
   `channel_streams`.
3. **YouTube's own search** — the event's name, then `<venue> wakesurf <year>`
   when the name matched nothing recent, read into `youtube_search`.
4. **The platform's own directions** — `stream_link_location`, which page and
   which section, and what the page looks like when nothing is streaming, so an
   absence becomes recognisable. `stream_lead_time` is what makes an empty page
   `too_early` rather than `none_found`. The registry before any search engine:
   somebody already wrote this down.
5. **`/@handle/live`**, for a channel the pipeline was not given.
6. **The open web** — Facebook, VK, Twitch, the platforms the rungs above cannot
   see.

`platforms.json` is what rung 4 reads: the `resources` table's stream knowledge,
projected (`docs/resources.md`). It is what turns rung 4 from exploration into
navigation.

### `stream_status`

| | |
| --- | --- |
| `confirmed` | loaded a URL that **is** this event's stream |
| `scheduled` | a source says it will be streamed; no URL yet |
| `likely` | nobody said so, but a cited platform demonstrably streams comparable events; needs a `channel` link |
| `too_early` | read the pages, found nothing, and a cited platform's lead time says the link is not up yet |
| `none_found` | read the pages, searched, nothing |
| `unreachable` | could not read enough to say |

The last three are *checked, nothing* / *checked, not yet due* / *could not
check*, and are not interchangeable.

`stored_url_status` answers a different question: what happened when the agent
loaded **this day's** stored URL — `works`, `dead`, `unverifiable`, or `absent`
when no row exists for this day. Written by an earlier check on this same day,
not by a research pass months earlier, which is what makes it worth re-loading
at all. Another day's row leaves this `absent`.

### Evidence

Every link must be one the agent fetched this run, carrying `evidence` that ties
it to *this* event. A constructed `youtube.com/@organizer` is not allowed, and
neither is a `stream_channel_url` copied out of the platforms file without
loading it — the survey loaded it months ago, which is knowledge, not evidence.

Only `confirmed`, `scheduled` and `likely` may have their links read into a post
(`render.py:POSTABLE_STATUSES`); the rest stay in the run summary.

**Keep reporting all three link kinds regardless.** Only `event_stream` links are
shown to a reader (`docs/telegram.md`), and only they propose a platform
(`wsnotifier/leads.py`), so a `likely` check reaches the channel carrying
nothing — but `channel` and `announcement` links are what justify that verdict to
an operator reading the run summary, which is what they are collected for.

### Cross-checks that fail the run

- Exactly one entry per exported event, none added, none dropped
  (`livestream.id_errors`).
- Every entry's `day_number` is the one its event was handed
  (`livestream.day_errors`). A wrong day stores the answer where the next
  morning's post will read it as that day's stream.
- Every `platforms_used` string and every `platform_notes[].source_url` is in
  `platforms.json` (`livestream.platform_errors`).
- Every `too_early` entry cites a platform with a non-null `stream_lead_time`.

### What the pipeline corrects rather than fails on

The day a **link** belongs to is not in that list, and deliberately not.

Every `event_stream` link is dated before it is used, by three witnesses in
order (`render.link_day`): its `starts_at` converted into `events.timezone`,
then the link's own `day_number`, then an explicit `Day N` in its title. A link
that belongs to another day of the run is filed under *that* day rather than
under the day the check was asked about — a past day's is a replay in today's
post, a future day's waits for the sweep that will ask about it. A `day_number`
outside the run is ignored; a date outside the run is dropped.

The link is stored **whatever `stream_status` says** (`streams.record_check`):
the status answers for the day the check was asked about, a link is a fact about
a broadcast, and day 1 coming back `none_found` with day 3's premiere attached is
the ordinary shape of a multi-day run. Only the placeholder row — an hour and no
link — still needs a postable status.

Failing the run instead would be the wrong trade. The 07:02 cron is `live &&
live-state && post-today`, so one off-day link would cost every event its post
for the day. The run summary names each one (`filed under 2026-08-29, not this
day`) and `_record_streams` counts them, which is where an operator sees the
check answering off-day.

This started as the second line under a rule, added after the CWSA European
Championship's day-2 post of 2026-08-30 linked day 1's broadcast and called it
live. It is now the mechanism the skill is written against: the check reports
every broadcast and the pipeline decides which day each one is.

### Back to the survey, twice

`report.platform_notes` says how each platform's directions held up — `held`,
`stale`, `too_vague`, `unreadable` — and its `note` describes the page, not the
verdict. They are stored on the run's report row, in `reports.platform_notes`,
so the account of a check outlives the output file the next run overwrites.

Stored, not applied: nothing edits `resources` off them. The run summary lists
them and an operator aims the next `wsnotifier source`.

The second loop back is newer and is Python's, not the skill's. Every
`event_stream` link the check reports is traced to the channel that published
it, and a channel the table does not already describe becomes a **lead** — a
proposal an operator surveys or dismisses (`docs/resources.md`). The skill is
unchanged by it: the link it already reports is the whole input.

### Two narrowings

`LIVE_ALLOWED_TOOLS` withholds `Glob` and `Grep`. The skill reads the paths it
is named and the web; search tools only offer it ways to find a different file.
The narrowing survived the fan-out: a lane is handed its event and its paths,
and has no more business hunting for an input file than the orchestrator does.

`ems.iwwf.sport` 403s WebFetch every time, so Python fetches those pages and
puts the text in the record's `source_text` (`docs/iwwf.md`). Transport only —
whether anything on the page is a broadcast link is still the agent's call.

A YouTube channel's listing is the same bargain against a worse failure. The
agent's fetcher gets a rendered page and the listing is built in JavaScript, so a
channel tab comes back as footer links and reads as *no stream* rather than as
*could not read*. `wsnotifier/ytchannel.py` takes the listing out of the page's
`ytInitialData` and hands it over as `channel_streams` — ids, titles, states and
times. Which broadcast is this competition's is still the agent's call, and
titles being prose, that is the half worth its judgement.

YouTube's **search** page is the same blob and the same bargain, one rung down.
It is there because the channel rung can only read a channel somebody surveyed —
`channel_urls_for` builds its list out of stored rows — so a federation on an
undescribed handle was invisible until the agent fell all the way through to a
general web search, which does not index this morning's stream. The results page
does, and names the publishing channel on each hit, which is also how that
channel reaches `resource_leads` for nothing. Python asks the question; the agent
decides which answer is this competition's.

## `wakesurf-resource-research`

Surveys the platforms that publish competitions — federations, series, clubs,
brands, aggregators — and describes each one.

**Arguments** — targets, known resources, output, findings directory.

**Returns** — `resources`, `verified_unchanged`, `retired`, `report`. The last
two are `source_url` strings.

Platforms, not events: a calendar is one row however many competitions it lists.
An orchestrator like the research skill, one lane per platform.

**A YouTube channel is a platform too**, and the one kind of target the pipeline
has to read for the skill. `resource_type: streaming_channel`, `fetch_method:
prefetch`, and its `/streams` listing arrives in the targets file under
`channel_streams` — the same field the day-of check gets, because the collector
hits the same JavaScript wall and would otherwise survey a busy channel as
`blocked`. For such a row `stream_link_location` answers a slightly different
question: **how this channel titles its competition broadcasts**, which is what
the day-of collector matches against. Channels reach the queue by themselves —
`docs/resources.md` § *Leads*.

**The field the table exists for is `stream_link_location`** — where a
competition's stream link is found here. A row whose `stream_role` is
`broadcaster`, `aggregator` or `announcer` must carry one; the database rejects
it otherwise. Everything else on the record is context for that answer.

**Never describe a platform no lane opened.** A 403 or a login wall *is* an
opened platform — a full record saying `access: blocked` and how to get past it,
not an omission. `stream_role: none` means a lane read it and found no stream
information; `unknown` means nobody could tell.

**The upsert replaces the row's skill-facing fields wholesale**, and a null in
the payload nulls the column. That is what lets a wrong field be corrected back
to empty, and it is why a record must carry forward everything it did not
re-check (`docs/resources.md`).

## Where the detail is

Each `SKILL.md` is the prompt the agent actually receives. Each
`reference/schema.json` is the field-by-field contract and the enum behind every
value named above. `docs/commands.md` has the commands, flags and exit codes.

## `wakesurf-timecodes`

Where each division, round and ceremony starts in one broadcast.

**Arguments** — transcript, entrants, output.

**Returns** — `segments` (`offset_seconds`, `label`, `kind`, optional `rider`)
and `report`.

**The odd one out, and deliberately.** It is not an orchestrator, it fans out to
nothing, and it reaches no network: `Read,Write` is the whole allowance. Both
its inputs are written for it by `cli.cmd_timecodes` — names from
`iwwfea.entrants`, and captions either from `transcript.py` or, on the server,
copied out of `transcripts/` after being fetched on a machine YouTube will talk
to (`docs/deploy.md`, *Captions come from a laptop*). Either way the file the
skill reads is the same `transcript.txt`, so nothing here changes with it. That
is why it is a fifth the length of its neighbours.

The judgement it exists for is narrow. A commentator names a division before it
starts, throughout it, and again in the wrap-up, so the transcript mentions each
one several times and a pattern cannot tell which mention is the boundary. That
choice is the skill; everything around it is deterministic.

**Rider names come from the entrants file or not at all.** ASR mangles proper
nouns, and inventing a spelling would put a name in the database that matches
neither the start list nor the results. Null is correct and costs nothing.

**Only `round` is unpublished.** `post-timecodes` prints the rest, so the awards
are one segment at the podium rather than one per category, and `other` is an
interruption rather than a topic.

`segments: []` is a valid answer and a good run: a transcript with no
discernible structure has no chapters in it.
