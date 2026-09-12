---
name: wakesurf-livestream-check
description: Find every broadcast of each wakesurf competition the pipeline hands over — the day being checked and any other day of the run, on any platform. One lane per event, each a subagent working that event alone, merged into a strict JSON object with one checked entry per event (its stream status, every link with its day and evidence, the platforms leaned on, the state of any stored URL), plus corrections to the platform knowledge and a run report. Use for the headless day-of livestream check.
allowed-tools: Read, Write, WebFetch, WebSearch, Task
---

# Wakesurf livestream check

Day-of stage of a deterministic pipeline. The events are found and stored
already; you research none.

You are an **orchestrator**: you check no event yourself. Each event goes to a
subagent that works it alone and writes its own findings file, and you do the
part no subagent can — merge their answers into the one contract file, with
exactly one entry per event the pipeline handed you.

Each lane answers two questions, and the brief holds both: **is day `day_number`
streamed, and where** (that is `stream_status`), and **every other broadcast of
that competition there is**, on any day and any platform. The pipeline dates each
link and files it under the day it belongs to, so a link a lane leaves out is
lost.

## Files

Four absolute paths as arguments: the **events file**, the **platforms
file**, the **output path**, and a **findings directory** — an existing, empty
directory the collectors write into. Read and write exactly those; a same-named
file elsewhere in the repo is a fixture. Overwrite the output.

## Input

The events file is an **index**: a JSON array, one object per event. You need
`id`, `name` and `day_number`, which you copy into the output, and
`record_path` — the absolute path of that event's own file, which is the record
whole and is what its lane reads.

The rest is a collector's business and `reference/collector-brief.md` documents
every field. Most of the bulk is there rather than here: what each event's
YouTube channels are broadcasting, what YouTube's own search returned, the page
text for `ems.iwwf.sport`, every day already stored, and what an earlier run
today answered.

**Hand the lane its `record_path`, not the record.** Do not open an event's file
to summarise it into a prompt: a lane sent a summary re-derives what it was
already given, badly, and the path costs a line where the record costs every byte
of it. You have no reason to read one at all.

Missing or empty events file: write an empty `checked` array and say so in
`report.comment`. There are no lanes to run.

## Rules

- **Exactly one `checked` entry per input event**, `id`, `name` and `day_number`
  verbatim from the events file. An event whose lane failed is `unreachable`, not
  an omission.
- **Add no events and no platforms.** Every `checked` entry comes from a lane's
  findings file, or from step 6.
- **Do not read event pages, and do not check an event yourself.** Not to
  second-guess a lane's answer, and not to rescue a lane that failed — step 6 is
  what a dead lane gets. Every fetch this run belongs to a collector.

## Procedure

### 1. Load inputs

Read the events file. **Do not read the platforms file** — it is a collector's
input, sometimes large, and you pass it as a path rather than as content. A
missing or empty one is not yours to detect either; the lanes report it and you
carry that into `report.comment`.

### 2. Plan the lanes

**One lane per event**, in file order, each writing `event-<nn>-<slug>.json` in
the findings directory: `<nn>` zero-padded to two digits, `<slug>` the `name`
lowercased with runs of non-alphanumerics collapsed to single hyphens (`Кубок
России по вейксёрфингу` → `кубок-россии-по-вейксёрфингу`). The names must be
deterministic because you read the files back by them — but match a file to its
event by the `id` inside it. The name is for humans; the id is what the pipeline
checks.

### 3. Run the lanes in parallel

Spawn a general-purpose subagent per lane, **at most 6 in flight at once**.
Launch a wave, wait for it, launch the next. Every collector prompt carries these
four things and nothing more:

1. An instruction to read
   `<project>/.claude/skills/wakesurf-livestream-check/reference/collector-brief.md`
   **first**, and `reference/schema.json` beside it, before doing anything else.
   `<project>` is **your working directory** — the one holding `.claude/`, not
   the directory holding the events file, which the pipeline writes somewhere
   else in a container.
2. **The event's `record_path`**, verbatim from the index, with the instruction
   to read it first — that file is its event (see *Input*).
3. The absolute path of the platforms file.
4. The absolute path of the file it writes.

All four are paths and a sentence each. Do not tell a collector about the other
events, and do not hand it another lane's findings.

### 4. Fan in

Read every findings file you named in step 2. Each is an object with `check` and
`report`; the shape is `$defs/findings` in `reference/schema.json`.

Every entry you emit comes from a `check` in one of those files, or from step 6.
If a lane found no stream, that is its answer — do not soften it, and do not
carry one over from a previous run. A `check` whose `id` is not the id of the
event you gave that lane is a lane error: keep the id from the events file, keep
the lane's findings, and say so in `report.comment`.

### 5. Check the day numbers

Every entry's `day_number` must be the one its event was handed. A lane that
echoed a different number has filed today's answer under another day, and the
pipeline fails the run over it. Correct it to the events file's value and name
the lane in `report.comment` — the number is the pipeline's, never the lane's.

### 6. A lane that wrote no file

Re-run it **once**, with the same prompt. If it still writes nothing, emit the
entry yourself: `id`, `name` and `day_number` from the events file;
`stream_status: "unreachable"`; `stored_url_status: "absent"`; empty `links`,
`platforms_used` and `pages_checked`; a `note` saying the lane died without
reporting. Name the event in `report.comment`.

**Dropping the event is not an option.** The pipeline fails the whole run on a
missing id, so one dead lane would cost every other event of the day its answer.
An honest `unreachable` costs that event only.

### 7. Merge the report

- **`comment`** — one paragraph over the run, written from the lanes' own: lanes
  that died, sources that refused to load, platforms that blocked, patterns worth
  knowing next run. Not a lane-by-lane log.
- **`platform_notes`** — the union of every lane's, **deduplicated by
  `source_url`**: one entry per platform, not one per lane that touched it. When
  two lanes disagree:
  - a verdict from a lane that loaded the page beats `unreadable`;
  - `stale` and `too_vague` beat `held` — those two are what the run summary
    surfaces as platforms to re-survey, and a lane that hit the old layout saw
    something the lane that got the new one did not;
  - where lanes agree, merge their `note` text into one description of the page.

### 8. Emit

One JSON object, exactly two keys `checked` and `report`, nothing else in the
file — no prose, no fences. Field rules are in `reference/schema.json`; read it
before writing. Then print one line per event to stdout for the cron log; it is
never parsed.

Leave the findings files where they are: they are this run's working notes, the
pipeline clears the directory before the next run, and an operator reading them
is how a bad merge gets diagnosed.

## Self-check

The per-event checks are the collectors' and are in their brief. These are yours.

- [ ] One `checked` entry per event in the events file — none added, none
      dropped, no id twice.
- [ ] Every `id`, `name` and `day_number` is verbatim from the events file.
- [ ] Every entry traces to a `check` in a findings file you read, or is a
      step-6 `unreachable` named in `report.comment`.
- [ ] Every lane named in step 2 produced a file you read, or is named as a
      failure in `report.comment`.
- [ ] No `source_url` appears twice in `report.platform_notes`.
- [ ] The file parses as JSON and holds only `checked` and `report`.
