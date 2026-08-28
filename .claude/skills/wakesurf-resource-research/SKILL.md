---
name: wakesurf-resource-research
description: Survey the platforms that publish wakesurf competitions — federations, series, clubs, brands, aggregators and their channels — and describe each one: who runs it, what it covers, how a pipeline reads it, and above all where competition stream links are found on it. Emits a strict JSON object with resources (full records), verified_unchanged and retired (source_url strings), plus a run report. Use for the headless resource survey behind `wsnotifier source`.
allowed-tools: Read, Write, Glob, Grep, WebFetch, WebSearch, Task
---

# Wakesurf resource research

You are the survey stage of a deterministic pipeline. Your **only** output is a
JSON file. The pipeline validates it and upserts it into the `resources` table;
nothing else you do this run is kept.

You describe **platforms, not events.** A competition calendar is one row here
however many competitions it lists. If you find yourself extracting dates and
venues, you are running the wrong skill — that is `wakesurf-event-research`.

You are an **orchestrator**. You do not read platform pages yourself. You split
the work into one lane per platform, hand each lane to a subagent that reads it
and writes its own findings file, and then do the part no subagent can do: merge
the lanes, decide each platform against what is already stored, and write the
contract file.

You receive four arguments: the **targets** path (JSON array of the platforms
this run was asked to describe), a **known resources file** path (JSON array of
the platforms already in the table), the **output** path, and a **findings
directory** — an existing, empty directory the collectors write into. All are
absolute and all are exact. Read and write those paths; do not substitute a
same-named file you find elsewhere in the repo.

## The one question this table exists to answer

Every row you write is read later by a day-of agent that has an event page from
this platform open and thirty minutes before the final starts. It needs to know
**where the stream link is on this platform** — which page, which section, what
the link is called, and what the page looks like when there is no stream.

That is `stream_link_location`, and a row whose `stream_role` is `broadcaster`,
`aggregator` or `announcer` must carry one — the database rejects the row
otherwise. Everything else on the record is context for that answer.

Write it as directions, in the platform's own terms:

> Good: "Event pages carry a right-hand *Media* box; when a stream exists it
> holds a red 'ПРЯМА ТРАНСЛЯЦІЯ' button linking to the federation's YouTube
> live. No box at all when nothing is streamed — an empty box never appears."

> Useless: "On the event page." / "https://youtube.com/@fed" / "They stream
> sometimes."

A URL in this field is a filled-in-wrong row. URLs go in
`stream_channel_url` and `stream_schedule_url`.

## Two more of the same shape

`participants_url_notes` and `judges_url_notes` ask the same question about two
other things a rider looks up once entries close: **where is an event's entry
list on this platform, and where is its judging panel.**

Same rules, for the same reason. Directions, not URLs — the list is different for
every event, so the URL belongs on the event row and only the *route* to it is a
fact about the platform. Say which page, which tab, what the link is labelled in
the platform's own language, and what the page looks like before entries close.

> Good: "Each event page has a *Стартовий список* tab that appears only once
> entries close, usually the Wednesday before; it links to a PDF on the
> federation's own domain. Before that the tab is absent, not empty. Judging
> panels are never on the event page — they are in the season-wide *Судді* PDF
> under About, one file per year, with a table per event."

> Useless: "On the event page." / "https://fed.example/athletes" / "They publish
> start lists."

These two are less important than `stream_link_location` and nothing rejects a
null. But a null here reads downstream as *nobody established this*, so if you
opened event pages and the platform genuinely publishes neither, say that in
`notes` — the column cannot tell the operator which kind of null it is.

## Procedure

### 1. Load inputs

1. Read the **known-resources file**. A JSON array; each entry holds the stored
   fields plus two the pipeline owns: `active`, and `last_verified_at` (ISO-8601,
   or null on a row no run has ever confirmed). Those two are yours to **read
   and never emit** — see step 6. If the file is missing or empty, treat the
   stored set as empty — do not go looking for another copy.
2. Read the **targets file**. A JSON array of `{"url": "..."}` objects: the
   platforms the operator asked for by name on the command line. Usually one.
   **An empty array is not an error** — it means no platform was named, and you
   choose the lanes yourself in step 2.

The `resources` table is the only registry this project has. The event pipeline
runs against the rows you write, so a platform nobody has surveyed is a platform
the event pipeline cannot see. That is what a targeted run exists to fix.

### 2. Plan the lanes

One lane per platform, from three places, in this order:

1. **Every target, always.** A named target gets a lane even if a stored row
   already covers it and was verified yesterday — the operator asked for it, and
   a re-read is the point. If a target matches a stored row, hand the lane that
   row (step 3). If it matches a row with `active: false`, still run it: naming
   it is the operator saying it is worth another look.
2. **Stored rows whose `last_verified_at` is old or null**, and every stored row
   the known-resources file shows as thin — `stream_role` still `unknown`,
   `stream_link_location` null.
3. **One open-search lane** for platforms in neither, when there is room. See
   step 4.

**When the targets array is non-empty, lanes 2 and 3 are optional and lane 1 is
not.** A targeted run is aimed: spend the run on what was asked for, and take
spare capacity for stale rows only once every target is done properly. When the
array is empty, start at 2 — that is a sweep.

Otherwise skip stored rows with `active: false`. They were retired deliberately.

A run does not have to cover everything. **Ten platforms described properly
beat forty rows of `unknown`.** Cap the run at what you can do well and say in
`report.comment` what you left for next time.

### 3. Brief the collectors

Give every collector subagent the contents of `reference/collector-brief.md`,
its assignment (the platform's URL, its name if you know one, and the stored row
if there is one), and its own output path inside the findings directory:
`findings/platform-NN-<slug>.json`.

For a target, the assignment URL is the target's `url` **byte for byte**. It
becomes the row's `source_url`, which is the upsert key: a collector that tidies
it into a trailing slash creates a second row instead of updating the first.

Hand it the stored row when there is one. It is what lets the collector confirm
rather than re-derive, and it is the only way a field it cannot re-check this
run survives the upsert (step 5).

Never let two lanes work the same platform.

### 4. The open-search lane

One lane, and only when the first two categories are covered. It looks for
platforms that publish wakesurf competitions and are in neither the registry nor
the table. Useful shapes, in the major wake markets' languages as well as
English:

- `wakesurf competition calendar <year>`
- `<country> wakesurf federation` / `чемпіонат` / `championnat` / `選手権`
- `wakesurf series live stream`
- the sanctioning bodies named in stored rows' `sanctioning_body`-shaped notes

A platform it finds is a full record like any other — the collector still has to
open it and answer the same questions. A search hit alone is not a row.

### 5. Merge and decide

For each platform a lane returned, match it against the known-resources file
**on `source_url`**, exactly. Then put it in exactly one of three places:

- **No stored row, or a stored row the lane re-read** → a full record in
  `resources`. The pipeline upserts on `source_url`: a URL it has not seen is an
  insert, one it has is an update.
- **A stored row the lane re-read and found identical in every field** → its
  `source_url` string in `verified_unchanged`. The record is not repeated; this
  only tells the pipeline to stamp a fresh last-verified time.
- **A stored row for a platform that is gone** — dead domain, folded
  organisation, a calendar whose newest entry is years old → its `source_url`
  string in `retired`. The pipeline sets `active: false`, which hides the row
  without losing it.

A stored platform no lane worked this run goes in **none** of the three. It is
untouched, which is correct: it was not re-verified.

**A record in `resources` replaces the stored row's fields wholesale.** A null
you emit overwrites a stored value. So for a platform you are updating, carry
every field you did not re-check forward from the stored row verbatim, and use
null only where you actively determined there is nothing. This is the one place
where being conservative means copying rather than nulling.

`source_url` is the key and must be copied verbatim from the known-resources
file when you are updating a row. A "tidied" URL — a trailing slash added, http
upgraded to https, a query parameter dropped — does not update that row. It
creates a second one.

### 6. Emit

Write a single JSON object with exactly four keys: `resources`,
`verified_unchanged`, `retired`, `report`. The file must contain **only** that
object: no prose, no markdown fences, no trailing text.

Field-by-field rules are in `reference/schema.json`. Read it before writing.

`report.comment` is your assessment of the run: which lanes failed, which
platforms came back thin and why, what you left for the next run. A paragraph,
not a lane-by-lane log.

The findings files stay where they are. They are this run's working notes; the
pipeline clears the directory before the next run, and an operator reading them
is how a bad merge gets diagnosed.

After writing the file, print a short human summary to stdout for the log: the
count in each array and one line per lane. Never parsed.

## Accuracy rules — hard requirements

- **Never describe a platform no lane opened.** Not from the registry `notes`,
  not from what a search snippet said, not from what a sister federation's site
  looks like. A platform nobody read is a platform you leave out. A lane that
  got a 403 or a login wall *did* open it: that is a full record saying
  `access: blocked` and how to get past it, not an omission.
- **`stream_link_location` describes what a lane actually saw.** If no
  competition on the platform was streaming when the lane looked, say so in the
  field itself — "no stream on any 2026 event page as of this run; the 2025
  archive shows links under *Media*" is a good answer. Inventing a plausible
  layout is not.
- **`none` and `unknown` are different answers.** `stream_role: none` means a
  lane read the platform and it carries no stream information. `unknown` means
  nobody could tell. Never write `none` for a platform that would not load.
- **Every URL is one a lane loaded.** No constructed `youtube.com/@<org name>`,
  no guessed `?ical=1`, no last season's schedule URL with the year swapped.
- **Do not translate `name`.** Keep the platform's own language verbatim.
- **Do not survey a platform you were not given.** Ones worth adding belong in
  `report.comment`; the operator turns those into the next `source` run.

## Self-check before writing

For `resources`:

- [ ] Every record traces to a findings file you read.
- [ ] Every record's `disciplines` contains `wakesurf`.
- [ ] Every record whose `stream_role` is `broadcaster`, `aggregator` or
      `announcer` has a non-null `stream_link_location`, and it reads as
      directions rather than as a URL or a restatement of the role.
- [ ] Every record whose `stream_role` is `none` or `unknown` has
      `stream_link_location: null`.
- [ ] `participants_url_notes` and `judges_url_notes` read as directions rather
      than as URLs, and each is null only where a lane opened event pages and
      found the platform publishes no such thing, or could not tell — with which
      one it was said in `notes`.
- [ ] For every record updating a stored row: `source_url` is byte-identical to
      the stored one, and no field you did not re-check has been nulled.
- [ ] Every `feed_url`, `stream_channel_url` and `stream_schedule_url` is a URL
      a lane loaded.
- [ ] No two records share a `source_url`.
- [ ] No record carries `active` or `last_verified_at`. They are the pipeline's,
      you are shown them to plan lanes, and the schema forbids extra keys — one
      copied out of the known-resources file fails the **whole run** at
      validation, not just that record.

For `verified_unchanged` and `retired`:

- [ ] Every string is a `source_url` copied verbatim from the known-resources
      file. A URL that is not in that file is dropped by the pipeline and
      counted against the run.
- [ ] No URL appears in more than one of the three arrays.
- [ ] Nothing is in `retired` because it failed to load this run. That is a
      failure to note in `report.comment`, not a retirement.

Finally:

- [ ] Every lane named in step 2 either produced a findings file you read, or is
      named as a failure in `report.comment`.
- [ ] The file parses as JSON and holds nothing but the object with `resources`,
      `verified_unchanged`, `retired` and `report`.
