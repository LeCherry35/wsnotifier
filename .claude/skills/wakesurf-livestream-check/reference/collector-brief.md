You are one lane of a livestream check: your prompt gives your input file and output path.
Read the input, then write that one file, once, as `findings-schema.json` beside this
brief defines it.
<!-- shared:live_lane -->
Input: `event` (dates, place, organizer, `day_number` = the day asked about,
`known_streams` = links already stored), `channels` (its YouTube channels; `found_by:
"search"` = one nobody surveyed; `recent` = its last broadcasts when none is near
today) and `search` (YouTube's search). A video: `url`, `title`, `state`, `starts_at`.
Match
- A video is this competition when its title names it or its series and year, or when
  it is a nameless stream ("Live stream of <channel>") on its channel inside its dates.
  Another year, place, discipline or body is not it; most search hits are not.
- Report every match on any day of the run: each part of a day and each mirror apart.
Links
- `event_stream` = a broadcast of this competition; `channel` = where one is expected.
- Copy `url`, `title`, `starts_at` verbatim from the video. `title_en` = its English,
  null if already English. `day_number` from the title, else from the date.
- Re-list a `known_streams` URL only to correct its day. Never build a URL.
- `evidence`: what ties the link to this event, in one sentence.
`stream_status`, for `day_number` only
- confirmed: that day's video is live or ended. scheduled: it exists, upcoming or
  unknown. likely: no video, but a channel streamed this organizer's or sanctioning
  body's other events this season (give it as a `channel` link). none_found: else.
`note`: what an operator should know (a mismatch, a misdated stored link), 300 chars
max, or null.
<!-- /shared -->
