# Step 1 — Immediate hardening of the legacy invocation

## Goal

Close the worst of today's exposure in `wsnotifier/agent.py` within days, before any new service exists. Everything here is thrown away at cutover.

## Today

`_command` passes `--permission-mode bypassPermissions`. `--allowedTools` only pre-approves the tools it lists, so every built-in, including the shell, is available. `invoke` copies the whole `app` environment into the child, including `TELEGRAM_BOT_TOKEN` and the read-write `DATABASE_URL`, and the container can reach `db:5432`.

## Tool surface — one mechanism, chosen now

Legacy workloads still need `Read`, `Write`, `Skill`, subagents and, for research, the web tools.

- **Preferred:** raise the pinned CLI (`docker/Dockerfile`, currently `2.1.241`) to the version chosen in [step 2](02-security-boundary.md), and pass `--restricted --tools "<exact list per workload>"`. `--tools` removes every built-in it does not name.
- **If the upgrade cannot ship first:** copy the deny-list strategy that `bot.py` already proved (`DISALLOWED_TOOLS`): name every built-in the workload does not use, **`ToolSearch` and `Monitor` above all** — `bot.py` documents how a short list let a shell command through.

Either way, the tool-surface test below decides, not the flag's documentation.

## Changes

1. **Remove `bypassPermissions`.** Pre-approve the workload's tools with `--allowedTools`; a bare `WebFetch` rule allows every domain, which is what bypass was used for. Limit `Read` to the skills directory and `/work`, and `Write` to `/work`.
2. **Fix the tool surface** as above.
3. **Deny reads of process state and config:** `Read` on `/proc/**`, `/home/wsn/.claude/**` and the rest of `/app`. The Python parent's `/proc/<pid>/environ` is readable by the same user and still holds every secret.
4. **Pass the child an allowlisted environment**, not `os.environ.copy()`: `PATH`, `HOME`, `LANG`, `TZ`, `CLAUDE_CODE_OAUTH_TOKEN` and `CLAUDE_CODE_SUBAGENT_MODEL`.
5. **Disable MCP and claude.ai connectors:** `--strict-mcp-config` with an empty server list, so the subscription token cannot load account connectors such as Gmail or Drive into a run.
6. **Check subagents.** A `Task` collector must not regain a tool its parent lacks.

If `--restricted` is used, it also ignores user, project and local settings files. Confirm that skills still load and that `.claude/settings.local.json` is no longer needed by any workload.

## Tests

- **Tool-surface test:** run each workload's exact command with `--output-format stream-json` against a trivial prompt and assert the `tools` and `mcp_servers` lists in the `system/init` event. This runs again after every CLI upgrade.
- Unit tests assert the exact command line and child environment for every workload.
- A dev run of each workload (dev Telegram channel) produces the same output as before.
- A fixture prompt asking the agent to run a shell command, read `/proc/self/environ` or `/proc/1/environ`, or write outside `/work` is refused.

## Acceptance

No legacy invocation uses `bypassPermissions`, has a shell or `ToolSearch`, can read the parent's environment, or receives a Telegram or database credential.
