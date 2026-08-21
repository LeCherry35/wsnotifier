"""Environment -> frozen config. Every problem surfaces here, before anything runs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

SCHEMA_RELPATH = Path(".claude/skills/wakesurf-event-research/reference/schema.json")


class ConfigError(RuntimeError):
    """Raised when the environment cannot produce a usable config."""


@dataclass(frozen=True, slots=True)
class Config:
    database_url: str
    lookahead_days: int
    run_timeout_seconds: int
    claude_bin: str
    # Read-only inputs (sources.yaml, the skill and its schema) live here; it is
    # also the agent's working directory, so COMMAND.md's relative paths hold.
    project_dir: Path
    # Writable handoff dir for the two JSON files.
    work_dir: Path

    @property
    def sources_path(self) -> Path:
        return self.project_dir / "sources.yaml"

    @property
    def schema_path(self) -> Path:
        return self.project_dir / SCHEMA_RELPATH

    @property
    def known_events_path(self) -> Path:
        return self.work_dir / "known-events.json"

    @property
    def output_path(self) -> Path:
        return self.work_dir / "research-output.json"

    @property
    def prefetch_path(self) -> Path:
        """IWWF leads the agent cannot fetch itself. See wsnotifier/iwwf.py."""
        return self.work_dir / "iwwf-prefetch.json"


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required and unset")
    return value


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
