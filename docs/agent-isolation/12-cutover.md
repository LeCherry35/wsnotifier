# Step 12 — Cutover and cleanup

## Goal

Remove the legacy agent runtime from `app` entirely, once every workload has passed its gate.

## Cutover

1. Put every kind in `WSN_REMOTE_KINDS`, then remove the flag and the legacy branches.
2. Run the full schedule for at least one weekly cycle.
3. Verify report costs, failure classifications, alerts, retries, crash recovery and operator commands.
4. Confirm `agent_jobs` retention and the worker TTL sweep work.
5. Re-run both proxy negative suites and the tool-surface test on the production host.

## Remove

- Prompt templates, tool lists, `bypassPermissions` handling and the `claude` subprocess path in `agent.py`. Keep `classify()` and the failure kinds, which now read worker results.
- Handoff and findings paths in `Config`, and their cleanup in `_run`.
- `.claude/skills/*`, now replaced by `prompts/`, together with the skill copies of the schemas and the identity test from [step 3](03-relocate-schemas.md). Canonical schemas stay in `wsnotifier/schemas/agents/`.
- `*-agent`, `*-validate` and `--from-output` behaviour, replaced by `agent_jobs` re-merge and re-apply commands.
- Node, npm and the Claude Code CLI from `docker/Dockerfile`, and the `.claude` mount, `claude_home` volume and `CLAUDE_CODE_OAUTH_TOKEN` from `app`.

The `bot` service also builds from `docker/Dockerfile` and needs the CLI. Give it its own image (or a build target) before stripping Claude Code from the `app` image.

## Operations

Commands in `app`: list a run's jobs, show one job's input, result and log, retry a failed lane, re-merge a run from stored results, reconcile jobs left by a crashed run, and cancel a running job.

Document rotation of the Claude OAuth token and both worker tokens (raw in `app`, hash in each worker). Update deploy, schedule, command and pipeline docs.

## Final verification

- Full unit and integration suite, plus `docker compose config` validation.
- Image and dependency scan.
- Network probes and the tool-surface test from both workers.
- Prompt-injection fixtures for every kind.
- Successful scheduled research, live, results, dedupe and review runs, with no handoff files created.

## Rollback

Before cleanup, rollback is per workload via `WSN_REMOTE_KINDS`. After cleanup, it means deploying the previous release. `agent_jobs` is additive, so that is safe.

## Acceptance

`app` contains no agent runtime and no Claude credentials. Every agent has no tools or only web tools, no credentials beyond its OAuth token, and one proxy route.
