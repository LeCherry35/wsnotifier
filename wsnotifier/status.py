"""What a run is doing, from outside the process doing it.

Read-only from end to end. It writes nothing and, in particular, it never takes
an advisory lock - it reads `pg_locks` instead. Calling `pg_try_advisory_lock`
to find out whether the lock was free would *acquire* it, which is the one thing
a status command must never do to a pipeline that uses that lock for mutual
exclusion.

It answers two questions a report row cannot answer on its own:

- **Is anything actually running?** `_open_report` commits `status='running'`
  before the agent starts, so a run killed at the console - or a machine that
  lost power - leaves a row that says `running` for ever. The advisory lock is
  held by a live session and released by the server the moment that session
  dies, so a `running` row with no lock behind it is a dead run, and saying so
  is most of this module's value.

- **How far has it got?** The agent writes its output file once, at the end, so
  until then that file says nothing. Its collectors each write a findings file
  as they finish, which makes the findings directory the only progress signal an
  orchestrator run emits while it is still working.

`live` is one section covering two report kinds. The 07:00 sweep (`live`) and a
tick of the retry ladder (`live_due`) are separate runs and separate rows, but
they share a lock, a set of handoff files and everything this module has to say
about them, so they are read together. The lock is still what proves something
is running: a row can be stale, and between taking the lock and opening its row
a run has no row at all.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from wsnotifier.config import Config
from wsnotifier.db import LIVE_LOCK_KEY, LOCK_KEY, RESOURCE_LOCK_KEY
from wsnotifier.models import Report

#: How long a run may go before `agent.py` kills it. Only the agent step is
#: bounded, so this is a floor on the deadline rather than the deadline itself -
#: the export and ingest either side of it are not counted.
_TIMEOUT_NOTE = "the agent step only; export and ingest are not counted"

#: Widest label any row uses ("known resources"), so every value lines up.
_LABEL_WIDTH = 15


#: Each pipeline's handoff files, in the order a run touches them - so the last
#: one that exists is roughly where the run has got to.
def _research_paths(cfg: Config) -> list[tuple[str, Path]]:
    return [
        ("known events", cfg.known_events_path),
        ("registry", cfg.registry_path),
        ("iwwf covered", cfg.iwwf_covered_path),
        ("seeds", cfg.seeds_path),
        ("findings", cfg.findings_dir),
        ("merge", cfg.merge_path),
        ("output", cfg.output_path),
    ]


def _resource_paths(cfg: Config) -> list[tuple[str, Path]]:
    return [
        ("known resources", cfg.known_resources_path),
        ("targets", cfg.resource_targets_path),
        ("findings", cfg.resource_findings_dir),
        ("output", cfg.resource_output_path),
    ]


def _live_paths(cfg: Config) -> list[tuple[str, Path]]:
    return [
        ("todays events", cfg.todays_events_path),
        ("findings", cfg.live_findings_dir),
        ("output", cfg.livestream_output_path),
    ]


#: Keyed by `Report.kind`, except `live`, which stands for two of them. Order is
#: the order `render` prints them.
PIPELINES: dict[str, tuple[int, Callable[[Config], list[tuple[str, Path]]]]] = {
    "research": (LOCK_KEY, _research_paths),
    "resource": (RESOURCE_LOCK_KEY, _resource_paths),
    "live": (LIVE_LOCK_KEY, _live_paths),
}

#: The report kinds one section covers, where that is more than its own name.
#: Only `live` needs an entry: a sweep and a ladder tick are separate runs with
#: separate rows, but one lock and one set of handoff files, so they are read as
#: one pipeline here.
PIPELINE_KINDS: dict[str, tuple[str, ...]] = {
    "live": ("live", "live_due"),
    # `iwwf-research` and `cwsa-research` alone take the research lock and write
    # the same rows.
    "research": ("research", "iwwf", "cwsa"),
}


def _kinds(pipeline: str) -> tuple[str, ...]:
    return PIPELINE_KINDS.get(pipeline, (pipeline,))


@dataclass(frozen=True, slots=True)
class Artifact:
    label: str
    path: Path
    exists: bool
    #: File size, or for a directory the number of JSON files in it - one per
    #: collector that has finished.
    size: int | None
    modified: dt.datetime | None
    is_dir: bool


@dataclass(frozen=True, slots=True)
class PipelineStatus:
    kind: str
    lock_held: bool
    #: The newest `running` row of any kind this section covers, if there is
    #: one. None is not proof nothing is running - see `orphan_lock`.
    running: Report | None
    artifacts: list[Artifact]

    @property
    def stale(self) -> bool:
        """A row that claims to be running with no live session behind it.

        The run died without closing its row. Nothing is going to close it now -
        the next run inserts its own - so the count is only ever a reading aid.
        """
        return self.running is not None and not self.lock_held

    @property
    def orphan_lock(self) -> bool:
        """A held lock with no `running` row: a run between the two.

        Every pipeline takes its lock before it opens its row - the livestream
        check by a whole export, because it will not open one at all on a day
        with no events. So this is the normal look of a run in its first
        seconds, not a fault.
        """
        return self.running is None and self.lock_held


def held_locks(engine: Engine) -> set[int]:
    """The advisory-lock keys some session currently holds, read not taken.

    `pg_locks` splits the bigint key `pg_try_advisory_lock` was given across
    `classid` (high 32 bits) and `objid` (low 32), so it is reassembled here.
    Every key this project uses fits in 32 bits, but doing it properly costs one
    shift and survives a fourth pipeline picking a larger one.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT (classid::bigint << 32) | objid::bigint AS key "
                "FROM pg_locks WHERE locktype = 'advisory' AND granted"
            )
        )
        return {int(row.key) for row in rows}


def _artifact(label: str, path: Path) -> Artifact:
    try:
        stat = path.stat()
    except OSError:
        return Artifact(label, path, False, None, None, False)

    is_dir = path.is_dir()
    if is_dir:
        # One file per finished collector. Counting them is the whole point:
        # this is the only number that moves while the agent is working.
        size = len(list(path.glob("*.json")))
    else:
        size = stat.st_size
    modified = dt.datetime.fromtimestamp(stat.st_mtime, dt.timezone.utc)
    return Artifact(label, path, True, size, modified, is_dir)


def _running(session: Session, kinds: tuple[str, ...]) -> Report | None:
    """The newest `running` row across these kinds.

    Newest-of-several is unambiguous for the only section that passes more than
    one: `live` and `live_due` share an advisory lock, so at most one of them
    can be running at a time.
    """
    stmt = (
        select(Report)
        .where(Report.kind.in_(kinds), Report.status == "running")
        .order_by(Report.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def recent(session: Session, limit: int) -> list[Report]:
    """The last few runs of any kind, newest first."""
    stmt = select(Report).order_by(Report.id.desc()).limit(limit)
    return list(session.scalars(stmt))


def collect(session: Session, engine: Engine, cfg: Config) -> list[PipelineStatus]:
    """One PipelineStatus per pipeline. Never raises on a pipeline that is idle."""
    locks = held_locks(engine)
    statuses = []
    for kind, (lock_key, paths) in PIPELINES.items():
        running = _running(session, _kinds(kind))
        statuses.append(
            PipelineStatus(
                kind=kind,
                lock_held=lock_key in locks,
                running=running,
                artifacts=[_artifact(label, path) for label, path in paths(cfg)],
            )
        )
    return statuses


def _duration(seconds: float) -> str:
    """`92m 04s`, not `0:01:32.000381`. Read at a glance beside a timeout."""
    total = int(seconds)
    if total < 0:
        total = 0
    minutes, secs = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    return f"{minutes}m {secs:02d}s"


def _size(artifact: Artifact) -> str:
    if artifact.is_dir:
        return f"{artifact.size} file(s)"
    return f"{artifact.size} byte(s)"


def _row(label: str, value: str) -> str:
    """One indented `label   value` line. All of them share a column."""
    return f"  {label:<{_LABEL_WIDTH}} {value}"


def render(
    statuses: list[PipelineStatus],
    history: list[Report],
    cfg: Config,
    now: dt.datetime,
) -> str:
    lines: list[str] = []

    for status in statuses:
        if status.running is None and not status.lock_held:
            lines.append(f"{status.kind}: idle")
            lines.append("")
            continue

        report = status.running
        if report is not None:
            started = report.started_at
            elapsed = (now - started).total_seconds()
            lines.append(f"{status.kind}: run #{report.id} running")
            lines.append(
                _row(
                    "started",
                    f"{started:%Y-%m-%d %H:%M:%S %z} ({_duration(elapsed)} ago)",
                )
            )
            remaining = cfg.run_timeout_seconds - elapsed
            deadline = started + dt.timedelta(seconds=cfg.run_timeout_seconds)
            if remaining > 0:
                lines.append(
                    _row(
                        "agent timeout",
                        f"{_duration(cfg.run_timeout_seconds)}, kills at "
                        f"{deadline.astimezone(started.tzinfo):%H:%M:%S} "
                        f"({_duration(remaining)} left)",
                    )
                )
            else:
                lines.append(
                    _row(
                        "agent timeout",
                        f"{_duration(cfg.run_timeout_seconds)}, passed "
                        f"{_duration(-remaining)} ago - {_TIMEOUT_NOTE}",
                    )
                )
        else:
            lines.append(f"{status.kind}: running (no report row)")

        if status.stale:
            lines.append(
                _row(
                    "lock",
                    "NOT held - nothing is running this. The row is stale: the "
                    "run died without closing it.",
                )
            )
        elif status.orphan_lock:
            lines.append(_row("lock", "held - a run is in flight"))
        else:
            lines.append(_row("lock", "held - a live session is running this"))

        for artifact in status.artifacts:
            if not artifact.exists:
                lines.append(_row(artifact.label, "-"))
                continue
            age = _duration((now - artifact.modified).total_seconds())
            lines.append(_row(artifact.label, f"{_size(artifact)}, {age} ago"))

        # Written when the agent step ends, so during a run this names a file
        # that does not exist yet. Printed anyway: it is where to look next.
        if report is not None:
            lines.append(_row("agent log", str(cfg.agent_log_path(report.id))))
        lines.append("")

    if history:
        lines.append("recent runs (newest first)")
        for report in history:
            when = f"{report.started_at:%Y-%m-%d %H:%M}"
            took = (
                f" {report.agent_duration_seconds}s agent"
                if report.agent_duration_seconds is not None
                else ""
            )
            lines.append(
                f"  #{report.id:<4} {report.kind:<9} {report.status:<18} {when}{took}"
            )
            if report.error:
                # The first line only: an agent failure's error is its
                # summary followed by the envelope fields and trimmed output,
                # which belongs in `reports_get`, not in a one-screen status.
                first = report.error.strip().splitlines()[0] if report.error.strip() else ""
                lines.append(f"        {first}")

    return "\n".join(lines).rstrip() + "\n"
