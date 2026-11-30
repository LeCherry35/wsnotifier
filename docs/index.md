# Docs index

| File | What it covers |
| --- | --- |
| `bot.md` | The Telegram chat bot: answers questions over the read-only MCP server, raises alerts, and hosts the stream-review card. |
| `changelog.md` | What changed in each version, and what deploying it takes. |
| `conventions.md` | Version numbers, changelog entries and how to release. |
| `commands.md` | Every `wsnotifier` subcommand, exit codes, agent failures, handoff files and configuration. |
| `deploy.md` | Deploying from a fresh clone to running jobs on a Linux host: `.env`, seeding, MCP, bot, workers, updates, backups. |
| `iwwf.md` | The two IWWF platforms read by Python: the EMS calendar (research) and iwwfed-ea.net (riders, medals). |
| `limitations.md` | Limits of outside APIs and platforms, and what we do about them. |
| `mcp.md` | The read-only MCP server: its tools, configuration and how to run it. |
| `ops.md` | The `ops` service, the one that changes the database on request, and stream review. |
| `pipelines.md` | Diagrams of what runs when and which tables each pipeline writes. |
| `resources.md` | The resource survey (`wsnotifier source`): the platform registry and its contract. |
| `results.md` | Riders and medals from IWWF, CWSA, Rideline and the results agent. |
| `schedule.md` | The cron schedule, why these hours were chosen, and the retry ladder. |
| `skills.md` | What each agent kind is asked to do, plus the two parked skills. |
| `telegram.md` | The channel publisher: posts, chapter comments, what gets stored, limits and formatting. |
| `workers.md` | The agent workers: containers, HTTP API, kinds, checks, deploy and rollback. |
| `notes.md` | Deferred work, and decisions worth keeping in mind. |
| `plan.md` | The current plan and its progress. Local only, gitignored. |
| `humanread/` | The source of truth, verified information only. Human-managed and read-only for AI. |
