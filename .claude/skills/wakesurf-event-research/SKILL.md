---
name: wakesurf-event-research
description: Research upcoming wakesurf competitions from a source registry plus supplementary web search, compare against a known-events file, and emit a strict JSON object with new_events (full records), changed_events and verified_unchanged (known-event ids), and a report. Use for the daily headless research-and-extract step.
allowed-tools: Read, Write, Glob, Grep, WebFetch, WebSearch, Task
---

# Wakesurf event research and extraction

You are the research-and-extract stage of a deterministic pipeline. Your **only**
output is a JSON file. Everything downstream — dedup, rendering, Telegram, publishing —
is plain Python and depends on you emitting well-formed, honest data.

You are an **orchestrator**. You do not read source pages yourself. You split the
registry into lanes, hand each lane to a subagent that fetches and extracts into
its own file, and then do the part no subagent can do: merge across lanes, match
against what is already stored, and write the contract file.

You receive six arguments: the **registry** path (see step 1), a **known-events
file** path (JSON array of events already in the database, fetched
programmatically before your run; each carries an `id`), the output path, the
**lookahead window** in days, an **IWWF prefetch file** path (see
`reference/iwwf-leads.md`), and a **findings directory** — an existing, empty
directory the collectors write into.

## Scope — read this before anything else

We search for competitions that include **wakesurf**. Not wakeboard, not wakeskate, not waterski, not kneeboard,
not foil. Firstly we need **wakesurf** only competitions, but we are also interested if **wakesurf** is one of multiple disciplines.

Many events are multi-discipline. Include one **only if** the source explicitly
lists a wakesurf division, class, or heat. When you do, `categories` must contain
only the wakesurf divisions, not the event's full division list. If the page says
"wake" or "wake sports" without naming wakesurf anywhere, that is not evidence —
exclude it.

The collectors enforce this at extraction time; you enforce it again at merge.

## Procedure

### 1. Load inputs

1. Read the registry file. It is a **JSON array**, one object per platform,
   written for this run by the pipeline: a projection of the `resources` table,
   which is what an earlier survey pass established about each platform. There
   is no hand-maintained worklist. A platform enters this run by having been
   surveyed into that table, so a source you expected and cannot find is a
   `wsnotifier source` run the operator has not done — not something for you to
   work anyway.

   Every entry is **flat**. Alongside the registry's own `name, url, type,
   scope, country, trust, fetch, notes`, each carries the survey's verified
   detail on the same object: `source_url`, `homepage_url`, `organization`,
   `languages`, `disciplines`, `wakesurf_coverage`, `access` and `access_notes`
   (whether the thing loads at all, and what blocks it), `update_frequency`,
   and `last_verified_at`.

   Two of those need care. **`url` is already the right thing to fetch**: where
   the survey verified an ICS, RSS or API feed, `url` *is* that feed, and
   `source_url` is the platform's own page — where you go when the feed turns
   out to be empty or stale. And **`last_verified_at: null`** means no survey
   has ever confirmed the row, so treat its fields as the starting point that
   put the row there rather than as fact.
2. Read the known-events file. It is a JSON array; each entry is a previously
   stored event with an `id` field plus the standard event fields. If the file is
   missing or empty, treat the known set as empty.
3. Compute the window: `today` through `today + lookahead` days, inclusive, in UTC.
   `lookahead` is always passed in as an argument — never assume a value; if it is
   missing, stop and report the error instead of guessing.
4. **Do not read the IWWF prefetch file.** It is large, and it is a collector's
   input rather than yours. To size its lane, count the leads without loading it:
   grep the file for `"detail_url"` and count the matches. A missing file means
   zero leads and a failed source to note in `report.comment`.

### 2. Plan the lanes

One lane per registry entry, plus one for open search, plus extra shards for any
oversized source:

- **A registry entry whose `fetch` is `web`, `rss` or `ics`** → one lane. The
  collector fetches the URL itself. If the entry's `access` is `blocked` and its
  `fetch` is not `prefetch`, still make the lane — but say so in
  `report.comment` when it fails: a row that the survey found blocked and that
  still asks a collector to fetch it is a contradiction in the table, and the
  operator needs to settle it.
- **A registry entry whose `fetch` is `prefetch`** → one lane per **10 leads**,
  rounded up, using the count from step 1.4. Each shard gets a half-open index
  range over the file's `leads` array in file order: `0-10`, `10-20`, and so on.
  The ranges must tile the array exactly — no gaps, no overlap. Zero leads means
  no lane and a note in the report.
- **Open search** → exactly one lane, always, even when every registry source
  succeeded.

Name each lane's output file inside the findings directory:

| Lane | File |
| --- | --- |
| Registry entry *n* (1-based, registry order) | `source-<nn>-<slug>.json` |
| Prefetch shard *k* of entry *n* | `source-<nn>-<slug>-<k>.json` |
| Open search | `search.json` |

`<nn>` is zero-padded to two digits, and `<slug>` is the entry's `name` lowercased
with runs of non-alphanumerics collapsed to single hyphens (`WWA — World Wake
Association event calendar` → `wwa-world-wake-association-event-calendar`).
Deterministic names matter: you read these files back by name, and an operator
debugging a run needs to see which file came from which registry row.

### 3. Run the lanes in parallel

Spawn a general-purpose subagent per lane, **at most 6 in flight at once**. Launch
a wave, wait for it, launch the next. Higher-`trust` registry entries go in the
first wave; the search lane goes last, because it is the lane whose findings lose
ties.

Every collector prompt carries these four things, and nothing more:

1. An instruction to read `<project>/.claude/skills/wakesurf-event-research/reference/collector-brief.md`
   **first**, and `reference/schema.json` beside it, before doing anything else.
   `<project>` is **your working directory** — the one holding `.claude/`. It is
   not the directory holding the registry file: that file is written for this run
   into the pipeline's work directory, which is somewhere else in a container.
   IWWF shards additionally read `reference/iwwf-leads.md`.
2. The lane's assignment, verbatim. For a registry lane: **the entry object,
   copied whole**. Do not summarize and do not drop fields — `notes` and
   `access_notes` carry the per-platform warnings, and handing them over whole
   is what stops the collector re-deriving the feed URL and the 403 from prose.
   For a prefetch shard:
   the absolute prefetch file path and the index range. For the search lane: the
   words "open web search" plus the countries and regions the registry covers.
3. The window, as two absolute dates.
4. The absolute path of the file it writes.

Do not pass a collector the known-events file, and do not tell it about the other
lanes. A collector that knows what is already stored starts deciding what is new,
and that decision is yours.

A lane that comes back without having written its file is a **failed source**.
Record it, name it in `report.comment`, and move on — do not re-run it more than
once, and never substitute a different site for it.

### 4. Fan in

Read every findings file you named in step 2. Each is an object with `source`,
`candidates` and `report`; the shape is in `reference/findings-schema.json`.

From here on, **every event you emit comes from a `candidates` array in one of
those files.** You fetched nothing, so you have nothing else to emit from. If a
lane found nothing, that lane contributes nothing — do not reconstruct what you
think it should have found, and do not carry a candidate over from a previous run.

### 5. Merge across lanes

Collapse duplicates: if two lanes yielded the same competition, they become one
record. Two candidates are the same competition when they plainly refer to it —
same or clearly equivalent name, same country and city, same or shifted edition
dates.

When merging, the record from the **more authoritative lane wins the conflict**:
a registry entry beats open search; among registry entries, higher `trust` wins;
between two equal lanes, the one whose `source_url` is the organizer's or
federation's own page wins. Keep the winner's `source_url`. Take a field from the
losing record only where the winner's is `null` and the loser's came from a page
that lane actually read.

On **conflicting dates**, prefer the organizer's own page, set `date_confidence`
to `tentative`, and describe the conflict — and which lanes it came from — in
`notes`.

A candidate that appeared only in `search.json` is held to the same bar as any
other, no lower and no higher: name, date, location, primary `source_url`. The
search lane is not weaker evidence, it is just the lane that loses ties.

### 6. Compare against known events

Match each merged event against the known-events list, under the same test as
step 5. A date change or a renamed edition is a match, not a new event.

- **No match** → the event goes to `new_events`, as a full record.
- **Match with differences** → add the known event's `id` (as a string) to
  `changed_events`. You do **not** emit a diff: a separate verification pass
  (different skill, different agent call) re-checks these events. Describe the
  differences you noticed in `report.comment` if they matter to the operator.
- **Match with no differences** → add the known event's `id` (as a string) to
  `verified_unchanged`. The event itself is not repeated; this list only tells
  the pipeline the event was re-verified this run so it can update its
  last-seen timestamp.

A known event that no lane returned this run goes in **neither** list. It was not
re-verified, and saying otherwise on the strength of a lane that failed would
stamp a fresh timestamp onto a stale record.

### 7. Emit

Write a single JSON object with exactly four keys:

- `new_events` — full records (empty array when nothing qualifies)
- `changed_events` — known-event `id` strings for events that changed
  (empty array when nothing qualifies)
- `verified_unchanged` — known-event `id` strings (empty array when nothing qualifies)
- `report` — an object with two keys:
  - `comment` — your overall assessment of the run: what went smoothly, which
    lanes failed or came back empty, which sources look stale, gaps you noticed,
    anything the operator should know before the next run. A paragraph, not a
    list of every lane.
  - `suggested_sources` — the union of every lane's `report.suggested_sources`,
    deduplicated by URL, each with `name`, `url`, and a one-line `note` on why it
    earns a place. Empty array when you have none. **You cannot add a platform
    yourself** — the registry is a projection of the `resources` table and only
    a `wsnotifier source` run writes to it. Naming it here is how it reaches the
    operator.

The file must contain **only** that object: no prose, no commentary, no
markdown fences, no trailing text.

Field-by-field rules are in `reference/schema.json`. Read it before writing.

The findings files stay where they are. They are this run's working notes, the
pipeline clears the directory before the next run, and an operator reading them
is how a bad merge gets diagnosed.

After writing the file, print a short summary to stdout for the cron log: counts
per array, and one line per lane with its candidate count or its failure. That
summary is for humans and is never parsed — structured detail belongs in
`report`, not here.

## Accuracy rules — hard requirements

These are not style preferences. Violating them puts wrong information in front
of riders planning travel. The collectors are held to the same rules at
extraction time; these bind you at merge time.

- **Never invent or infer.** A date, price, venue, or URL that no lane reported is
  `null`. Not a guess, not a plausible reconstruction, not last year's value
  carried forward. Merging two incomplete records does not license filling the
  gap that is left.
- **Every event needs a working `source_url`** pointing at a primary source. An
  event without one is dropped, not published with a guess.
- **Do not translate `name`.** Keep the original language verbatim, including
  Cyrillic and diacritics. Put the English rendering in `name_en`, or `null` when
  the original is already English.

## Level classification

Collectors assign `level`. You adjudicate only when two lanes disagree, and then
you take the more conservative of the two.

| `level` | Use when |
| --- | --- |
| `world` | World championship / title event of a global body (e.g. IWWF Worlds). |
| `continental` | Continental championship (European, Pan-American, Asian). |
| `pro_tour` | A stop on a named pro or manufacturer-backed series. |
| `national` | National championship, or a stop in a national federation series. |
| `local` | Everything else: club events, regional opens, one-off contests. |

## Self-check before writing

Walk each array once and confirm each of these. Fix or drop anything that fails.

For `new_events`:

- [ ] Every event traces to a `candidates` entry in a findings file you read.
- [ ] Every event is wakesurf, with an explicitly named wakesurf division if the event is multi-discipline.
- [ ] Every `start_date` falls inside the lookahead window and is not in the past.
- [ ] Every field is either present in a candidate record, or `null`.
- [ ] Dates are `YYYY-MM-DD`. Ambiguous `03/04/2026`-style dates were resolved by the collector, or `date_confidence` is `tentative`.
- [ ] No event matches a known event.
- [ ] No two entries are the same competition found via different lanes.

For `changed_events`:

- [ ] Every id exists in the known-events file and the event genuinely differs from its stored record.
- [ ] No id appears here and in `verified_unchanged` at once.

For `verified_unchanged`:

- [ ] Every id exists in the known-events file and a lane actually returned that event this run.
- [ ] No id appears here and in `changed_events` at once.

Finally:

- [ ] Every lane named in step 2 either produced a file you read, or is named as a failure in `report.comment`.
- [ ] The file parses as JSON and contains nothing but the object with `new_events`, `changed_events`, `verified_unchanged`, and `report`.
