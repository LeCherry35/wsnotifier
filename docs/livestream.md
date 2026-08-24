# The livestream check

The second pipeline, and a read-only one. Once a day it asks a single question
about every competition running that day:

> Is this being streamed, and what is the link?

`wsnotifier live`. It shares the database, the config and the agent plumbing
with the research pipeline (`docs/pipeline.md`) and nothing else: separate
skill, separate schema, separate advisory lock, separate handoff files.

**It writes nothing.** No report row, no event updates, no new table. The run's
whole output is the summary it prints. Storing the answers, and keeping
`events.livestream_url` current from them, is `docs/todo.md`. Publishing them is
a separate command that runs after the check — see below.

## Run sequence

`wsnotifier live` (`cli.py`), and each step is its own subcommand.

1. **Lock.** `LIVE_LOCK_KEY`, not the research pipeline's key. Two checks would
   fight over the same handoff files, so a slow run overlapping the next tick
   exits; but the check only reads, so making it queue behind a research run
   would cost it its day for nothing. A lockout prints one line and exits `0` —
   there is no report row to record it on.

2. **Export today's events.** `livestream.py` selects
   `start_date <= today <= coalesce(end_date, start_date)` in UTC and writes
   `todays-events.json`, the same record shape as `known-events.json` — the id
   plus the schema fields — so the skill reads a format it already knows.

   *Running today*, not *starting today*: a three-day championship is checked on
   each of its three days. A stream that does not exist on the Friday usually
   does by the Sunday final, and that is exactly the day someone wants the link.

   Today is **UTC**, as everywhere else in this project. An event in UTC+2 with
   a local date of the 22nd first appears in the export at 02:00 its time — long
   before anyone rides, but a reason to schedule the cron tick in the UTC
   morning rather than just after midnight.

   **Zero events short-circuits the run.** Most days nothing is running, and
   spending an agent call to be told so is waste.

3. **Fetch what the agent cannot.** Roughly a third of stored events carry a
   `source_url` on `ems.iwwf.sport`, and WebFetch gets a 403 there every time —
   the same Cloudflare wall `docs/iwwf.md` describes. `attach_source_text()`
   fetches those pages with `iwwf.fetch_detail_text()`, the plain urllib call
   that does get through, and puts the text in the record's `source_text`.

   Without it every IWWF-sanctioned event comes back `unreachable` forever,
   which is most of the national championships in the catalogue. Best-effort: a
   failure leaves `source_text` null and the skill searches around it
   (SKILL.md 2a).

4. **Agent run.** Headless `claude -p` invoking `wakesurf-livestream-check` with
   two arguments: today's-events path, output path (`docs/command.md`). Same
   timeout and API-key stripping as the research call — `agent.py` builds both —
   but **absolute paths and a narrower tool list**, `Read,Write,WebFetch,
   WebSearch,Skill`. Both of those are scar tissue; see below. Non-zero exit or
   timeout ends the run; nothing is printed but the failure.

5. **Validate, then cross-check the ids.** Two passes, and the second is the one
   that matters. `jsonschema` against
   `.claude/skills/wakesurf-livestream-check/reference/schema.json` catches
   shape. Then `id_errors()` compares the returned ids against the file the
   agent was handed: **exactly one entry per exported event, none added, none
   duplicated.**

   JSON Schema cannot express that — it never sees the input file. Without it a
   run that quietly skipped half the events reads as a clean pass, and "no
   stream found" becomes indistinguishable from "never looked". A mismatch fails
   the run.

6. **Print.** `render_summary()` renders the answer: a tally, then one line per
   event worst-news-last, each with its best link, a flag when the stored
   `livestream_url` turned out to be dead, and any note. Then the agent's
   comment.

## What the skill returns

Two keys, `checked` and `report`. Per event: `stream_status`,
`stored_url_status`, `links`, `pages_checked`, `note`.

The two status fields answer different questions, and both matter:

- `stream_status` — `confirmed` (a URL that *is* this event's stream was
  loaded), `scheduled` (a source says it will be streamed, no URL yet), `likely`
  (nobody said so, but the organizer demonstrably streams comparable events),
  `none_found` (checked, nothing), `unreachable` (could not check).

  `none_found` and `unreachable` are deliberately not interchangeable. Collapsing
  them would turn a source outage into a confident "no stream".

- `stored_url_status` — what happened when the agent loaded the event's stored
  `livestream_url`: `works`, `dead`, `unverifiable`, or `absent` when there was
  none. That field was written by the research pass, possibly months earlier, and
  a link that has quietly become last year's video is the failure mode this
  catches.

Every link carries `evidence` — what tied it to *this* event. A channel URL with
no evidence beyond "the organizer's official channel" is not allowed to be
`confirmed`; it is `likely` at best. A constructed `youtube.com/@organizer` URL
is not allowed at all.

## Why the prompt spells everything out

The first live run, 2026-08-21, cost $1.34 and answered the wrong question. The
prompt named its files relatively — `todays-events.json` — the agent had `Glob`,
and `tests/fixtures/todays-events.json` existed. It found the fixture, decided
that was the input, researched four sample events including two RFC 2606 example
domains, and then declined to write to `livestream-output.json` in case it was
clobbering a fixture. Exit code 0.

Three things changed, and all three are load-bearing:

- **Absolute paths in the prompt** (`agent.py:_agent_path`). A bare filename is
  a question. An absolute path is not. This applies to the research prompt too —
  `tests/fixtures/research-output.json` is the same trap, still unsprung.
- **No `Glob` or `Grep` for this call** (`LIVE_ALLOWED_TOOLS`). The skill reads
  two named files and the web. Search tools only offer it ways to find a
  different file.
- **The fixtures are named `*.sample.json`**, so no decoy with a live handoff
  name exists in the repo at all.

The run was still not a silent failure, and that part worked: the pipeline
demanded `livestream-output.json`, did not find it, and exited 1. Every layer
after the agent assumes the agent may be wrong.

## Publishing the answers

The check's answers reach the channel inside the day-of post, not as a message
of their own. `wsnotifier post-today` sends one post per event running today and
folds this check's stream section into it (`docs/telegram.md`).

It is a separate command, not part of `live`: the check is read-only by design,
and posting is not.

`post-today` reads `livestream-output.json` directly, so it has to run before
the next check overwrites that file:

```
wsnotifier live
wsnotifier post-today --dry-run    # read them first
wsnotifier post-today
```

Only `confirmed`, `scheduled` and `likely` reach the channel. `none_found` and
`unreachable` stay in the run summary, where the operator reads them — the
day-of post still goes out, carrying whatever `livestream_url` is stored.

Reading the file is best-effort. If `live` has not run today, or its output is
unreadable, the posts lose their stream section and nothing else.

The standalone `post-livestream` command that used to do this is gone: it sent a
second message about a competition that already had one that day.

## Determinism boundary

Same line as the research pipeline, in the same place. **The skill never
receives a clock.** The export decides what "today" means and hands over the
events; the agent only checks the list it is given and may not add to it. Which
day it is, which events qualify, and whether the answer is complete are all
Python's.

`source_text` sits on the Python side of that line and stays there, exactly as
the IWWF prefetch does: transport only. The pipeline fetches the page; deciding
whether anything on it is a broadcast link is still the agent's.

## Failure modes

| | Result |
| --- | --- |
| Another check running | one line, exit `0` |
| No events today | summary says so, no agent call, exit `0` |
| Agent non-zero or timeout | logged, exit `1` |
| Output fails the schema | every error listed, exit `1` |
| Ids do not match the export | every mismatch listed, exit `1` |

Nothing here can corrupt stored data, because nothing here writes.
