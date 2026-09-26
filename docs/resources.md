# The resource survey

`wsnotifier source` describes **platforms**: the federations, series, clubs,
brands, aggregators and channels that publish wakesurf competitions. One row per
platform in `resources`, however many competitions it lists.

The field it exists for is `stream_link_location`: where on this platform a
competition's stream link is found, what it is labelled, and what the page looks
like when there is none. `participants_url_notes` and `judges_url_notes` do the
same for entry lists and judging panels, and are read by research collectors.
`results_url_notes` and `athletes_url_notes` say where results are and what rider
data the platform has - what a per-platform results pipeline is built from. All
are directions, not URLs. Every note is capped by the schema (300 chars, 120 for
`update_frequency`/`stream_lead_time`): facts only, unknown is null.

## The chain

```
wsnotifier source
  ├─ source-export   resources          → known-resources.json
  ├─ targets         URLs, leads        → resource-targets.json
  ├─ source-agent    claude -p          → resource-output.json
  ├─ source-validate against reference/schema.json
  └─ source-ingest   upsert             → resources, reports
```

Its own advisory lock (`RESOURCE_LOCK_KEY`). Not scheduled: platforms change on
the order of seasons, and every row is a survey someone aimed. The agent never
touches the database, only the two files; `wsnotifier/resources.py` runs the
statements, in one transaction, and a failed upsert can be replayed with
`source-ingest --input`.

## The contract

`.claude/skills/wakesurf-resource-research/reference/schema.json`:

| Key | |
| --- | --- |
| `resources` | full records for platforms the run read |
| `verified_unchanged` | `source_url`s re-read and unchanged |
| `retired` | `source_url`s of platforms that are gone |
| `report.comment` | the agent's assessment, including platforms worth adding |

- **No ids.** `source_url` is the key end to end (`uq_resources_source_url`).
  The export carries the stored fields plus `active` and `last_verified_at`,
  read-only; copying either back fails validation.
- **The upsert replaces**, not merges: a null nulls the column, which is the
  only way a wrong field can be cleared. So the skill must carry forward what it
  did not re-check. `active` is pipeline-owned: `retired` sets it false, a full
  record sets it true.
- A `verified_unchanged` or `retired` key matching no stored row is dropped and
  counted in `reports.unmatched_count`, the hallucination detector.
- A key in two arrays resolves by precedence `resources` > `verified_unchanged`
  > `retired`, and is counted.

On a `kind='resource'` report row, `changed_count` is rows rewritten.

```sql
select id, started_at, status, known_exported, new_count, changed_count,
       verified_count, retired_count, unmatched_count
from reports where kind = 'resource' order by started_at desc limit 5;
```

## What reads the table

### Research: `registry.json`

`wsnotifier/registry.py` projects the table into the research run's lanes. It is
the only list of what research searches, and an empty one fails the run.

- A row makes a lane only if it is a `calendar`, `results_portal`, `news` or
  `other`, not `fetch_method: manual`, active, and has a URL. Channel and social
  rows are for the livestream check.
- Where `fetch_method` is `ics`, `rss` or `api` and a `feed_url` is stored, the
  feed is the lane's `url` and the page stays as `source_url`.
- The nine `stream_*` columns are withheld; streams are not research's job.
- Highest `trust` first.

### The livestream check: `platforms.json`

`events.resource_id` links an event to its platform, filled by
`resources.link_events()` from URL hosts (the event's `source_url` against each
active row's `source_url`, `homepage_url`, `feed_url`). Several rows can share a
host, so the tie-break is the longest `source_url` prefix, then highest `trust`,
then no link. It fills only nulls, and runs on event ingest, resource ingest and
`live-export`.

The check is handed the `stream_*` columns of every active row that says
anything about streams, plus every row an exported event links to. Its verdict on
each platform's directions lands in `reports.platform_notes`, the only way a
stale `stream_link_location` is found:

```sql
select r.id, r.started_at, note ->> 'source_url' as platform,
       note ->> 'directions' as directions, note ->> 'note' as detail
from reports r, jsonb_array_elements(r.platform_notes) note
where note ->> 'directions' in ('stale', 'too_vague', 'unreadable')
order by r.started_at desc limit 20;
```

Nothing applies them; an operator aims the next `source`.

## Leads

`resource_leads`: a channel the day-of check found a broadcast on that
`resources` does not describe, `pending` until handled.

`wsnotifier/leads.py` finds the channel behind each `event_stream` link, cheapest
first: the link is a channel URL; the link appears in `channel_streams` or
`youtube_search`, which name the channel; or one GET of the watch page. A
Facebook or VK video URL names no publisher, so it is counted, not proposed.

```
wsnotifier leads                       # the queue
wsnotifier source --from-live          # survey it
wsnotifier leads --dismiss <url>       # not worth describing
```

- A lead becomes `surveyed` when a row for its URL is ingested, however the
  survey was aimed, or `dismissed` by hand.
- A stored row suppresses its channel even when retired. Survey-then-retire puts
  a lead down for good.
- Matching is URL equality after `ytchannel.channel_url`, not host matching,
  since every YouTube channel shares a host.

**Surveying a channel.** The agent cannot read a YouTube channel tab, so
`write_targets` prefetches its listing into `resource-targets.json` under
`channel_streams`. A channel row makes no research lane
(`registry.LANE_RESOURCE_TYPES`), so surveying one never changes the weekly
search.

## Seeding

A fresh install has an empty table, and `research` fails until it has lanes.
Survey each platform once by hand: `wsnotifier source <calendar url>`.
