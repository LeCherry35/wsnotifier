"""Headless `claude -p` invocation: the one non-deterministic step."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from wsnotifier.config import Config

#: `Task` is the subagent tool: the research skill is an orchestrator that fans
#: the registry out to one collector per source and merges their files. Without
#: it the skill silently degrades to doing every fetch in one context, which is
#: what it was before. Both spellings are listed because the tool is named
#: `Task` in the CLI and `Agent` in some newer builds; an unrecognized name in
#: --allowedTools is ignored, a missing one is not.
ALLOWED_TOOLS = "Read,Write,Glob,Grep,WebFetch,WebSearch,Skill,Task,Agent"

PROMPT_TEMPLATE = (
    "Run the wakesurf-event-research skill with arguments in this order. "
    "Registry {registry}. Known events {known}. Output {output}. "
    "Lookahead {lookahead} days. IWWF prefetch {prefetch}. "
    "Findings directory {findings}."
)


class AgentError(RuntimeError):
    """The agent could not be started at all."""


@dataclass(frozen=True, slots=True)
class AgentResult:
    exit_code: int
    duration_seconds: float
    timed_out: bool
    cost_usd: Decimal | None
    #: The agent's human summary. Goes to the log, never to the parser.
    result_text: str | None
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def _relative(path: Path, base: Path) -> str:
    """Path as the agent should see it: relative to its cwd when possible."""
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def build_prompt(cfg: Config) -> str:
    return PROMPT_TEMPLATE.format(
        registry=_relative(cfg.sources_path, cfg.project_dir),
        known=_relative(cfg.known_events_path, cfg.project_dir),
        output=_relative(cfg.output_path, cfg.project_dir),
        lookahead=cfg.lookahead_days,
        prefetch=_relative(cfg.prefetch_path, cfg.project_dir),
        findings=_relative(cfg.findings_dir, cfg.project_dir),
    )


def build_command(cfg: Config) -> list[str]:
    executable = shutil.which(cfg.claude_bin) or cfg.claude_bin
    return [
        executable,
        "-p",
        build_prompt(cfg),
        "--allowedTools",
        ALLOWED_TOOLS,
        # settings.local.json allowlists WebFetch on three domains only, while
        # SKILL.md section 3 reaches arbitrary domains. Headless -p cannot
        # prompt, so without this the open search is silently denied and the run
        # under-reports. Safe here: the only writes are the handoff files.
        "--permission-mode",
        "bypassPermissions",
        "--output-format",
        "json",
    ]


def run_agent(cfg: Config) -> AgentResult:
    """Invoke the research skill. Never raises on a failed run - inspect .ok."""
    if shutil.which(cfg.claude_bin) is None and not Path(cfg.claude_bin).exists():
        raise AgentError(f"claude executable not found: {cfg.claude_bin!r}")

    # A stale output file from a previous run must never be mistaken for this
    # run's result if the agent dies before writing.
    cfg.output_path.unlink(missing_ok=True)
    # Same hazard, one level down: the orchestrator reads its collectors'
    # files back by name, so yesterday's `source-01-*.json` sitting in the
    # directory would be read as this run's findings by a lane that died
    # before writing. Hand the agent an empty directory, always.
    cfg.findings_dir.mkdir(parents=True, exist_ok=True)
    for stale in cfg.findings_dir.glob("*.json"):
        stale.unlink(missing_ok=True)

    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)

    started = time.monotonic()
    try:
        completed = subprocess.run(
            build_command(cfg),
            cwd=cfg.project_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            # This CLI build has no --max-turns, so the timeout is the only
            # bound on a runaway run.
            timeout=cfg.run_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        return AgentResult(
            exit_code=-1,
            duration_seconds=time.monotonic() - started,
            timed_out=True,
            cost_usd=None,
            result_text=None,
            stderr=stderr,
        )

    duration = time.monotonic() - started
    cost, result_text = _parse_envelope(completed.stdout)
    return AgentResult(
        exit_code=completed.returncode,
        duration_seconds=duration,
        timed_out=False,
        cost_usd=cost,
        result_text=result_text,
        stderr=completed.stderr or "",
    )


def _parse_envelope(stdout: str) -> tuple[Decimal | None, str | None]:
    """Pull cost and the human summary out of --output-format json.

    The envelope is a convenience, not part of the contract: a malformed one
    costs us the cost figure, not the run.
    """
    try:
        envelope = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None, (stdout or None)
    if not isinstance(envelope, dict):
        return None, (stdout or None)

    cost = envelope.get("total_cost_usd")
    try:
        cost_dec = Decimal(str(cost)) if cost is not None else None
    except ArithmeticError:
        cost_dec = None
    result = envelope.get("result")
    return cost_dec, result if isinstance(result, str) else None
