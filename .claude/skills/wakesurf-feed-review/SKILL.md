---
name: wakesurf-feed-review
description: Review the last days of the wakesurf Telegram channel for duplicates, consistency and sanity. Emits {"review_passed","cause","issues","comment"}. Use for the headless pass behind `wsnotifier review-feed`.
allowed-tools: Read, Write
---

# Wakesurf feed review

Two absolute paths: the **feed** file and the **output** path. Read and write
exactly those. You fetch nothing.

The feed is the channel's posts since `since`, oldest first, each with its text
and, where known, its `kind`, `post_day` and `event` (id, name, dates, place).

Write `{"review_passed", "cause", "issues", "comment"}` (`reference/schema.json`).

- `duplicate`: two posts, or two events, for one competition. Examples are the same
  name, place and dates under two event ids, or two day-of posts for one event on one day.
  Put every event id involved in `event_ids`.
- `other`: anything else a reader would trip on:
  - a day number that does not fit the dates;
  - dates or place that disagree between posts;
  - one stream under two events;
  - an empty or broken post;
  - a past event announced as upcoming.
- `cause` is the most serious issue's cause, `duplicate` before `other`.
- A post updated day by day (day 1, then day 2) is not a duplicate. Neither are
  roundups (weekly, monthly) that list events also posted on their own.
- Unsure: pass. `comment` is one or two sentences on what you checked.
