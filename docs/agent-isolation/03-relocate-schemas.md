# Step 3 — Relocate agent schemas into the package

## Goal

One canonical schema per agent contract, owned by the package, used by both the worker (structured output and repair) and `app` (authoritative validation). Today every schema lives under `.claude/skills/*/reference/` and `Config` reads it from there (`wsnotifier/config.py`, `*_SCHEMA_RELPATH`), so removing skills at cutover would break validation.

## Layout

`wsnotifier/schemas/agents/`, shipped as package data in every image that installs `wsnotifier`:

| File | Contract | Source today |
|---|---|---|
| `event_research.json` | final research output | `wakesurf-event-research/reference/schema.json` |
| `event_lane.json` | one research lane's findings | `wakesurf-event-research/reference/findings-schema.json` |
| `livestream.json` | final livestream output | `wakesurf-livestream-check/reference/schema.json` |
| `livestream_lane.json` | one event's findings | `$defs/findings` of the same file |
| `resource.json` | final resource output | `wakesurf-resource-research/reference/schema.json` |
| `resource_lane.json` | one platform's **partial** record | new, see [step 9](09-migrate-resource-research.md) |
| `results.json` | final results output | `wakesurf-results-research/reference/schema.json` |
| `results_lane.json` | one event's result | new, from the final schema's entry |
| `dedupe.json` | verdicts | `wakesurf-dedupe/reference/schema.json` |
| `feed_review.json` | review verdict | `wakesurf-feed-review/reference/schema.json` |
| `iwwf_enrich.json` | enrichment answers | new, from what `iwwf_enrich.py` checks |

Lane schemas are written in the step that migrates their workload; this step moves the existing ones and creates the directory.

## Changes

1. Move the existing schemas; point `Config`'s schema paths at the package location.
2. Until cutover, legacy skills still tell the agent to read `reference/schema.json`. Keep those copies, and add a test asserting each is byte-identical to its canonical file, so they cannot drift.
3. Check every schema against `--json-schema` on the pinned CLI. Where structured output rejects a keyword, the worker sends a reduced schema derived mechanically from the canonical one, and `app` still validates against the canonical file. List any such keyword here.

## Acceptance

`Config` reads no schema from `.claude`, the identity test passes, and every canonical schema loads in both `app` and worker images.
