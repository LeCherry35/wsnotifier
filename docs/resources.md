# The resource survey

`wsnotifier source`. The third pipeline, and the first whose agent both reads
and writes the same table.

Where `research` finds **events** and `live` checks **streams for one day**, this
one describes **platforms**: the federations, series, clubs, brands, aggregators
and channels that publish wakesurf competitions in the first place. One row per
platform in the `resources` table, however many competitions it lists.

It exists for one field. `resources.stream_link_location` says, for each
platform, *where a competition's stream link is found on it* — which page, which
section, what the link is labelled, and what the page looks like when there is no
stream. The day-of check used to work that out from scratch for every event of
every run, learning nothing between runs; this table is that knowledge kept, and
`docs/skills.md` is the pipeline that now reads it.

Two more columns are the same idea aimed elsewhere, and they are worth knowing
about without mistaking them for the reason the table exists.
`participants_url_notes` and `judges_url_notes` say where an event's **entry
list** and its **judging panel** are found on this platform — a tab on the event
page, a link out to a timing provider, a PDF under a federation's officials
section. Directions, not URLs, for the same reason: the list is different for
every event, so only the route to it is a fact about the platform. These two go
to the *event* research run rather than the day-of check — `registry.py` projects
them into the registry file, and a collector follows them onto
`events.participants_url` and `events.judges_url`. Nothing rejects a null in
either, unlike `stream_link_location`, so a survey that looked and found nothing
should say so in `notes`.

## The chain

```
wsnotifier source
  ├─ 1. export    resources table   → known-resources.json
  ├─ 2. agent     claude -p         → resource-output.json
  ├─ 3. validate  against reference/schema.json
  └─ 4. upsert    resource-output.json → resources table
```

Each step is also a command of its own — `source-export`, `source-agent`,
`source-validate`, `source-ingest` — for watching one stage work. `source` is the
whole chain under one advisory lock (`RESOURCE_LOCK_KEY`, its own: a resource run
must not overlap itself, but there is no reason to queue it behind the
research run or the other way round).

Not scheduled. Platforms change on the order of seasons, and the table is small
enough that a run every few months costs less than a cron nobody watches.

## Can the skill talk to the table?

Yes, and this pipeline is the first place where it goes both ways — but not by
handing the agent a database connection. It reads the table through
`known-resources.json` and writes it through `resource-output.json`, and only
`wsnotifier/resources.py` ever executes a statement. The determinism boundary is
exactly where it is for the other two pipelines (`docs/commands.md`).

That is a deliberate choice, not a limitation of the tooling. Three things fall
out of it that a direct connection would cost:

- **Nothing partial reaches the table.** The output is schema-validated as one
  document and applied in one transaction. An agent that dies halfway through
  writes nothing; an agent with a cursor writes half a survey.
- **The run is reproducible.** Both handoff files survive the run, so a bad
  upsert can be replayed with `source-ingest --input` and diagnosed without
  spending another agent call.
- **The blast radius is a file.** The agent's credentials do not include the
  database, so no prompt injection on a platform's page can reach it.

The cost is that the skill cannot ask follow-up questions of the table
mid-run — it gets one read, at the start. For a survey of a few dozen platforms
that has not been a real constraint.

## The contract

`.claude/skills/wakesurf-resource-research/reference/schema.json`. Four keys:

| key | what it is |
| --- | --- |
| `resources` | full records, for platforms the run actually read |
| `verified_unchanged` | `source_url` strings, re-read and identical |
| `retired` | `source_url` strings, for platforms that are gone |
| `report.comment` | the agent's assessment of the run |

**There are no ids in it.** `source_url` is the key from end to end, backed by
the `uq_resources_source_url` unique index, so the agent never receives a uuid
and never has to echo one back — one whole class of handoff error that the event
pipeline has to guard against and this one cannot have. The export carries the
stored fields plus `active`, and nothing else.

The three arrays map onto the three things that can happen to a platform, and a
platform the run did not look at is in none of them and is left alone.

### The upsert erases

A record in `resources` **replaces the stored row's skill-facing fields
wholesale**. A null in the payload nulls the column.

That is the only reading under which a field can ever be corrected back to
empty — a merge-the-non-nulls upsert can add facts but never retract one. The
price is that the skill has to carry forward what it did not re-check, which is
why the export hands it the stored row and SKILL.md §5 and the collector brief
both say so twice. `active` is the exception: it is pipeline-owned, and the only
things that move it are `retired` (to false) and a full record (back to true).

### What the schema cannot check

Two things, both handled in `ingest_resources` and both counted rather than
fatal:

- **A key that matches nothing.** A `source_url` in `verified_unchanged` or
  `retired` that is not in the exported set is dropped, never inserted — those
  arrays carry claims *about* stored rows, so a key matching nothing is a
  mistake, not a discovery. It lands on `reports.unmatched_count`, which is the
  only hallucination detector either pipeline has. A figure that climbs is worth
  reading the run's `comment` over.
- **A key in two arrays.** Resolved by precedence — `resources` beats
  `verified_unchanged` beats `retired`, because a full record is the strongest
  claim — and counted into the run summary.

## The report row

Resource runs open rows in `reports` like every other pipeline does, so
`resources.first_seen_report_id` points at something. They are told apart by
`reports.kind` (`research` | `resource` | `live` | `live_due`), which is why
that column exists: the counts mean different things on each, and
`changed_count` on a resource run is rows this run rewrote rather than rows it
noticed had moved. `docs/commands.md` has what they mean on a livestream run.

```sql
select id, started_at, status, known_exported, new_count, changed_count,
       verified_count, retired_count, unmatched_count
from reports where kind = 'resource' order by started_at desc limit 5;
```

## Running it by hand

```powershell
wsnotifier source-export                    # what the agent will see
wsnotifier source-agent                     # watch the survey run
wsnotifier source-validate                  # schema-check before touching the DB
wsnotifier source-ingest                    # apply it
```

`docs/commands.md` covers the flags the agent is invoked with and why each one is
load-bearing; they are the same here, with `RESOURCE_ALLOWED_TOOLS` — the
research set, because this skill is an orchestrator too and fans out one
collector per platform.

## What reads the table

Two things, and they read different halves of it.

### The research pipeline's registry step

`docs/commands.md`, `wsnotifier/registry.py`. The table **is** the registry —
`registry.json` is a projection of it, one flat entry per row, and it is the only
thing that decides the research run's lanes.

There is no hand-maintained worklist any more. A platform enters the event
pipeline by being surveyed into this table, which makes a `wsnotifier source` run
the one way in, and this table the one place to look when asking what the weekly
run covers.

That is a real trade, and worth stating plainly: an agent-maintained input to the
one expensive job is how "we quietly stopped looking at Japan" could happen. What
stands in for the old human floor is that **nothing automatic writes this table**
— every row is a `source` run someone aimed by hand — and that a table yielding
no lanes raises rather than writing an empty file. The day-of check *proposes*
platforms (see **Leads** below), which is the one thing that floor allows.

Three details of the projection:

- **Not every row makes a lane.** A row must be a `calendar`, `results_portal`,
  `news` or `other`, must not be `fetch_method: manual`, and must have a URL. A
  `streaming_channel` or `social_profile` row is here for the livestream check;
  pointing an event collector at one yields a channel, not a calendar. Retired
  rows (`active: false`) are skipped entirely.
- **A verified feed wins.** Where `fetch_method` is `ics`, `rss` or `api` and the
  survey stored a `feed_url`, that is the entry's `url` — the WWA's `?ical=1` is
  exactly this case — and the human page stays alongside as `source_url`, which
  is where a collector goes when the feed turns out to be empty or stale.
- **The nine `stream_*` columns are withheld**, and an event now carries no
  stream field at all for a collector to misfile one into. A channel is not an
  event's stream, and *where this Saturday's broadcast is* is a fact about one
  day. Getting that right, per event and per day, is the whole job of the
  livestream check — the consumer those fields exist for, and which now has
  them.

Entries come out highest `trust` first, because the skill runs its first wave in
registry order.

### The livestream check

`docs/skills.md`, `wsnotifier/livestream.py`. The consumer the `stream_*`
columns were written for, and the reason `stream_link_location` is the field this
table exists for.

`events.resource_id` joins the two — a nullable FK filled by deterministic URL
matching in `resources.link_events()`, never by anything an agent returned. It
matches the host of an event's `source_url` against the host of each active
row's `source_url`, `homepage_url` and `feed_url`. One host commonly carries
several rows — a federation runs a calendar, a results portal and a news row on
one domain — so the tiebreak is: **longest `source_url` prefix**, then **highest
`trust`**, then **nothing**, because an arbitrary pick is a silent wrong answer
while a null only costs that platform's directions. Retired rows never match.

It fills only nulls and never re-points an existing link, which is what lets it
run from three places — `ingest.ingest()`, `ingest_resources()` and
`livestream.export_events()`. A platform is routinely surveyed months after its
events were ingested, and a once-at-insert fill would leave those rows null
forever.

The day-of check is handed `platforms.json`, the `stream_*` half of every active
row that says anything about streams, plus every row an exported event points
at — so every platform an event names is one the agent can see.

It reads that projection and **writes back to it, on paper.**
`report.platform_notes` says, per platform whose directions the run actually
followed, whether they `held`, had gone `stale`, or were `too_vague`. That is the
only way a wrong `stream_link_location` is ever discovered: this survey writes
the field once and never opens a live event page on that platform again, while
the day-of check opens one every day.

On paper, and now on a row: the notes are stored in `reports.platform_notes`,
which is what makes them a queryable backlog rather than a line an operator had
to catch in a run summary. Nothing applies them to `resources` — that is still a
`wsnotifier source` an operator aims.

```sql
select r.id, r.started_at, note ->> 'source_url' as platform,
       note ->> 'directions' as directions, note ->> 'note' as detail
from reports r, jsonb_array_elements(r.platform_notes) note
where note ->> 'directions' in ('stale', 'too_vague', 'unreadable')
order by r.started_at desc limit 20;
```

Nothing applies those corrections automatically — see the human floor above. The
run summary lists them and an operator aims the next `source` run.

## Leads

A platform the day-of check found a broadcast on and this table does not
describe. `resource_leads`, one row per channel, `state` `pending` until
somebody deals with it.

It closes the one gap in the seeding story above. The check is the only pass in
this project that opens a live event page, so it is the only thing that ever
meets a national federation streaming its own championship on a handle nobody
surveyed — and that sighting used to last exactly as long as the run.
`streams.record_check` stores a URL and a start time and drops the link's
`kind`, `platform` and `evidence`, so `event_streams` cannot say where a
broadcast was found, and nothing can turn a `watch?v=` URL back into its
channel. The same channel was rediscovered and forgotten every morning.

`wsnotifier/leads.py` names the channel behind each `event_stream` link by three
rules in cost order: the link is already a channel URL; the link is in something
the pipeline prefetched — `channel_streams`, which carries the channel on the
entry, or `youtube_search`, which carries it on each hit; or, one GET, the watch
page says who published it. The second rule used to recognise only channels the
table already had, because `channel_urls_for` builds `channel_streams` out of
stored rows; a search hit is all of YouTube and names its own publisher, so the
common case — a federation broadcasting on a handle nobody has described — is now
free, and the fetch is the last resort rather than the usual one. A Facebook or
VK video URL names a video and not its publisher, so it yields no lead and is
counted instead.

**Proposing is not writing.** Nothing here touches `resources`; `wsnotifier
source` still does, and a person still aims it:

```powershell
wsnotifier leads                       # the queue: url, channel, times seen
wsnotifier source --from-live          # survey it
wsnotifier leads --dismiss <url>       # not worth describing
```

A lead leaves the queue two ways, and it needs both or it cannot empty. Ingest
stamps `surveyed` when a row for that URL lands — in `ingest_resources`, not the
CLI, so it happens however the survey was aimed. `dismissed` is the operator
saying no.

**A stored row suppresses its channel even when retired.** `active: false` is
somebody having looked and said no, so re-proposing it tomorrow would make the
queue unreadable; surveying-then-retiring is how a lead is put down for good.
Matching is URL equality after canonicalisation (`ytchannel.channel_url`), not
the host matching `match_resource` does — every YouTube channel in the world
shares a host, so host matching would call the first channel surveyed a match
for every channel since.

### Surveying a channel

A `streaming_channel` row needs no new column and no schema change:
`resource_type: streaming_channel` and `fetch_method: prefetch` already exist
and already mean this. Two things are worth knowing.

The collector **cannot read a YouTube channel** any more than the day-of check
can — same wall, the listing is built in JavaScript and the tab comes back as
footer links. So `write_targets` prefetches a channel target's listing with
`ytchannel.listing` and writes it into `resource-targets.json` under
`channel_streams`, the same field name and shape the check receives. Without
that a channel could only ever be surveyed as `blocked`.

And `stream_link_location` means something slightly different here. There is no
event page to give directions to, so the useful answer is **how this channel
titles its competition broadcasts and which tab they appear on** — which is
exactly what the day-of collector matches against.

A channel row makes **no event-research lane** (`registry.LANE_RESOURCE_TYPES`),
so nothing about this widens or narrows the weekly sweep. That is what makes an
auto-proposed channel safe to survey.

## Seeding

The table starts empty, and an empty table means `wsnotifier research` fails at
the registry step rather than running with no lanes. So the first thing a fresh
install does is survey its platforms by hand, one `wsnotifier source <url>` per
platform, until the table has the calendars the event pipeline should be reading.

The survey's own lanes come from its arguments, not from a file: `source <url>`
surveys exactly those URLs, and a bare `source` sweeps the stored rows that are
thin or stale. The skill is handed the known-resources export as context — what
is already here — and is forbidden from writing anything but its output path.
Platforms it thinks are worth adding go in `report.comment`, and an operator
turns those into the next `source` run. **Leads** above are the same route
walked by the day-of check instead of the survey, and the only one of the two
with a queue behind it.
