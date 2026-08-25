# Running the agent by hand

The pipeline runs the agent itself — `wsnotifier research`, or `wsnotifier agent`
for that step alone. This file is for when you want to watch the agent work, or to
reproduce a run outside the pipeline.

`wsnotifier/agent.py` is the source of truth for all three invocations; keep
this file in step with `PROMPT_TEMPLATE`, `LIVE_PROMPT_TEMPLATE`,
`RESOURCE_PROMPT_TEMPLATE` and `_command()` there.

## The command the pipeline runs

```powershell
claude -p 'Run the wakesurf-event-research skill with arguments in this order. Registry C:\wsnotifier\registry.json. Known events C:\wsnotifier\known-events.json. Output C:\wsnotifier\research-output.json. Lookahead 28 days. IWWF prefetch C:\wsnotifier\iwwf-prefetch.json. Findings directory C:\wsnotifier\findings.' `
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
| Registry | `wsnotifier registry` | `registry.json` — `sources.yaml` joined against the `resources` table. **Not `sources.yaml` itself**, which the agent no longer reads; a hand-run that passes the YAML gets an entry shape the skill stopped expecting at step 1 |
| Known events | `wsnotifier export` | must exist, or the agent re-emits every stored event as new |
| Output | the agent | `research-output.json`, still the one file the pipeline reads |
| Lookahead days | `LOOKAHEAD_DAYS` | never assume a value (SKILL.md 1.3) — the pipeline substitutes the configured one, so a hand-run should pass the same number |
| IWWF prefetch | `wsnotifier prefetch` | see `docs/iwwf.md`; a missing file is a failed source, not an error |
| Findings directory | the collectors | `WORK_DIR/findings`; `agent.py` creates it and deletes any `*.json` left there before the run |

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

The pipeline passes every path absolute — `PROJECT_DIR` for the read-only
inputs, `WORK_DIR` for the handoff files. They used to be relative to the agent's
working directory, until a run read a same-named test fixture instead
(`docs/livestream.md`).

## Doing it end to end by hand

```powershell
wsnotifier export     # writes known-events.json
wsnotifier registry   # writes registry.json
wsnotifier prefetch   # writes iwwf-prefetch.json
claude -p '...'       # the command above
wsnotifier validate   # schema-check the result
wsnotifier ingest     # validate again, then insert
```

`wsnotifier research` is these six plus the advisory lock and the report row — see
`docs/pipeline.md`. Running the stages by hand skips the lock, so do not do it
while a cron run may be in flight.

## The livestream check

The second pipeline's agent call (`docs/livestream.md`). Same flags — they are
built by the same `_command()` — but a different skill and only two arguments,
in this order:

```powershell
claude -p "Run the wakesurf-livestream-check skill with arguments in this order. Today's events C:\wsnotifier\todays-events.json. Output C:\wsnotifier\livestream-output.json. Both are absolute paths. Read and write exactly those files - do not look for a file of the same name anywhere else." `
  --allowedTools 'Read,Write,WebFetch,WebSearch,Skill' `
  --permission-mode bypassPermissions `
  --output-format json
```

| | Written by | Notes |
| --- | --- | --- |
| Today's events | `wsnotifier live-export` | the events running today, each with the `source_text` the pipeline fetched for it; the skill may not add to this list, and must return exactly one entry per event in it |
| Output | the agent | `livestream-output.json` |

Two differences from the research command, both deliberate:

- **Absolute paths, and a sentence saying so.** Relative ones sent the first
  live run into `tests/fixtures/todays-events.json` — `docs/livestream.md` has
  the post-mortem. `agent.py` now passes absolute paths for *both* skills.
- **No `Glob` or `Grep`.** This skill reads two named files and the web; search
  tools only give it ways to find a different input.

No lookahead argument and no clock: which day it is, and which events count as
running on it, are decided by the export before the agent starts.

End to end by hand:

```powershell
wsnotifier live-export     # writes todays-events.json
claude -p '...'            # the command above
wsnotifier live-validate   # schema-check, then confirm the ids match the export
```

`wsnotifier live` is those three plus its own advisory lock and the printed
summary. There is no ingest step — the check writes nothing.

## The resource survey

The third pipeline's agent call (`docs/resources.md`). Same flags and the same
`--allowedTools` as the research command — this skill is an orchestrator too, so
it needs `Task`/`Agent` — with four arguments:

```powershell
claude -p 'Run the wakesurf-resource-research skill with arguments in this order. Registry C:\wsnotifier\sources.yaml. Known resources C:\wsnotifier\known-resources.json. Output C:\wsnotifier\resource-output.json. Findings directory C:\wsnotifier\resource-findings. All are absolute paths. Read and write exactly those paths.' `
  --allowedTools 'Read,Write,Glob,Grep,WebFetch,WebSearch,Skill,Task,Agent' `
  --permission-mode bypassPermissions `
  --output-format json
```

| | Written by | Notes |
| --- | --- | --- |
| Registry | hand-edited | `sources.yaml`, read-only to the skill as ever |
| Known resources | `wsnotifier source-export` | the stored platforms; must exist, or the skill nulls fields it did not re-check |
| Output | the agent | `resource-output.json` |
| Findings directory | the collectors | `WORK_DIR/resource-findings`, cleared before each run |

No lookahead and no clock: this survey has no window. It describes platforms,
which do not have dates.

End to end by hand:

```powershell
wsnotifier source-export     # writes known-resources.json
claude -p '...'              # the command above
wsnotifier source-validate   # schema-check the result
wsnotifier source-ingest     # validate again, then upsert on source_url
```

`wsnotifier source` is those four plus its own advisory lock and a report row.
Unlike the livestream check it *does* write — see `docs/resources.md` for why the
upsert erases fields the skill nulls, and what that asks of the skill.
