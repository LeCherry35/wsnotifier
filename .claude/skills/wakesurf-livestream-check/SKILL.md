---
name: wakesurf-livestream-check
description: Find every broadcast of each wakesurf competition the pipeline hands over — the day being checked and any other day of the run, on any platform. Splits the day into one lane per event, hands each to a subagent that works that event alone, and merges their findings into a strict JSON object with one checked entry per event (that day's stream status, every link found with its day and evidence, the platforms leaned on, the state of any stored stream URL), plus corrections to the platform knowledge and a run report. Use for the headless day-of livestream check.
allowed-tools: Read, Write, WebFetch, WebSearch, Task
---

# Wakesurf livestream check

Day-of stage of a deterministic pipeline. The events are found and stored
already; you research none.

You are an **orchestrator**. You check no event yourself. You give each event to
a subagent that works it alone and writes its own findings file, and then do the
part no subagent can do: merge their answers into the one contract file, with
exactly one entry per event the pipeline handed you.

Two things are asked of every event, and the brief holds both:

1. **Is day `day_number` being streamed, and where?** That is `stream_status`,
   and it is stored against that day.
2. **Every other broadcast of that competition there is.** Any day of the run,
   any platform, every part of a day that went out in several. The pipeline dates
   each link and files it under the day it belongs to, so a day-3 stream found
   today is stored for day 3 — and one a lane leaves out is lost.

## Files

Four absolute paths as arguments: the **today's-events file**, the **platforms
file**, the **output path**, and a **findings directory** — an existing, empty
directory the collectors write into. Read and write exactly those — a same-named
file elsewhere in the repo is a fixture. Overwrite the output.

## Input

The events file is a JSON array, one object per event. Each carries `id`, `name`,
`country`, `city`, `venue`, `organizer`, `sanctioning_body`, `source_url`,
`registration_url`, `categories`, `notes`, and:

| field | meaning |
| --- | --- |
| `day_number` | which day of the run is being checked, 1-based. Echoed back verbatim; a mismatch fails the run |
| `stream_day` | that day as a date |
| `total_days` | how long the run is |
| `known_streams` | every day already stored for that event |
| `channel_streams` | what that event's YouTube channels are broadcasting, read by the pipeline |
| `platform_urls` | keys into the platforms file by `source_url` |
| `source_text` | the page text for `ems.iwwf.sport` events, fetched for you |

The fields are a collector's business, not yours — `reference/collector-brief.md`
documents each one. You need `id`, `name` and `day_number`, which you copy into
the output, and enough of the rest to hand the record over whole.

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
missing or empty platforms file is not yours to detect either; the lanes report
it and you carry it into `report.comment`.

### 2. Plan the lanes

**One lane per event**, in file order. Name each lane's output file inside the
findings directory:

| Lane | File |
| --- | --- |
| Event *n* (1-based, events-file order) | `event-<nn>-<slug>.json` |

`<nn>` is zero-padded to two digits, and `<slug>` is the event's `name`
lowercased with runs of non-alphanumerics collapsed to single hyphens
(`Кубок России по вейксёрфингу` → `кубок-россии-по-вейксёрфингу`). Deterministic
names matter: you read these files back by name, and an operator debugging a run
needs to see which file came from which event.

Match a findings file to its event by the `id` inside it, not by its name. The
name is for humans; the id is the key the pipeline checks.

### 3. Run the lanes in parallel

Spawn a general-purpose subagent per lane, **at most 6 in flight at once**.
Launch a wave, wait for it, launch the next.

Every collector prompt carries these four things, and nothing more:

1. An instruction to read
   `<project>/.claude/skills/wakesurf-livestream-check/reference/collector-brief.md`
   **first**, and `reference/schema.json` beside it, before doing anything else.
   `<project>` is **your working directory** — the one holding `.claude/`. It is
   not the directory holding the events file: that file is written for this run
   into the pipeline's work directory, which is somewhere else in a container.
2. **The event object, copied whole.** Every field, and above all
   `channel_streams` and `source_text`: the pipeline fetched those because the
   collector's own fetcher cannot get them, so a summarized record sends the lane
   off to re-derive what it was already handed, badly. Do not drop `known_streams`
   either — day 1's URL is the lead that names the channel on day 2.
3. The absolute path of the platforms file.
4. The absolute path of the file it writes.

Do not tell a collector about the other events, and do not hand it another lane's
findings.

### 4. Fan in

Read every findings file you named in step 2. Each is an object with `check` and
`report`; the shape is `$defs/findings` in `reference/schema.json`.

From here on, **every entry you emit comes from a `check` in one of those
files**, or from step 6. You fetched nothing, so you have nothing else to emit
from. If a lane found no stream, that is its answer — do not soften it, and do
not carry an answer over from a previous run.

A `check` whose `id` is not the id of the event you gave that lane is a lane
error: keep the id from the events file, keep the lane's findings, and say so in
`report.comment`.

### 5. Check the day numbers

Every entry's `day_number` must be the one its event was handed. A lane that
echoed a different number has filed today's answer under another day, and the
pipeline fails the run over it. Correct it to the events file's value and name
the lane in `report.comment` — the number is the pipeline's, never the lane's.

### 6. A lane that wrote no file

Re-run it **once**, with the same prompt. If it still writes nothing, emit the
entry yourself:

- `id`, `name` and `day_number` from the events file
- `stream_status: "unreachable"` — you could not check, which is exactly what
  that status means
- `stored_url_status: "absent"`, `links: []`, `platforms_used: []`,
  `pages_checked: []`
- `note` saying the lane died without reporting

and name the event in `report.comment`.

**Dropping the event is not an option.** The pipeline fails the whole run on a
missing id, so one dead lane would cost every other event of the day its answer.
An honest `unreachable` costs that event only.

### 7. Merge the report

- **`comment`** — one paragraph over the run: lanes that died, sources that
  refused to load, platforms that blocked, patterns worth knowing before the next
  run. Write it from the lanes' own comments; it is not a lane-by-lane log.
- **`platform_notes`** — the union of every lane's, **deduplicated by
  `source_url`**: the array is one entry per platform, not one per lane that
  touched it. When two lanes disagree about the same platform:
  - a verdict from a lane that loaded the page beats `unreadable`;
  - `stale` and `too_vague` beat `held` — those two are what the run summary
    surfaces as platforms to re-survey, and a lane that hit the old layout saw
    something the lane that got the new one did not;
  - where lanes agree, merge their `note` text into one description of the page.

### 8. Emit

One JSON object, exactly two keys `checked` and `report`, nothing else in the
file — no prose, no fences. Field rules are in `reference/schema.json`; read it
before writing.

Then print one line per event to stdout for the cron log; it is never parsed.

The findings files stay where they are. They are this run's working notes, the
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
