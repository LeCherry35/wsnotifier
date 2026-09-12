# Skills

The four pipeline skills in `.claude/skills/`. Each is one headless `claude -p`
call: Python writes the inputs, the skill writes one JSON file, Python validates
it and does the rest. Each `SKILL.md` is the prompt; each
`reference/schema.json` is the contract.

The fifth, `wakesurf-captions`, is not one of them: an operator runs it by hand
on the laptop (`/wakesurf-captions <event>`) to fetch and copy one event's
captions (`docs/deploy.md` § *Captions come from a laptop*).

| Skill | Run by | Reads | Writes |
| --- | --- | --- | --- |
| `wakesurf-event-research` | `research` | `registry.json`, `known-events.json`, `iwwf-prefetch.json` | `research-output.json` |
| `wakesurf-livestream-check` | `live`, `live-due` | `todays-events.json` (index), `live-events/*.json`, `platforms.json` | `livestream-output.json` |
| `wakesurf-resource-research` | `source` | `resource-targets.json`, `known-resources.json` | `resource-output.json` |
| `wakesurf-timecodes` | `timecodes` | `transcript.txt`, `entrants.json` | `timecodes-output.json` |

Common rules:

- Arguments are positional absolute paths (`agent._agent_path`). Test fixtures
  are named `*.sample.json`, so no same-named file can be picked up by mistake.
- The export decides the workload; a skill may not add to it, and has no clock
  or database.
- The output is one JSON object, no prose. The stdout summary is only logged.
- Output is validated against the schema, then cross-checked against the
  inputs. Any failure ends the run.
- The first three are orchestrators: one collector subagent per lane, merged by
  the orchestrator, which fetches nothing itself (`docs/commands.md` § *The
  agent invocation*).

## `wakesurf-event-research`

Finds upcoming wakesurf competitions. Returns `new_events`, `changed_events`
(an id plus only the fields that moved), `verified_unchanged`, `report`.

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
broadcast found, on any day and platform, each with its own `day_number` and
`starts_at`. A day mirrored on Facebook is two links; a feed that restarted
three times is four.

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

Every `confirmed` verdict this pipeline has produced came off rung 2 or rung 3,
which is why the pipeline spends its fetches there: `channel_streams` now also
covers a channel the registry does not know, followed back from a search hit
(`found_by: "search"`), and a channel tab that cannot be parsed falls back to the
same feed rather than reporting a channel that never streamed.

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

`Glob` and `Grep` are withheld: the skill has no reason to look for input files.
Each event's own file is named in the index (`record_path`), so the orchestrator
never has to enumerate a directory to find one.

**A re-check** (`live-due`) also carries `previous_check` — what an earlier run
today answered, read off `livestream-output.json`. It says where to look; it is
not a source of links to re-report, and a page named by a platform's directions
is re-read anyway, because a late announcement is what the ladder exists for.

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
