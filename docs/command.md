# Running the agent by hand

The pipeline runs the agent itself — `wsnotifier run`, or `wsnotifier agent` for
that step alone. This file is for when you want to watch the agent work, or to
reproduce a run outside the pipeline.

`wsnotifier/agent.py` is the source of truth for the invocation; keep this file
in step with `PROMPT_TEMPLATE` and `build_command()` there.

## The command the pipeline runs

```powershell
claude -p 'Run the wakesurf-event-research skill with arguments in this order. Registry sources.yaml. Known events known-events.json. Output research-output.json. Lookahead 28 days. IWWF prefetch iwwf-prefetch.json. Findings directory findings.' `
  --allowedTools 'Read,Write,Glob,Grep,WebFetch,WebSearch,Skill,Task,Agent' `
  --permission-mode bypassPermissions `
  --output-format json
```

Four flags carry weight:

- **`--permission-mode bypassPermissions`.** `.claude/settings.local.json`
  allowlists WebFetch on three domains only, while SKILL.md section 3 reaches
  arbitrary domains, and headless `-p` cannot prompt. Without this the open
  search is silently denied and the run under-reports rather than failing.
- **`--output-format json`** wraps the run in an envelope carrying
  `total_cost_usd` and the human summary in `.result`. The pipeline reads the
  cost onto the report row and logs the summary. Neither is part of the
  contract — the agent's real output is the file it writes.
- **`--allowedTools ... ,Skill`** — without `Skill` the agent cannot invoke the
  skill it is being asked to run.
- **`--allowedTools ... ,Task,Agent`** — the subagent tool. SKILL.md is an
  orchestrator: it fans the registry out to one collector per source and merges
  their files. Without this the skill quietly degrades into doing every fetch in
  one context, which is the thing the fan-out exists to stop. Both spellings are
  listed because the tool is `Task` in the CLI and `Agent` in some newer builds;
  an unrecognized name here is ignored, a missing one is not.

Drop `--output-format json` when running by hand if you would rather read the
agent's prose as it goes.

## The six arguments

Order matters; SKILL.md reads them positionally.

| | Written by | Notes |
| --- | --- | --- |
| Registry | hand-edited | `sources.yaml` |
| Known events | `wsnotifier export` | must exist, or the agent re-emits every stored event as new |
| Output | the agent | `research-output.json`, still the one file the pipeline reads |
| Lookahead days | `LOOKAHEAD_DAYS` | never assume a value (SKILL.md 1.3) — the pipeline substitutes the configured one, so a hand-run should pass the same number |
| IWWF prefetch | `wsnotifier prefetch` | see `docs/iwwf.md`; a missing file is a failed source, not an error |
| Findings directory | the collectors | `WORK_DIR/findings`; `agent.py` creates it and deletes any `*.json` left there before the run |

The paths above are relative to `PROJECT_DIR`, which is the agent's working
directory. With a separate `WORK_DIR` the three handoff files move there and the
pipeline substitutes the paths accordingly.

## The fan-out

The orchestrator does not fetch. It plans one lane per registry entry, one for
open search, and one per ten leads in the IWWF prefetch file, then spawns a
collector subagent for each (six in flight at most) and reads their files back.

Each collector writes one `findings/source-<nn>-<slug>.json` or
`findings/search.json`: its source's status, its candidate events, and its own
report. `reference/findings-schema.json` has the shape;
`reference/collector-brief.md` is the brief every collector reads before
fetching, and holds the extraction and accuracy rules that used to live in
SKILL.md.

Two things did **not** change. The pipeline's contract is still one file at the
output path, validated against `reference/schema.json` — the findings directory
is working notes and nothing downstream parses it. And cross-lane dedup plus
matching against known events is still done in one place, by the orchestrator,
after every lane is in: a collector cannot see the other lanes or the database,
so it cannot make either call.

What the fan-out buys is the careful part running on a clean context. Before it,
one agent pulled a 42-event ICS, followed series pages two links deep and read
~25 IWWF detail pages, *then* did the merge — on the most polluted context of the
run. Now the raw pages stay in the collectors.

When a lane fails, its file is missing, and the orchestrator reports a failed
source. `findings/` is the first place to look when a run's output is wrong: it
shows which lane contributed what.

## Doing it end to end by hand

```powershell
wsnotifier export     # writes known-events.json
wsnotifier prefetch   # writes iwwf-prefetch.json
claude -p '...'       # the command above
wsnotifier validate   # schema-check the result
wsnotifier ingest     # validate again, then insert
```

`wsnotifier run` is these five plus the advisory lock and the report row — see
`docs/pipeline.md`. Running the stages by hand skips the lock, so do not do it
while a cron run may be in flight.
