# Skills

The six pipeline skills in `.claude/skills/`. Each is one headless `claude -p`
call: Python writes the inputs, the skill writes one JSON file, Python validates
it and does the rest. Each `SKILL.md` is the prompt; each
`reference/schema.json` is the contract.

| Skill | Run by | Reads | Writes |
| --- | --- | --- | --- |
| `wakesurf-event-research` | `research` | `registry.json`, `known-events.json`, `iwwf-covered.json` | `merge.json` (Python assembles `research-output.json`) |
| `wakesurf-livestream-check` | `live`, `live-due` | `todays-events.json` (index), `live-events/*.json`, `platforms.json` | `livestream-output.json` |
| `wakesurf-resource-research` | `source` | `resource-targets.json`, `known-resources.json` | `resource-output.json` |
| `wakesurf-timecodes` | `timecodes` | `transcript.txt`, `entrants.json` | `timecodes-output.json` |
| `wakesurf-dedupe` | `dedupe` | `dedupe-candidates.json` | `dedupe-output.json` |
| `wakesurf-results-research` | `results` | `results-events.json` | `results-findings/*.json` (Python assembles `results-output.json`) |
| `wakesurf-feed-review` | `review-feed` | `feed.json` | `review-output.json` |

Common rules:

- Arguments are positional absolute paths (`agent._agent_path`). Test fixtures
  are named `*.sample.json`, so no same-named file can be picked up by mistake.
- The export decides the workload; a skill may not add to it, and has no clock
  or database.
- The output is one JSON object, no prose. The stdout summary is only logged.
- Output is validated against the schema, then cross-checked against the
  inputs. Any failure ends the run.
- Research, livestream, resource and results are orchestrators: one collector
  subagent per lane, merged by the orchestrator, which fetches nothing itself
  (`docs/commands.md` § *The agent invocation*). Results has no merge: Python
  assembles its lanes' files.

## `wakesurf-event-research`

Finds upcoming wakesurf competitions: one collector per lane, then a merge that
only judges. It writes `merge.json` (`reference/merge-schema.json`): groups of
candidates that are one competition, the stored id each matches, the fields that
materially changed, the fields the source dropped. `research_merge.assemble`
builds `new_events`, `changed_events`, `verified_unchanged` and `report` from it
and the findings; no agent writes the research contract.

The rules live once, in the two shared blocks the worker prompts carry too
(`wsnotifier/agents/event_lane/prompt.md`, `event_merge/prompt.md`);
`tests/test_package_data.py` keeps them identical and within their line budgets.

- **Wakesurf only**: not wakeboard, wakeskate, waterski, kneeboard or foil. A
  multi-discipline event counts only if the source names a wakesurf division,
  and `categories` then holds only that division.
- `towboats`: maker plus model, `[]` when none is named or "To Be Advised".
- No stream URLs or start times. Those belong to a day of a run and are the
  livestream check's (`event_streams`).
- Ingest guards on `changed_events`: `docs/commands.md` § *Research*.

## `wakesurf-livestream-check`

For each event handed over: is it streamed, and where. Returns `checked` (one
entry per event) and `report`. One lane per event; a lane that writes nothing is
re-run once, then filed `unreachable`.

**One day asked, every day reported.** Each event arrives with `day_number`,
`stream_day`, `total_days` and `known_streams` (all stored days), and each entry
echoes `day_number`. `stream_status` answers for that day. `links` holds every
broadcast found, on any day and platform, each with its own `day_number`,
`starts_at`, and `title` (verbatim, what the post prints as the link) with
`title_en` (its English, or null). A day mirrored on Facebook is two links; a
feed that restarted three times is four.

**The ladder**, cheapest first, stopping once the day is answered but still
reporting everything seen:

1. this day's stored URL (`known_streams`);
2. the registry's channels, prefetched into `channel_streams`;
3. YouTube search, prefetched into `youtube_search`;
4. the platform's written directions (`platforms.json`: `stream_link_location`,
   `stream_lead_time`);
5. for a channel not given: its RSS feed
   (`feeds/videos.xml?channel_id=`, keyed on the `channel_id` handed over), then
   `/@handle/live`;
6. the open web (Facebook, VK, Twitch…), last and capped.

Rungs 2 and 3 are fetched by Python because the pages are built in JavaScript
and the agent's fetcher cannot read them; the feed at rung 5 is static XML, which
is why a collector may read that one itself. `ems.iwwf.sport` pages arrive as
`source_text` for the same reason (it refuses the agent), and its competition
pages carry no stream section at all, so they are read for the organizer and
federation names only.

Every `confirmed` this pipeline has produced came off rung 2 or 3, so the
fetches go there: `channel_streams` also covers a channel the registry does not
know, followed back from a search hit (`found_by: "search"`), and a tab that is
unreadable or empty falls back to the feed rather than reporting a channel that
never streamed.

**`stream_status`**:

| | |
| --- | --- |
| `confirmed` | loaded a URL that is this event's stream |
| `scheduled` | a source says it will be streamed; no URL yet |
| `likely` | a cited platform demonstrably streams comparable events; needs a `channel` link |
| `too_early` | nothing yet, and a cited platform's lead time says it is not due |
| `none_found` | searched, nothing |
| `unreachable` | could not read enough to say |

`stored_url_status` says what loading this day's stored URL showed: `works`,
`dead`, `unverifiable`, or `absent` (no row for this day).

**Evidence.** Every link must have been fetched this run, with `evidence` tying
it to this event. Constructed or copied URLs are not allowed. Link kinds are
`event_stream`, `channel` and `announcement`; only `event_stream` links are
posted or become leads, while the others justify a verdict in the run summary.

**Cross-checks that fail the run** (`wsnotifier/livestream.py`): one entry per
exported event (`id_errors`); each `day_number` as handed (`day_errors`); every
cited platform in `platforms.json` (`platform_errors`); every `too_early` cites a
platform with a `stream_lead_time`.

**Corrected rather than failed.** A link's own day is not checked: every
`event_stream` link is filed by `render.link_day` and stored whatever the
status (`streams.record_check`). Only the placeholder row (an hour, no link)
needs a postable status. The run summary notes each off-day link.

**Platform notes.** `report.platform_notes` rates each platform's directions
`held`, `stale`, `too_vague` or `unreadable`. They are stored in
`reports.platform_notes`, never applied to `resources` automatically.

`Glob` and `Grep` are withheld: the skill has no reason to look for input
files — each event's own file is named in the index (`record_path`).

**A re-check** (`live-due`) also carries `previous_check` — what an earlier run
today answered, read off `livestream-output.json`. It says where to look, not
which links to re-report, and a page named by a platform's directions is re-read
anyway: a late announcement is what the ladder exists for.

## `wakesurf-resource-research`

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

## `wakesurf-timecodes`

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

## `wakesurf-dedupe`

`same` true or false per candidate pair (two riders, two places, two events, or
a team and a place), nothing else. An omitted pair is asked again next run.
Python picks the row to keep, merges and writes aliases (`docs/iwwf.md` §
*Duplicates and aliases*). Offline: `Read,Write,Skill`.

## `wakesurf-results-research`

One lane per finished event, nothing else: each follows the platform's
`results_url_notes` / `athletes_url_notes`, else searches, and writes one
findings file (`reference/findings-schema.json`). `results.assemble` builds
`results-output.json` from them. Names in Latin script as printed, and no
guessed birth year, gender or club city, so `dedupe` can pair them
(`docs/results.md`). The rules are one shared block, also in the worker prompt
(`wsnotifier/agents/results_lane/prompt.md`).

## `wakesurf-feed-review`

Reads the channel's last three days (`feed.json`: each post's text, plus its
kind, day and event where known). It answers `review_passed`, and when that is
false a `cause` (`duplicate` or `other`) and the `issues` behind it. A
`duplicate` issue names the event ids, so `review-feed` can hand them to the
event dedupe. When unsure it passes. Offline: `Read,Write,Skill`.
