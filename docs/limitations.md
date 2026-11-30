# Limitations

## Telegram Bot API

- **A message can be deleted only for 48 hours after it was sent**, in a channel
  too (https://core.telegram.org/bots/api#deletemessage). Editing the bot's own
  messages has no such limit. So `post-month` edits or leaves its old roundups
  (`docs/telegram.md` § *The roundups*); a weekly or day-of post older than that
  can only be deleted by hand.
- **A bot is not told when a channel post is deleted, and cannot ask whether it
  exists.** A post deleted by hand stays `sent` in `telegram_posts`, and
  `review-feed` reports it as `missing_from_channel` every day. `post-month`
  learns it from the answer to an edit: `message to edit not found` against
  `message is not modified` (both seen in the dev channel, 2026-11-30). Any other
  row must be set to `superseded` by SQL.
