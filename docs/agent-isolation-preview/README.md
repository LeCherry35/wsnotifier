# Agent isolation preview: dedupe on a worker

A pilot of the worker architecture with one pipeline: `wsnotifier dedupe`. The goal is to learn how the architecture behaves in practice — its moving parts, failure modes and operating cost — before deciding what to do with the other pipelines.

[`../agent-isolation/plan.md`](../agent-isolation/plan.md) describes the long-range target. This preview builds the smallest slice of it that works end to end, and nothing more.

## Why dedupe

- **No tools, one answer.** One input (candidate pairs) and one answer (`{"verdicts": [...]}`). The agent fetches nothing.
- **One call site.** `_dedupe` in `wsnotifier/cli.py` is the only place the dedupe agent is invoked. Both `wsnotifier dedupe` and the follow-up from `wsnotifier review-feed` go through it, so both triggers are covered by one change.
- **One report row, either way.** Dedupe's `kind='dedupe'` row is opened and closed in `_dedupe`, around the call, from the common `AgentResult`, so the worker needs no accounting of its own.
- **Small contract.** A 31-line skill and a 20-line schema.
- **One test seam.** `tests/test_dedupe.py` already fakes the agent in one place (`_agent`, monkeypatching `run_dedupe_agent`).

## Scope

In scope:

- a worker service (`wsnotifier-worker`) that runs one tool-free `claude -p` per job;
- a worker container, an Anthropic-only egress proxy and an internal network;
- an `app`-side client and a flag (`WSN_DEDUPE_VIA_WORKER`) that switches `_dedupe` between the legacy agent and the worker;
- the dedupe prompt and schema moved into the package, so worker and `app` share one schema.

Out of scope:

- every other pipeline, and timecodes;
- `agent_jobs`, run ids and multi-job accounting — `app` keeps its own files, `dedupe-candidates.json` and `dedupe-output.json`, exactly as today;
- the web worker and its SSRF-resistant proxy;
- hardening the legacy invocation;
- removing Claude Code from `app` — the legacy path stays for every other pipeline and as the dedupe fallback.

## Steps

1. [Worker service](01-worker-service.md) — the HTTP service and how it runs Claude.
2. [Infrastructure](02-infrastructure.md) — image, compose services, networks, environment.
3. [Dedupe migration](03-dedupe-migration.md) — package-owned prompt and schema, the `app` client, the `_dedupe` switch.
4. [Verification and rollout](04-verification.md) — tests, probes, local run, production rollout.

[Architecture](architecture.md) shows the containers and one run end to end.

## What the pilot should answer

Before choosing the next pipeline, write down what was learned about:

- **Latency and cost** of a worker run against the legacy run on the same candidates.
- **Verdict quality** with the brief in the system prompt and the input on stdin, instead of a skill reading files.
- **`--json-schema`:** whether structured output holds, and how often the repair turn is needed.
- **Failures:** how worker, proxy and token failures surface in logs and alerts, and whether the hints are enough to act on.
- **Operations:** the cost of the extra containers, the second CLI pin, the token and its hash, and the logs split across two containers.
- **Local development:** running the worker on the Windows host next to the CLI.
- **Gaps:** what the in-memory job state, a single slot and no `agent_jobs` cost in practice.

## Findings log

Fill this in during the pilot: date, observation, consequence for the full plan.

| Date | Observation | Consequence |
|---|---|---|
| | | |

## Done when

- The scheduled Monday `dedupe` and at least one `review-feed`-triggered dedupe have run through the worker for several weeks without a regression.
- Unsetting `WSN_DEDUPE_VIA_WORKER` returns to the legacy path immediately, and this has been tried once.
- The findings log answers every question above, and the next pipeline (or a change to the full plan) has been chosen from it.
