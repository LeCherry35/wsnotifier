"""Environment -> frozen config. Every problem surfaces here, before anything runs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from wsnotifier import countries

# The research contract. Only Python writes it now (`research_merge.assemble`),
# so it lives in the package with no copy in the skill.
SCHEMA_PATH = Path(__file__).resolve().parent / "agents" / "research" / "schema.json"
LIVE_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-livestream-check/reference/schema.json"
)
TIMECODES_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-timecodes/reference/schema.json"
)
# The legacy skill's copy, which its agent still reads. The pipeline validates
# against the package's own (DEDUPE_SCHEMA_PATH), the one the agent worker uses
# too; tests/test_package_data.py keeps the two byte-identical.
DEDUPE_SCHEMA_RELPATH = Path(".claude/skills/wakesurf-dedupe/reference/schema.json")
DEDUPE_SCHEMA_PATH = Path(__file__).resolve().parent / "agents" / "dedupe" / "schema.json"
REVIEW_SCHEMA_RELPATH = Path(".claude/skills/wakesurf-feed-review/reference/schema.json")
RESULTS_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-results-research/reference/schema.json"
)
RESOURCE_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-resource-research/reference/schema.json"
)


@dataclass(frozen=True, slots=True)
class WorkerTarget:
    """One agent worker as `app` reaches it, and the variables that name it."""

    url: str | None
    token: str | None
    url_var: str
    token_var: str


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

    # Where agent failures, dedupe merges and failed feed reviews are reported
    # (wsnotifier/alerts.py), resolved by
    # `_alert_target`: by default the chat bot's private chats - the chat where
    # the operators already ask the agent about the database, so a reply to an
    # alert can ask about it. Empty means alerts are off, and failures only
    # reach the reports table and the container log.
    alert_bot_token: str | None = None
    alert_chat_ids: tuple[str, ...] = ()
    #: Whether a failure alert carries an [Explain] button. Only when the chat
    #: bot sends it: a press goes to the bot that sent the message, and only the
    #: chat bot answers presses (bot.handle_press).
    alert_buttons: bool = False

    # How long one kind of failure stays quiet after it was reported. live-due
    # runs every 15 minutes, so without this an expired token is 96 messages a
    # day; with it, one, then a reminder every this-many hours while it lasts.
    alert_repeat_hours: int = 6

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

    # The hour, at the venue, from which `iwwfea` asks for an IWWF event's
    # results on its last day; it asks every tick until the venue's midnight,
    # then once more at the next day's `results --yesterday`.
    iwwf_results_hour: int = 14

    # How long the day-of check waits before looking again, for an event whose
    # start time nobody published. The other branch - a known start time - waits
    # until the event starts instead.
    stream_retry_hours: int = 3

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
    # in prose: an English name, a city, a timezone, a boat (prefetch_enrich.py).
    # Short, batched, no tools. Defaulted rather than falling back to
    # AGENT_MODEL: this is a lookup, and the research orchestrator's model is
    # the wrong size for it.
    iwwf_model: str = "haiku"

    # The model `review-feed` reads the channel with. Defaulted for the reason
    # `iwwf_model` is: one short read a day, no tools beyond its two files.
    review_model: str = "sonnet"

    # The ~/.ssh/config alias of the server's upload-only account, on a laptop
    # that fetches captions. Optional: `transcripts` fetches without it and
    # prints the copy it cannot make. Only `transcripts --upload` requires it.
    captions_ssh: str | None = None

    # The dedupe pilot (docs/workers.md): send `dedupe` to the
    # agent worker over HTTP instead of running the skill in this container.
    # Off by default, and turning it off again is the rollback.
    dedupe_via_worker: bool = False
    worker_no_web_url: str | None = None
    worker_no_web_token: str | None = None

    # Event research on the workers (docs/workers.md): the lanes on agent-web,
    # the merge on agent-no-web. Off by default; turning it off is the rollback.
    research_via_worker: bool = False
    worker_web_url: str | None = None
    worker_web_token: str | None = None
    lane_timeout_seconds: int = 900
    merge_timeout_seconds: int = 600
    #: At most this many seeds for the search lane; 0 sends none (research_seeds.py).
    seed_limit: int = 20
    # Results research on the workers: one lane per event on agent-web, with
    # WSN_LANE_TIMEOUT_SECONDS. Off by default; turning it off is the rollback.
    results_via_worker: bool = False
    # The IWWF/CWSA enrichment (prefetch_enrich.py) as one job on agent-no-web.
    # Off by default; turning it off is the rollback.
    prefetch_enrich_via_worker: bool = False

    @property
    def worker_no_web_target(self) -> WorkerTarget:
        return WorkerTarget(
            self.worker_no_web_url,
            self.worker_no_web_token,
            "WSN_WORKER_NO_WEB_URL",
            "WSN_WORKER_NO_WEB_TOKEN",
        )

    @property
    def worker_web_target(self) -> WorkerTarget:
        return WorkerTarget(
            self.worker_web_url, self.worker_web_token, "WSN_WORKER_WEB_URL", "WSN_WORKER_WEB_TOKEN"
        )

    @property
    def alerts_enabled(self) -> bool:
        return bool(self.alert_bot_token and self.alert_chat_ids)

    @property
    def registry_path(self) -> Path:
        """The research agent's lanes: the resources table projected into a file.
        See wsnotifier/registry.py."""
        return self.work_dir / "registry.json"

    @property
    def schema_path(self) -> Path:
        return SCHEMA_PATH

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
        return DEDUPE_SCHEMA_PATH

    @property
    def review_schema_path(self) -> Path:
        return self.project_dir / REVIEW_SCHEMA_RELPATH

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
    def merge_path(self) -> Path:
        """The research merge's judgement: groups, matches, changed fields.

        What the agent writes. `research_merge.assemble` turns it and the
        findings into `output_path`, which no agent writes any more.
        """
        return self.work_dir / "merge.json"

    @property
    def findings_dir(self) -> Path:
        """Where the research agent's per-lane collector subagents write.

        One file per lane. `research_merge.assemble` reads them back with the
        judgement in `merge_path`; the merge refers to candidates by lane key
        and index.
        """
        return self.work_dir / "findings"

    @property
    def seeds_path(self) -> Path:
        """Pages the search lane opens first. See research_seeds.py."""
        return self.work_dir / "seeds.json"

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
    def feed_path(self) -> Path:
        """The last days of the channel, as `review-feed` hands them over."""
        return self.work_dir / "feed.json"

    @property
    def review_output_path(self) -> Path:
        return self.work_dir / "review-output.json"

    @property
    def results_events_path(self) -> Path:
        return self.work_dir / "results-events.json"

    @property
    def results_output_path(self) -> Path:
        return self.work_dir / "results-output.json"

    @property
    def results_findings_dir(self) -> Path:
        """Per-event findings of the results lanes, for `results.assemble`. Cleared each run."""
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


def _count(name: str, default: str) -> int:
    """An integer >= 0: as `_require_int`, but 0 is a value (off)."""
    raw = os.environ.get(name, "").strip() or default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < 0:
        raise ConfigError(f"{name} must be 0 or more, got {value}")
    return value


def _id_list(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _alert_target() -> dict[str, object]:
    """Which bot sends agent-failure alerts, and to which chats. First match wins.

    1. ALERTS=false: off.
    2. ALERT_CHAT_ID: the channel publisher's bot, to those chats - an explicit
       override, e.g. @wsnotifier_dev.
    3. WSN_BOT_TOKEN + WSN_BOT_ALLOWED_USER_IDS: the chat bot, to each allowed
       user's private chat (there the chat id is the user id, and every one of
       them has already started the bot). The default: the cron container gets
       both from .env, and it is the chat where a reply can ask why. The chat
       bot's token can only message those users, so this process holding it
       widens nothing - the rule bot.py enforces is the other way round.
    4. Neither: off.
    """
    off = {"alert_bot_token": None, "alert_chat_ids": ()}
    if not _flag("ALERTS", default=True):
        return off
    explicit = _id_list(os.environ.get("ALERT_CHAT_ID", ""))
    if explicit:
        return {
            "alert_bot_token": _optional("TELEGRAM_BOT_TOKEN"),
            "alert_chat_ids": explicit,
        }
    users = _id_list(os.environ.get("WSN_BOT_ALLOWED_USER_IDS", ""))
    token = _optional("WSN_BOT_TOKEN")
    if token and users:
        return {"alert_bot_token": token, "alert_chat_ids": users, "alert_buttons": True}
    return off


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
        **_alert_target(),
        alert_repeat_hours=_require_int("ALERT_REPEAT_HOURS", "6"),
        post_recent_hours=_require_int("POST_RECENT_HOURS", "24"),
        digest_days=_require_int("DIGEST_DAYS", "30"),
        pin_digest=_flag("PIN_DIGEST", default=True),
        banned_countries=_country_set("BANNED_COUNTRIES"),
        stream_deadline_hour=_require_int("STREAM_DEADLINE_HOUR", "20"),
        stream_retry_hours=_require_int("STREAM_RETRY_HOURS", "3"),
        iwwf_results_hour=_require_int("IWWF_RESULTS_HOUR", "14"),
        research_model=_model("RESEARCH_MODEL"),
        live_model=_model("LIVE_MODEL"),
        resource_model=_model("RESOURCE_MODEL"),
        timecodes_model=_model("TIMECODES_MODEL"),
        dedupe_model=_model("DEDUPE_MODEL"),
        results_model=_model("RESULTS_MODEL"),
        subagent_model=_optional("SUBAGENT_MODEL"),
        iwwf_model=_optional("IWWF_MODEL") or "haiku",
        review_model=_optional("REVIEW_MODEL") or "sonnet",
        captions_ssh=_optional("WSN_CAPTIONS_SSH"),
        dedupe_via_worker=_flag("WSN_DEDUPE_VIA_WORKER", default=False),
        worker_no_web_url=_optional("WSN_WORKER_NO_WEB_URL"),
        worker_no_web_token=_optional("WSN_WORKER_NO_WEB_TOKEN"),
        research_via_worker=_flag("WSN_RESEARCH_VIA_WORKER", default=False),
        worker_web_url=_optional("WSN_WORKER_WEB_URL"),
        worker_web_token=_optional("WSN_WORKER_WEB_TOKEN"),
        lane_timeout_seconds=_require_int("WSN_LANE_TIMEOUT_SECONDS", "900"),
        merge_timeout_seconds=_require_int("WSN_MERGE_TIMEOUT_SECONDS", "600"),
        seed_limit=_count("WSN_SEED_LIMIT", "20"),
        results_via_worker=_flag("WSN_RESULTS_VIA_WORKER", default=False),
        prefetch_enrich_via_worker=_flag("WSN_PREFETCH_ENRICH_VIA_WORKER", default=False),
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
    if cfg.iwwf_results_hour > 23:
        raise ConfigError(
            f"IWWF_RESULTS_HOUR must be an hour of the day (1-23), "
            f"got {cfg.iwwf_results_hour}"
        )
    if cfg.stream_retry_hours > 24:
        raise ConfigError(
            f"STREAM_RETRY_HOURS must be 24 or less, got {cfg.stream_retry_hours}"
        )
    # Here rather than at the first run: a flag set without the address or the
    # token would otherwise surface only at the next scheduled run, as a failure.
    for flag, on in (
        ("WSN_DEDUPE_VIA_WORKER", cfg.dedupe_via_worker),
        ("WSN_PREFETCH_ENRICH_VIA_WORKER", cfg.prefetch_enrich_via_worker),
    ):
        if not on:
            continue
        for name, value in (
            ("WSN_WORKER_NO_WEB_URL", cfg.worker_no_web_url),
            ("WSN_WORKER_NO_WEB_TOKEN", cfg.worker_no_web_token),
        ):
            if not value:
                raise ConfigError(f"{flag} is set but {name} is unset")
    # Both workers: the lanes go to agent-web, the merge to agent-no-web.
    if cfg.research_via_worker:
        for name, value in (
            ("WSN_WORKER_WEB_URL", cfg.worker_web_url),
            ("WSN_WORKER_WEB_TOKEN", cfg.worker_web_token),
            ("WSN_WORKER_NO_WEB_URL", cfg.worker_no_web_url),
            ("WSN_WORKER_NO_WEB_TOKEN", cfg.worker_no_web_token),
        ):
            if not value:
                raise ConfigError(f"WSN_RESEARCH_VIA_WORKER is set but {name} is unset")
    if cfg.results_via_worker:
        for name, value in (
            ("WSN_WORKER_WEB_URL", cfg.worker_web_url),
            ("WSN_WORKER_WEB_TOKEN", cfg.worker_web_token),
        ):
            if not value:
                raise ConfigError(f"WSN_RESULTS_VIA_WORKER is set but {name} is unset")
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
