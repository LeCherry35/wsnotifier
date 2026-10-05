# Step 7 — Migrate event research

## Goal

Replace the orchestrator skill with Python lane planning, one web job per lane, and one no-web merge job.

## Lanes (Python)

Following the skill's step 2:

- one lane per registry entry whose `fetch` is `web`, `rss` or `ics`, including `blocked` ones;
- exactly one open-search lane, carrying the countries and regions the registry covers;
- stable lane keys (`source-<nn>-<slug>`, `search`) and the entry's `trust`.

Higher-trust lanes are submitted first and the search lane last. All lane rows are written to `agent_jobs` before the first submission.

## `event_lane` job (web)

- **Instructions:** `reference/collector-brief.md`, rewritten for prompt input.
- **Input:** the registry entry copied whole (or the open-search assignment), the window as two dates, and the IWWF-covered list.
- **Answer:** `event_lane.json` — `source`, `candidates`, `report`.

Collectors never receive known events, as now. A failed lane is retried once (except for `auth` and `limit` failures), then recorded as a failed source.

## Known-event shortlist (Python)

A fixed window margin would miss an event whose date moved further than the margin, and emit it as new. Instead, once lanes are done:

1. For each candidate, match known events by exact or merged `source_url`, normalized name, country and place, and overlapping or nearby dates.
2. Take the union of those matches, plus a conservative fallback set (every known event inside the lookahead window).
3. **Preflight:** if the merge input exceeds the size limit, fail the run before paying for the merge job.

## `event_merge` job (no-web)

The one merge that needs judgement: cross-lane dedupe and comparison with known events.

- **Instructions:** skill steps 4–7, rewritten for prompt input.
- **Input:** every lane's findings with its key, trust and failure state; the shortlist; the IWWF-covered list.
- **Answer:** `event_research.json` — `new_events`, `changed_events`, `verified_unchanged`, `report`.

## Unchanged in `app`

Final schema validation, IWWF protection, the `null`-clears rule, the ingest transaction and report diagnostics.

## Rollout

1. Replay captured registry runs. Compare old and new final payloads: evidence may differ, invariants may not. Include a known event whose date moved by more than a month.
2. Run a production shadow pass with no ingest, and review every lane.
3. Add `event_lane` and `event_merge` to `WSN_REMOTE_KINDS`.

## Acceptance

Every emitted event traces to one stored lane result. Collectors never see known events, the merge job has no tools, and no research handoff or findings files are written.
