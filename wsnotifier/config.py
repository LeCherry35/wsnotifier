"""Environment -> frozen config. Every problem surfaces here, before anything runs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from wsnotifier import countries

SCHEMA_RELPATH = Path(".claude/skills/wakesurf-event-research/reference/schema.json")
LIVE_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-livestream-check/reference/schema.json"
)
TIMECODES_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-timecodes/reference/schema.json"
)
DEDUPE_SCHEMA_RELPATH = Path(".claude/skills/wakesurf-dedupe/reference/schema.json")
RESULTS_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-results-research/reference/schema.json"
)
RESOURCE_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-resource-research/reference/schema.json"
)


class ConfigError(RuntimeError):
    """Raised when the environment cannot produce a usable config."""


@dataclass(frozen=True, slots=True)
class Config:
    database_url: str
    lookahead_days: int
    run_timeout_seconds: int
    claude_bin: str
    # Read-only inputs (the skills and their schemas) live here. It is also the
    # agent subprocess's working directory, but nothing relies on that: every
    # path in every prompt is absolute (agent.py:_agent_path).
    project_dir: Path
    # Writable handoff dir for the JSON files the two pipelines pass around.
    work_dir: Path

    # Optional, and deliberately so. Both pipelines and every existing test call
    # load_config(); making these required would break any machine with no bot
    # set up. The post commands demand them at use instead - require_telegram.
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    # Whether an event post's send is followed by a short getUpdates poll for the
    # copy Telegram forwards into the channel's linked discussion group. That id
    # is what `post-timecodes` comments under, it is offered once, and it expires
    # after 24 hours - so it is caught then or never (publish.link_discussion).
    #
    # Turn it off for a channel with no discussion group: the poll can only ever
    # time out there, and it costs every event post a few seconds. Chapter lists
    # then have nothing to hang under and say so.
    telegram_comments: bool = True

    # How far back `post-new` looks at events.first_seen_at when deciding what
    # counts as latest. Defaulted, unlike lookahead_days: an unset value here
    # cannot make the agent invent anything, and every existing .env predates it.
    post_recent_hours: int = 24

    # How far ahead `post-digest` looks at events.start_date. A forward window,
    # where post_recent_hours is a backward one, and defaulted for the same
    # reason: an unset value here cannot make the agent invent anything.
    digest_days: int = 30

    # The hour, at the venue, that the day-of livestream check gives up looking
    # for a stream. Local rather than UTC: a competition in Japan is over long
    # before 20:00 UTC, and one in California has not started. See
    # wsnotifier/watches.py for what happens when an event's zone is unknown.
    stream_deadline_hour: int = 20

    # How long the day-of check waits before looking again, for an event whose
    # start time nobody published. The other branch - a known start time - waits
    # until the event starts instead.
    stream_retry_hours: int = 3

    # How far past its own stated hour a broadcast that has never been seen live
    # is taken to have never happened.
    #
    # YouTube lets a channel schedule a video and then stream to its default key
    # instead of binding to it, which leaves the scheduled video dark behind a
    # "will begin in a few moments" slate for good. The page loads, the title is
    # right and the hour is right, so nothing but the clock can tell it from a
    # stream that is about to start - and until this existed the post went on
    # offering it. Past this window `render.phase_of` calls the broadcast
    # `missed`, the post drops the link, and `live-state` goes looking on the
    # channel for whatever went out instead.
    #
    # Generous on purpose: mistaking a late session for a dead one pulls a link
    # out from under a stream that was about to begin, which is the worse of the
    # two errors. Three hours is comfortably past any start slip seen so far.
    #
    # It is now only one of two conditions, and it was never the load-bearing
    # one. A generous window is no protection at all when nothing is looking:
    # `render.phase_of` also demands that a probe successfully read the page at
    # or after this deadline before it will call a broadcast a no-show. On
    # 2026-09-09 the window did its job for three hours and the post still
    # deleted a link to a stream that was on air, because the row had gone
    # unread all day and an unread row and a dead one looked identical.
    stream_missed_after_hours: int = 3

    # How long after an event's last day the day-of pipeline keeps watching it.
    #
    # A broadcast still open when the run ends has nobody left to close it. The
    # probe and the post refresh both ask `publish.select_events_on` what is
    # running today, so the moment UTC passes the final day the stream stops
    # being probed and the post stops being rewritten - and a row holding
    # `live_at` with no `ended_at` renders as LIVE NOW forever. This is the
    # window in which the quarter-hourly tick can still catch an end that landed
    # after the last tick of the final day, or heal a day whose ticks were
    # missed. Past it, `live-state` closes the row itself.
    stream_settle_days: int = 1

    # The countries this channel refuses to promote, as the canonical keys
    # `wsnotifier/countries.py` compares on. Empty by default, which is the ban
    # switched off.
    #
    # **A publishing rule, and only that.** Research still finds these events,
    # ingest still stores them, `known-events.json` still exports them so the
    # agent does not re-emit them as new every run, and the day-of check still
    # gathers their stream links. The catalogue stays complete and lifting the
    # ban is one edit to .env; what the setting reaches is the last step alone -
    # the five `select_*` functions in publish.py and the two publish entry
    # points that take an event id straight from an operator.
    banned_countries: frozenset[str] = frozenset()

    # Whether `post-digest` pins its roundup and unpins the one before it. On by
    # default: a roundup nobody can find at the top of the channel is half a
    # feature. `--no-pin` skips it for one run. Pinning in a channel needs the
    # bot's `can_edit_messages` right - `telegram-check` says whether it has it.
    pin_digest: bool = True

    # Which model each pipeline's `claude -p` runs on, in whatever form
    # `--model` takes - an alias ('sonnet') or a full id ('claude-sonnet-5').
    # None passes no flag, which is the account default: what every run used
    # before these existed, and not a stable thing to rely on - two runs in
    # September got the 1M-context variant of it and the rest did not.
    research_model: str | None = None
    live_model: str | None = None
    resource_model: str | None = None
    timecodes_model: str | None = None
    dedupe_model: str | None = None
    results_model: str | None = None

    # The model the orchestrating skills hand their per-lane collectors to.
    # Unset, a collector inherits the orchestrator's, and that is where the bulk
    # of a research run's output tokens go: fetching one page and filling one
    # findings file is narrower work than the merge the orchestrator does after.
    # Reaches the CLI as CLAUDE_CODE_SUBAGENT_MODEL (agent._run).
    subagent_model: str | None = None

    # The model `iwwf-research` asks for the few fields an EMS page states only
    # in prose: an English name, a city, a timezone, a boat (iwwf_enrich.py).
    # Short, batched, no tools. Defaulted rather than falling back to
    # AGENT_MODEL: this is a lookup, and the research orchestrator's model is
    # the wrong size for it.
    iwwf_model: str = "haiku"

    # The ~/.ssh/config alias of the server's upload-only account, on a laptop
    # that fetches captions. Optional: `transcripts` fetches without it and
    # prints the copy it cannot make. Only `transcripts --upload` requires it.
    captions_ssh: str | None = None

    @property
    def registry_path(self) -> Path:
        """The research agent's lanes: the resources table projected into a file.
        See wsnotifier/registry.py."""
        return self.work_dir / "registry.json"

    @property
    def schema_path(self) -> Path:
        return self.project_dir / SCHEMA_RELPATH

    @property
    def live_schema_path(self) -> Path:
        return self.project_dir / LIVE_SCHEMA_RELPATH

    @property
    def resource_schema_path(self) -> Path:
        return self.project_dir / RESOURCE_SCHEMA_RELPATH

    @property
    def timecodes_schema_path(self) -> Path:
        return self.project_dir / TIMECODES_SCHEMA_RELPATH

    @property
    def dedupe_schema_path(self) -> Path:
        return self.project_dir / DEDUPE_SCHEMA_RELPATH

    @property
    def results_schema_path(self) -> Path:
        return self.project_dir / RESULTS_SCHEMA_RELPATH

    @property
    def known_events_path(self) -> Path:
        return self.work_dir / "known-events.json"

    @property
    def output_path(self) -> Path:
        return self.work_dir / "research-output.json"

    @property
    def findings_dir(self) -> Path:
        """Where the research agent's per-source collector subagents write.

        Working notes, not a contract: the pipeline creates and clears this
        directory and never parses what lands in it. The contract is still the
        single `output_path` the orchestrator writes after merging every lane.
        """
        return self.work_dir / "findings"

    @property
    def iwwf_covered_path(self) -> Path:
        """IWWF events the research agent must leave alone. See iwwf_research.py."""
        return self.work_dir / "iwwf-covered.json"

    @property
    def todays_events_path(self) -> Path:
        """The sweep's events file: everything running today (livestream.py)."""
        return self.work_dir / "todays-events.json"

    @property
    def platforms_path(self) -> Path:
        """The livestream check's second input: the platforms that carry streams.

        The `resources` table projected down to what a day-of agent needs -
        above all `stream_link_location`, which says where a stream link is
        found on this platform. See wsnotifier/livestream.py.
        """
        return self.work_dir / "platforms.json"

    @property
    def livestream_output_path(self) -> Path:
        return self.work_dir / "livestream-output.json"

    @property
    def live_target_output_path(self) -> Path:
        """A targeted run's answers, beside the day's rather than over them."""
        return self.work_dir / "livestream-target-output.json"

    @property
    def due_events_path(self) -> Path:
        """The ladder's events file: whatever came due, a subset of the day."""
        return self.work_dir / "due-events.json"

    @property
    def due_output_path(self) -> Path:
        """The ladder's answers, before they are merged into the day's by id."""
        return self.work_dir / "livestream-due-output.json"

    @property
    def live_findings_dir(self) -> Path:
        """Where the livestream check's per-event collector subagents write.

        Working notes, exactly as `findings_dir` is: created and cleared by the
        pipeline, never parsed by it. The contract is still the single output
        path the orchestrator writes after merging every lane.

        One directory serves all three live call sites - the sweep, a targeted
        run and the ticker each write their own output file, but they never run
        at once (`cli.LIVE_LOCK_KEY`), and `agent._run` empties this before
        every invocation. Three directories would only be three ways to read
        yesterday's lane as today's.
        """
        return self.work_dir / "live-findings"

    @property
    def live_records_dir(self) -> Path:
        """One file per event the livestream check is handed.

        The events file is the index - ids, names, day numbers, the paths - and
        the bulk of each record lives here: the channel listings, the search
        hits, the IWWF page text. The orchestrator hands a lane the path out of
        the index rather than copying the record into the lane's prompt, which
        is what it used to do with every byte of it.

        Written by the export, unlike `live_findings_dir` beside it, so it is
        emphatically **not** in `agent._run`'s clear list: this directory holds
        the run's input, and clearing it before the agent starts would empty it.
        `export_events` clears it instead, on its way past.
        """
        return self.work_dir / "live-events"

    @property
    def known_resources_path(self) -> Path:
        """The resource pipeline's read of the table. See wsnotifier/resources.py."""
        return self.work_dir / "known-resources.json"

    def agent_log_path(self, tag: object) -> Path:
        """Where one agent invocation's transcript goes.

        Keyed on the report id, so a run's log outlives it and two runs never
        overwrite each other - unlike the handoff files, which are cleared and
        rewritten every time. `wsnotifier agent` and its siblings have no report
        row, so they pass a word instead ('manual'), and those do overwrite.
        """
        return self.work_dir / f"agent-{tag}.log"

    @property
    def resource_targets_path(self) -> Path:
        """The platforms this survey run was asked to describe.

        Written from `wsnotifier source <url> ...`. An empty array is a sweep
        run: the skill picks its own lanes from the known-resources file, the
        way it did when a hand-maintained registry chose them.
        """
        return self.work_dir / "resource-targets.json"

    @property
    def resource_output_path(self) -> Path:
        return self.work_dir / "resource-output.json"

    @property
    def transcript_path(self) -> Path:
        """The broadcast's captions, as the timecodes skill reads them.

        Rewritten per run like every other handoff file. One broadcast at a
        time: the command takes one event and one day, so there is nothing here
        to key on. What fills it is either `transcripts_dir` or, on a host
        YouTube will still talk to, the fetch itself.
        """
        return self.work_dir / "transcript.txt"

    @property
    def transcripts_dir(self) -> Path:
        """Captions fetched somewhere else, waiting to be read here.

        The one handoff directory that is *not* working notes the pipeline
        clears: `wsnotifier transcripts` fills it on a machine YouTube serves,
        and it reaches the server by rsync (`docs/deploy.md`, *Captions come
        from a laptop*). Locally `work_dir` is the repo, so this is the same
        `./transcripts` the container mounts read-only at `/work/transcripts` -
        one property, both sides.
        """
        return self.work_dir / "transcripts"

    def stored_transcript(self, video_id: str) -> Path:
        """Where this broadcast's captions live, if someone has fetched them.

        Keyed by the YouTube video id and not the `event_streams` id, because
        the two hosts do not share row ids - they read different databases - and
        both can derive this one from the stored URL with
        `transcript.video_id_of`. That is what lets the copy be a plain rsync
        with no manifest to keep in step.
        """
        return self.transcripts_dir / f"{video_id}.txt"

    @property
    def entrants_path(self) -> Path:
        return self.work_dir / "entrants.json"

    @property
    def timecodes_output_path(self) -> Path:
        return self.work_dir / "timecodes-output.json"

    @property
    def dedupe_candidates_path(self) -> Path:
        return self.work_dir / "dedupe-candidates.json"

    @property
    def dedupe_output_path(self) -> Path:
        return self.work_dir / "dedupe-output.json"

    @property
    def results_events_path(self) -> Path:
        return self.work_dir / "results-events.json"

    @property
    def results_output_path(self) -> Path:
        return self.work_dir / "results-output.json"

    @property
    def results_findings_dir(self) -> Path:
        """Per-event findings of the results agent. Cleared each run, never parsed."""
        return self.work_dir / "results-findings"

    @property
    def resource_findings_dir(self) -> Path:
        """Where the resource agent's per-platform collectors write.

        Working notes, exactly as `findings_dir` is: created and cleared by the
        pipeline, never parsed by it.
        """
        return self.work_dir / "resource-findings"


def _optional(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required and unset")
    return value


def _model(name: str) -> str | None:
    """One pipeline's model, falling back to AGENT_MODEL, then to no flag at all.

    Not validated. The CLI knows which ids exist and says so on the first run;
    a list kept here would be one more thing to fall behind the next release.
    """
    return _optional(name) or _optional("AGENT_MODEL")


def _flag(name: str, *, default: bool) -> bool:
    """A boolean setting. Anything but a recognised word is a ConfigError.

    Silently reading PIN_DIGEST=yes as false is the kind of default that only
    surfaces as "why did nothing get pinned" three weeks later.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false, got {raw!r}")


def _country_set(name: str) -> frozenset[str]:
    """A comma-separated list of countries, as comparison keys.

    Optional and empty when unset, unlike `_flag`'s strictness about a value it
    cannot read: there is no way to write this one wrong. Anything unrecognised
    is simply a country no stored event is held in, which costs nothing and is
    indistinguishable from banning a country that has no competitions yet.
    """
    return countries.parse_banned(os.environ.get(name, ""))


def _require_int(name: str, default: str | None = None) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        if default is None:
            raise ConfigError(f"{name} is required and unset")
        raw = default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {value}")
    return value


def database_url() -> str:
    """Just the URL, for callers that have no business needing an API key
    (Alembic's env.py, the test fixtures)."""
    load_dotenv(override=False)
    return _require("DATABASE_URL")


def load_config() -> Config:
    """Build the config or raise ConfigError. Never returns a partial config."""
    load_dotenv(override=False)

    project_dir = Path(os.environ.get("PROJECT_DIR", ".")).resolve()
    work_dir = Path(os.environ.get("WORK_DIR", str(project_dir))).resolve()

    cfg = Config(
        database_url=_require("DATABASE_URL"),
        # No default: SKILL.md section 1.3 forbids assuming a lookahead value,
        # so the pipeline refuses to invent one either.
        lookahead_days=_require_int("LOOKAHEAD_DAYS"),
        run_timeout_seconds=_require_int("RUN_TIMEOUT_SECONDS", "1800"),
        claude_bin=os.environ.get("CLAUDE_BIN", "").strip() or "claude",
        project_dir=project_dir,
        work_dir=work_dir,
        telegram_bot_token=_optional("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_optional("TELEGRAM_CHAT_ID"),
        telegram_comments=_flag("TELEGRAM_COMMENTS", default=True),
        post_recent_hours=_require_int("POST_RECENT_HOURS", "24"),
        digest_days=_require_int("DIGEST_DAYS", "30"),
        pin_digest=_flag("PIN_DIGEST", default=True),
        banned_countries=_country_set("BANNED_COUNTRIES"),
        stream_deadline_hour=_require_int("STREAM_DEADLINE_HOUR", "20"),
        stream_retry_hours=_require_int("STREAM_RETRY_HOURS", "3"),
        stream_missed_after_hours=_require_int("STREAM_MISSED_AFTER_HOURS", "3"),
        stream_settle_days=_require_int("STREAM_SETTLE_DAYS", "1"),
        research_model=_model("RESEARCH_MODEL"),
        live_model=_model("LIVE_MODEL"),
        resource_model=_model("RESOURCE_MODEL"),
        timecodes_model=_model("TIMECODES_MODEL"),
        dedupe_model=_model("DEDUPE_MODEL"),
        results_model=_model("RESULTS_MODEL"),
        subagent_model=_optional("SUBAGENT_MODEL"),
        iwwf_model=_optional("IWWF_MODEL") or "haiku",
        captions_ssh=_optional("WSN_CAPTIONS_SSH"),
    )

    if not cfg.database_url.startswith("postgresql+psycopg://"):
        raise ConfigError(
            "DATABASE_URL must use the psycopg 3 driver "
            f"(postgresql+psycopg://...), got {cfg.database_url.split('://')[0]}://"
        )
    # _require_int already refuses zero and negatives, which leaves the upper
    # bound: hour 24 is not a time of day, and a retry interval longer than a day
    # is a watch that can never fire twice.
    if cfg.stream_deadline_hour > 23:
        raise ConfigError(
            f"STREAM_DEADLINE_HOUR must be an hour of the day (1-23), "
            f"got {cfg.stream_deadline_hour}"
        )
    if cfg.stream_missed_after_hours > 24:
        raise ConfigError(
            "STREAM_MISSED_AFTER_HOURS must be 24 or less, "
            f"got {cfg.stream_missed_after_hours}"
        )
    if cfg.stream_retry_hours > 24:
        raise ConfigError(
            f"STREAM_RETRY_HOURS must be 24 or less, got {cfg.stream_retry_hours}"
        )
    # A settle window is a grace period, not a retention policy. More than a
    # week means somebody meant days and typed something else.
    if cfg.stream_settle_days > 7:
        raise ConfigError(
            f"STREAM_SETTLE_DAYS must be 7 or less, got {cfg.stream_settle_days}"
        )
    if not cfg.work_dir.is_dir():
        raise ConfigError(f"WORK_DIR is not a directory: {cfg.work_dir}")
    if not cfg.project_dir.is_dir():
        raise ConfigError(f"PROJECT_DIR is not a directory: {cfg.project_dir}")

    return cfg


def require_telegram(cfg: Config) -> tuple[str, str]:
    """The bot token and chat id, or a ConfigError naming what is missing.

    The Telegram settings are optional at load time so an unconfigured machine
    can still run both pipelines. The commands that actually post call this and
    fail with something actionable instead of a confusing 401 from the API.
    """
    missing = [
        name
        for name, value in (
            ("TELEGRAM_BOT_TOKEN", cfg.telegram_bot_token),
            ("TELEGRAM_CHAT_ID", cfg.telegram_chat_id),
        )
        if not value
    ]
    if missing:
        raise ConfigError(
            f"{' and '.join(missing)} must be set to post to Telegram "
            "(see docs/telegram.md)"
        )
    assert cfg.telegram_bot_token and cfg.telegram_chat_id
    return cfg.telegram_bot_token, cfg.telegram_chat_id
