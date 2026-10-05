# Step 0 — Retire timecodes

## Goal

Switch off timecode generation instead of migrating it, so `app` can lose Claude Code entirely at cutover. The feature is rarely used, and its transcript does not fit the prompt-in, JSON-out job shape.

This is the first step. It depends on nothing and only switches things off, and once it is done [step 1](01-immediate-hardening.md) has one workload fewer to harden.

Code used **only** by timecodes is commented out, not deleted — a deliberate choice, so the implementation stays readable in place for a revival. Each commented block starts with a one-line marker pointing at `docs/archive/timecodes/README.md`. Code shared with other processes stays live.

## Comment out (timecodes only)

CLI (`wsnotifier/cli.py`):

- `cmd_timecodes`, the `timecodes` parser and the agent call inside it;
- `cmd_post_timecodes`, `_post_timecodes` and the `post-timecodes` parser;
- `cmd_transcripts`, `_fetch_transcript`, `_upload_transcripts`, `_finish_transcripts`, `_timecodes_commands`, `CAPTIONS_REMOTE_DIR` and the `transcripts` parser;
- `cmd_transcript_check` and the `transcript-check` parser;
- the `transcript_mod` import.

Agent (`wsnotifier/agent.py`): `TIMECODES_PROMPT_TEMPLATE`, `build_timecodes_prompt`, `build_timecodes_command`, `run_timecodes_agent`. `DEDUPE_ALLOWED_TOOLS` and `REVIEW_ALLOWED_TOOLS` are currently defined as `TIMECODES_ALLOWED_TOOLS`, so give them their own literal before commenting the timecodes constant out.

Modules:

- `wsnotifier/transcript.py`, the whole module;
- `timecodes.parse` and `timecodes.replace`.

Config: `timecodes_model`, `captions_ssh`, `TIMECODES_SCHEMA_RELPATH`, `timecodes_schema_path`, `transcript_path`, `transcripts_dir`, `stored_transcript`, `entrants_path`, `timecodes_output_path`; and in `.env.example`, `TIMECODES_MODEL`, `WSN_CAPTIONS_SSH` and `WSN_TRANSCRIPTS_DIR`.

Compose: the `${WSN_TRANSCRIPTS_DIR:-./transcripts}:/work/transcripts:ro` mount on `app`.

Tests: skip `test_timecodes_cli.py` and `test_transcript.py` with a module-level `pytest.skip(..., allow_module_level=True)` that points at the archive. Remove the timecodes cases from `test_agent_model.py` and `test_agent_log.py`. Tests for the live parts below stay and must pass.

## Keep (shared with other processes)

- The `stream_timecodes` table, `StreamTimecode`, `TIMECODE_KINDS` and the migrations. Existing chapters stay in the database and in `wsdb`.
- `publish_timecodes`, `carry_timecodes`, `render_timecodes`, `timecodes.select_for_stream` and `timecodes.for_comment`. A forced re-send of an announcement still moves the chapters comment already under it.
- The `timecodes` kind in `telegram_posts`.
- The stream-twin branch in `dedupe.py` that moves chapters onto the surviving stream.
- `iwwfea.entrants`, which other commands use.

## Archive

Move `.claude/skills/wakesurf-timecodes/` to `docs/archive/timecodes/skill/` (`SKILL.md` and `reference/schema.json`). It then no longer loads as a live skill, and [step 3](03-relocate-schemas.md) does not move its schema.

Add `docs/archive/timecodes/README.md`, one page:

- **What it did:** turned a broadcast's auto-captions into chapters (division, round, ceremony, optionally rider) posted as a comment under the day-of post.
- **How it ran:**
  1. `wsnotifier transcripts` on an operator's machine, because YouTube serves the server a bot-wall;
  2. `--upload` rsync to the upload-only account, then the read-only mount at `/work/transcripts`;
  3. `wsnotifier timecodes` wrote `transcript.txt` and `entrants.json`, ran the skill with `Read,Write,Skill`, validated the result and replaced `stream_timecodes`;
  4. `post-timecodes` sent the comment;
  5. `transcript-check` diagnosed a missing caption file.
- **What stays live** (the Keep list above) and where each commented block is.
- **How to revive it:** as a tool-free `agent-no-web` job kind. The transcript is split into overlapping windows of two to three hours in Python, the segments are joined and de-duplicated, and the existing checks apply (offsets ascending and unique, riders null or exactly one supplied entrant).
- The commit that retired it.

Update `docs/commands.md`, `docs/pipelines.md`, `docs/deploy.md` (the *Captions come from a laptop* section), `docs/skills.md` and `docs/telegram.md` to say the feature is retired and link the archive.

## Production

- Stop any operator cron or habit that runs `wsnotifier transcripts --upload`.
- The upload-only SSH account and its directory can be removed later; they are outside the repository.

## Acceptance

- `wsnotifier --help` lists no `timecodes`, `post-timecodes`, `transcripts` or `transcript-check`.
- The test suite passes, with the two timecodes modules skipped.
- A forced announcement re-send on the dev channel still carries an existing chapters comment.
- Nothing in `app` invokes `claude` for timecodes, and nothing reads `/work/transcripts`.
