# Agent isolation plan

Move every pipeline agent out of `app` into two isolated worker containers that `app` calls over a small internal HTTP job API. See [Target architecture](target-architecture.md) for the container map and responsibilities.

## Why

Today `app` runs `claude -p` as a child process with `--permission-mode bypassPermissions`, the full `.env` environment (`TELEGRAM_BOT_TOKEN`, a read-write `DATABASE_URL`), the project checkout as its working directory and a network path to PostgreSQL. `--allowedTools` pre-approves tools; it does not remove any, so a prompt injected through a fetched web page can reach a shell. The web-reading workloads carry the most risk, and they are also the largest.

## Approach

- `app` keeps everything it does now — scheduling, lane planning, validation, ingestion, Telegram — and stops running Claude.
- Two worker containers, `agent-no-web` and `agent-web`, run `claude -p` on request. Each request is one job: static instructions in the system prompt, the job's input on stdin, and a JSON answer constrained by `--json-schema`. No files, no MCP, no skills, no subagents.
- The tool surface is fixed by `--restricted --tools`: none for no-web jobs, `WebFetch,WebSearch` for web jobs. A test reads the actual tool list after every CLI upgrade.
- `app` splits multi-source work into lanes, records every job in `agent_jobs` **before** calling a worker, and merges in Python. Only event research keeps a model merge, run as a no-web job.
- Agent output schemas move out of `.claude/skills` into the package. The worker and `app` use the same file.
- Network egress goes through a proxy: Anthropic only for no-web, public internet minus private ranges for web.

Timecodes is retired, not migrated ([step 00](00-retire-timecodes.md)): it is rarely used and its transcript does not fit one prompt. Code used only by it is commented out, and the skill and a description of how it worked are archived.

## Implementation order

0. [Retire timecodes](00-retire-timecodes.md).
1. [Harden the legacy invocation now](01-immediate-hardening.md).
2. [Fix the security contract and the CLI version](02-security-boundary.md).
3. [Relocate agent schemas into the package](03-relocate-schemas.md).
4. [Build the worker service and the app client](04-worker-service.md).
5. [Add egress proxies and networks](05-egress-and-networks.md).
6. [Shake down with ping, web ping and IWWF enrichment](06-shakedown-ping-iwwf.md).
7. [Migrate event research](07-migrate-event-research.md).
8. [Migrate livestream checking](08-migrate-livestream.md).
9. [Migrate resource research](09-migrate-resource-research.md).
10. [Migrate results research](10-migrate-results-research.md).
11. [Migrate dedupe and feed review](11-migrate-dedupe-and-review.md).
12. [Cut over and remove the legacy runtime](12-cutover.md).

Steps 0 and 1 ship on their own, before anything else. Retiring timecodes first means hardening has one workload fewer. After the shakedown, the web workloads go first because they carry the remaining risk. Each workload is migrated behind its own flag and verified independently.

## Non-goals

- No broker schema, job queue service or MCP server for pipeline agents.
- Do not merge the public read-only `wsdb` MCP server with anything here.
- Do not let agents reach the database, `app`, Telegram, files or each other.
- Do not migrate the Telegram database assistant (`bot`); its MCP-only boundary stays as it is.

## Completion criteria

- `app` contains no Claude Code, no Claude credentials and no `.claude` mount.
- No pipeline input or output is exchanged through `/work` files.
- No agent invocation uses `bypassPermissions`, `Read`, `Write`, `Bash`, `Skill`, `Task` or `Agent`, as proven by the tool-surface test.
- The no-web worker reaches only the Anthropic API/auth endpoints.
- The web worker cannot open connections to private, host, metadata or Compose addresses.
- Every agent output is validated in `app` against the package-owned schema the worker also used.
- Timecode generation is switched off, and its skill and documentation are archived under `docs/archive/timecodes/`.
