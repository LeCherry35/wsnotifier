"""Environment -> frozen config. Every problem surfaces here, before anything runs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

SCHEMA_RELPATH = Path(".claude/skills/wakesurf-event-research/reference/schema.json")
LIVE_SCHEMA_RELPATH = Path(
    ".claude/skills/wakesurf-livestream-check/reference/schema.json"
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
    # Read-only inputs (sources.yaml, the skills and their schemas) live here. It
    # is also the agent subprocess's working directory, but nothing relies on that:
    # every path in both prompts is absolute (agent.py:_agent_path).
    project_dir: Path
    # Writable handoff dir for the JSON files the two pipelines pass around.
    work_dir: Path

    # Optional, and deliberately so. Both pipelines and every existing test call
    # load_config(); making these required would break any machine with no bot
    # set up. The post commands demand them at use instead - require_telegram.
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    # How far back `post-new` looks at events.first_seen_at when deciding what
    # counts as latest. Defaulted, unlike lookahead_days: an unset value here
    # cannot make the agent invent anything, and every existing .env predates it.
    post_recent_hours: int = 24

    # How far ahead `post-digest` looks at events.start_date. A forward window,
    # where post_recent_hours is a backward one, and defaulted for the same
    # reason: an unset value here cannot make the agent invent anything.
    digest_days: int = 30

    # Whether `post-digest` pins its roundup and unpins the one before it. On by
    # default: a roundup nobody can find at the top of the channel is half a
    # feature. `--no-pin` skips it for one run. Pinning in a channel needs the
    # bot's `can_edit_messages` right - `telegram-check` says whether it has it.
    pin_digest: bool = True

    @property
    def sources_path(self) -> Path:
        """The hand-maintained registry. Read by the pipeline, never the agent."""
        return self.project_dir / "sources.yaml"

    @property
    def registry_path(self) -> Path:
        """What the research agent is handed instead: sources.yaml joined against
        the resources table. See wsnotifier/registry.py."""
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
    def prefetch_path(self) -> Path:
        """IWWF leads the agent cannot fetch itself. See wsnotifier/iwwf.py."""
        return self.work_dir / "iwwf-prefetch.json"

    @property
    def todays_events_path(self) -> Path:
        """The livestream check's input: the events running today. See livestream.py."""
        return self.work_dir / "todays-events.json"

    @property
    def livestream_output_path(self) -> Path:
        return self.work_dir / "livestream-output.json"

    @property
    def known_resources_path(self) -> Path:
        """The resource pipeline's read of the table. See wsnotifier/resources.py."""
        return self.work_dir / "known-resources.json"

    @property
    def resource_output_path(self) -> Path:
        return self.work_dir / "resource-output.json"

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
        post_recent_hours=_require_int("POST_RECENT_HOURS", "24"),
        digest_days=_require_int("DIGEST_DAYS", "30"),
        pin_digest=_flag("PIN_DIGEST", default=True),
    )

    if not cfg.database_url.startswith("postgresql+psycopg://"):
        raise ConfigError(
            "DATABASE_URL must use the psycopg 3 driver "
            f"(postgresql+psycopg://...), got {cfg.database_url.split('://')[0]}://"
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
