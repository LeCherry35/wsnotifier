"""Headless `claude -p` invocation: the one non-deterministic step."""

from __future__ import annotations

import datetime as dt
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

#: The livestream check is an orchestrator too - one lane per event of the day,
#: merged from their findings files - so it needs `Task,Agent` for the same
#: reason the research skill does. `Glob` and `Grep` stay withheld: it reads the
#: files it is named and the open web, and search tools would only give it ways
#: to go looking for a *different* input file, which is exactly how the first
#: live run went wrong (see `_agent_path`).
LIVE_ALLOWED_TOOLS = "Read,Write,WebFetch,WebSearch,Skill,Task,Agent"

#: The resource skill is an orchestrator like the research one - one collector
#: per platform, merged from their findings files - so it needs the same set.
RESOURCE_ALLOWED_TOOLS = ALLOWED_TOOLS

#: The timecodes skill is not an orchestrator and reaches no network: it reads
#: one transcript and one entrants file, both written for it, and writes one
#: answer. Everything else is withheld - there is nothing for a fetch or a
#: subagent to add, and the narrower set is what keeps a nine-hour transcript
#: from turning into a research run.
TIMECODES_ALLOWED_TOOLS = "Read,Write,Skill"

#: The dedupe skill is the same shape: one file in, one answer out, no network.
DEDUPE_ALLOWED_TOOLS = TIMECODES_ALLOWED_TOOLS

#: The results skill is an orchestrator - one lane per event - with the web.
RESULTS_ALLOWED_TOOLS = ALLOWED_TOOLS

PROMPT_TEMPLATE = (
    "Run the wakesurf-event-research skill with arguments in this order. "
    "Registry {registry}. Known events {known}. Output {output}. "
    "Lookahead {lookahead} days. IWWF covered {covered}. "
    "Findings directory {findings}."
)

LIVE_PROMPT_TEMPLATE = (
    "Run the wakesurf-livestream-check skill with arguments in this order. "
    "Events {events}. Platforms {platforms}. Output {output}. "
    "Findings directory {findings}. "
    "All four are absolute paths. Read and write exactly those files - do not "
    "look for a file of the same name anywhere else."
)

RESOURCE_PROMPT_TEMPLATE = (
    "Run the wakesurf-resource-research skill with arguments in this order. "
    "Targets {targets}. Known resources {known}. Output {output}. "
    "Findings directory {findings}. "
    "All are absolute paths. Read and write exactly those paths."
)


TIMECODES_PROMPT_TEMPLATE = (
    "Run the wakesurf-timecodes skill with arguments in this order. "
    "Transcript {transcript}. Entrants {entrants}. Output {output}. "
    "All are absolute paths. Read and write exactly those paths."
)


DEDUPE_PROMPT_TEMPLATE = (
    "Run the wakesurf-dedupe skill with arguments in this order. "
    "Candidates {candidates}. Output {output}. "
    "Both are absolute paths. Read and write exactly those paths."
)


RESULTS_PROMPT_TEMPLATE = (
    "Run the wakesurf-results-research skill with arguments in this order. "
    "Events {events}. Output {output}. Findings directory {findings}. "
    "All are absolute paths. Read and write exactly those paths."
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
    #: Where the full transcript was written, or None if it could not be. The
    #: only record of *why* a run failed: `result_text` and `stderr` are printed
    #: once and land on no column (`_record_agent_result` keeps three numbers).
    log_path: Path | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


def write_log(
    path: Path,
    command: list[str],
    started_at: dt.datetime,
    duration_seconds: float,
    outcome: str,
    stdout: str,
    stderr: str,
    extra_env: dict[str, str] | None = None,
) -> Path | None:
    """Write one run's whole transcript. Returns the path, or None if it failed.

    Never raises. A run that did its work must not be reported as failed because
    the log of it could not be written - the log is a debugging aid, not part of
    the pipeline's contract.

    The command line is included because it carries every path the agent was
    handed, which is the first thing to check when a run reads the wrong file.
    It is safe to write: authentication reaches the agent through the
    environment (`CLAUDE_CODE_OAUTH_TOKEN`), never through argv, and the
    environment is deliberately not logged - only `extra_env`, the few settings
    `invoke` layered on top of it.
    """
    header = [
        f"# wsnotifier agent run",
        f"# started   {started_at.isoformat()}",
        f"# duration  {duration_seconds:.1f}s",
        f"# outcome   {outcome}",
        *(f"# env       {name}={value}" for name, value in (extra_env or {}).items()),
        "#",
        "# command:",
        # Split on newlines so a prompt that ever gains one keeps every line
        # inside the comment block rather than spilling into the stdout section.
        *(f"#   {line}" for part in command for line in str(part).splitlines() or [""]),
        "",
        "--- stdout ---",
        stdout or "(empty)",
        "",
        "--- stderr ---",
        stderr or "(empty)",
        "",
    ]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(header), encoding="utf-8", errors="replace")
    except OSError:
        return None
    return path


def _agent_path(path: Path) -> str:
    """Path as the agent should see it: absolute, always.

    These were relative to the agent's cwd until a live run on 2026-08-21 read
    `tests/fixtures/todays-events.json` instead of the `todays-events.json` the
    pipeline had just written beside it, and then wrote its output somewhere
    else to avoid clobbering what it took for a fixture. A bare filename is a
    question in a repo that holds same-named test fixtures. An absolute path is
    not.
    """
    return str(path)


@dataclass(frozen=True, slots=True)
class LiveHandoff:
    """The two files a livestream run disagrees about if they are chosen apart.

    `events` is what the agent reads and what its answer is cross-checked
    against; `output` is where it writes. A targeted or a due run moves both or
    neither - passing them separately is what let `live-due` export one file and
    hand the agent another for every tick it ever ran. Platforms and the
    findings directory are the same in all three modes and stay on Config.
    """

    events: Path
    output: Path

    @classmethod
    def sweep(cls, cfg: Config) -> LiveHandoff:
        """Every event running today; the file `post-today` renders."""
        return cls(cfg.todays_events_path, cfg.livestream_output_path)

    @classmethod
    def targeted(cls, cfg: Config) -> LiveHandoff:
        """One named event, answered beside the day rather than over it."""
        return cls(cfg.todays_events_path, cfg.live_target_output_path)

    @classmethod
    def due(cls, cfg: Config) -> LiveHandoff:
        """Whatever the retry ladder has come due for: a subset, not the day."""
        return cls(cfg.due_events_path, cfg.due_output_path)


def build_prompt(cfg: Config) -> str:
    return PROMPT_TEMPLATE.format(
        # The resources table projected into lanes, written before the agent
        # starts (wsnotifier/registry.py).
        registry=_agent_path(cfg.registry_path),
        known=_agent_path(cfg.known_events_path),
        output=_agent_path(cfg.output_path),
        lookahead=cfg.lookahead_days,
        # IWWF competitions the pipeline already maintains, for every lane to
        # leave alone (wsnotifier/iwwf_owned.py).
        covered=_agent_path(cfg.iwwf_covered_path),
        findings=_agent_path(cfg.findings_dir),
    )


def build_live_prompt(cfg: Config, handoff: LiveHandoff) -> str:
    """The day-of prompt. `handoff` is the whole of what a mode changes."""
    return LIVE_PROMPT_TEMPLATE.format(
        events=_agent_path(handoff.events),
        # The resources table's stream_* knowledge, projected down to what a
        # day-of agent needs (wsnotifier/livestream.py).
        platforms=_agent_path(cfg.platforms_path),
        output=_agent_path(handoff.output),
        # One lane per event lands here. Working notes the pipeline clears and
        # never parses (wsnotifier/config.py).
        findings=_agent_path(cfg.live_findings_dir),
    )


def build_resource_prompt(cfg: Config) -> str:
    return RESOURCE_PROMPT_TEMPLATE.format(
        # What this run was asked to survey, written from the command line. The
        # resources table is the registry now, so there is no worklist file to
        # hand over (wsnotifier/registry.py).
        targets=_agent_path(cfg.resource_targets_path),
        known=_agent_path(cfg.known_resources_path),
        output=_agent_path(cfg.resource_output_path),
        findings=_agent_path(cfg.resource_findings_dir),
    )


def build_timecodes_prompt(cfg: Config) -> str:
    return TIMECODES_PROMPT_TEMPLATE.format(
        transcript=_agent_path(cfg.transcript_path),
        entrants=_agent_path(cfg.entrants_path),
        output=_agent_path(cfg.timecodes_output_path),
    )


def build_dedupe_prompt(cfg: Config) -> str:
    return DEDUPE_PROMPT_TEMPLATE.format(
        candidates=_agent_path(cfg.dedupe_candidates_path),
        output=_agent_path(cfg.dedupe_output_path),
    )


def build_results_prompt(cfg: Config) -> str:
    return RESULTS_PROMPT_TEMPLATE.format(
        events=_agent_path(cfg.results_events_path),
        output=_agent_path(cfg.results_output_path),
        findings=_agent_path(cfg.results_findings_dir),
    )


def _command(cfg: Config, prompt: str, tools: str, model: str | None) -> list[str]:
    executable = shutil.which(cfg.claude_bin) or cfg.claude_bin
    return [
        executable,
        "-p",
        prompt,
        "--allowedTools",
        tools,
        # settings.local.json allowlists WebFetch on three domains only, while
        # all three skills reach arbitrary domains - open search in the research
        # skill, organizer and platform pages in the livestream check, whole
        # platforms in the resource survey. Headless -p cannot prompt, so
        # without this those fetches are silently denied and the run
        # under-reports. Safe here: the only writes are the handoff files.
        "--permission-mode",
        "bypassPermissions",
        "--output-format",
        "json",
        # On argv rather than in the environment so the run's log says which
        # model it asked for. The envelope's `modelUsage` says which it got.
        *(["--model", model] if model else []),
    ]


def build_command(cfg: Config) -> list[str]:
    return _command(cfg, build_prompt(cfg), ALLOWED_TOOLS, cfg.research_model)


def build_live_command(cfg: Config, handoff: LiveHandoff) -> list[str]:
    return _command(
        cfg, build_live_prompt(cfg, handoff), LIVE_ALLOWED_TOOLS, cfg.live_model
    )


def build_resource_command(cfg: Config) -> list[str]:
    return _command(
        cfg, build_resource_prompt(cfg), RESOURCE_ALLOWED_TOOLS, cfg.resource_model
    )


def build_timecodes_command(cfg: Config) -> list[str]:
    return _command(
        cfg, build_timecodes_prompt(cfg), TIMECODES_ALLOWED_TOOLS, cfg.timecodes_model
    )


def build_dedupe_command(cfg: Config) -> list[str]:
    return _command(
        cfg, build_dedupe_prompt(cfg), DEDUPE_ALLOWED_TOOLS, cfg.dedupe_model
    )


def build_results_command(cfg: Config) -> list[str]:
    return _command(
        cfg, build_results_prompt(cfg), RESULTS_ALLOWED_TOOLS, cfg.results_model
    )


def subagent_env(cfg: Config) -> dict[str, str]:
    """What the agent's environment gains for its collectors' model, if anything.

    An environment variable because there is no flag for it: `--model` sets the
    session's own model, and a subagent spawned without one inherits that.
    """
    if not cfg.subagent_model:
        return {}
    return {"CLAUDE_CODE_SUBAGENT_MODEL": cfg.subagent_model}


def run_agent(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """Invoke the research skill. Never raises on a failed run - inspect .ok."""
    return _run(
        cfg, build_command(cfg), cfg.output_path, cfg.findings_dir, log_path
    )


def run_live_agent(
    cfg: Config, handoff: LiveHandoff, log_path: Path | None = None
) -> AgentResult:
    """Invoke the livestream-check skill. Same contract as run_agent.

    `handoff` is required and carries both paths, so the file the prompt names
    and the file `_run` waits on can only ever be the same one.
    """
    return _run(
        cfg,
        build_live_command(cfg, handoff),
        handoff.output,
        cfg.live_findings_dir,
        log_path,
    )


def run_resource_agent(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """Invoke the resource-research skill. Same contract as run_agent."""
    return _run(
        cfg,
        build_resource_command(cfg),
        cfg.resource_output_path,
        cfg.resource_findings_dir,
        log_path,
    )


def run_timecodes_agent(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """Invoke the timecodes skill. Same contract as run_agent.

    No findings directory: this skill has no lanes to merge, so there is nothing
    for one to hold.
    """
    return _run(
        cfg,
        build_timecodes_command(cfg),
        cfg.timecodes_output_path,
        None,
        log_path,
    )


def run_dedupe_agent(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """Invoke the dedupe skill. Same contract as run_agent, no findings directory."""
    return _run(
        cfg, build_dedupe_command(cfg), cfg.dedupe_output_path, None, log_path
    )


def run_results_agent(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """Invoke the results skill. Same contract as run_agent."""
    return _run(
        cfg,
        build_results_command(cfg),
        cfg.results_output_path,
        cfg.results_findings_dir,
        log_path,
    )


def _run(
    cfg: Config,
    command: list[str],
    output_path: Path,
    findings_dir: Path | None = None,
    log_path: Path | None = None,
) -> AgentResult:
    if shutil.which(cfg.claude_bin) is None and not Path(cfg.claude_bin).exists():
        raise AgentError(f"claude executable not found: {cfg.claude_bin!r}")

    # A stale output file from a previous run must never be mistaken for this
    # run's result if the agent dies before writing.
    output_path.unlink(missing_ok=True)
    if findings_dir is not None:
        # Same hazard, one level down: the orchestrator reads its collectors'
        # files back by name, so yesterday's `source-01-*.json` sitting in the
        # directory would be read as this run's findings by a lane that died
        # before writing. Hand the agent an empty directory, always.
        findings_dir.mkdir(parents=True, exist_ok=True)
        for stale in findings_dir.glob("*.json"):
            stale.unlink(missing_ok=True)

    return invoke(
        command,
        cwd=cfg.project_dir,
        timeout=cfg.run_timeout_seconds,
        log_path=log_path,
        extra_env=subagent_env(cfg),
    )


def invoke(
    command: list[str],
    *,
    cwd: Path,
    timeout: int,
    log_path: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> AgentResult:
    """Run one `claude -p` command. Never raises on a failed run - inspect .ok.

    Everything here is about the subprocess and nothing about this project's
    pipelines: no Config, no handoff files, no findings directory. `_run` above
    is one caller and clears its files first; wsnotifier/bot.py is the other,
    and it has none to clear - it hands the agent an empty working directory and
    reads the answer off stdout.

    `extra_env` is set on top of the inherited environment and, unlike it, is
    logged: callers pass settings here, never credentials.
    """
    extra_env = extra_env or {}
    env = os.environ.copy()
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    env.update(extra_env)

    started = time.monotonic()
    started_at = dt.datetime.now(dt.timezone.utc)

    def _log(outcome: str, duration: float, stdout: str, stderr: str) -> Path | None:
        if log_path is None:
            return None
        return write_log(
            log_path, command, started_at, duration, outcome, stdout, stderr, extra_env
        )

    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            # This CLI build has no --max-turns, so the timeout is the only
            # bound on a runaway run.
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = _text(exc.stderr)
        duration = time.monotonic() - started
        # The partial output is the whole point of logging a timeout: it is the
        # only evidence of what the agent was doing when the clock ran out.
        return AgentResult(
            exit_code=-1,
            duration_seconds=duration,
            timed_out=True,
            cost_usd=None,
            result_text=None,
            stderr=stderr,
            log_path=_log("timed out", duration, _text(exc.stdout), stderr),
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
        log_path=_log(
            f"exit {completed.returncode}",
            duration,
            completed.stdout or "",
            completed.stderr or "",
        ),
    )


def _text(raw: str | bytes | None) -> str:
    """A captured pipe as text. TimeoutExpired hands back bytes on some paths."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw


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
