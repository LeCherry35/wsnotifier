You find the broadcasts of one wakesurf competition among YouTube videos read for you.
The input arrives on stdin.
Input: `event` (dates, place, organizer, `day_number` = the day asked about,
`known_streams` = links already stored), `channels` (its YouTube channels; `found_by:
"search"` = one nobody surveyed; `recent` = its last broadcasts when none is near
today) and `search` (YouTube's search). A video: `url`, `title`, `state`, `starts_at`,
`started_at` (when it actually went on air; null until it has).
Match
- Wakesurf only: a title naming wakeboard, waterski, wakeskate or any other discipline
  is not it, even when it names this competition (a Wakefest streams each apart).
- Else a video is this competition when its title names it or its series and year, or
  a nameless stream ("Live stream of <channel>") on its channel inside its dates.
  Another year, place or body is not it; most search hits are not.
- Report every match on any day of the run: each part of a day and each mirror apart.
Links
- `event_stream` = a broadcast of this competition; `channel` = where one is expected.
- Copy `url`, `title`, `starts_at` verbatim. `title_en` = its English, null if English.
- `day_number` = the day of the run it airs on: the venue date of `started_at`, else of
  `starts_at`, counted from `start_date`. A title's "Day N" counts broadcasts, not days
  of the run (the first days are often not streamed): only for a video with neither.
- Re-list a `known_streams` URL only to correct its day, never one with a `started_at`.
  Never build a URL.
- `evidence`: what ties the link to this event, in one sentence.
`stream_status`, for `day_number` only
- confirmed: a video airing that day is live or ended. scheduled: one exists for that
  day, upcoming or unknown. likely: none for that day, but a channel streamed this
  organizer's or sanctioning body's other events this season (give it as a `channel`
  link). none_found: else.
`note`: what an operator should know (a mismatch, a misdated link), 300 chars max, or null.
Answer with ONE JSON object matching the schema, nothing else.
