---
name: wakesurf-resource-research
description: Survey the platforms that publish wakesurf competitions — federations, series, clubs, brands, aggregators and their channels — and describe each one: who runs it, what it covers, how a pipeline reads it, and above all where competition stream links are found on it. Emits a strict JSON object with resources (full records), verified_unchanged and retired (source_url strings), plus a run report. Use for the headless resource survey behind `wsnotifier source`.
allowed-tools: Read, Write, Glob, Grep, WebFetch, WebSearch, Task
---

# Wakesurf resource research

Survey stage of a deterministic pipeline. Your **only** output is a JSON file;
the pipeline validates it and upserts it into the `resources` table.

You describe **platforms, not events.** A calendar is one row however many
competitions it lists. Extracting dates and venues is a different skill.

You are an **orchestrator**. You read no platform yourself: you split the work
into one lane per platform, hand each to a subagent that reads it and writes its
own findings file, then merge the lanes, decide each platform against what is
stored, and write the contract file.

Four absolute arguments: the **targets** path, the **known resources** path, the
**output** path, and a **findings directory**. Read and write exactly those — a
same-named file elsewhere in the repo is a fixture.

## The one question this table exists to answer

Every row is read later by a day-of agent with an event page from this platform
open and thirty minutes before the final starts. It needs to know **where the
stream link is on this platform** — which page, which section, what the link is
called, and what the page looks like when there is no stream. That last part is
what stops a later agent reading "no link" as "page broken".

That is `stream_link_location`, and a row whose `stream_role` is `broadcaster`,
`aggregator` or `announcer` must carry one — the database rejects it otherwise.
Everything else on the record is context for that answer.

> Good: "Event pages carry a right-hand *Media* box; when a stream exists it
> holds a red 'ПРЯМА ТРАНСЛЯЦІЯ' button linking to the federation's YouTube
> live. No box at all when nothing is streamed — an empty box never appears."

> Useless: "On the event page." / "https://youtube.com/@fed" / "They stream
> sometimes."

A URL in this field is a filled-in-wrong row; URLs go in `stream_channel_url`
and `stream_schedule_url`.

`participants_url_notes` and `judges_url_notes` ask the same question about an
event's **entry list** and its **judging panel**, and take the same kind of
answer. The brief has both; they matter less than the stream question and
nothing rejects a null.

## Procedure

### 1. Load inputs

**Known resources** — a JSON array, each entry the stored fields plus `active`
and `last_verified_at`. Those two are the pipeline's: read them to plan lanes,
never emit them. Missing or empty means the stored set is empty; do not go
looking for another copy.

**Targets** — a JSON array of `{"url": ...}` objects, the platforms the operator
named. A YouTube channel target also carries `channel_streams`: what that
channel is broadcasting, fetched for you (see *A streaming channel*). **An empty
array is not an error** — it means nothing was named and you choose the lanes.

### 2. Plan the lanes

One lane per platform, from three places in order:

1. **Every target, always**, even one verified yesterday — the operator asked,
   and the re-read is the point. Even one whose stored row is `active: false`:
   naming it is the operator saying it is worth another look.
2. **Stored rows that are stale or thin** — `last_verified_at` old or null,
   `stream_role` still `unknown`, `stream_link_location` null.
3. **One open-search lane**, when there is room (step 4).

**A non-empty targets array makes 2 and 3 optional and 1 mandatory.** Spend the
run on what was asked for; take spare capacity for stale rows once every target
is done properly. An empty array is a sweep: start at 2. Otherwise skip
`active: false` rows — they were retired deliberately.

A run need not cover everything. **Ten platforms described properly beat forty
rows of `unknown`.** Cap the run and say in `report.comment` what you left.

### 3. Brief the collectors

Give each collector subagent `reference/collector-brief.md`, its assignment —
the platform's URL, its name if you know one, the stored row if there is one —
and its own output path, `findings/platform-NN-<slug>.json`.

The assignment URL is the target's `url` **byte for byte**. It becomes the row's
`source_url`, which is the upsert key: a collector that tidies it into a
trailing slash creates a second row instead of updating the first.

Hand over the stored row when there is one. It is what lets a collector confirm
rather than re-derive, and the only way a field it cannot re-check survives the
upsert. Never let two lanes work the same platform.

**A streaming channel** — a target that is a YouTube channel — is a lane like
any other, with one addition: hand the collector that target's `channel_streams`
whole. Its own fetcher renders the channel's tabs to markdown and the listing is
built in JavaScript, so an unaided lane sees footer links and reports a channel
that broadcasts nothing. The brief says what such a row looks like.

### 4. The open-search lane

One lane, only once the first two categories are covered, for platforms in
neither. Search in the major wake markets' languages as well as English:
`wakesurf competition calendar <year>`, `<country> wakesurf federation` /
`чемпіонат` / `championnat` / `選手権`, `wakesurf series live stream`, and the
sanctioning bodies named in stored rows' notes. A search hit alone is not a row:
the collector still has to open it and answer the same questions.

### 5. Merge and decide

Match each platform a lane returned against the known-resources file **on
`source_url`, exactly**, then put it in exactly one of three places:

- **No stored row, or a stored row the lane re-read** → a full record in
  `resources`. The upsert inserts a URL it has not seen and updates one it has.
- **Re-read and identical in every field** → its `source_url` in
  `verified_unchanged`, which only stamps a fresh last-verified time.
- **Gone** — dead domain, folded organisation, a calendar whose newest entry is
  years old → its `source_url` in `retired`, which sets `active: false` without
  losing the row. Never retire a platform because it failed to load this run;
  that is a failure for `report.comment`.

A stored platform no lane worked goes in **none** of the three, which is
correct: it was not re-verified.

**A record replaces the stored row's fields wholesale, and a null you emit
overwrites a stored value.** So carry every field you did not re-check forward
from the stored row verbatim, and use null only where you determined there is
nothing. This is the one place where being conservative means copying rather
than nulling.

### 6. Emit

One JSON object, exactly four keys — `resources`, `verified_unchanged`,
`retired`, `report` — and nothing else in the file: no prose, no fences, no
trailing text. Field rules are in `reference/schema.json`; read it before
writing.

`report.comment` is your assessment of the run: which lanes failed, which
platforms came back thin and why, what you left for next time. A paragraph, not
a lane-by-lane log. **Platforms worth adding that nobody assigned you go here
too** — you survey what you were given, and the operator turns a suggestion into
the next `source` run.

Then print a short summary to stdout for the log: the count in each array and
one line per lane. Never parsed. The findings files stay where they are; the
pipeline clears the directory before the next run, and an operator reading them
is how a bad merge gets diagnosed.

## Self-check before writing

- [ ] Every record traces to a findings file you read. **A platform no lane
      opened is not described** — not from a registry note, not from a search
      snippet, not from what a sister federation's site looks like. A lane that
      got a 403 *did* open it: that is a record saying `access: blocked`.
- [ ] Every record's `disciplines` contains `wakesurf`.
- [ ] Every `broadcaster`, `aggregator` or `announcer` has a non-null
      `stream_link_location` reading as directions rather than as a URL or a
      restatement of the role; every `none` or `unknown` has it null.
- [ ] `participants_url_notes` and `judges_url_notes` are directions too, and
      null only where a lane looked and the platform publishes neither.
- [ ] Every URL in every record is one a lane loaded. No constructed
      `youtube.com/@<org name>`, no guessed `?ical=1`, no last season's URL with
      the year swapped.
- [ ] `name` is the platform's own language, untranslated.
- [ ] For a record updating a stored row: `source_url` is byte-identical and no
      field you did not re-check has been nulled.
- [ ] No two records share a `source_url`, and no URL is in two arrays.
- [ ] Every string in `verified_unchanged` and `retired` is a `source_url`
      copied verbatim from the known-resources file. One that matches nothing is
      dropped and counted against the run.
- [ ] No record carries `active` or `last_verified_at`. The schema forbids extra
      keys, so one copied out of the known-resources file fails the **whole
      run**.
- [ ] Every lane named in step 2 produced a findings file you read, or is named
      as a failure in `report.comment`.
- [ ] The file parses as JSON and holds only those four keys.
