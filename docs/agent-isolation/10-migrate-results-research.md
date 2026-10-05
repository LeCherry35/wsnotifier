# Step 10 — Migrate results research

## Goal

One web job per finished event, merged in Python.

## Lanes (Python)

Pending-event selection is unchanged. Each event becomes one `results_lane` job.

## `results_lane` job (web)

- **Instructions:** `reference/collector-brief.md`, rewritten for prompt input.
- **Input:** the event object as exported today — identity, dates, place, `source_url`, `participants_url`, `podiums_known`, and the `platform` notes.
- **Answer:** `results_lane.json` — found or not found, with entrants, podiums, pages checked and evidence.

## Merge (Python)

- found → `results`;
- not found → `not_found`;
- a result whose evidence URLs are not all in its `pages_checked` → `not_found`;
- `event_id` is forced from the input;
- `report.comment` joins lane comments, including resource notes worth adding.

**A lane that fails after one retry** stays `failed` in `agent_jobs`. Only the final payload gets a synthesized `not_found` entry, with a note saying the collector failed. Ingestion reads only `results` (`wsnotifier/results.py`), so the event is not marked recorded and stays pending for the next scheduled run.

The existing checks still apply: ranks 1–3, rider fields per schema, every input event exactly once. Rider and place reconciliation, medal writes and post refresh stay in `app`.

## Rollout

Test found results, known podiums with entrants only, not found, malformed evidence and a failed lane. Confirm that the failed lane's event is selected again on the next run. Shadow recent finished events before enabling ingestion and post refresh.

## Acceptance

Each event's result is stored independently, a failed lane loses only that event, and a failed event stays pending.
