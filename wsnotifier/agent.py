"""Headless `claude -p` invocation: the one non-deterministic step."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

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

#: The feed review too: the channel's last days in one file, one verdict out.
REVIEW_ALLOWED_TOOLS = TIMECODES_ALLOWED_TOOLS

#: The results skill is an orchestrator - one lane per event - with the web.
RESULTS_ALLOWED_TOOLS = ALLOWED_TOOLS

PROMPT_TEMPLATE = (
    "Run the wakesurf-event-research skill with arguments in this order. "
    "Registry {registry}. Known events {known}. Merge {merge}. "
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


REVIEW_PROMPT_TEMPLATE = (
    "Run the wakesurf-feed-review skill with arguments in this order. "
    "Feed {feed}. Output {output}. "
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
    #: From the --output-format json envelope, None when there was none. The
    #: CLI reports an API failure here and nowhere else: a refused token comes
    #: back as exit 1 with `is_error: true`, `terminal_reason: "api_error"`,
    #: `api_error_status: 401` - and `subtype: "success"`, so subtype alone says
    #: nothing (tests/fixtures/agent/).
    is_error: bool | None = None
    subtype: str | None = None
    api_error_status: int | None = None
    terminal_reason: str | None = None
    structured_output: Any = None
    session_id: str | None = None
    #: Whether stdout parsed as an envelope at all. False is the CLI dying
    #: before it could write one - a crash, a Node error.
    envelope: bool = False
    #: A kind the caller already knows, which `classify` takes as given. Set by
    #: the worker client (wsnotifier/workers.py) for what no envelope can say:
    #: the worker unreachable, busy or restarted, or its answer refused there.
    failure_kind: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.exit_code == 0
            and not self.timed_out
            and not self.is_error
            and self.failure_kind is None
        )

    @property
    def failure(self) -> AgentFailure | None:
        """What went wrong, classified, or None for a run that succeeded."""
        return classify(self)


#: Every value `reports.failure_kind` can hold. The first nine come from the
#: agent process (`classify`, `failure_from_error`); the next two from the file
#: it was meant to write, judged after a clean exit (`output_failure`); the
#: last three from the agent worker's HTTP API (wsnotifier/workers.py).
FAILURE_KINDS = (
    "not_installed",
    "timeout",
    "auth",
    "limit",
    "api_error",
    "max_turns",
    "exec_error",
    "bad_envelope",
    "unknown",
    "no_output",
    "invalid_output",
    "worker_unreachable",
    "worker_busy",
    "job_lost",
)

#: What an operator does about each kind. The summary ends with it, so the alert
#: says the fix and not only the fault.
FAILURE_HINTS = {
    "not_installed": "Check CLAUDE_BIN and that the CLI is installed in the image.",
    "timeout": "The run hit RUN_TIMEOUT_SECONDS; the log shows where it was.",
    "auth": (
        "Run `claude setup-token` on a machine with a browser and replace "
        "CLAUDE_CODE_OAUTH_TOKEN in .env (docs/deploy.md step 2)."
    ),
    "limit": "Subscription or rate limit; it clears on its own at the reset time.",
    "api_error": "Anthropic API trouble (overload, outage, network); usually transient.",
    "max_turns": "The agent ran out of turns before finishing.",
    "exec_error": "The CLI reported an error during the run; see the log.",
    "bad_envelope": "The CLI died without a JSON result; stderr says why.",
    "unknown": "Unclassified; read the log.",
    "no_output": "The agent exited cleanly but never wrote its output file.",
    "invalid_output": "The agent's output file failed schema validation.",
    "worker_unreachable": (
        "Is the `agents` profile up, and does app's token for that worker "
        "(WSN_WORKER_NO_WEB_TOKEN, WSN_WORKER_WEB_TOKEN) hash to its WSN_WORKER_TOKEN_SHA256?"
    ),
    "worker_busy": "Another job is running on the worker; this one retries next run.",
    "job_lost": "The worker restarted mid-job; it retries next run.",
}

# Only ever matched against the result text and stderr of a run that already
# failed, so a research summary that mentions "expired" cannot trip them.
_AUTH_RE = re.compile(
    r"/login|not logged in|failed to authenticate|oauth|invalid api key|"
    r"authentication_error|unauthori[sz]ed|token (?:has )?expired",
    re.IGNORECASE,
)
_LIMIT_RE = re.compile(
    r"usage limit|limit reached|rate.?limit|credit balance|too many requests",
    re.IGNORECASE,
)
_API_RE = re.compile(
    r"overloaded|internal server error|api error|service unavailable|"
    r"econnreset|etimedout|enotfound|econnrefused|socket hang up",
    re.IGNORECASE,
)
#: Not a failure on its own - agent-8.log carries it on a run that exited 0 and
#: did its work - so it only ever lands in the detail, as a note.
_BG_KILLED_RE = re.compile(r"background tasks still running", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class AgentFailure:
    kind: str
    #: One line: the kind, what the CLI said, what to do about it.
    summary: str
    #: The numbers and trimmed text behind it.
    detail: str

    def describe(self) -> str:
        """Summary and detail together: what `reports.error` holds."""
        return f"{self.summary}\n\n{self.detail}"


def _first_line(text: str | None, limit: int = 200) -> str:
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def _trim(text: str | None, limit: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + " [...]"


def _kind(result: AgentResult) -> str:
    if result.failure_kind is not None:
        return result.failure_kind
    if result.timed_out:
        return "timeout"
    text = f"{result.result_text or ''}\n{result.stderr or ''}"
    status = result.api_error_status
    if status in (401, 403) or _AUTH_RE.search(text):
        return "auth"
    if status == 429 or _LIMIT_RE.search(text):
        return "limit"
    if (status is not None and status >= 500) or _API_RE.search(text):
        return "api_error"
    if result.terminal_reason == "api_error":
        return "api_error"
    if result.subtype == "error_max_turns" or "max_turns" in (result.terminal_reason or ""):
        return "max_turns"
    if not result.envelope:
        return "bad_envelope"
    if result.is_error or (result.subtype or "").startswith("error"):
        return "exec_error"
    return "unknown"


def classify(result: AgentResult) -> AgentFailure | None:
    """Name what went wrong with one run, or None if nothing did.

    Structured fields first - the envelope's `api_error_status` is the CLI's own
    word on an API refusal - and text only where they are silent: "Not logged
    in · Please run /login" arrives with `api_error_status: null`.
    """
    if result.ok:
        return None
    kind = _kind(result)
    if kind == "timeout":
        said = f"no result after {result.duration_seconds:.0f}s"
    else:
        said = (
            _first_line(result.result_text)
            or _first_line(result.stderr)
            or f"exit {result.exit_code}, no output"
        )
    if result.api_error_status is not None:
        said += f" (HTTP {result.api_error_status})"
    summary = f"{kind}: {said}. {FAILURE_HINTS[kind]}"

    lines = [
        f"exit={result.exit_code} timed_out={result.timed_out} "
        f"seconds={result.duration_seconds:.1f} cost_usd={result.cost_usd}",
        f"is_error={result.is_error} subtype={result.subtype} "
        f"api_error_status={result.api_error_status} "
        f"terminal_reason={result.terminal_reason} envelope={result.envelope}",
    ]
    if result.log_path is not None:
        lines.append(f"log {result.log_path}")
    if _BG_KILLED_RE.search(result.stderr or ""):
        lines.append("note: the CLI killed background tasks still running at exit")
    if result.result_text:
        lines += ["--- result ---", _trim(result.result_text)]
    if result.stderr:
        lines += ["--- stderr ---", _trim(result.stderr)]
    return AgentFailure(kind=kind, summary=summary, detail="\n".join(lines))


def failure_from_error(exc: AgentError) -> AgentFailure:
    """The agent could not be started at all (`_run`'s missing binary)."""
    return AgentFailure(
        kind="not_installed",
        summary=f"not_installed: {exc}. {FAILURE_HINTS['not_installed']}",
        detail=str(exc),
    )


def output_failure(
    exc: Exception, output_path: Path, log_path: Path | None = None
) -> AgentFailure:
    """A clean exit whose output file is missing or fails its schema."""
    kind = "invalid_output" if output_path.exists() else "no_output"
    lines = [f"output {output_path}"]
    if log_path is not None:
        lines.append(f"log {log_path}")
    lines.append(_trim(str(exc)))
    return AgentFailure(
        kind=kind,
        summary=f"{kind}: {_first_line(str(exc))}. {FAILURE_HINTS[kind]}",
        detail="\n".join(lines),
    )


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
        # The merge's judgement. `research_merge.assemble` writes the research
        # contract from it, so no agent writes `research-output.json`.
        merge=_agent_path(cfg.merge_path),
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


def build_review_prompt(cfg: Config) -> str:
    return REVIEW_PROMPT_TEMPLATE.format(
        feed=_agent_path(cfg.feed_path),
        output=_agent_path(cfg.review_output_path),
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


def build_review_command(cfg: Config) -> list[str]:
    return _command(
        cfg, build_review_prompt(cfg), REVIEW_ALLOWED_TOOLS, cfg.review_model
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
        cfg, build_command(cfg), cfg.merge_path, cfg.findings_dir, log_path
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


def run_review_agent(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """Invoke the feed-review skill. Same contract as run_agent, no findings directory."""
    return _run(
        cfg, build_review_command(cfg), cfg.review_output_path, None, log_path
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


#: The daily credentials check: the smallest call that still goes through the
#: API, so a refused token, an exhausted subscription or an outage shows up
#: within a day even on days no pipeline calls the agent.
PING_PROMPT = "Reply with the single word ok."
PING_MODEL = "haiku"
PING_TIMEOUT_SECONDS = 180


def build_ping_command(cfg: Config) -> list[str]:
    executable = shutil.which(cfg.claude_bin) or cfg.claude_bin
    return [
        executable,
        "-p",
        PING_PROMPT,
        "--output-format",
        "json",
        "--model",
        PING_MODEL,
    ]


def run_ping(cfg: Config, log_path: Path | None = None) -> AgentResult:
    """One trivial `claude -p`, in an empty directory. Raises AgentError like `_run`."""
    if shutil.which(cfg.claude_bin) is None and not Path(cfg.claude_bin).exists():
        raise AgentError(f"claude executable not found: {cfg.claude_bin!r}")
    with tempfile.TemporaryDirectory(prefix="wsn-ping-") as cwd:
        return invoke(
            build_ping_command(cfg),
            cwd=Path(cwd),
            timeout=PING_TIMEOUT_SECONDS,
            log_path=log_path,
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
    stdin: str | None = None,
    base_env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> AgentResult:
    """Run one `claude -p` command. Never raises on a failed run - inspect .ok.

    Everything here is about the subprocess and nothing about this project's
    pipelines: no Config, no handoff files, no findings directory. `_run` above
    is one caller and clears its files first; wsnotifier/bot.py is the other,
    and it has none to clear - it hands the agent an empty working directory and
    reads the answer off stdout.

    `extra_env` is set on top of the inherited environment and, unlike it, is
    logged: callers pass settings here, never credentials.

    `base_env`, when given, replaces the inherited environment as the starting
    point - the agent worker passes an allowlist, credentials included, and it
    is not logged either. `stdin` is written to the process's standard input.
    `cancel_event`, when set, stops the run and its whole process tree; the
    result is then a failed one.
    """
    extra_env = extra_env or {}
    env = (base_env if base_env is not None else os.environ).copy()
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
        if cancel_event is None:
            completed = subprocess.run(
                command,
                cwd=cwd,
                env=env,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                # This CLI build has no --max-turns, so the timeout is the only
                # bound on a runaway run.
                timeout=timeout,
                check=False,
            )
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            returncode = completed.returncode
        else:
            returncode, stdout, stderr = _run_cancellable(
                command, cwd, env, stdin, timeout, cancel_event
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
    envelope = _parse_envelope(stdout)
    return AgentResult(
        exit_code=returncode,
        duration_seconds=duration,
        timed_out=False,
        cost_usd=envelope.cost,
        result_text=envelope.result,
        stderr=stderr,
        is_error=envelope.is_error,
        subtype=envelope.subtype,
        api_error_status=envelope.api_error_status,
        terminal_reason=envelope.terminal_reason,
        structured_output=envelope.structured_output,
        session_id=envelope.session_id,
        envelope=envelope.parsed,
        log_path=_log(f"exit {returncode}", duration, stdout, stderr),
    )


def _run_cancellable(
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    stdin: str | None,
    timeout: int,
    cancel_event: threading.Event,
) -> tuple[int, str, str]:
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=os.name != "nt",
        creationflags=creationflags,
    )
    deadline = time.monotonic() + timeout
    pending_input = stdin
    while True:
        if cancel_event.is_set():
            _terminate_process_tree(process)
            stdout, stderr = process.communicate()
            return process.returncode or -1, stdout or "", stderr or ""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _terminate_process_tree(process)
            stdout, stderr = process.communicate()
            raise subprocess.TimeoutExpired(command, timeout, stdout, stderr)
        try:
            stdout, stderr = process.communicate(
                input=pending_input, timeout=min(0.25, remaining)
            )
            return process.returncode, stdout or "", stderr or ""
        except subprocess.TimeoutExpired:
            pending_input = None


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
        if process.poll() is None:
            process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _text(raw: str | bytes | None) -> str:
    """A captured pipe as text. TimeoutExpired hands back bytes on some paths."""
    if raw is None:
        return ""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", "replace")
    return raw


@dataclass(frozen=True, slots=True)
class Envelope:
    """The fields of one --output-format json result this project reads."""

    parsed: bool = False
    cost: Decimal | None = None
    result: str | None = None
    is_error: bool | None = None
    subtype: str | None = None
    api_error_status: int | None = None
    terminal_reason: str | None = None
    structured_output: Any = None
    session_id: str | None = None


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _parse_envelope(stdout: str) -> Envelope:
    """Pull cost, the human summary and the error fields out of --output-format json.

    The envelope is a convenience, not part of the contract: a malformed one
    costs us the cost figure and the classification, not the run.
    """
    try:
        envelope = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return Envelope(result=stdout or None)
    if not isinstance(envelope, dict):
        return Envelope(result=stdout or None)

    cost = envelope.get("total_cost_usd")
    try:
        cost_dec = Decimal(str(cost)) if cost is not None else None
    except ArithmeticError:
        cost_dec = None
    is_error = envelope.get("is_error")
    status = envelope.get("api_error_status")
    return Envelope(
        parsed=True,
        cost=cost_dec,
        result=_str_or_none(envelope.get("result")),
        is_error=is_error if isinstance(is_error, bool) else None,
        subtype=_str_or_none(envelope.get("subtype")),
        api_error_status=(
            status if isinstance(status, int) and not isinstance(status, bool) else None
        ),
        terminal_reason=_str_or_none(envelope.get("terminal_reason")),
        structured_output=envelope.get("structured_output"),
        session_id=_str_or_none(envelope.get("session_id")),
    )
