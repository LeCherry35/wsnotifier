# Step 9 — Migrate resource research

## Goal

Deterministic platform selection, one web job per platform, merged in Python.

This is the least settled migration: the lane contract changes from a full record, where `null` can erase a stored value, to a partial record, where an omitted field means "not checked". **Do not implement it until the transition table and the notes-applicability rules below are reviewed and final.**

## Lanes (Python)

Explicit targets always become lanes, retired ones included. Without targets, select active resources that are:

- missing a verification date;
- null in an **applicable** `*_notes` field or missing required classifications;
- verified longer ago than a configured threshold;

up to a configured maximum per run. Selected and deferred resources go into the report.

**Notes applicability.** Some resource types legitimately have no stream, entry-list, judges or results data. Define in Python which `*_notes` fields apply to which `stream_role` and resource type. Without that, those rows are selected on every run.

## `resource_lane` job (web)

- **Instructions:** `reference/collector-brief.md` plus the notes rule, rewritten for prompt input.
- **Input:** the target URL byte for byte, the stored row if any, and `channel_streams` for a YouTube channel.
- **Answer:** `resource_lane.json`, a new **partial** schema: a lane status, pages checked, the fields the lane verified, and a report. An omitted field means not checked; `null` means "verified absent". Note length caps are in the schema, so an over-long note triggers the repair turn.

## Lane status transitions (draft)

| Lane status | Meaning | Stored row | Outcome |
|---|---|---|---|
| `read` | pages loaded and readable | none | new record; every required field must be present |
| `read` | | exists | omitted fields filled from the stored row, then compared: identical → `verified_unchanged`, different → `resources` |
| `blocked` | site identifiable but refuses access | either | update `access` and `access_notes` only; never retire; not verified |
| `unreachable` | temporary failure (timeout, 5xx, DNS) | either | no change; named in the report; not verified |
| `dead` | demonstrably gone: domain expired, persistent 404/410, site replaced | exists | `retired` |
| `dead` | | none | dropped; named in the report |
| `not_wakesurf` | loads, but no longer covers wakesurf | exists | `retired` |
| `not_wakesurf` | | none | dropped; named in the report |

A failed job (`agent_jobs` state `failed`) is treated as `unreachable`. Only `dead` and `not_wakesurf` can retire a row.

## Merge (Python)

Applies the table above, joins lane comments into `report.comment`, and produces today's final shape for the existing schema validation and resource upsert. The pending-lead workflow from livestream checks is preserved.

## Rollout

Test every row of the transition table, plus explicit retired targets and a type whose notes are legitimately null. Shadow a sweep and compare lane selection before enabling writes.

## Acceptance

Each surveyed platform is one stored, auditable job; no agent chooses what gets surveyed; only `dead` and `not_wakesurf` retire a row; no resource is reselected forever for an inapplicable null note.
