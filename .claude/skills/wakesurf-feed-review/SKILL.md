---
name: wakesurf-feed-review
description: Review the last week of the wakesurf Telegram channel for duplicates, drift from the database, and sanity. Emits {"review_passed","cause","issues","comment"}. Use for the headless pass behind `wsnotifier review-feed`.
allowed-tools: Read, Write
---

# Wakesurf feed review

Two absolute paths: the **feed** file (the input) and the **output** path. Read and
write exactly those. You fetch nothing. Write `{"review_passed", "cause", "issues",
"comment"}` (`reference/schema.json`).

<!-- shared:feed_review -->
Input: `posts` = the channel since `since`, oldest first (only the newest are sent;
`posts_left_out` says how many older were not): `text` (links as `label (url)`),
`service` (a Telegram notice), `link_preview` (the card under the text), and where
known `kind`, `status`, `post_day`, `event` (id, name, dates, place). `checks` = where
the channel and the database disagree, or a post is plainly wrong, found exactly;
null when the channel could not be read (`source: database`, `fallback_reason`).
Checks
- Each check becomes an issue with its `cause`, `message_ids` and `event_ids`. Never
  drop one; if it looks harmless, say why in its `note`.
- `drift` is the channel against the database: a post deleted, added by hand, left up
  after it was retired, or reading differently from what was sent.
Duplicates (`duplicate`)
- Two posts or event ids for one competition (by name, translation, transliteration,
  place and dates, even under different ids). Every event id goes in `event_ids`.
- A post updated day by day is not a duplicate. Neither are roundups (weekly,
  monthly) that list events also posted on their own.
Sanity (`other`): anything a reader would trip on
- a day number that does not fit the dates; dates or place disagreeing between posts;
- a finished event still called tentative or upcoming; a garbled place (a city or
  country twice); an empty or broken post; markup or entities shown as text;
- a link whose label does not match where it goes; a card for the wrong thing;
- one stream under two events.
Verdict
- `cause` is the most serious issue's cause: duplicate, then drift, then other.
- Unsure about a judgement of your own: pass. Checks are not judgements.
- `comment`: one or two sentences on what you checked; say so if `checks` is null.
<!-- /shared -->
