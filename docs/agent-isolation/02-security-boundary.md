# Step 2 — Security boundary and CLI version

## Goal

Write down the boundaries, and fix the Claude Code version and flags they rely on, before building the worker.

## CLI version and restriction mechanism

The whole design rests on one control: an exact, verified tool surface per job.

- Raise the pinned Claude Code version from `2.1.241` to one that has `--restricted`, `--tools`, `--json-schema` and `--append-system-prompt-file`. A local `2.1.289` has all four; the review that prompted this cites `2.1.248` as the first with `--restricted`. Confirm against the changelog and pin one exact version.
- No-web jobs: `--restricted --tools ""`. Web jobs: `--restricted --tools "WebFetch,WebSearch"` plus `--allowedTools "WebFetch,WebSearch"`, so nothing waits on a prompt.
- Always `--strict-mcp-config` with an empty server list.
- The tool-surface test from [step 1](01-immediate-hardening.md) is the release gate for every CLI upgrade. If the pinned version cannot produce exactly these surfaces, the worker is not built on a fallback.

## Decisions

- `app` is trusted and is the only component that touches the database, Telegram or files.
- Each worker has its own token (`WSN_WORKER_NO_WEB_TOKEN`, `WSN_WORKER_WEB_TOKEN`). `app` holds the raw tokens; a worker receives only the SHA-256 of its own and compares in constant time.
- Supervisor and Claude run under one non-root UID; with `cap_drop: [ALL]` a second UID is not available, and the hashed token makes it unnecessary. The child environment holds the OAuth token, proxy settings and the job's own directories, nothing else.
- Every job has its own `HOME`, `CLAUDE_CONFIG_DIR`, working directory and session directory, removed at the job's TTL.
- Static instructions go in the system prompt; job input, which may carry page-derived text, goes on stdin as the user prompt.
- Containers, networks and the absence of credentials are the primary controls. Claude tool restrictions are the second layer.
- `wsdb`, `caddy` and `bot` remain separate and unchanged.

## Work

1. Write a threat matrix covering prompt injection, tool escape, credential exposure, SSRF, cross-job leakage, data poisoning, stale results, orphaned and repeated paid calls. Name an enforcement layer for each.
2. List service-to-service flows and deny every unlisted one.
3. List the environment for each service and for the Claude child.
4. Set resource limits, per-kind timeouts, worker concurrency, maximum input and result sizes, and job TTL.
5. Set retention for `agent_jobs` rows, worker job state and job logs.
6. Pin the Claude Code, proxy and base-image versions.

## Residual risk to record

Isolation stops an injected page from *doing* anything. It does not stop it from *saying* something false: a fake stream link or a fake event can pass the structural checks and get published. The matrix should name the existing mitigations — evidence URLs must appear in pages the lane loaded, source authority, cross-input checks — and accept the remaining risk explicitly.

The proxies see destinations, not content (no TLS interception). Response size is bounded by `WebFetch`'s own limits, the job timeout and the model context, not by the proxy. `WebSearch` runs on Anthropic's side and never passes through `web-egress`.

## Acceptance

- One CLI version is pinned and passes the tool-surface test for both job profiles.
- Every threat has an enforcement layer or an explicit acceptance.
- Every service and the Claude child have an explicit environment allowlist.
- Compose defines no implicit default-network access for agent containers.
