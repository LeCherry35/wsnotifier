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
stream. The day-of check currently works that out from scratch for every event of
every run; this table is that knowledge kept.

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
must not overlap itself, but there is no reason to queue it behind the Friday
research run or the other way round).

Not scheduled. Platforms change on the order of seasons, and the table is small
enough that a run every few months costs less than a cron nobody watches.

## Can the skill talk to the table?

Yes, and this pipeline is the first place where it goes both ways — but not by
handing the agent a database connection. It reads the table through
`known-resources.json` and writes it through `resource-output.json`, and only
`wsnotifier/resources.py` ever executes a statement. The determinism boundary is
exactly where it is for the other two pipelines (`docs/pipeline.md`).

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

Resource runs open rows in `reports` like research runs do, so
`resources.first_seen_report_id` points at something. They are told apart by
`reports.kind` (`research` | `resource`), which is why that column exists: the
counts mean different things on the two, and `changed_count` on a resource run is
rows this run rewrote rather than rows it noticed had moved.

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

`docs/command.md` covers the flags the agent is invoked with and why each one is
load-bearing; they are the same here, with `RESOURCE_ALLOWED_TOOLS` — the
research set, because this skill is an orchestrator too and fans out one
collector per platform.

## What reads the table

One thing, so far: the research pipeline's registry step (`docs/pipeline.md`
step 4, `wsnotifier/registry.py`). It joins `sources.yaml` against `resources` on
URL and hands the research agent the result as `registry.json` — each registry
entry verbatim, plus a `resource` key carrying what the survey established about
that platform, or `null` where it has not covered it.

The split is deliberate and worth stating plainly, because the two files look
like duplicates of each other:

- `sources.yaml` is a **worklist** — what the weekly run must cover, curated,
  short, and the human floor under the one expensive job.
- `resources` is a **catalogue** — everything known about every platform,
  filled by an agent.

A catalogue is not a worklist. The registry decides the lanes, entry for entry;
the table can enrich an entry and can never add or remove one. That is what
keeps a bad survey run from silently shrinking what the event pipeline looks at.

Two details of the projection:

- **The match is on `source_url` *and* `feed_url`**, normalised (scheme and host
  lowercased, default port dropped, one trailing slash trimmed, query kept). The
  registry routinely points at a feed the survey stored as a calendar's
  `feed_url` — the WWA's `?ical=1` is exactly that — and a strict match on
  `source_url` alone would miss it. A URL two rows claim is left unenriched
  rather than guessed at.
- **The seven `stream_*` columns are withheld.** An event collector handed a
  platform's standing channel URL will put it in the event's `livestream_url`,
  and a channel is not an event's stream. Getting that right per event is the
  whole job of the livestream check — which is the consumer these fields are
  waiting for, and which cannot use them yet (`docs/todo.md`).

Retired rows (`active: false`) are not attached to anything.

## Seeding

The table starts empty and `sources.yaml` stays hand-maintained. The first run's
best lanes are the registry entries with no stored row: the event pipeline
already depends on those platforms and the table knows nothing about them.

Neither file generates the other, and the survey's own input is the registry
read the same way the research run reads it: the skill is handed `sources.yaml`
directly, and is forbidden from writing it. Platforms worth adding to it go in
`report.comment`.
