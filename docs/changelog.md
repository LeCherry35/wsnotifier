# Changelog

## Unreleased

## 2026.11.30

First tracked version; earlier history is in git. Same code as 4f30e79.

### Changes

- The schedule's days and times come from `CRON_*` in `.env` (schedule-env).
- LIVE NOW is cleared for a broadcast that reads live with 0 viewers three times (live-audience).

### Deploy

Since 35c84d1:

- Migrations: none
- `.env`: `CRON_*`, optional
- Rebuild: `cron`, `mcp`
- One-off steps: none
