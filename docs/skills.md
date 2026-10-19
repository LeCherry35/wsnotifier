# Agent briefs

What each agent is asked to do. Every scheduled one is a worker kind
(`docs/workers.md`): Python writes the input, one `claude -p` on a worker
answers one JSON object, Python validates it and does the rest. Each kind's
`wsnotifier/agents/<kind>/prompt.md` is the brief and `schema.json` the
contract. The two parked pipelines are still skills in `.claude/skills/`, run
only where the CLI is installed (`docs/workers.md` § *Parked*).

| Brief | Run by | Input | Answer |
| --- | --- | --- | --- |
| `event_lane`, `event_merge` | `research` | an assignment; then every lane's findings and the known events | `findings/<lane>.json`, `merge.json` (Python assembles `research-output.json`) |
| `live_lane` | `live`, `live-due` | one `live-events/*.json` record | `live-findings/*.json` (Python assembles `livestream-output.json`) |
| `results_lane` | `results` | one `results-events.json` entry | `results-findings/*.json` (Python assembles `results-output.json`) |
| `dedupe` | `dedupe` | `dedupe-candidates.json` | `dedupe-output.json` |
| `feed_review` | `review-feed` | `feed.json` | `review-output.json` |
| `wsdb_audit` | `wsdb-audit` | `{sportsman_id, today}`; reads wsdb over MCP | `audit-output.json` |
| `prefetch_enrich` | `research` (IWWF, CWSA) | the events to enrich | four fields per event (`docs/iwwf.md`) |
| skill `wakesurf-resource-research` | `source` (parked) | `resource-targets.json`, `known-resources.json` | `resource-output.json` |
| skill `wakesurf-timecodes` | `timecodes` (parked) | `transcript.txt`, `entrants.json` | `timecodes-output.json` |

Common rules:

- The export decides the workload; an agent may not add to it, and has no clock
  or database (except `wsdb_audit`, which reads wsdb over MCP).
- The answer is one JSON object, no prose.
- The answer is validated against the schema, then cross-checked against the
  inputs. A worker gives an invalid answer one repair turn, with no tools.
- Research, livestream and results run one lane per source or event, in
  parallel. Research merges them with one more job that only judges; for
  livestream and results Python assembles the lanes' answers.
- The parked skills take positional absolute paths (`agent._agent_path`). Test
  fixtures are named `*.sample.json`, so no same-named file can be picked up by
  mistake.

## Research: `event_lane` and `event_merge`

Finds upcoming wakesurf competitions: one collector per lane, then a merge that
only judges. It writes `merge.json` (`reference/merge-schema.json`): groups of
candidates that are one competition, the stored id each matches, the fields that
materially changed, the fields the source dropped. `research_merge.assemble`
builds `new_events`, `changed_events`, `verified_unchanged` and `report` from it
and the findings; no agent writes the research contract.

The rules live in the two briefs (`wsnotifier/agents/event_lane/prompt.md`,
`event_merge/prompt.md`); `tests/test_package_data.py` keeps them within their
line budgets.

- **Wakesurf only**: not wakeboard, wakeskate, waterski, kneeboard or foil. A
  multi-discipline event counts only if the source names a wakesurf division,
  and `categories` then holds only that division.
- `towboats`: maker plus model, `[]` when none is named or "To Be Advised".
- No stream URLs or start times. Those belong to a day of a run and are the
  livestream check's (`event_streams`).
- Ingest guards on `changed_events`: `docs/commands.md` § *Research*.

## Livestream: `live_lane`

For each event running today: which of the YouTube videos Python read for it are
its broadcasts. One lane per event (`wsnotifier/agents/live_lane/prompt.md`), no
tools: the lanes judge, they fetch
nothing. `livestream.assemble` builds `livestream-output.json` from the lanes'
files.

**What a lane is handed** (`livestream.lane_input`): the event (dates, place,
organizer, `day_number`, `known_streams`), its channels' videos near today (or
their last three as `recent`), and the search hits not already under a channel.
Every stored stream so far came from YouTube, so Python reads only YouTube
(`docs/commands.md` § *live-export*); a lane needs nothing the web could add.

**One day asked, every day reported.** `stream_status` answers for `day_number`.
`links` holds every broadcast of the competition on any day, each with its own
`day_number`, `starts_at`, and `title` (verbatim, what the post prints) with
`title_en`. Each part of a day and each mirror is its own link. A lane's
`day_number` is a last resort: Python files a link by the video's own times
first (`docs/commands.md` § *stream-times*).

**`stream_status`**:

| | |
| --- | --- |
| `confirmed` | that day's video is live or ended |
| `scheduled` | that day's video exists, upcoming or unknown |
| `likely` | no video, but a channel in the input streamed this organizer's or body's other events this season; carries that `channel` link |
| `none_found` | nothing; also Python's answer when YouTube named no candidate, with no lane |
| `unreachable` | Python's: the lane failed, or nothing on YouTube could be read |

**Checks** (`wsnotifier/livestream.py`): the lane's answer against
`live_lane/schema.json`; the assembled file against `agents/livestream/schema.json`,
one entry per exported event (`id_errors`), each with its event's `day_number`
(`day_errors`). A link's own day is not checked: every `event_stream` link is
filed by `render.link_day` and stored whatever the status
(`streams.record_check`). The run summary notes each off-day link. A link whose
URL the lane was not handed is dropped (`livestream.handed_links`); a
`confirmed` or `scheduled` left with no `event_stream` link falls back to
`likely` (a channel link left) or `none_found`, and so does one whose links are
all filed under other days (`livestream.settle`).

## Resource survey (parked skill `wakesurf-resource-research`)

Describes the platforms that publish competitions. Returns `resources` (full
records), `verified_unchanged` and `retired` (`source_url` strings), `report`.
One lane per platform.

- `stream_link_location` is the field the table exists for, and is required
  for a `broadcaster`, `aggregator` or `announcer` row (the database enforces it).
- A 403 or login wall is still an opened platform: record `access: blocked` and
  how to get past it. `stream_role: none` means read and nothing found;
  `unknown` means nobody could tell.
- A YouTube channel is `resource_type: streaming_channel`, `fetch_method:
  prefetch`, its listing arriving in `channel_streams`. Its
  `stream_link_location` describes how the channel titles competition
  broadcasts.
- The upsert replaces every skill-facing field, so a record must carry forward
  what it did not re-check (`docs/resources.md`).
- `results_url_notes` / `athletes_url_notes`: where results are and what rider
  data exists. All notes are brief facts, capped in the schema.

## Timecodes (parked skill `wakesurf-timecodes`)

Where each division, round and ceremony starts in one broadcast. Returns
`segments` (`offset_seconds`, `label`, `kind`, optional `rider`) and `report`.

- Not an orchestrator and no network: `Read,Write,Skill`. Both inputs are
  written by `cmd_timecodes`: captions from `transcripts/` or `transcript.py`,
  entrants from `iwwfea.entrants`.
- Its one judgement: which of a commentator's many mentions of a division is the
  point where it starts.
- `rider` comes from the entrants file or is null, never guessed from captions.
- `kind` is `division`, `round`, `ceremony` or `other`. Everything except
  `round` is posted.
- `segments: []` is a valid answer.

## Dedupe: `dedupe`

`same` true or false per candidate pair (two riders, two places, two events, or
a team and a place), nothing else. An omitted pair is asked again next run.
Python picks the row to keep, merges and writes aliases (`docs/iwwf.md` §
*Duplicates and aliases*). No tools.

## Results: `results_lane`

One lane per finished event, nothing else: each follows the platform's
`results_url_notes` / `athletes_url_notes`, else searches, and writes one
findings file (`results_lane/schema.json`). `results.assemble` builds
`results-output.json` from them. Names in Latin script as printed, and no
guessed birth year, gender or club city, so `dedupe` can pair them
(`docs/results.md`). The brief: `wsnotifier/agents/results_lane/prompt.md`.

## Feed review: `feed_review`

Reads the channel's last week, at most its newest 30 posts (`feed.json`: each post's text, card and
notice flag, plus its kind, status, day and event where known) and `checks`,
the exact disagreements `feed.checks` found between the channel and
`telegram_posts`. It answers `review_passed`, and when that is false a `cause`
(`duplicate`, `drift` or `other`) and the `issues` behind it. Every check
becomes an issue, and `feed.enforce` adds any it leaves out. A `duplicate`
issue names the event ids, so `review-feed` can hand them to the event dedupe.
On its own judgements, when unsure it passes. No tools. The brief:
`wsnotifier/agents/feed_review/prompt.md`.

## wsdb audit: `wsdb_audit`

Gets one rider id and reads wsdb itself, through the read-only MCP server and
nothing else. It writes a 3-5 sentence `bio` from stored facts, names the
`similar` rider with a reason, and lists each row that read wrong as an issue
(`wrong`, `inconsistent`, `duplicate`, `missing`, `misleading_tool`), with
table, ids and a note. `rows_read` 0 (wsdb unreachable) fails the run; `app`
checks every id it names. The brief: `wsnotifier/agents/wsdb_audit/prompt.md`.
