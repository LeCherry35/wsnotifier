# Collector brief

You describe **one platform** and write **one file** (your output path). Nothing else.
Do not survey a substitute if yours is dead.

## Steps

1. **Open** the assigned URL. From a landing page follow at most two links to the
   calendar/listing.
2. **Open 2–3 past event pages** from this season.
3. **Answer, from those pages** (directions: page, section, label in the site's
   language; not URLs):
   - `stream_link_location`: where a stream link appears; what the page shows when
     none. Follow one stream link once: platform, free?, recording kept?
   - `participants_url_notes`: where the entry/start list is.
   - `judges_url_notes`: where the judging panel is.
   - `results_url_notes`: where results are, format (HTML table / PDF / image /
     article), how soon after the event.
   - `athletes_url_notes`: which rider data exists (name, country, club, birth year,
     gender, division, place, score) and where (start list, results, profiles,
     rankings); HTML, JS-rendered or PDF.
4. **Fill the rest** of the record per `schema.json`. Read it before writing.
5. **Write** the output file.

## Notes rule
Facts only, at most 2 short sentences (≤300 chars). No hedging, no run history, no
URLs in directions. Unknown → null. `stream_role: none` = you looked, nothing;
`unknown` = you could not look.

## Cases
- **Stored row given**: re-check each field; copy forward what you cannot re-check,
  shortened to the notes rule. `source_url` stays byte-identical.
- **YouTube channel** (`channel_streams` given; you cannot fetch its tabs): use the
  listing. `resource_type: streaming_channel`, `stream_role: broadcaster`,
  `fetch_method: prefetch`; `stream_link_location` = how broadcasts are titled and
  which tab. Entry/judges/results/athletes notes null.
- **Feed/API**: confirm it returns events; put it in `feed_url`.
- **Won't load** (max 2 tries): still a record. `access: blocked`, `access_notes` =
  what you got (status, bot wall, login, empty JS shell), `fetch_method: prefetch`
  (or `manual`), stream fields `unknown`/null.
- **Operator notes**: context, not evidence. Verify first-hand.

## Output file

```json
{
  "assignment": "<platform name>",
  "status": "ok | unreachable | not_wakesurf | dead",
  "pages_checked": ["<every URL requested, failures too>"],
  "record": { "...one $defs/resource record, or null..." },
  "report": "<what you found and what would not load>"
}
```

`ok` = you identified the platform (a blocked one included) and wrote a record.
`unreachable` = cannot tell what it is. `not_wakesurf` / `dead` = loaded, and it is
that. `record` is null unless `ok`.

## Before writing
- [ ] Every field seen, copied forward, or null; every URL loaded this run.
- [ ] `disciplines` has `wakesurf` (else `not_wakesurf`).
- [ ] Notes follow the notes rule.
