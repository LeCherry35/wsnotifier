# Changelog

## Unreleased

## 2026.11.30.1

### Changes

- `post-month` edits the roundup that is still the channel's last post; otherwise it posts a new one and unpins the old, which stays. It no longer deletes on schedule (monthly-in-place).
- `review-feed` does not call an older roundup left in the channel a duplicate or a mistake (monthly-in-place).

### Deploy

- Migrations: none
- `.env`: none
- Rebuild: `cron` (the workers are in it)
- One-off steps: retire the 23 Nov roundup deleted by hand, or `review-feed` alerts daily:
  `UPDATE telegram_posts SET status='superseded' WHERE id=137 AND message_id=192;`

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
