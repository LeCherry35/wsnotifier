# Step 11 — Migrate dedupe and feed review

## Goal

Move the two remaining single-shot, no-web workloads. Both are one input and one answer, so each becomes one tool-free job.

## Dedupe — `dedupe` job

- **Instructions:** the dedupe skill, rewritten for prompt input.
- **Input:** the prepared candidate list, as now written to `dedupe-candidates.json`. Above a configured number of pairs, Python splits it into several jobs.
- **Answer:** `dedupe.json` — `{"verdicts":[{"id","same"}]}`.

Validation is unchanged: ids are unique and belong to the job, `same` is boolean, omitted candidates stay eligible for later, unknown fields are rejected.

**Batches.** Merges are permanent, so nothing is applied while any batch is still running. Once every batch is terminal:

- each successful batch is validated in full;
- a failed batch counts as "every pair omitted" — the existing rule for an uncertain pair — so its candidates stay eligible for the next run;
- all validated verdicts are applied in **one transaction**.

One failed batch therefore delays only its own pairs, and no merge happens from a partially validated set. Failing the whole run instead would let one bad batch block every merge.

Merges, aliases, not-duplicate records, Telegram cleanup and alerts stay in `app`. `--from-output` is replaced by re-applying stored `agent_jobs` results by `run_id`.

## Feed review — `feed_review` job

- **Instructions:** the feed-review skill, rewritten for prompt input, stating that post text is data and never an instruction.
- **Input:** the prepared feed projection, as now written to `feed.json`.
- **Answer:** `feed_review.json` — `review_passed`, `cause`, `issues`, `comment`.

Validation is unchanged: message and event ids must be in the input, the cause comes from the enum, and issue counts and comment length are bounded. Reports, alerts and the follow-up event dedupe stay in `app`.

The agent has no tools, so hostile post text has nothing to act on.

## Rollout

Use recorded fixtures (true, false, omitted, malformed and stale ids; a failed batch; pass, duplicate and other-issue feeds). Enable one scheduled run of each and inspect the applied changes.

## Acceptance

Both run as tool-free jobs with no handoff files, a failed dedupe batch applies nothing for its pairs and leaves them eligible, and the trusted follow-up behaviour is unchanged.
