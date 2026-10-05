# Step 6 — Shakedown: ping, web ping and IWWF enrichment

## Goal

Prove the whole path — client, worker, proxy, accounting, alerts — on the smallest workloads before touching anything with lanes.

## Health checks

`agent-ping` runs three jobs:

- `ping` on `agent-no-web`: OAuth and the Anthropic route through `anthropic-egress`;
- `ping` on `agent-web`: the same through `web-egress`;
- `web_ping` on `agent-web`: `WebFetch` of a stable public endpoint you control (for example the `wsdb` domain's `/healthz`), answering with a token found on the page. This is the only check that proves the public-web path; a plain `ping` only reaches Anthropic.

Failure alerts and the all-clear behave as today, naming the failing check.

## IWWF enrichment

It is already prompt-in, JSON-out with every tool denied (`iwwf_enrich.py`), so it moves almost as it is:

1. `PROMPT` becomes `prompts/iwwf_enrich.md`; the item list becomes the job input; `iwwf_enrich.json` becomes its schema.
2. `iwwf_enrich` calls `run_jobs` with one `iwwf_enrich` job instead of `agent.invoke`.
3. Cleanup, the IANA timezone check, failure classification and best-effort behaviour stay in `app`.

Validation is unchanged: submitted keys must be a subset of the supplied keys, unknown fields are rejected, and invalid answers stay non-fatal.

Use this workload to decide between `--append-system-prompt-file` and `--system-prompt-file` for tool-free kinds.

## Rollout

`WSN_REMOTE_KINDS` lists the kinds that go to workers; everything else uses the legacy path. Add `ping`, `web_ping` and `iwwf_enrich`, compare normalized answers on captured fixtures, then run several scheduled days.

## Acceptance

All three checks and IWWF enrichment run only on workers for a week of scheduled runs, with costs in reports, and a deliberately broken token or blocked web route raises the right alert.
