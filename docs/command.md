# Running the agent by hand

The pipeline runs the agent itself — `wsnotifier run`, or `wsnotifier agent` for
that step alone. This file is for when you want to watch the agent work, or to
reproduce a run outside the pipeline.

`wsnotifier/agent.py` is the source of truth for the invocation; keep this file
in step with `PROMPT_TEMPLATE` and `build_command()` there.

## The command the pipeline runs

```powershell
claude -p 'Run the wakesurf-event-research skill with arguments in this order. Registry sources.yaml. Known events known-events.json. Output research-output.json. Lookahead 28 days. IWWF prefetch iwwf-prefetch.json.' `
  --allowedTools 'Read,Write,Glob,Grep,WebFetch,WebSearch,Skill' `
  --permission-mode bypassPermissions `
  --output-format json
```

Three flags carry weight:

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

Drop `--output-format json` when running by hand if you would rather read the
agent's prose as it goes.

## The five arguments

Order matters; SKILL.md reads them positionally.

| | Written by | Notes |
| --- | --- | --- |
| Registry | hand-edited | `sources.yaml` |
| Known events | `wsnotifier export` | must exist, or the agent re-emits every stored event as new |
| Output | the agent | `research-output.json`, the one file it produces |
| Lookahead days | `LOOKAHEAD_DAYS` | never assume a value (SKILL.md 1.3) — the pipeline substitutes the configured one, so a hand-run should pass the same number |
| IWWF prefetch | `wsnotifier prefetch` | see `docs/iwwf.md`; a missing file is a failed source, not an error |

The paths above are relative to `PROJECT_DIR`, which is the agent's working
directory. With a separate `WORK_DIR` the three handoff files move there and the
pipeline substitutes the paths accordingly.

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
