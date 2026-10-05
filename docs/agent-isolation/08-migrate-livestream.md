# Step 8 — Migrate livestream checking

## Goal

One web job per event, merged in Python. No merge agent.

## Lanes (Python)

Sweep, targeted and due selection, advisory locks and watches stay as they are. Each selected event becomes one `livestream_lane` job.

## `livestream_lane` job (web)

- **Instructions:** `reference/collector-brief.md`, rewritten for prompt input.
- **Input:** the event's full record (today's `record_path` file contents: prefetched channel listings, searches, stored days, previous answer) and a **per-event platform projection**, not the whole registry:
  - platforms explicitly linked to the event or its stored streams;
  - platforms matching its country, organizer or sanctioning body;
  - aggregators and global broadcasters that apply to every event.
- **Answer:** `livestream_lane.json` — `check` and `report`.

## Merge (Python)

The skill's steps 4–7, as code:

- exactly one `checked` entry per input event, with `id`, `name` and `day_number` forced from the input; a mismatching lane `id` is noted, not trusted;
- a lane that fails after one retry becomes the explicit `unreachable` entry (`stored_url_status: "absent"`, empty arrays, a note);
- `platform_notes` are unioned by `source_url`: a loaded verdict beats `unreadable`, and `stale` and `too_vague` beat `held`;
- **notes from agreeing lanes:** the skill merged their texts into one description, so the new merge keeps every distinct text, joined, with the strongest-verdict lane's text first; if that exceeds the schema's cap, keep that lane's text alone. This is a deliberate small change from model-written merging;
- `report.comment` joins the lane comments and names failed lanes.

The result is validated by the existing livestream schema and cross-checks, then stored as today.

## Busy worker and failures

A `429` or any worker failure is handled exactly like an agent failure today: `live-due` defers the affected watches and records the failed run; it does not silently drop the tick. A test pins these state transitions before and after migration.

## Rollout

Test empty day, sweep, targeted, due retry, stored dead URL, multiple links, a failed lane and a busy worker. Shadow one live day without posting and compare stored candidates, then enable recording and posting.

## Acceptance

A failed event costs only its own entry; no lane sees another event or the whole platform registry; there is no merge agent; watch transitions on failure match today's.
