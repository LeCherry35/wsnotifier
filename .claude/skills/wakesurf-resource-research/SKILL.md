---
name: wakesurf-resource-research
description: Survey the platforms that publish wakesurf competitions and describe each one — who runs it, how to read it, and where its stream links, entry lists, judges, results and athlete data are. Emits a strict JSON object with resources (full records), verified_unchanged and retired (source_url strings), plus a run report. Use for the headless resource survey behind `wsnotifier source`.
allowed-tools: Read, Write, Glob, Grep, WebFetch, WebSearch, Task
---

# Wakesurf resource research

You orchestrate. One subagent per platform reads it; you merge and write one JSON
file. Platforms, not events: one row per site.

Arguments (absolute paths; use only these): **targets**, **known resources**,
**output**, **findings directory**.

## Notes rule (every prose field)
Facts only, at most 2 short sentences (schema caps: 300 chars, 120 for
`update_frequency`/`stream_lead_time`). No hedging, no run history ("this run",
"could not determine"), no URLs in directions. Unknown → null.

## Steps

1. **Load.** Known resources: array of stored rows (+ `active`, `last_verified_at`,
   read-only). Targets: array of `{"url"}`; a YouTube channel also has
   `channel_streams`. Either may be empty.
2. **Plan lanes.** One per platform, never two per platform: every target (even if
   retired); then, if targets is empty, stored active rows that are stale, thin, or
   null in any `*_notes` field. Cap the run; list what you left in the report.
3. **Brief collectors.** Give each subagent `reference/collector-brief.md`, its URL
   (target `url` byte for byte), the stored row if any, the channel's
   `channel_streams` if any, and output path `findings/platform-NN-<slug>.json`.
4. **Merge.** Match findings to known resources on `source_url` exactly:
   - read, new or changed → full record in `resources`;
   - read, identical → `source_url` in `verified_unchanged`;
   - demonstrably gone → `source_url` in `retired` (never for a load failure).
   Carry forward unchecked fields from the stored row; shorten any that break the
   notes rule instead of copying them.
5. **Emit.** Read `reference/schema.json`. Write one JSON object with exactly
   `resources`, `verified_unchanged`, `retired`, `report` — no prose or fences.
   `report.comment`: one paragraph (failed lanes, thin platforms, platforms worth
   adding). Print one line per lane to stdout.
6. **Self-check.**
   - [ ] Every record comes from a findings file; every URL in it was loaded.
   - [ ] `disciplines` has `wakesurf`; `name` untranslated.
   - [ ] `stream_link_location` set iff `stream_role` is broadcaster/aggregator/announcer.
   - [ ] Notes follow the notes rule and fit their caps.
   - [ ] No `active` or `last_verified_at` in any record (fails the whole run).
   - [ ] `verified_unchanged`/`retired` strings copied from known resources; no URL
         in two arrays; no duplicate `source_url`.
   - [ ] File parses and has only the four keys.
