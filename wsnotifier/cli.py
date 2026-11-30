"""Command line entry point: each stage alone, or `research` for the whole chain."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from wsnotifier import agent as agent_mod
from wsnotifier import alerts as alerts_mod
from wsnotifier import athletes as athletes_mod
from wsnotifier import audit as audit_mod
from wsnotifier import cwsa as cwsa_mod
from wsnotifier import cwsa_research as cwsa_research_mod
from wsnotifier import rideline as rideline_mod
from wsnotifier import dedupe as dedupe_mod
from wsnotifier import feed as feed_mod
from wsnotifier import iwwf as iwwf_mod
from wsnotifier import iwwf_owned as iwwf_owned_mod
from wsnotifier import iwwf_research as iwwf_research_mod
from wsnotifier import iwwfea as iwwfea_mod
from wsnotifier import leads as leads_mod
from wsnotifier import livestream as livestream_mod
from wsnotifier import publish as publish_mod
from wsnotifier import registry as registry_mod
from wsnotifier import render as render_mod
from wsnotifier import research_checks as research_checks_mod
from wsnotifier import research_lanes as research_lanes_mod
from wsnotifier import research_merge as research_merge_mod
from wsnotifier import research_seeds as research_seeds_mod
from wsnotifier import resources as resources_mod
from wsnotifier import results as results_mod
from wsnotifier import status as status_mod
from wsnotifier import stream_review as stream_review_mod
from wsnotifier import streams as streams_mod
from wsnotifier import summary as summary_mod
from wsnotifier import telegram as telegram_mod
from wsnotifier import timecodes as timecodes_mod
from wsnotifier import transcript as transcript_mod
from wsnotifier import watches as watches_mod
from wsnotifier import workers as workers_mod
from wsnotifier import youtube as youtube_mod
from wsnotifier import youtube_api as youtube_api_mod
from wsnotifier import ytchannel as ytchannel_mod
from wsnotifier.config import Config, ConfigError, load_config, require_telegram
from wsnotifier.db import (
    LIVE_LOCK_KEY,
    RESOURCE_LOCK_KEY,
    advisory_lock,
    make_engine,
    make_session_factory,
)
from wsnotifier.export import export_known_events
from wsnotifier.ingest import ingest
from wsnotifier.livestream import load_and_verify, render_summary
from wsnotifier.models import (
    LEAD_STATES,
    Event,
    EventStream,
    Location,
    Report,
    Sportsman,
)
from wsnotifier.render import (
    POSTABLE_STATUSES,
    content_hash,
    render_day,
    render_digest,
    render_event,
    render_week,
)
from wsnotifier.validate import ValidationFailed, load_and_validate

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _open_report(session: Session, cfg: Config, kind: str = "research") -> Report:
    """Insert the run's report row up front and commit it.

    It has to exist before ingest - events.first_seen_report_id points at it -
    and committing now means a crash mid-run still leaves the row behind.

    `lookahead_days` scopes event discovery and means nothing to a resource or
    livestream run, so it is left null on those. The livestream check has a day
    rather than a window: the sweep takes `_now().date()` and the ladder takes
    each watch's own `watch_day`, and neither is a lookahead.
    """
    lookahead = cfg.lookahead_days if kind in ("research", "iwwf", "cwsa") else None
    report = Report(status="running", kind=kind, lookahead_days=lookahead)
    session.add(report)
    session.commit()
    return report


def _close_report(
    factory: sessionmaker[Session],
    report_id: int,
    status: str,
    error: str | None = None,
    failure_kind: str | None = None,
    comment: str | None = None,
) -> Report:
    """Stamp the outcome in a fresh session, so it survives a rolled-back ingest."""
    with factory() as session:
        report = session.get(Report, report_id)
        assert report is not None
        report.status = status
        report.finished_at = _now()
        if error:
            report.error = error[:8000]
        if failure_kind:
            report.failure_kind = failure_kind
        if comment:
            report.comment = comment
        session.commit()
        return report


def _agent_failed(
    cfg: Config,
    pipeline: str,
    failure: agent_mod.AgentFailure,
    factory: sessionmaker[Session] | None = None,
    report_id: int | None = None,
    status: str = "failed_agent",
) -> Report | None:
    """One agent failure, everywhere it needs to go: log, report row, alert.

    `factory` and `report_id` are None for the commands that keep no row
    (timecodes, results, agent-ping); those still log and alert. The
    row gets the classified kind and the readable description. `status` is
    `failed_validation` for an agent that exited cleanly but wrote nothing
    usable - still the agent's failure, and still alerted.
    """
    _log(f"agent failure: {failure.summary}")
    report = None
    if factory is not None and report_id is not None:
        report = _close_report(
            factory, report_id, status, failure.describe(), failure.kind
        )
    alerts_mod.notify_failure(cfg, pipeline, failure, report_id=report_id)
    return report


def _agent_ok(cfg: Config, pipeline: str) -> None:
    """The agent ran and its output validated: clear any alert it disproves."""
    alerts_mod.notify_success(cfg, pipeline)


def _log(message: str) -> None:
    summary_mod.use_utf8_stdout()
    print(message, flush=True)


def _agent_log(result: agent_mod.AgentResult) -> str:
    head = (
        f"agent exit={result.exit_code} timed_out={result.timed_out} "
        f"seconds={result.duration_seconds:.1f} cost_usd={result.cost_usd}"
    )
    # The path first, so a run that failed says where to look before it says
    # anything long. On a failure the summary below is usually the useless half.
    if result.log_path is not None:
        head += f"\nlog {result.log_path}"
    tail = result.result_text or result.stderr
    return f"{head}\n{tail}" if tail else head


def _iwwf_step(
    cfg: Config, session: Session, report: Report
) -> iwwf_research_mod.Outcome | None:
    """IWWF research inside `report`, committed on its own. Never raises.

    Best-effort by design. EMS being down, or a page this run could not turn
    into a valid record, costs the run its IWWF competitions and nothing else:
    the stored IWWF rows stay as they were, and the agent's half of `research`
    still runs. Committed here rather than with the agent's ingest, so an agent
    failure later does not undo it.
    """
    try:
        outcome = iwwf_research_mod.run(
            session, cfg, report, log_path=cfg.agent_log_path(f"iwwf-{report.id}")
        )
    except iwwf_mod.IwwfError as exc:
        session.rollback()
        _log(f"iwwf research failed, continuing without it: {exc}")
        alerts_mod.notify_source_failure(cfg, "iwwf-source", str(exc), report_id=report.id)
        return None
    except ValidationFailed as exc:
        session.rollback()
        _log(f"iwwf research built an invalid payload; nothing written: {exc}")
        return None
    except Exception as exc:  # noqa: BLE001 - a parser bug costs IWWF, never the run
        session.rollback()
        _log(f"iwwf research crashed, continuing without it: {exc!r}")
        alerts_mod.notify_source_failure(
            cfg, "iwwf-source", f"crashed: {exc!r}", report_id=report.id
        )
        return None

    report.agent_cost_usd = outcome.enrich_cost_usd
    session.commit()
    _log(outcome.summary())
    alerts_mod.notify_success(cfg, "iwwf-source")
    # The enrichment step is optional - research goes on without its fields -
    # so its failure fails nothing and would otherwise pass unseen.
    if outcome.enrich_failure is not None:
        _agent_failed(cfg, "iwwf", outcome.enrich_failure, report_id=report.id)
    elif outcome.enrich_called:
        _agent_ok(cfg, "iwwf")
    if outcome.counts is not None:
        _log_ingest_links(cfg, outcome.counts, report.id)
    return outcome


def _cwsa_step(
    cfg: Config, session: Session, report: Report
) -> cwsa_research_mod.Outcome | None:
    """CWSA research inside `report`, committed on its own. Never raises.

    Best-effort, as `_iwwf_step` is. None means thecwsa.org could not be read
    or no longer parses (`cwsa.CwsaError`): that is alerted, and the caller
    gives the agent the CWSA lane back for this run instead of owning CWSA.
    """
    try:
        outcome = cwsa_research_mod.run(
            session, cfg, report, log_path=cfg.agent_log_path(f"cwsa-{report.id}")
        )
    except cwsa_mod.CwsaError as exc:
        session.rollback()
        _log(f"cwsa research failed, the agent covers CWSA this run: {exc}")
        alerts_mod.notify_source_failure(cfg, "cwsa-source", str(exc), report_id=report.id)
        return None
    except ValidationFailed as exc:
        session.rollback()
        _log(f"cwsa research built an invalid payload; the agent covers CWSA this run: {exc}")
        alerts_mod.notify_source_failure(
            cfg, "cwsa-source", f"invalid payload: {exc}", report_id=report.id
        )
        return None
    except Exception as exc:  # noqa: BLE001 - a parser bug falls back like a guard
        session.rollback()
        _log(f"cwsa research crashed; the agent covers CWSA this run: {exc!r}")
        alerts_mod.notify_source_failure(
            cfg, "cwsa-source", f"crashed: {exc!r}", report_id=report.id
        )
        return None

    if outcome.enrich_cost_usd is not None:
        report.agent_cost_usd = (report.agent_cost_usd or Decimal(0)) + outcome.enrich_cost_usd
    session.commit()
    _log(outcome.summary())
    if outcome.missing:
        # The list parsed, so this is not a fallback: alert, and leave the rows.
        alerts_mod.notify_source_failure(
            cfg,
            "cwsa-source",
            f"stored upcoming event(s) no longer on CWSA's lists: {', '.join(outcome.missing)}",
            report_id=report.id,
        )
    else:
        alerts_mod.notify_success(cfg, "cwsa-source")
    if outcome.enrich_failure is not None:
        _agent_failed(cfg, "cwsa", outcome.enrich_failure, report_id=report.id)
    elif outcome.enrich_called:
        _agent_ok(cfg, "cwsa")
    if outcome.counts is not None:
        _log_ingest_links(cfg, outcome.counts, report.id)
    return outcome


def _owned_hosts(cwsa_outcome: cwsa_research_mod.Outcome | None) -> tuple[str, ...]:
    """This run's owned hosts: CWSA only when its step read the site."""
    if cwsa_outcome is None:
        return iwwf_owned_mod.IWWF_HOSTS
    return iwwf_owned_mod.PREFETCH_HOSTS


def _fold_prefetch(report: Report, *outcomes) -> None:
    """Add each prefetch step's counts and summary to a row the agent's ingest rewrote."""
    summaries = []
    for outcome in outcomes:
        if outcome is None or outcome.counts is None:
            continue
        counts = outcome.counts
        report.new_count = (report.new_count or 0) + counts.new
        report.changed_count = (report.changed_count or 0) + counts.changed
        report.verified_count = (report.verified_count or 0) + counts.verified
        summaries.append(outcome.summary())
    report.comment = "\n\n".join(filter(None, [*summaries, report.comment]))


def _assembled_payload(cfg: Config) -> dict:
    """`merge.json` and `findings/` into `research-output.json`, validated.

    Raises `research_merge.AssembleError` for a judgement that breaks its
    contract, and `ValidationFailed` for an output that does.
    """
    research_merge_mod.write_output(
        findings_dir=cfg.findings_dir,
        merge_path=cfg.merge_path,
        known_path=cfg.known_events_path,
        registry_path=cfg.registry_path,
        output_path=cfg.output_path,
    )
    return load_and_validate(cfg.output_path, cfg.schema_path)


def _research_window(cfg: Config) -> tuple[dt.date, dt.date]:
    today = _now().date()
    return today, today + dt.timedelta(days=cfg.lookahead_days)


def _checked(cfg: Config, session: Session, payload: dict) -> dict:
    """The agent's payload after `research_checks`, each drop logged and on the comment."""
    payload, dropped = research_checks_mod.apply(session, payload, _research_window(cfg))
    for line in dropped:
        _log(f"dropped by research_checks: {line}")
    if dropped:
        report = payload["report"]
        lines = [f"dropped: {line}" for line in dropped]
        payload = {
            **payload,
            "report": {**report, "comment": "\n".join(filter(None, [report["comment"], *lines]))},
        }
    return payload


#: Lane failures not worth a second try: they fail the same way again.
_NO_RETRY = frozenset({"auth", "limit"})


def _research_agent(cfg: Config, tag: object) -> agent_mod.AgentResult:
    """The research agent step: lanes on agent-web and a merge on agent-no-web.

    It leaves `findings/<lane>.json` and `merge.json` for `_assembled_payload`,
    and returns one AgentResult for the report row.
    """
    return _research_on_workers(cfg, tag)


def _lane_reason(run: agent_mod.AgentResult) -> str:
    """Why a lane has no findings, in one line: the kind and what was said, no hint."""
    kind = run.failure.kind if run.failure else "no_output"
    said = next(
        (line.strip() for line in (run.stderr or run.result_text or "").splitlines() if line.strip()),
        "",
    )
    return f"{kind}: {said[:200]}" if said else kind


def _with_one_retry(
    send: Callable[[int], object], count: int, keys: list[str]
) -> tuple[list[tuple[object, agent_mod.AgentResult]], list[agent_mod.AgentResult]]:
    """`count` lane jobs at once, each failed one retried once (not for auth or limit).

    Returns each lane's final (payload, run), and every run paid for.
    """
    outcomes = workers_mod.wait([send(n) for n in range(count)], log=_log)
    runs = [run for _, run in outcomes]
    retry = [
        n for n, (payload, run) in enumerate(outcomes)
        if payload is None and (run.failure is None or run.failure.kind not in _NO_RETRY)
    ]
    if retry:
        _log(f"retrying {len(retry)} failed lane(s) once: {', '.join(keys[n] for n in retry)}")
        again = workers_mod.wait([send(n) for n in retry], log=_log)
        runs += [run for _, run in again]
        for n, outcome in zip(retry, again):
            outcomes[n] = outcome
    return outcomes, runs


def _combined(
    head: agent_mod.AgentResult,
    runs: list[agent_mod.AgentResult],
    started: float,
    lines: list[str],
    text: str | None = None,
) -> agent_mod.AgentResult:
    """`head` with every run's cost, the whole duration, and one line per lane."""
    costs = [run.cost_usd for run in runs if run.cost_usd is not None]
    return replace(
        head,
        cost_usd=sum(costs, Decimal(0)) if costs else None,
        duration_seconds=time.monotonic() - started,
        # The head's own text first: a failure's summary is its first line,
        # and that is what says what went wrong.
        result_text="\n".join(filter(None, [text if text is not None else head.result_text, *lines])),
    )


def _research_on_workers(cfg: Config, tag: object) -> agent_mod.AgentResult:
    """Every lane on agent-web at once, then one merge on agent-no-web.

    `app` writes every file in /work; no agent process sees it. A failed lane
    is retried once (not for auth or limit), and named to the merge as
    failed. With every lane failed there is no merge to pay for.
    """
    started = time.monotonic()
    # A stale file from a previous run must never be read as this one's.
    cfg.output_path.unlink(missing_ok=True)
    cfg.merge_path.unlink(missing_ok=True)
    cfg.findings_dir.mkdir(parents=True, exist_ok=True)
    for stale in cfg.findings_dir.glob("*.json"):
        stale.unlink(missing_ok=True)

    def read(path: Path) -> list:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    registry = read(cfg.registry_path)
    known = read(cfg.known_events_path)
    covered = read(cfg.iwwf_covered_path)
    today = _now().date()
    window = {
        "start": today.isoformat(),
        "end": (today + dt.timedelta(days=cfg.lookahead_days)).isoformat(),
    }
    lanes = research_lanes_mod.plan(registry, read(cfg.seeds_path))
    _log(f"research on workers: {len(lanes)} lane(s): {', '.join(lane.key for lane in lanes)}")

    def send(n: int):
        lane = lanes[n]
        job_input = {"assignment": lane.assignment, "window": window, "covered": covered}
        size = workers_mod.input_size(job_input)
        if size > workers_mod.INPUT_LIMITS["event_lane"]:
            return agent_mod.AgentResult(
                -1, 0.0, False, None, None,
                f"lane input too large: {size} bytes", failure_kind="invalid_output",
            )
        return workers_mod.submit(
            cfg.worker_web_target,
            "event_lane",
            job_input,
            model=cfg.research_model,
            timeout=cfg.lane_timeout_seconds,
            log_path=cfg.agent_log_path(f"{tag}-{lane.key}"),
            log=_log,
        )

    outcomes, runs = _with_one_retry(send, len(lanes), [lane.key for lane in lanes])

    merge_lanes: list[dict] = []
    lines: list[str] = []
    for lane, (payload, run) in zip(lanes, outcomes):
        if payload is not None:
            (cfg.findings_dir / f"{lane.key}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            count = len(payload.get("candidates") or [])
            merge_lanes.append({"key": lane.key, "trust": lane.trust, "status": "ok", "findings": payload})
            lines.append(f"{lane.key}: ok, {count} candidate(s)")
        else:
            reason = _lane_reason(run)
            merge_lanes.append({"key": lane.key, "trust": lane.trust, "status": "failed", "reason": reason})
            lines.append(f"{lane.key}: failed ({reason})")

    if all(entry["status"] == "failed" for entry in merge_lanes):
        first = next(run for _, run in outcomes)
        return _combined(first, runs, started, lines, "every lane failed; no merge")

    # Known events in whole, minus what this run's prefetch steps cover: no
    # lane may return those, so there is nothing to match them against.
    owned = {entry.get("source_url") for entry in covered}
    merge_input = {
        "lanes": merge_lanes,
        "known": [event for event in known if event.get("source_url") not in owned],
        "window": window,
    }
    size = workers_mod.input_size(merge_input)
    if size > workers_mod.INPUT_LIMITS["event_merge"]:
        refused = agent_mod.AgentResult(
            -1, 0.0, False, None, None,
            f"merge input too large: {size} bytes, add the known-events shortlist",
            failure_kind="invalid_output",
        )
        return _combined(refused, runs, started, lines, refused.stderr)

    # Queued, not refused, when agent-no-web is busy with a dedupe.
    merge = workers_mod.submit(
        cfg.worker_no_web_target,
        "event_merge",
        merge_input,
        model=cfg.research_model,
        timeout=cfg.merge_timeout_seconds,
        log_path=cfg.agent_log_path(f"{tag}-merge"),
        log=_log,
    )
    judgement, merge_run = workers_mod.wait([merge], log=_log)[0]
    if judgement is not None:
        cfg.merge_path.write_text(
            json.dumps(judgement, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return _combined(merge_run, [*runs, merge_run], started, lines)


def _results_agent(cfg: Config, events: list[dict]) -> tuple[agent_mod.AgentResult, dict[str, str]]:
    """The results lanes: one `results_lane` job per event on agent-web.

    The lanes' files land in `results_findings_dir` for `results.assemble`.
    Also returns why each failed lane failed, by event id.
    """
    return _results_on_workers(cfg, events)


def _results_on_workers(
    cfg: Config, events: list[dict]
) -> tuple[agent_mod.AgentResult, dict[str, str]]:
    """Every event's lane on agent-web at once; it queues them past its slots.

    A failed lane is retried once (not for auth or limit). With every lane
    failed the run failed; otherwise the failed events go to `not_found`.
    """
    started = time.monotonic()
    # Nothing stale may be read as this run's.
    cfg.results_output_path.unlink(missing_ok=True)
    cfg.results_findings_dir.mkdir(parents=True, exist_ok=True)
    for stale in cfg.results_findings_dir.glob("*.json"):
        stale.unlink(missing_ok=True)
    keys = [f"event-{n:02d}" for n in range(1, len(events) + 1)]
    _log(f"results on workers: {len(events)} lane(s)")

    def send(n: int):
        job_input = {"event": events[n]}
        size = workers_mod.input_size(job_input)
        if size > workers_mod.INPUT_LIMITS["results_lane"]:
            return agent_mod.AgentResult(
                -1, 0.0, False, None, None,
                f"lane input too large: {size} bytes", failure_kind="invalid_output",
            )
        return workers_mod.submit(
            cfg.worker_web_target,
            "results_lane",
            job_input,
            model=cfg.results_model,
            timeout=cfg.lane_timeout_seconds,
            log_path=cfg.agent_log_path(f"results-{keys[n]}"),
            log=_log,
        )

    outcomes, runs = _with_one_retry(send, len(events), keys)
    failed: dict[str, str] = {}
    lines: list[str] = []
    for key, event, (payload, run) in zip(keys, events, outcomes):
        if payload is not None:
            (cfg.results_findings_dir / f"{key}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            lines.append(f"{key}: {payload['status']}")
        else:
            failed[event["id"]] = reason = _lane_reason(run)
            lines.append(f"{key}: failed ({reason})")
    done = next((run for payload, run in outcomes if payload is not None), None)
    if done is None:
        return _combined(outcomes[0][1], runs, started, lines, "every lane failed"), failed
    return _combined(done, runs, started, lines), failed


def _record_agent_result(report: Report, result: agent_mod.AgentResult) -> None:
    report.agent_exit_code = result.exit_code
    report.agent_duration_seconds = Decimal(f"{result.duration_seconds:.3f}")
    report.agent_cost_usd = result.cost_usd


def _stamp_agent(
    factory: sessionmaker[Session], report_id: int, result: agent_mod.AgentResult
) -> None:
    """What the agent cost, in its own session. For the pipelines that keep none open.

    `research` and `source` hold one session across the whole run and can stamp
    the report they already have. The livestream commands deliberately do not -
    an agent call can take the whole `RUN_TIMEOUT_SECONDS` and holding a
    connection idle-in-transaction that long buys nothing here - so they reopen.

    Called before the run's outcome is known, so a timed-out run still records
    what it spent.
    """
    with factory() as session:
        report = session.get(Report, report_id)
        assert report is not None
        _record_agent_result(report, result)
        session.commit()


# --- subcommands ---------------------------------------------------------


def cmd_migrate(cfg: Config, args: argparse.Namespace) -> int:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    ini = Path(args.config) if args.config else cfg.project_dir / "alembic.ini"
    if not ini.is_file():
        _log(f"alembic.ini not found at {ini}")
        return EXIT_CONFIG
    command.upgrade(AlembicConfig(str(ini)), args.revision)
    return EXIT_OK


def cmd_export(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.output) if args.output else cfg.known_events_path
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        count = export_known_events(session, path)
        # The research agent's other input about what is stored, so a chain run
        # by hand (`export ; registry ; agent`) hands it the same pair.
        covered = iwwf_owned_mod.write_covered(session, cfg.iwwf_covered_path)
        _write_seeds(cfg, session, iwwf_owned_mod.PREFETCH_HOSTS)
    _log(f"exported {count} known event(s) to {path}")
    _log(f"iwwf covered: {covered} event(s) -> {cfg.iwwf_covered_path}")
    return EXIT_OK


def _write_seeds(cfg: Config, session: Session, hosts: tuple[str, ...]) -> None:
    """`seeds.json` (research_seeds.py). Never fails a run: without it the
    search lane only searches."""
    try:
        count = research_seeds_mod.write_seeds(session, cfg.seeds_path, hosts, cfg.seed_limit)
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        cfg.seeds_path.unlink(missing_ok=True)
        _log(f"seeds failed, searching without: {exc!r}")
        return
    _log(f"seeds: {count} page(s) -> {cfg.seeds_path}")


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    """What is running, how far it has got, and what ran before.

    Safe to run against a live pipeline from a second terminal - it writes
    nothing and takes no lock (wsnotifier/status.py).
    """
    engine = make_engine(cfg)
    factory = make_session_factory(engine)
    with factory() as session:
        statuses = status_mod.collect(session, engine, cfg)
        history = status_mod.recent(session, args.limit)
    _log(status_mod.render(statuses, history, cfg, _now()))
    return EXIT_OK


def cmd_registry(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.output) if args.output else cfg.registry_path
    factory = make_session_factory(make_engine(cfg))
    try:
        with factory() as session:
            counts = registry_mod.write_registry(session, path)
    except registry_mod.RegistryError as exc:
        _log(f"registry error: {exc}")
        return EXIT_FAILED
    _log(registry_mod.render_counts(counts, path))
    return EXIT_OK


def cmd_iwwf_research(cfg: Config, args: argparse.Namespace) -> int:
    """IWWF research alone: EMS into the events table, no skill.

    Takes the research lock, since it writes the rows `research` does, and opens
    its own `iwwf` report row. `--dry-run` prints the payload it would ingest
    and writes nothing, not even the report row.
    """
    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    if args.dry_run:
        with factory() as session:
            try:
                outcome = iwwf_research_mod.run(
                    session,
                    cfg,
                    Report(status="running", kind="iwwf"),
                    dry_run=True,
                    log_path=cfg.agent_log_path("iwwf-dry-run"),
                )
            except (iwwf_mod.IwwfError, ValidationFailed) as exc:
                _log(f"iwwf research failed: {exc}")
                return EXIT_FAILED
            finally:
                session.rollback()
        _log(json.dumps(outcome.payload, ensure_ascii=False, indent=2))
        _log(outcome.summary())
        return EXIT_OK

    with advisory_lock(engine) as acquired:
        if not acquired:
            _log("another research run holds the lock; not running")
            return EXIT_OK
        with factory() as session:
            report = _open_report(session, cfg, kind="iwwf")
            report_id = report.id
            outcome = _iwwf_step(cfg, session, report)
        if outcome is None:
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", "iwwf research failed")
            )
            return EXIT_FAILED
        summary_mod.print_summary(_close_report(factory, report_id, "ok"))
        return EXIT_OK


def cmd_cwsa_research(cfg: Config, args: argparse.Namespace) -> int:
    """CWSA research alone: thecwsa.org into the events table, no skill.

    The same shape as `iwwf-research`: the research lock, its own `cwsa`
    report row, and `--dry-run` that writes nothing at all.
    """
    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    if args.dry_run:
        with factory() as session:
            try:
                outcome = cwsa_research_mod.run(
                    session,
                    cfg,
                    Report(status="running", kind="cwsa"),
                    dry_run=True,
                    log_path=cfg.agent_log_path("cwsa-dry-run"),
                )
            except (cwsa_mod.CwsaError, ValidationFailed) as exc:
                _log(f"cwsa research failed: {exc}")
                return EXIT_FAILED
            finally:
                session.rollback()
        _log(json.dumps(outcome.payload, ensure_ascii=False, indent=2))
        _log(outcome.summary())
        return EXIT_OK

    with advisory_lock(engine) as acquired:
        if not acquired:
            _log("another research run holds the lock; not running")
            return EXIT_OK
        with factory() as session:
            report = _open_report(session, cfg, kind="cwsa")
            report_id = report.id
            outcome = _cwsa_step(cfg, session, report)
        if outcome is None:
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", "cwsa research failed")
            )
            return EXIT_FAILED
        summary_mod.print_summary(_close_report(factory, report_id, "ok"))
        return EXIT_OK


def cmd_agent(cfg: Config, args: argparse.Namespace) -> int:
    result = _research_agent(cfg, "manual")
    _log(_agent_log(result))
    if result.failure is not None:
        _log(f"agent failure: {result.failure.summary}")
        return EXIT_FAILED
    # The agent writes the judgement; `ingest` reads the assembled contract.
    try:
        payload = _assembled_payload(cfg)
    except (research_merge_mod.AssembleError, ValidationFailed) as exc:
        _log(f"could not assemble {cfg.output_path}: {exc}")
        return EXIT_FAILED
    _log(
        f"assembled {cfg.output_path}: {len(payload['new_events'])} new, "
        f"{len(payload['changed_events'])} changed, "
        f"{len(payload['verified_unchanged'])} verified"
    )
    return EXIT_OK


def cmd_agent_ping(cfg: Config, args: argparse.Namespace) -> int:
    """Can the agent still authenticate and answer? Alerts if not, all-clear if again.

    The daily insurance behind docs/schedule.md: the pipelines only call the
    agent when they have work, so on a quiet day an expired token would say
    nothing until the next research run. One `ping` job on each worker.
    """
    return _ping_on_workers(cfg)


def _ping_on_workers(cfg: Config) -> int:
    """One `ping` job on each worker, at once: the token works and both answer.

    Each failure alerts under `agent-ping`, its summary naming the worker. The
    all-clear goes only when both answered, so one worker's success never
    clears the alert the other one raised.
    """
    targets = (
        ("agent-no-web", cfg.worker_no_web_target),
        ("agent-web", cfg.worker_web_target),
    )
    jobs = [
        workers_mod.submit(
            target,
            "ping",
            None,
            model=None,
            timeout=agent_mod.PING_TIMEOUT_SECONDS,
            log_path=cfg.agent_log_path(f"ping-{name}"),
            log=_log,
        )
        for name, target in targets
    ]
    failed = False
    for (name, _target), (_payload, result) in zip(targets, workers_mod.wait(jobs, log=_log)):
        _log(f"{name}: {_agent_log(result)}")
        if result.failure is not None:
            failed = True
            _agent_failed(
                cfg,
                "agent-ping",
                replace(result.failure, summary=f"{name}: {result.failure.summary}"),
            )
    if failed:
        return EXIT_FAILED
    _agent_ok(cfg, "agent-ping")
    _log("agent ok on both workers")
    return EXIT_OK


def cmd_alert_test(cfg: Config, args: argparse.Namespace) -> int:
    """Send one message to the alert chats, to prove the alert path end to end."""
    if not cfg.alerts_enabled:
        _log(
            "alerts are off: ALERTS=false, or WSN_BOT_TOKEN or "
            "WSN_BOT_ALLOWED_USER_IDS (the chat bot) is unset"
        )
        return EXIT_CONFIG
    text = (
        "🔔 wsnotifier alert test from "
        f"{telegram_mod.escape(socket.gethostname())}: agent failures will be reported here."
    )
    if not alerts_mod.send(cfg, text):
        _log("could not send to any alert chat; see the messages above")
        return EXIT_FAILED
    _log(f"sent to {', '.join(cfg.alert_chat_ids)}")
    return EXIT_OK


def cmd_validate(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.input) if args.input else cfg.output_path
    try:
        payload = load_and_validate(path, cfg.schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        return EXIT_FAILED
    _log(
        f"{path} is valid: {len(payload['new_events'])} new, "
        f"{len(payload['changed_events'])} changed, "
        f"{len(payload['verified_unchanged'])} verified"
    )
    return EXIT_OK


def _log_ingest_links(cfg: Config, counts, report_id: int | None = None) -> None:
    """The join, on the run log. Nothing stores these numbers.

    Worth printing rather than counting on the report row: they are about the
    state of the `resources` table, not about this run, and `unlinked` climbing
    means the catalogue is drifting ahead of the survey (docs/resources.md).
    """
    if counts.changed:
        _log(f"updated {counts.changed} stored event(s) from re-extracted records")
    if counts.unmatched:
        # Recorded on the report row too. Printed as well because it is the one
        # count that means the agent got something wrong.
        _log(f"{counts.unmatched} changed record(s) matched no stored event; dropped")
    if counts.refused_clears:
        _log(
            f"{counts.refused_clears} correction(s) tried to clear an event's last "
            f"city or venue; kept it and applied the rest"
        )
    if counts.bad_timezones:
        _log(
            f"{counts.bad_timezones} event(s) carried an unrecognised timezone; "
            f"stored as null, so their day-of check deadlines in UTC"
        )
    for line in counts.owned_skipped:
        _log(f"dropped, owned by a prefetch step: {line}")
    # On the report row too (`Counts.country_note`), and alerted: an event kept
    # out of the catalogue is one nobody would otherwise miss.
    for line in counts.bad_countries:
        _log(f"unrecognised country, not stored: {line}")
    alerts_mod.notify_bad_countries(cfg, counts.bad_countries, report_id=report_id)
    if counts.linked:
        _log(f"linked {counts.linked} event(s) to the platform they were found on")
    if counts.unlinked:
        _log(f"{counts.unlinked} event(s) have no platform row to point at")
    if counts.new_locations:
        _log(f"{counts.new_locations} new location(s)")
    if counts.relocated:
        _log(f"moved {counts.relocated} event(s) to a corrected location")


def cmd_ingest(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.input) if args.input else cfg.output_path
    factory = make_session_factory(make_engine(cfg))

    try:
        payload = load_and_validate(path, cfg.schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        return EXIT_FAILED

    with factory() as session:
        report = _open_report(session, cfg)
        report_id = report.id
        try:
            payload = _checked(cfg, session, payload)
            _log_ingest_links(
                cfg,
                ingest(session, payload, report, protect=iwwf_owned_mod.PREFETCH_HOSTS),
                report_id,
            )
            session.commit()
        except Exception as exc:  # noqa: BLE001 - recorded on the report row
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", repr(exc))
            )
            return EXIT_FAILED

    summary_mod.print_summary(_close_report(factory, report_id, "ok"))
    return EXIT_OK


def cmd_research(cfg: Config, args: argparse.Namespace) -> int:
    """The research pipeline: IWWF, export, registry, agent, validate, ingest, report.

    The weekly Friday job (docker/crontab). Named for what it does rather than
    for the fact that it runs - `wsnotifier agent` is still the agent step on its
    own, for watching the one non-deterministic stage work.
    """
    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    with advisory_lock(engine) as acquired:
        if not acquired:
            # A previous run is still going. Exit rather than double-insert.
            with factory() as session:
                report = Report(
                    status="locked_out",
                    lookahead_days=cfg.lookahead_days,
                    started_at=_now(),
                    finished_at=_now(),
                    error="another run holds the advisory lock",
                )
                session.add(report)
                session.commit()
                summary_mod.print_summary(report)
            return EXIT_OK
        return _run_locked(cfg, factory)


def _run_locked(cfg: Config, factory: sessionmaker[Session]) -> int:
    with factory() as session:
        report = _open_report(session, cfg)
        report_id = report.id
        _log(f"run #{report_id} started")

        # 1. IWWF research. Best-effort, and first, so the export below already
        #    carries this week's IWWF rows (wsnotifier/iwwf_research.py).
        iwwf_outcome = _iwwf_step(cfg, session, report)

        # 1b. CWSA research, the same way (wsnotifier/cwsa_research.py). When it
        #     fails, CWSA is not owned this run and the agent gets its lane back.
        cwsa_outcome = _cwsa_step(cfg, session, report)
        owned = _owned_hosts(cwsa_outcome)

        # 2. Export: known events, and what the prefetch steps cover for the
        #    agent to leave alone - read from the table, so it is complete on a
        #    day EMS was down. Fatal on failure: they are the only thing
        #    preventing the agent from re-emitting known events as new.
        try:
            report.known_exported = export_known_events(session, cfg.known_events_path)
            covered = iwwf_owned_mod.write_covered(session, cfg.iwwf_covered_path, owned)
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", f"export failed: {exc!r}")
            )
            return EXIT_FAILED
        _log(f"exported {report.known_exported} known event(s)")
        _log(f"iwwf covered: {covered} event(s) -> {cfg.iwwf_covered_path}")
        _write_seeds(cfg, session, owned)

        # 3. Registry. The resources table projected into the file the agent
        #    actually reads. Fatal on a table with no active row. Zero lanes is
        #    a search-only run, now that Python reads both known calendars; when
        #    the CWSA step failed, its row is forced back in as a lane
        #    (wsnotifier/registry.py).
        force = () if cwsa_outcome is not None else iwwf_owned_mod.CWSA_HOSTS
        try:
            counts = registry_mod.write_registry(session, cfg.registry_path, force=force)
        except (registry_mod.RegistryError, OSError) as exc:
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", f"registry failed: {exc}")
            )
            return EXIT_FAILED
        _log(registry_mod.render_counts(counts, cfg.registry_path))

        # 4. Agent.
        try:
            result = _research_agent(cfg, report_id)
        except agent_mod.AgentError as exc:
            summary_mod.print_summary(
                _agent_failed(
                    cfg, "research", agent_mod.failure_from_error(exc), factory, report_id
                )
            )
            return EXIT_FAILED
        _record_agent_result(report, result)
        for outcome in (iwwf_outcome, cwsa_outcome):
            if outcome is not None and outcome.enrich_cost_usd is not None:
                report.agent_cost_usd = (
                    report.agent_cost_usd or Decimal(0)
                ) + outcome.enrich_cost_usd
        session.commit()
        _log(_agent_log(result))
        if result.failure is not None:
            summary_mod.print_summary(
                _agent_failed(cfg, "research", result.failure, factory, report_id)
            )
            return EXIT_FAILED

        # 5. Assemble the merge's judgement and the lanes' findings into the
        #    research contract, and 6. validate it. Nothing partial reaches the
        #    database.
        try:
            payload = _assembled_payload(cfg)
        except (research_merge_mod.AssembleError, ValidationFailed) as exc:
            path = cfg.merge_path if isinstance(exc, research_merge_mod.AssembleError) else cfg.output_path
            failure = agent_mod.output_failure(exc, path, result.log_path)
            summary_mod.print_summary(
                _agent_failed(
                    cfg, "research", failure, factory, report_id, "failed_validation"
                )
            )
            return EXIT_FAILED
        _agent_ok(cfg, "research")

        # 7. Check (`research_checks`) and ingest, in one transaction. Whatever
        #    the agent said about a competition a prefetch step owns is dropped
        #    here (`ingest._without_prefetched`).
        try:
            payload = _checked(cfg, session, payload)
            _log_ingest_links(
                cfg, ingest(session, payload, report, protect=owned), report_id
            )
            _fold_prefetch(report, iwwf_outcome, cwsa_outcome)
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", repr(exc))
            )
            return EXIT_FAILED

    # 8. Report row.
    summary_mod.print_summary(_close_report(factory, report_id, "ok"))
    return EXIT_OK


# --- livestream check ----------------------------------------------------
#
# The second pipeline: export today's events, ask the livestream-check skill
# where they are being streamed, print the answer. It writes no events, but it
# does open a report row - `live` for the sweep and a targeted re-check,
# `live_due` for one tick of the ladder - and only when a run actually spends an
# agent call. A quiet tick, a day with no events and a lost lock all write
# nothing: they cost nothing, and a row each would bury the runs that cost money
# (docs/commands.md).


#: How long the daily sweep waits for the lock before giving the day up. Sized
#: for the one thing that legitimately holds it that long - a ladder tick that
#: found work and is inside an agent call - and short enough that the 07:02
#: chain cannot still be waiting when the 07:15 tick fires.
LIVE_LOCK_WAIT_SECONDS = 600.0


def _swept_today(session: Session, day: dt.date) -> bool:
    """Whether a sweep has already finished for `day`.

    The sweep's own idempotence check, and it reads the report row rather than
    the watches because a sweep that resolved every event opens none. Targeted
    runs are excluded by `unmatched_count`: only a sweep sets it, which is the
    same marker `docs/commands.md` uses to tell the two apart.

    Unfinished runs do not count. A row still `running` belongs to a sweep this
    one waited on and which has not committed its answer, and a failed row is a
    day that still wants sweeping - both should be re-run, not skipped.
    """
    start = dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc)
    stmt = (
        select(Report.id)
        .where(Report.kind == "live")
        .where(Report.status == "ok")
        .where(Report.unmatched_count.isnot(None))
        .where(Report.started_at >= start)
        .where(Report.started_at < start + dt.timedelta(days=1))
        .limit(1)
    )
    return session.scalar(stmt) is not None


def _live_event_ids(args: argparse.Namespace):
    """The run's targets, parsed before the lock. Raises EventTargetError.

    None means the sweep - every event running today. Anything else is a
    targeted run, and a targeted run ignores dates entirely.
    """
    return livestream_mod.resolve_event_ids(getattr(args, "event_ids", None) or None)


def _log_live_export(counts, events_path: Path, targeted: bool) -> None:
    scope = "named" if targeted else "running today"
    _log(f"exported {counts.events} event(s) {scope} to {events_path}")
    if counts.channels or counts.channels_failed:
        # The number to read when a check comes back `none_found`: it separates
        # "the channel was read and is not streaming" from "the channel could not
        # be read at all", which the agent's answer alone cannot distinguish.
        total = counts.channels + counts.channels_failed
        _log(
            f"read {counts.channels}/{total} stream channel(s); "
            f"{counts.broadcasts} broadcast(s) around today"
        )
    if counts.searches or counts.searches_failed:
        # The search beside the channels. A climbing `by venue` count means the
        # event names themselves are returning nothing, which is usually the
        # registry missing the channel rather than nobody streaming.
        total = counts.searches + counts.searches_failed
        venue = f", {counts.venue_searches} by venue" if counts.venue_searches else ""
        _log(
            f"ran {counts.searches}/{total} YouTube search(es){venue}; "
            f"{counts.search_hits} result(s) near today"
        )
    if counts.found_channels or counts.found_channels_failed:
        # Channels the search named and the registry does not know. Every one is
        # a broadcaster nobody has surveyed, so a number that stays high is the
        # registry's backlog rather than this pass misbehaving.
        total = counts.found_channels + counts.found_channels_failed
        _log(
            f"followed {counts.found_channels}/{total} unsurveyed channel(s) "
            f"from search; {counts.found_broadcasts} broadcast(s) around today"
        )
    if counts.linked:
        _log(f"linked {counts.linked} event(s) to the platform they were found on")
    if counts.unlinked:
        # Not a failure - those events have no platform channel to read, only
        # search; a targeted `wsnotifier source` run shrinks the number.
        _log(f"{counts.unlinked} event(s) still have no platform row to point at")


def cmd_live_export(cfg: Config, args: argparse.Namespace) -> int:
    try:
        event_ids = _live_event_ids(args)
    except livestream_mod.EventTargetError as exc:
        _log(f"bad target: {exc}")
        return EXIT_FAILED

    path = Path(args.output) if args.output else cfg.todays_events_path
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            counts = livestream_mod.export_events(
                session,
                path,
                day=_now().date(),
                event_ids=event_ids,
                records_dir=cfg.live_records_dir,
                api_key=cfg.youtube_api_key,
            )
        except livestream_mod.EventTargetError as exc:
            _log(str(exc))
            return EXIT_FAILED
        session.commit()
    _log_live_export(counts, path, event_ids is not None)
    return EXIT_OK


def cmd_live_agent(cfg: Config, args: argparse.Namespace) -> int:
    try:
        event_ids = _live_event_ids(args)
    except livestream_mod.EventTargetError as exc:
        _log(f"bad target: {exc}")
        return EXIT_FAILED

    handoff = (
        agent_mod.LiveHandoff.targeted(cfg)
        if event_ids is not None
        else agent_mod.LiveHandoff.sweep(cfg)
    )
    try:
        result, payload = _live_lanes(cfg, handoff)
    except agent_mod.AgentError as exc:
        _log(str(exc))
        return EXIT_FAILED
    _log(_agent_log(result))
    if payload is None:
        _log("no answer assembled")
        return EXIT_FAILED
    _log(f"assembled {handoff.output}")
    return EXIT_OK


def cmd_live_validate(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.input) if args.input else cfg.livestream_output_path
    events = Path(args.events) if args.events else cfg.todays_events_path
    try:
        payload = load_and_verify(path, cfg.live_schema_path, events)
    except ValidationFailed as exc:
        _log(str(exc))
        return EXIT_FAILED
    _log(f"{path} is valid: {len(payload['checked'])} event(s) checked")
    return EXIT_OK


def cmd_live(cfg: Config, args: argparse.Namespace) -> int:
    """The livestream pipeline: export, agent, validate, print.

    Bare, it sweeps - every event running today. Named, it checks exactly those
    events whatever their dates, which is the shape `wsnotifier source <url>`
    already has and the answer to "nothing at 07:00; is there anything now?".
    """
    # Before the lock and before any work: a mistyped id should cost nothing.
    try:
        event_ids = _live_event_ids(args)
    except livestream_mod.EventTargetError as exc:
        _log(f"bad target: {exc}")
        return EXIT_FAILED

    targeted = event_ids is not None
    # Settled once, here, and handed to everything downstream: which day the
    # check answers for is the export's decision, not the agent's and not a
    # second `date.today()` that could land the far side of midnight.
    day = _now().date()
    # Both files or neither: a targeted run answers beside the day's output
    # rather than over it, and it reads the same events file the sweep does.
    handoff = (
        agent_mod.LiveHandoff.targeted(cfg)
        if targeted
        else agent_mod.LiveHandoff.sweep(cfg)
    )
    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    # Its own lock key: two checks would fight over the handoff files, but this
    # pipeline reads only, so it must not queue behind a research run.
    #
    # It WAITS for the lock rather than skipping its turn, and that is the
    # difference between this job and every other one holding a lock. A ladder
    # tick can skip - the next is fifteen minutes away. The sweep runs once a
    # day: standing down costs every event running today its watch, its agent
    # call and its stream link, until tomorrow morning.
    with advisory_lock(engine, LIVE_LOCK_KEY, wait=LIVE_LOCK_WAIT_SECONDS) as acquired:
        if not acquired:
            # Non-zero on purpose. `post-today` renders the rows this run
            # stores, so a sweep that never ran must take the chain down with it
            # rather than post today without today's answers
            # (docs/schedule.md). A whole day with no sweep is also worth one
            # loud line in the log, which EXIT_OK never gave it.
            _log(
                f"another livestream check still holds the lock after "
                f"{LIVE_LOCK_WAIT_SECONDS:.0f}s; today has not been swept"
            )
            return EXIT_FAILED

        # Holding it now, and who was holding it before does not matter - what
        # the day's state says does. A tick released it and today is unswept, so
        # sweep; another sweep released it having finished the day, so there is
        # nothing left to spend an agent on. Deciding by the row rather than by
        # the lock is what makes waiting safe.
        if not targeted:
            with factory() as session:
                if _swept_today(session, day):
                    _log(f"{day} has already been swept; nothing to do")
                    return EXIT_OK

        with factory() as session:
            try:
                counts = livestream_mod.export_events(
                    session,
                    handoff.events,
                    day=day,
                    event_ids=event_ids,
                    records_dir=cfg.live_records_dir,
                    api_key=cfg.youtube_api_key,
                )
            except livestream_mod.EventTargetError as exc:
                _log(str(exc))
                return EXIT_FAILED
            # `export_events` links events to their platforms, which is the one
            # write this otherwise read-only pipeline makes.
            session.commit()
        _log_live_export(counts, handoff.events, targeted)

        if counts.events == 0:
            # Most days. Spending an agent run to be told so is waste. A
            # targeted run cannot land here: an id matching no row raised above.
            _log(render_summary({"checked": [], "report": {"comment": ""}}))
            return EXIT_OK

        # Only now, and not one line earlier. Everything above is cheap and
        # deterministic; from here the run spends an agent, and every agent run
        # this project makes gets a row. A sweep on a day with no events is not
        # a run - it is a query answered in one SELECT.
        #
        # Its own short session rather than the export's: `_open_report`
        # commits, and reusing that session would commit `link_events`' writes
        # earlier than the block above chooses to.
        with factory() as session:
            report = _open_report(session, cfg, kind="live")
            report_id = report.id
            report.known_exported = counts.events
            session.commit()
        _log(f"live run #{report_id} started")

        try:
            result, _ = _live_lanes(cfg, handoff)
        except agent_mod.AgentError as exc:
            _agent_failed(
                cfg, "live", agent_mod.failure_from_error(exc), factory, report_id
            )
            return EXIT_FAILED
        # Before the outcome is checked, so a timed-out run still records what
        # it spent.
        _stamp_agent(factory, report_id, result)
        _log(_agent_log(result))
        if result.failure is not None:
            _agent_failed(cfg, "live", result.failure, factory, report_id)
            return EXIT_FAILED

        try:
            payload = load_and_verify(handoff.output, cfg.live_schema_path, handoff.events)
        except ValidationFailed as exc:
            _log(str(exc))
            _agent_failed(
                cfg,
                "live",
                agent_mod.output_failure(exc, handoff.output, result.log_path),
                factory,
                report_id,
                "failed_validation",
            )
            return EXIT_FAILED
        _agent_ok(cfg, "live")

        # `|`, not `or`: both have to run.
        if _drop_declined(factory, payload) | _settle(payload, handoff.events):
            # The day's file is what the ladder carries an answer over from.
            livestream_mod.write_json(handoff.output, payload)

        _log(
            render_summary(
                payload,
                context=livestream_mod.day_context(handoff.events),
                videos=livestream_mod.videos_by_id(handoff.events),
            )
        )

        with factory() as session:
            report = session.get(Report, report_id)
            assert report is not None
            # Storing first, seeding second, and the order is load-bearing: a
            # watch is armed off this day's start time, and an unresolved event
            # can still have had one found for it this very run.
            line, stream_counts = _record_streams(
                session, payload, day, event_ids, events_path=handoff.events
            )
            _log(line)
            _log(_record_leads(session, payload, handoff.events, report_id))
            _log(_record_channels(session, payload, handoff.events))
            if targeted:
                _log(
                    f"targeted run: answers are in {handoff.output}, and "
                    f"{cfg.livestream_output_path} is untouched"
                )
                # A targeted run answers an operator's question and does not run
                # the day: it leaves the output file and the watches alone. The
                # ladder belongs to the sweep, and an afternoon spot-check of
                # next week's event has no business opening or closing one.
                #
                # Storing its answer is a different matter. A row is keyed by
                # the day it describes, so unlike the shared output file there
                # is nothing here for it to overwrite, and a stream found by
                # hand is as true as one found at 07:00.
                #
                # Which is also what leaves `unmatched_count` null on its report
                # row, and that null is how a targeted run is told apart from a
                # sweep later: same kind, no watch pass (docs/commands.md).
                watch_counts = None
            else:
                line, watch_counts = _seed_watches(cfg, session, payload, day)
                _log(line)
            _record_check_counts(report, payload, stream_counts)
            report.unmatched_count = None if watch_counts is None else watch_counts.opened
            session.commit()

        # After the session closes, like the other two pipelines: `_close_report`
        # opens its own, and a second connection reading a row the first has not
        # committed would see nothing.
        _close_report(factory, report_id, "ok")
        _notify_new_streams(cfg, factory, stream_counts)
        _log(f"live run #{report_id} recorded")
        return EXIT_OK


def _drop_declined(factory, payload: dict) -> bool:
    """Take declined links out of the answer (`livestream.drop_declined`).

    Before anything writes the answer - the day's file or the tables - so a
    refused link neither closes a watch nor survives to be carried over by the
    next tick. True if any entry changed.
    """
    with factory() as session:
        lines = livestream_mod.drop_declined(session, payload)
    for line in lines:
        _log(f"declined: {line}")
    return bool(lines)


def _notify_new_streams(cfg: Config, factory, counts: streams_mod.RecordCounts | None) -> None:
    """The chat bot's notice of new links, once their rows are committed."""
    if counts is None or not counts.new_links:
        return
    sent = stream_review_mod.notify_new_streams(cfg, factory, counts.new_links)
    _log(f"{len(counts.new_links)} new link(s) to review; notice {'sent' if sent else 'not sent'}")


def _settle(payload: dict, events_path: Path) -> bool:
    """Hold the verdicts to the filing (`livestream.settle`). True if any moved."""
    lines = livestream_mod.settle(payload, events_path)
    for line in lines:
        _log(f"verdict lowered: {line}")
    return bool(lines)


def _record_check_counts(
    report: Report, payload: dict, counts: streams_mod.RecordCounts
) -> None:
    """The run's answer, onto its report row. Everything but `unmatched_count`.

    The columns are research's, reused, and they do not mean there what they
    mean here - `docs/commands.md` carries the table. The one that needs saying
    twice is `unmatched_count`, and it is the one this function leaves alone:
    on a research run it counts keys the agent invented, and a livestream run
    cannot count those because `load_and_verify` refuses the whole payload over
    one (`livestream.id_errors`). So it is free, and the two callers spend it on
    the number that has nowhere else to go - the watches still open.
    `platform_notes` stays null: the lanes read no platform pages.
    """
    report.new_count = counts.written
    report.changed_count = counts.updated
    report.verified_count = sum(
        1 for item in payload["checked"] if item["stream_status"] in POSTABLE_STATUSES
    )
    # A broadcast that began outside the run's dates is not in any post, so the
    # row is where an operator learns the dates or the link need a look.
    outside = [f"not filed, outside the run: {line}" for line in counts.outside]
    report.comment = "\n".join([payload["report"]["comment"], *outside]).strip()


def _record_streams(
    session: Session,
    payload: dict,
    day: dt.date,
    event_ids: Sequence[uuid.UUID] | None,
    days: Mapping[uuid.UUID, dt.date] | None = None,
    *,
    events_path: Path | None = None,
) -> tuple[str, streams_mod.RecordCounts]:
    """Store this day's stream URLs and start times. Returns a log line and the counts.

    The one write in this pipeline that is an agent's answer rather than
    bookkeeping. A competition running three days is at least three broadcasts -
    more when a feed drops and restarts - and this is the table that holds every
    one of them (`wsnotifier/streams.py`).

    Re-selects the events rather than trusting the payload, for the same reason
    the seeding pass does: the answer is keyed on ids, and the rows are what say
    what day number each id is on.

    `events_path` is the handoff the agent read: its `channel_streams` and
    `youtube_search` are what `streams.placeholder_starts` checks a link's
    state against. Unreadable, it costs that one signal and nothing else.
    """
    events = livestream_mod.select_events(session, event_ids)
    videos = livestream_mod.videos_by_id(events_path) if events_path else {}
    counts = streams_mod.record_check(
        session, events, payload, day=day, days=days, videos=videos
    )

    parts = []
    if counts.written:
        parts.append(f"{counts.written} broadcast(s) stored")
    if counts.updated:
        parts.append(f"{counts.updated} corrected")
    if counts.other_day:
        # Worth saying out loud. The check was asked about one day and answered
        # partly about another; the links are filed under the day they belong to
        # rather than dropped, but a number that climbs means the agent is
        # routinely handing back the wrong day's broadcast.
        parts.append(f"{counts.other_day} filed under another day of the run")
    if counts.skipped:
        # The common case, and not a failure: most competitions are not
        # streamed, and a check that found nothing has nothing to store.
        parts.append(f"{counts.skipped} with nothing to store")
    if counts.distrusted:
        # A start YouTube filled in rather than one anybody meant; the link was
        # dated by its day number or title instead (`placeholder_starts`).
        parts.append(f"{counts.distrusted} placeholder start(s) ignored")
    if counts.moves:
        # Each one moves a link to another day of a post. Usually a correction,
        # and listed in full so a wrong one is seen the morning it happens.
        parts.append("moved " + ", ".join(counts.moves))
    if counts.outside:
        parts.append("outside the run, not filed: " + ", ".join(counts.outside))
    return "; ".join(parts) or "no streams to store", counts


def _record_leads(
    session: Session,
    payload: dict,
    events_path: Path,
    report_id: int | None = None,
) -> str:
    """Propose the platforms this run found broadcasts on. Returns a log line.

    Reads the events file rather than the database because `channel_streams` -
    what the pipeline itself fetched, and the cheapest way to name the channel
    behind a video - lives only in the export.

    **Never fails a run.** A malformed or missing export, or a watch page that
    times out while being asked who published it, costs the leads and nothing
    else: the morning post does not depend on any of this.
    """
    try:
        # A savepoint, so a failure here rolls back the leads and leaves the
        # report counts about to be committed beside them untouched. Without it
        # a database error mid-pass would poison the session and cost the run
        # the very thing it is not allowed to cost.
        with session.begin_nested():
            records = livestream_mod.load_events(events_path)
            counts = leads_mod.record(session, payload, records, report_id=report_id)
    except Exception as exc:  # noqa: BLE001 - a lead is never worth a run
        return f"leads skipped: {exc!r}"
    return leads_mod.render_summary(counts)


def _record_channels(session: Session, payload: dict, events_path: Path) -> str:
    """Add each found stream's YouTube channel to its event's resource. Returns
    a log line. Never fails a run: a savepoint, as `_record_leads` takes."""
    try:
        with session.begin_nested():
            records = livestream_mod.load_events(events_path)
            counts = streams_mod.record_channels(session, payload, records)
    except Exception as exc:  # noqa: BLE001 - a channel is never worth a run
        return f"channels skipped: {exc!r}"
    parts = [f"{counts.added} channel(s) added to resources"]
    if counts.unlinked:
        parts.append(f"{counts.unlinked} stream(s) on events with no resource")
    if counts.unnamed:
        parts.append(f"{counts.unnamed} stream(s) whose channel could not be named")
    return "; ".join(parts)


def _live_lanes(
    cfg: Config,
    handoff: agent_mod.LiveHandoff,
    carried: Mapping[str, dict] | None = None,
) -> tuple[agent_mod.AgentResult, dict | None]:
    """Judge every exported event that needs it, and assemble `handoff.output`.

    A lane runs for each record with a channel or a search hit to judge and no
    answer `carried` over by the ladder, as one `live_lane` job on
    agent-no-web. The findings land in `live_findings_dir`, and
    `livestream.assemble` writes the output. Returns the run and the payload;
    the payload is None when the run failed.
    """
    carried = carried or {}
    records = livestream_mod.load_events(handoff.events)
    send = [
        n
        for n, record in enumerate(records, start=1)
        if str(record.get("id")) not in carried and livestream_mod.needs_lane(record)
    ]
    handoff.output.unlink(missing_ok=True)
    cfg.live_findings_dir.mkdir(parents=True, exist_ok=True)
    for stale in cfg.live_findings_dir.glob("*.json"):
        stale.unlink(missing_ok=True)

    failed: dict[str, str] = {}
    if not send:
        result = agent_mod.AgentResult(0, 0.0, False, Decimal(0), "no lane to run", "")
    else:
        result, failed = _live_on_workers(cfg, records, send)
    if result.failure is not None:
        return result, None

    found, problems = livestream_mod.read_findings(cfg.live_findings_dir)
    for line in problems:
        _log(f"findings dropped: {line}")
    lanes = {}
    for n in send:
        event_id = str(records[n - 1].get("id"))
        if n in found:
            lanes[event_id] = found[n]
        else:
            failed.setdefault(event_id, "no findings")
    payload = livestream_mod.assemble(records, lanes, failed, carried)
    livestream_mod.write_json(handoff.output, payload)
    return result, payload


def _live_on_workers(
    cfg: Config, records: list[dict], send: list[int]
) -> tuple[agent_mod.AgentResult, dict[str, str]]:
    """One `live_lane` job per event on agent-no-web, at once; one retry each.

    Writes each answer to `live_findings_dir/event-NN.json`. With every lane
    failed the run failed. Also returns why each failed lane failed, by event id.
    """
    started = time.monotonic()
    keys = [livestream_mod.lane_key(n) for n in send]
    inputs = [livestream_mod.lane_input(records[n - 1]) for n in send]
    _log(f"live on workers: {len(send)} lane(s)")

    def submit(i: int):
        size = workers_mod.input_size(inputs[i])
        if size > workers_mod.INPUT_LIMITS["live_lane"]:
            return agent_mod.AgentResult(
                -1, 0.0, False, None, None,
                f"lane input too large: {size} bytes", failure_kind="invalid_output",
            )
        return workers_mod.submit(
            cfg.worker_no_web_target,
            "live_lane",
            inputs[i],
            model=cfg.live_model,
            timeout=cfg.lane_timeout_seconds,
            log_path=cfg.agent_log_path(f"live-{keys[i]}"),
            log=_log,
        )

    outcomes, runs = _with_one_retry(submit, len(send), keys)
    failed: dict[str, str] = {}
    lines: list[str] = []
    for i, (payload, run) in enumerate(outcomes):
        if payload is not None:
            livestream_mod.write_json(cfg.live_findings_dir / f"{keys[i]}.json", payload)
            lines.append(f"{keys[i]}: {payload['stream_status']}")
        else:
            failed[str(records[send[i] - 1].get("id"))] = reason = _lane_reason(run)
            lines.append(f"{keys[i]}: failed ({reason})")
    done = next((run for payload, run in outcomes if payload is not None), None)
    if done is None:
        return _combined(outcomes[0][1], runs, started, lines, "every lane failed"), failed
    return _combined(done, runs, started, lines), failed


def _seed_watches(
    cfg: Config, session: Session, payload: dict, day: dt.date
) -> tuple[str, watches_mod.SeedCounts]:
    """Open a watch for every event this sweep could not resolve.

    Returns a log line and the counts.

    This is what turns a single morning answer into the day's retry ladder. An
    event with a stream is done; everything else - a `likely` included - is
    asked again later, until it is answered or 20:00 comes at the venue
    (wsnotifier/watches.py, `livestream.resolves_watch`).
    """
    resolved = {
        item["id"] for item in payload["checked"] if livestream_mod.resolves_watch(item)
    }
    events = livestream_mod.select_todays_events(session)
    counts = watches_mod.seed(
        session,
        events,
        resolved,
        day=day,
        deadline_hour=cfg.stream_deadline_hour,
        retry_hours=cfg.stream_retry_hours,
    )

    parts = [f"{counts.opened} watch(es) opened"]
    if counts.resolved:
        parts.append(f"{counts.resolved} resolved already")
    if counts.existing:
        parts.append(f"{counts.existing} already watched today")
    if counts.expired:
        # The sweep ran after the venue's deadline. Worth saying out loud: it
        # means the tick is scheduled too late for those timezones, not that
        # anything failed.
        parts.append(f"{counts.expired} past their deadline at the venue")
    return "; ".join(parts), counts


def cmd_live_due(cfg: Config, args: argparse.Namespace) -> int:
    """Re-check the events whose watches have come due. The retry ladder's tick.

    Runs every few minutes and, on almost every tick, does nothing at all: it
    takes one query to learn that nothing is due, and no agent is called. That
    is what makes a frequent schedule affordable.

    When something *is* due it behaves like a targeted `wsnotifier live`, with
    one difference that matters: its answers are merged into the day's output
    file rather than written beside it, because the whole point of the retry is
    to improve what `post-today` will send.
    """
    # The ladder's own pair. Its events file is a subset - whatever came due -
    # and its output is merged into the day's rather than replacing it.
    handoff = agent_mod.LiveHandoff.due(cfg)
    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    # Before the lock, and that order is the point. This line and the morning
    # sweep share LIVE_LOCK_KEY and fire on the same minute, and the sweep
    # stands down when it finds the lock held - so a tick that took it and only
    # then found nothing due would cost the day its sweep entirely. It has:
    # 2026-09-03, both jobs at 07:00:00, this one first, nothing due because the
    # sweep is what opens the day's watches.
    #
    # Cheaper as well as safer. On the ninety-odd ticks a day with no work this
    # is now one indexed query and not a lock round-trip.
    with factory() as session:
        # A day that has begun at its venue with no stream link is searched
        # now, by this tick, so the post that follows carries what it finds.
        opened = watches_mod.open_today(
            session,
            publish_mod.select_events_today(session),
            deadline_hour=cfg.stream_deadline_hour,
        )
        session.commit()
        if opened:
            _log(f"{opened} watch(es) opened for a day with no stream link")
        if not watches_mod.work_waiting(session):
            _log("nothing due; no agent call")
            return EXIT_OK

    # The same lock the sweep takes. Two checks would fight over the handoff
    # files, and a tick landing on top of the morning sweep should stand down -
    # the sweep is about to answer these very events.
    with advisory_lock(engine, LIVE_LOCK_KEY) as acquired:
        if not acquired:
            _log("another livestream check holds the lock; exiting")
            return EXIT_OK

        with factory() as session:
            now = _now()
            closed = watches_mod.expire_overdue(session, now=now)
            due = watches_mod.select_due(session, now=now)
            event_ids = [watch.event_id for watch in due]
            # Each watch's own day, not this tick's. `select_due` is not
            # filtered by `watch_day` on purpose, so a tick can hold one watch
            # opened yesterday in UTC beside one opened this morning, and each
            # answer belongs on the day its watch was opened for.
            days = {watch.event_id: watch.watch_day for watch in due}
            session.commit()

            if closed:
                _log(f"{closed} watch(es) reached their deadline and were closed")
            if not due:
                _log("nothing due; no agent call")
                return EXIT_OK

            _log(f"{len(due)} watch(es) due")
            # Before the export, unlike the sweep, which opens its row after
            # one. Each command opens at the first point where "this run is
            # real" is known, and they learn it from different queries: the
            # sweep needs the export to find out whether anything runs today,
            # the ladder already knows from the watches. Opening before the
            # export also gets the branch below a row, and that branch is the
            # one failure in this pipeline that destroys state.
            report_id = _open_report(session, cfg, kind="live_due").id
            _log(f"live-due run #{report_id} started")

            try:
                counts = livestream_mod.export_events(
                    session,
                    handoff.events,
                    day=now.date(),
                    days=days,
                    event_ids=event_ids,
                    records_dir=cfg.live_records_dir,
                    api_key=cfg.youtube_api_key,
                )
            except livestream_mod.EventTargetError as exc:
                # An event deleted out from under a live watch. Nothing else can
                # produce this, and it must not wedge the ticker forever.
                message = f"{exc}; closing the watches that named it"
                _log(message)
                for watch in due:
                    watch.state = "expired"
                    watch.closed_at = now
                session.commit()
                # Expire first, close the row second. The watches are the state
                # that matters; a row left `running` is something `status`
                # already reports as stale.
                #
                # `failed_ingest` rather than a status of its own: research
                # labels its export failures the same way, and there is no
                # `failed_export` in RUN_STATUSES.
                _close_report(factory, report_id, "failed_ingest", message)
                return EXIT_FAILED
            report = session.get(Report, report_id)
            assert report is not None
            report.known_exported = counts.events
            session.commit()
        _log_live_export(counts, handoff.events, True)

        # The gate. An event whose YouTube reads turned up no video the day's
        # last answer had not already seen keeps that answer, with no lane.
        carried = _unchanged_answers(cfg, handoff.events)
        if carried:
            _log(f"{len(carried)} event(s) with no new videos keep their answer")

        def failed(
            status: str, message: str, failure: agent_mod.AgentFailure | None = None
        ) -> int:
            """Log why, back the watches off, close the row, give the tick up.

            Backing off matters more here than it looks. A watch left due after
            a failure is picked up again by the very next tick, so an agent that
            is broken rather than unlucky would be called every fifteen minutes
            until the deadline - fifty-odd agent runs in a day, all failing.
            Deferring by one interval costs a transient failure three hours and
            caps a persistent one at what a normal day would have spent anyway.

            The watch is deferred, never closed: nothing was learned, so the
            question is still open.

            The defer commits before the row is closed, and that order is
            load-bearing. If closing the row raises - the database went away
            mid-run - the watches are already backed off and the row is left
            saying `running`, which `status` reports as stale. The other order
            would leave a tidy `failed_*` row and watches still due, and the
            next tick fifteen minutes later would call the broken agent again.
            """
            _log(message)
            with factory() as session:
                _log(_defer_due_watches(cfg, session, event_ids))
                session.commit()
            if failure is None:
                _close_report(factory, report_id, status, message)
            else:
                _agent_failed(cfg, "live-due", failure, factory, report_id, status)
            return EXIT_FAILED

        try:
            # Tagged with the run id, like every other agent call. The ladder can
            # reach the agent on any of the day's quarter-hourly ticks and each
            # one is its own run, so each one is its own row and its own
            # transcript. These are the runs that answer "why did it keep saying
            # none_found all afternoon"; the row is how you find which is which.
            result, _ = _live_lanes(cfg, handoff, carried)
        except agent_mod.AgentError as exc:
            return failed(
                "failed_agent", str(exc), agent_mod.failure_from_error(exc)
            )
        _stamp_agent(factory, report_id, result)
        _log(_agent_log(result))
        if result.failure is not None:
            return failed(
                "failed_agent",
                "the agent did not finish; the watches keep their question",
                result.failure,
            )

        try:
            payload = load_and_verify(handoff.output, cfg.live_schema_path, handoff.events)
        except ValidationFailed as exc:
            return failed(
                "failed_validation",
                str(exc),
                agent_mod.output_failure(exc, handoff.output, result.log_path),
            )
        _agent_ok(cfg, "live-due")

        # The whole payload, carried answers included: `_close_due_watches`
        # reads all of it, and an answer carried from before a decline would
        # otherwise close the re-opened watch on the declined link.
        _drop_declined(factory, payload)
        _settle(payload, handoff.events)

        _log(
            render_summary(
                payload,
                context=livestream_mod.day_context(handoff.events),
                videos=livestream_mod.videos_by_id(handoff.events),
            )
        )

        # Only now, once the answer has survived the schema and both
        # cross-checks. A run that failed validation must not close a watch: the
        # question is still open, and the ladder is what will ask it again.
        replaced, added = livestream_mod.merge_checked(cfg.livestream_output_path, payload)
        _log(
            f"merged into {cfg.livestream_output_path}: "
            f"{replaced} answer(s) updated, {added} added"
        )

        with factory() as session:
            report = session.get(Report, report_id)
            assert report is not None
            # A carried answer was recorded when it was first given.
            fresh = {
                "checked": [i for i in payload["checked"] if i["id"] not in carried],
                "report": payload["report"],
            }
            looked = [uuid.UUID(i["id"]) for i in fresh["checked"]]
            line, stream_counts = _record_streams(
                session, fresh, now.date(), looked, days=days, events_path=handoff.events
            )
            _log(line)
            _log(_record_leads(session, fresh, handoff.events, report_id))
            _log(_record_channels(session, fresh, handoff.events))
            line, tick_counts = _close_due_watches(cfg, session, payload)
            _log(line)
            _record_check_counts(report, payload, stream_counts)
            # The watches this tick asked about and still could not answer. The
            # ladder will ask again; the number is what says how much of the day
            # is still open.
            report.unmatched_count = tick_counts.rearmed
            session.commit()

        _close_report(factory, report_id, "ok")
        _notify_new_streams(cfg, factory, stream_counts)
        _log(f"live-due run #{report_id} recorded")
        return EXIT_OK


def _unchanged_answers(cfg: Config, events_path: Path) -> dict[str, dict]:
    """The day's answers the ladder may keep: same day, and every video this
    export handed over was already seen by that answer (`videos_seen`). An
    `unreachable` one is never kept: that question was not answered."""
    answers = livestream_mod.day_answers(cfg.livestream_output_path)
    carried: dict[str, dict] = {}
    for record in livestream_mod.load_events(events_path):
        previous = answers.get(str(record.get("id")))
        if previous is None or "videos_seen" not in previous:
            continue
        if previous.get("stream_status") == "unreachable":
            continue
        if previous.get("day_number") != record.get("day_number"):
            continue
        seen = livestream_mod.videos_seen(livestream_mod.lane_input(record))
        if set(seen) <= set(previous["videos_seen"]):
            carried[str(record.get("id"))] = previous
    return carried


def _defer_due_watches(cfg: Config, session: Session, event_ids: list) -> str:
    """Push a failed tick's watches out one interval. Returns a log line.

    Not `record_attempt`: no attempt was made. Nothing was checked, so nothing
    is counted and no status is recorded - only the clock moves.
    """
    deferred = expired = 0
    for watch in watches_mod.select_by_event_ids(session, event_ids):
        watches_mod.defer(watch, retry_hours=cfg.stream_retry_hours)
        if watch.state == "expired":
            expired += 1
        else:
            deferred += 1

    parts = []
    if deferred:
        parts.append(f"{deferred} watch(es) deferred {cfg.stream_retry_hours}h")
    if expired:
        parts.append(f"{expired} out of day")
    return "; ".join(parts) or "no watches to defer"


@dataclass(frozen=True, slots=True)
class _TickCounts:
    """What one `live-due` tick did to the watches it looked at.

    The ladder's own counts, in the shape the rest of the project already uses
    for these (`streams.RecordCounts`, `watches.SeedCounts`).
    """

    #: A stream was found; the question is answered and the watch is closed.
    resolved: int = 0
    #: Asked, not answered, and the ladder will ask again. This is the number
    #: that lands on the report row's `unmatched_count`.
    rearmed: int = 0
    #: 20:00 came at the venue first.
    expired: int = 0


def _close_due_watches(
    cfg: Config, session: Session, payload: dict
) -> tuple[str, _TickCounts]:
    """Resolve or re-arm each watch this tick looked at.

    Returns a log line and the counts.

    Re-read inside a fresh session rather than reusing the rows selected before
    the agent ran: that run can take many minutes, and the watches are what the
    next tick will act on.
    """
    answers = {item["id"]: item for item in payload["checked"]}
    resolved = rearmed = expired = 0

    for watch in watches_mod.select_by_event_ids(session, list(answers)):
        answer = answers[str(watch.event_id)]
        watches_mod.record_attempt(
            watch,
            answer["stream_status"],
            resolved=livestream_mod.resolves_watch(answer),
            retry_hours=cfg.stream_retry_hours,
        )
        if watch.state == "resolved":
            resolved += 1
        elif watch.state == "expired":
            expired += 1
        else:
            rearmed += 1

    parts = []
    if resolved:
        parts.append(f"{resolved} resolved")
    if rearmed:
        parts.append(f"{rearmed} re-armed for another look")
    if expired:
        parts.append(f"{expired} out of day")
    return (
        "; ".join(parts) or "no watches changed state",
        _TickCounts(resolved=resolved, rearmed=rearmed, expired=expired),
    )


# --- resource survey -----------------------------------------------------
#
# The third pipeline: export the resources table, ask the resource-research
# skill what each platform is and where its competition streams are announced,
# write the answer back. The first one whose agent both reads and writes the
# same table - through the handoff files, like the other two (docs/resources.md).


def cmd_source_export(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.output) if args.output else cfg.known_resources_path
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        count = resources_mod.export_known_resources(session, path)
    _log(f"exported {count} known resource(s) to {path}")
    return EXIT_OK


def _write_targets(cfg: Config, args: argparse.Namespace) -> list[str]:
    """The targets handoff, from the command line. Raises TargetError on a typo."""
    targets = resources_mod.write_targets(
        cfg.resource_targets_path,
        getattr(args, "targets", None) or [],
        fetch_listing=ytchannel_mod.listing,
    )
    if targets:
        _log(f"surveying {len(targets)} target(s): {', '.join(targets)}")
    else:
        _log("no targets given: the skill picks its own lanes from the table")
    return targets


def _parked(cfg: Config, command: str) -> bool:
    """True, having said so, when `command` cannot run: it is parked.

    Timecodes and the resource survey still run their skill through the CLI,
    which `app` no longer carries (docs/workers.md, Parked). Better a message
    that says so than "claude executable not found" from deep inside the run.
    """
    if shutil.which(cfg.claude_bin) is not None or Path(cfg.claude_bin).exists():
        return False
    _log(
        f"{command} is parked: this container has no Claude CLI since the cutover "
        "to the workers; see docs/workers.md, Parked"
    )
    return True


def cmd_source_agent(cfg: Config, args: argparse.Namespace) -> int:
    if _parked(cfg, "source-agent"):
        return EXIT_FAILED
    try:
        _write_targets(cfg, args)
    except resources_mod.TargetError as exc:
        _log(f"bad target: {exc}")
        return EXIT_FAILED
    result = agent_mod.run_resource_agent(cfg, cfg.agent_log_path("manual"))
    _log(_agent_log(result))
    return EXIT_OK if result.ok else EXIT_FAILED


def cmd_leads(cfg: Config, args: argparse.Namespace) -> int:
    """The queue of platforms the day-of check found and nobody has described.

    Read-only but for `--dismiss`, and it takes no lock: it is meant to be run
    against a pipeline in flight, like `status`.
    """
    factory = make_session_factory(make_engine(cfg))

    if args.dismiss:
        with factory() as session:
            lead = leads_mod.dismiss(session, args.dismiss)
            if lead is None:
                _log(f"no lead for {args.dismiss}")
                return EXIT_FAILED
            session.commit()
            _log(f"dismissed {lead.url}")
        return EXIT_OK

    states = LEAD_STATES if args.all else ("pending",)
    with factory() as session:
        rows = leads_mod.select_leads(session, states=states, limit=args.limit)
        if not rows:
            _log("no leads")
            return EXIT_OK
        for lead in rows:
            seen = f"seen {lead.times_seen}x" if lead.times_seen > 1 else "seen once"
            _log(f"  [{lead.state}] {lead.url}")
            _log(
                f"      {lead.name or '(name unknown)'} - {seen}, "
                f"last {lead.last_seen_at:%Y-%m-%d}"
            )
            if lead.note:
                _log(f"      found on {lead.note}")
    _log("")
    _log("survey them with: wsnotifier source --from-live")
    return EXIT_OK


def _log_resource_validation(path: Path, payload: dict) -> None:
    _log(
        f"{path} is valid: {len(payload['resources'])} resource(s), "
        f"{len(payload['verified_unchanged'])} verified, "
        f"{len(payload['retired'])} retired"
    )


def cmd_source_validate(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.input) if args.input else cfg.resource_output_path
    try:
        payload = load_and_validate(path, cfg.resource_schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        return EXIT_FAILED
    _log_resource_validation(path, payload)
    return EXIT_OK


def cmd_source_ingest(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.input) if args.input else cfg.resource_output_path
    factory = make_session_factory(make_engine(cfg))

    try:
        payload = load_and_validate(path, cfg.resource_schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        return EXIT_FAILED

    with factory() as session:
        report = _open_report(session, cfg, kind="resource")
        report_id = report.id
        try:
            counts = resources_mod.ingest_resources(session, payload, report)
            session.commit()
        except Exception as exc:  # noqa: BLE001 - recorded on the report row
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", repr(exc))
            )
            return EXIT_FAILED

    _log(resources_mod.render_summary(counts))
    summary_mod.print_summary(_close_report(factory, report_id, "ok"))
    return EXIT_OK


def cmd_source(cfg: Config, args: argparse.Namespace) -> int:
    """The resource pipeline: export, targets, agent, validate, ingest, report.

    Hand-run, and normally aimed: `wsnotifier source <url> ...` surveys exactly
    those platforms, which is how a new one gets into the table. With no URL it
    sweeps - the skill picks its own lanes from the stored rows that are thin or
    stale. Unlike `research` it has no schedule: platforms change on the order
    of seasons.
    """
    if _parked(cfg, "source"):
        return EXIT_FAILED
    # Before the lock and before a report row exists: a mistyped URL should cost
    # nothing, and it is the one input here that cannot be recovered from later
    # - `source_url` is the upsert key, so a bad one silently makes a bad row.
    try:
        targets = [
            resources_mod.normalize_target(url) for url in (args.targets or [])
        ]
    except resources_mod.TargetError as exc:
        _log(f"bad target: {exc}")
        return EXIT_FAILED

    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    # The queue the day-of check fills. Read before the lock, like the typed
    # targets beside it, and added to them rather than replacing them: a run can
    # be aimed at a platform and drain the queue in the same agent call.
    if getattr(args, "from_live", False):
        with factory() as session:
            queued = [
                lead.url
                for lead in leads_mod.select_leads(session, limit=args.limit)
                if lead.url not in targets
            ]
        if not queued:
            _log("no pending leads: nothing the day-of check found is unsurveyed")
        targets = targets + queued

    with advisory_lock(engine, RESOURCE_LOCK_KEY) as acquired:
        if not acquired:
            with factory() as session:
                report = Report(
                    status="locked_out",
                    kind="resource",
                    started_at=_now(),
                    finished_at=_now(),
                    error="another resource run holds the advisory lock",
                )
                session.add(report)
                session.commit()
                summary_mod.print_summary(report)
            return EXIT_OK
        return _run_source_locked(cfg, factory, targets)


def _run_source_locked(
    cfg: Config, factory: sessionmaker[Session], targets: list[str]
) -> int:
    with factory() as session:
        report = _open_report(session, cfg, kind="resource")
        report_id = report.id
        _log(f"resource run #{report_id} started")

        # 1. Export. Fatal, but for a different reason than the event export:
        #    the skill carries stored values forward for fields it does not
        #    re-check, so a run against a missing file would come back full of
        #    nulls and the upsert would write them.
        try:
            report.known_exported = resources_mod.export_known_resources(
                session, cfg.known_resources_path
            )
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", f"export failed: {exc!r}")
            )
            return EXIT_FAILED
        _log(f"exported {report.known_exported} known resource(s)")

        # 2. Targets. Written under the lock, not beside the validation above:
        #    a run that loses the race must not overwrite the handoff file the
        #    winner's agent is still reading.
        try:
            resources_mod.write_targets(
                cfg.resource_targets_path, targets, fetch_listing=ytchannel_mod.listing
            )
        except OSError as exc:
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", f"targets failed: {exc}")
            )
            return EXIT_FAILED
        _log(
            f"surveying {len(targets)} target(s): {', '.join(targets)}"
            if targets
            else "no targets given: the skill picks its own lanes from the stored rows"
        )

        # 3. Agent.
        try:
            result = agent_mod.run_resource_agent(cfg, cfg.agent_log_path(report_id))
        except agent_mod.AgentError as exc:
            summary_mod.print_summary(
                _agent_failed(
                    cfg, "source", agent_mod.failure_from_error(exc), factory, report_id
                )
            )
            return EXIT_FAILED
        _record_agent_result(report, result)
        session.commit()
        _log(_agent_log(result))
        if result.failure is not None:
            summary_mod.print_summary(
                _agent_failed(cfg, "source", result.failure, factory, report_id)
            )
            return EXIT_FAILED

        # 4. Validate. Nothing partial reaches the database.
        try:
            payload = load_and_validate(cfg.resource_output_path, cfg.resource_schema_path)
        except ValidationFailed as exc:
            failure = agent_mod.output_failure(
                exc, cfg.resource_output_path, result.log_path
            )
            summary_mod.print_summary(
                _agent_failed(
                    cfg, "source", failure, factory, report_id, "failed_validation"
                )
            )
            return EXIT_FAILED
        _agent_ok(cfg, "source")
        _log_resource_validation(cfg.resource_output_path, payload)

        # 5. Upsert, in one transaction.
        try:
            counts = resources_mod.ingest_resources(session, payload, report)
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", repr(exc))
            )
            return EXIT_FAILED
        _log(resources_mod.render_summary(counts))

    # 6. Report row.
    summary_mod.print_summary(_close_report(factory, report_id, "ok"))
    return EXIT_OK


# --- telegram ------------------------------------------------------------
#
# The sender the pipelines will call, exposed by hand first. Nothing in `run` or
# `live` posts anything yet: the cron calls the post commands separately.


def _apply_ban(cfg: Config, events: list) -> list:
    """A selection minus the countries the channel refuses to promote.

    Every command that sends something about a stored event runs its selection
    through here, and nothing else does. The ban is a publishing rule: research
    keeps finding these events, ingest keeps storing them, `export` keeps
    listing them so the agent does not re-emit them as new every run, and the
    day-of check keeps gathering their stream links. Only the last step changes.

    `cmd_iwwfea` is the one that looks as though it was forgotten and was not -
    see the note at its selection.

    The held-back count is logged rather than left to be inferred from a short
    roundup, which is the project's standing habit with an exclusion
    (`registry.render_counts`, `iwwf.build_leads`): an operator wondering where
    an event went should find the answer in the run log.
    """
    kept = publish_mod.drop_banned(events, cfg.banned_countries)
    held = len(events) - len(kept)
    if held:
        listed = ", ".join(sorted(cfg.banned_countries))
        _log(f"held back {held} event(s) by BANNED_COUNTRIES ({listed})")
    return kept


def _read_post_text(args: argparse.Namespace) -> str | None:
    """--text, or stdin when it is piped. Never an interactive prompt."""
    if args.text:
        return args.text
    if not sys.stdin.isatty():
        piped = sys.stdin.read()
        if piped.strip():
            return piped
    return None


def cmd_telegram_check(cfg: Config, args: argparse.Namespace) -> int:
    """Prove the token, the channel and the bot's rights before posting anything.

    A bot that was never made a channel administrator is the usual first
    failure, and Telegram reports it as a bare 400 on the eventual send. This
    asks the question directly.
    """
    try:
        token, chat = require_telegram(cfg)
    except ConfigError as exc:
        _log(f"config error: {exc}")
        return EXIT_CONFIG
    if args.chat_id:
        chat = args.chat_id

    try:
        me = telegram_mod.get_me(token)
        _log(f"bot          @{me.get('username')} ({me.get('first_name')})")
    except telegram_mod.TelegramError as exc:
        _log(f"getMe failed - the token is wrong or revoked: {exc}")
        return EXIT_FAILED

    try:
        info = telegram_mod.get_chat(token, chat)
    except telegram_mod.TelegramError as exc:
        _log(f"getChat {chat} failed - wrong id, or the bot is not a member: {exc}")
        return EXIT_FAILED
    _log(f"chat         {chat} ({info.get('type')}) {info.get('title') or ''}".rstrip())

    try:
        member = telegram_mod.get_chat_member(token, chat, int(me["id"]))
    except (telegram_mod.TelegramError, KeyError, TypeError, ValueError) as exc:
        _log(f"getChatMember failed: {exc}")
        return EXIT_FAILED

    status = member.get("status")
    can_post = status == "administrator" and bool(member.get("can_post_messages"))
    _log(f"membership   {status}")
    if not can_post:
        _log("")
        _log(f"the bot cannot post to {chat}.")
        _log("open the channel -> Administrators -> Add Administrator -> the bot,")
        _log("and enable 'Post Messages'. See docs/telegram.md.")
        return EXIT_FAILED

    _log("can post     yes")

    # Pinning in a channel rides on can_edit_messages, not can_pin_messages -
    # that one is the supergroup right. Reported rather than demanded: a digest
    # posts perfectly well unpinned, and PIN_DIGEST can be turned off.
    can_pin = bool(member.get("can_edit_messages"))
    _log(f"can pin      {'yes' if can_pin else 'no'}")
    if not can_pin:
        _log("")
        _log("`post-month` will post but not pin. To let it pin, enable")
        _log("'Edit Messages' on the bot in the channel's Administrators list,")
        _log("or set PIN_DIGEST=false. See docs/telegram.md.")
    return EXIT_OK


def cmd_post(cfg: Config, args: argparse.Namespace) -> int:
    body = _read_post_text(args)
    if body is None:
        _log("nothing to post: pass --text or pipe the message on stdin")
        return EXIT_FAILED

    if args.dry_run:
        _log(body)
        return EXIT_OK

    factory = make_session_factory(make_engine(cfg))
    try:
        with factory() as session:
            post = publish_mod.send_text(session, cfg, body, chat_id=args.chat_id)
    except ConfigError as exc:
        _log(f"config error: {exc}")
        return EXIT_CONFIG
    except telegram_mod.TelegramError as exc:
        _log(f"send failed: {exc}")
        return EXIT_FAILED
    _log(f"posted to {post.chat_id} as message {post.message_id} (row {post.id})")
    return EXIT_OK


def cmd_post_event(cfg: Config, args: argparse.Namespace) -> int:
    factory = make_session_factory(make_engine(cfg))
    try:
        with factory() as session:
            if args.dry_run:
                _log(render_event(publish_mod.load_event(session, args.event_id)))
                return EXIT_OK

            post, was_new = publish_mod.publish_event(
                session, cfg, args.event_id, chat_id=args.chat_id, force=args.force
            )
    except ConfigError as exc:
        _log(f"config error: {exc}")
        return EXIT_CONFIG
    except publish_mod.PublishError as exc:
        _log(str(exc))
        return EXIT_FAILED
    except telegram_mod.TelegramError as exc:
        _log(f"send failed: {exc}")
        return EXIT_FAILED

    if not was_new:
        # Idempotent on purpose: a pipeline can call this for every event it has
        # without first working out which ones it already published.
        _log(
            f"already posted to {post.chat_id} as message {post.message_id} "
            f"(row {post.id}, {post.status})"
        )
        return EXIT_OK
    _log(f"posted to {post.chat_id} as message {post.message_id} (row {post.id})")
    return EXIT_OK


def cmd_post_new(cfg: Config, args: argparse.Namespace) -> int:
    """Publish every event first seen inside the recency window.

    The window is POST_RECENT_HOURS (`--hours` overrides it for one run), so
    "latest" means when the pipeline discovered the event, not when it happens.
    Idempotent per channel through publish_event, so a cron that runs this after
    every `run` reposts nothing.
    """
    hours = args.hours if args.hours is not None else cfg.post_recent_hours

    factory = make_session_factory(make_engine(cfg))
    sent = already = failed = 0
    with factory() as session:
        try:
            events = _apply_ban(cfg, publish_mod.select_recent_events(session, hours))
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        if not events:
            _log(f"nothing to post: no event first seen in the last {hours}h")
            return EXIT_OK

        for event in events:
            if args.dry_run:
                _log(render_event(event))
                _log("")
                continue

            try:
                post, was_new = publish_mod.publish_event(
                    session, cfg, event.id, chat_id=args.chat_id, force=args.force
                )
            except ConfigError as exc:
                _log(f"config error: {exc}")
                return EXIT_CONFIG
            except (publish_mod.PublishError, telegram_mod.TelegramError) as exc:
                # One bad send must not cost the rest of the batch.
                _log(f"failed {event.name}: {exc}")
                failed += 1
                continue

            if was_new:
                sent += 1
                _log(f"posted {event.name} as message {post.message_id}")
            else:
                already += 1
                _log(f"already posted {event.name} (message {post.message_id})")

    if args.dry_run:
        _log(f"dry run: {len(events)} post(s) in the last {hours}h, nothing sent")
        return EXIT_OK
    _log(f"{sent} posted, {already} already there, {failed} failed (last {hours}h)")
    return EXIT_FAILED if failed else EXIT_OK

def _pin_digest(cfg: Config, session: Session, post: publish_mod.TelegramPost) -> str:
    """Pin part one and unpin the roundup it replaces. Never raises.

    Non-fatal by design, the same treatment as `_iwwf_step`: the digest is
    already live in the channel by the time this runs, so a missing
    `can_edit_messages` right costs the run its pin and not its post.

    Part one, because that is the part carrying the title and the tally - a
    reader who taps the pinned message wants the top of the roundup.
    """
    try:
        unpinned = publish_mod.pin_post(session, cfg, post)
    except (ConfigError, publish_mod.PublishError) as exc:
        return f"posted, but not pinned: {exc}"
    except telegram_mod.TelegramError as exc:
        return (
            f"posted, but pinning failed: {exc}\n"
            "in a channel the bot needs the 'Edit Messages' administrator right "
            "to pin; see docs/telegram.md"
        )
    if unpinned:
        return f"pinned message {post.message_id}, unpinned {len(unpinned)} before it"
    return f"pinned message {post.message_id}"


def cmd_post_digest(cfg: Config, args: argparse.Namespace) -> int:
    """One message listing every event on the water inside the next DIGEST_DAYS.

    The hand-run window. `post-month` is the scheduled sibling: the same post,
    keyed on the Monday it goes out in and pinned. This one is keyed on nothing
    and repeats freely, because "what has a reader got coming up" is a different
    answer every day it is asked, and the operator running it is what decides one
    goes out.

    The other direction from `post-new`, which announces what the pipeline found
    yesterday: this says what a reader has coming up, however long ago it was
    discovered. So the same event appears in both, once as an announcement and
    again in each roundup that covers it - which is the point of a roundup, and
    why rolling digests are not deduplicated the way per-event posts are.

    Split across several messages when the window does not fit in Telegram's
    4096 units, never truncated: a roundup that quietly drops the back half of
    the month is worse than two posts.
    """
    days = args.days if args.days is not None else cfg.digest_days
    today = _now().date()

    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            events = _apply_ban(
                cfg, publish_mod.select_upcoming_events(session, days, today=today)
            )
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        if not events:
            _log(f"nothing to post: no event runs in the next {days}d")
            return EXIT_OK

        if args.dry_run:
            try:
                bodies = render_digest(events, days=days, today=today)
            except ValueError as exc:
                _log(str(exc))
                return EXIT_FAILED
            for index, body in enumerate(bodies, start=1):
                if len(bodies) > 1:
                    _log(f"--- part {index}/{len(bodies)} ---")
                _log(body)
                _log("")
            _log(
                f"dry run: {len(events)} event(s) in {len(bodies)} part(s), nothing sent"
            )
            return EXIT_OK

        try:
            posts = publish_mod.publish_digest(
                session, cfg, events, days=days, today=today, chat_id=args.chat_id
            )
        except ConfigError as exc:
            _log(f"config error: {exc}")
            return EXIT_CONFIG
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED
        except ValueError as exc:
            # render_digest refuses a date it cannot fit rather than dropping
            # the overflow. Nothing has been sent when it does.
            _log(str(exc))
            return EXIT_FAILED

        pin_note = None
        # PIN_DIGEST deliberately does not reach here. The pin belongs to
        # `post-month`, and pin_post unpins whatever the bot had pinned before -
        # so a hand-run digest that pinned itself by default would quietly take
        # the top of the channel away from Monday's roundup. `--pin` still works
        # for an operator who means it.
        #
        # Only a whole digest is worth pinning: publish_digest stops at a
        # failure, and pinning part one of a roundup that is missing its tail
        # puts the incomplete half at the top of the channel.
        if args.pin and posts and posts[-1].status == "sent":
            pin_note = _pin_digest(cfg, session, posts[0])

    sent = [post for post in posts if post.status == "sent"]
    for index, post in enumerate(sent, start=1):
        _log(f"posted part {index} as message {post.message_id}")
    if len(sent) != len(posts):
        # publish_digest stops at the first failure rather than leaving a hole,
        # so the failed part is the last row and everything after it is unsent.
        failed = posts[-1]
        _log(f"part {len(posts)} failed: {failed.error}")
        _log(f"{len(sent)} part(s) posted before the failure; re-run to send it whole")
        return EXIT_FAILED
    _log(f"posted {len(sent)} part(s) covering {len(events)} event(s) (next {days}d)")
    if pin_note:
        _log(pin_note)
    return EXIT_OK


#: How long a "not on that platform" answer stands before it is asked again.
#: Most competitions in the catalogue are scored on other software and will
#: never have an IWWF code, and without this the probe would put the same
#: hopeless request through every quarter hour of every day of every run. A day
#: is short enough that an event added to the platform mid-run is still found on
#: the next morning's tick.
IWWFEA_RECHECK = dt.timedelta(hours=24)


def _in_results_window(event, now: dt.datetime, hour: int | None) -> bool:
    """Is it the event's last day at the venue, at or past `hour`? Always, with no hour.

    The quarter-hour tick passes `IWWF_RESULTS_HOUR`, so results are asked for
    from then until the venue's midnight; `results --yesterday` passes None and
    asks once more the next day.
    """
    if hour is None:
        return True
    last = publish_mod.last_day_of(event)
    local = now.astimezone(render_mod.zone_of(event))
    return last is not None and local.date() == last and local.hour >= hour


def _probe_iwwfea(
    events: list, *, now: dt.datetime, results_hour: int | None = None
) -> tuple[int, int, int, int]:
    """Ask iwwfed-ea.net for each event's code, start list, results and podiums.

    No agent, a couple of HTTP requests, and nothing it learns is a judgement.
    The scoring software publishes the combined results file when the last
    division is scored, so a 200 on it is the competition saying it is over in
    its own voice (`wsnotifier/iwwfea.py`).

    It runs over every event of the day rather than over stored rows, because
    there is nothing to have found first: the addresses are a function of the
    competition code and the code is a function of the EMS page the event was
    already found on.

    **Nothing here raises and nothing here is fatal.** Every call answers None on
    failure, and None is never stored: `iwwf_ea_code` and `iwwf_ea_results_at`
    are write-once and a site having a bad afternoon must not be able to unsay
    either. Returns (coded, rostered, results, podiums) for the log line.

    Results and podiums are asked for only `_in_results_window`.
    """
    coded = rostered = results = podiums = 0
    for event in events:
        code = (event.iwwf_ea_code or "").strip()

        if code and event.iwwf_ea_results_at is not None and event.iwwf_ea_riders:
            # Everything this platform can say about the event has been said.
            # The results file is out, so the entry list will not move again.
            continue

        if not code:
            checked = event.iwwf_ea_checked_at
            if checked is not None and now - checked < IWWFEA_RECHECK:
                continue
            # Stamped before the answer, and whatever the answer turns out to
            # be. The stamp records that we looked, so a site that is down costs
            # a day of not looking rather than a day of looking every tick.
            event.iwwf_ea_checked_at = now

            found = iwwfea_mod.code_from_source(event.source_url)
            if not found:
                _log(f"{event.name}: no IWWF code on {event.source_url}")
                continue
            if iwwfea_mod.has_page(found) is not True:
                _log(f"{event.name}: {found} is not on iwwfed-ea.net")
                continue
            event.iwwf_ea_code = code = found
            coded += 1
            _log(f"{event.name}: {code} — {iwwfea_mod.event_url(code)}")
        else:
            event.iwwf_ea_checked_at = now

        # Re-read while the competition is still on: riders withdraw and the
        # published list shrinks with them. Once the results are out it is
        # settled, and the branch above stops coming here at all.
        roster = iwwfea_mod.roster(code)
        if roster is not None and (
            roster.riders != event.iwwf_ea_riders
            or roster.countries != event.iwwf_ea_countries
        ):
            event.iwwf_ea_riders = roster.riders
            event.iwwf_ea_countries = roster.countries
            rostered += 1
            _log(
                f"{event.name}: {roster.riders} rider(s) from "
                f"{roster.countries} country(ies) on the start list"
            )

        if not _in_results_window(event, now, results_hour):
            continue
        settling = False
        if event.iwwf_ea_results_at is None and iwwfea_mod.results_ready(code) is True:
            event.iwwf_ea_results_at = now
            results += 1
            settling = True
            _log(f"{event.name}: results published — {iwwfea_mod.results_url(code)}")

        # New finals each tick, then all of them once more when the combined
        # file appears - it comes after the last correction. After that the
        # branch at the top skips the event.
        if event.iwwf_ea_results_at is None or settling:
            if _read_podiums(event, code, refresh=settling):
                podiums += 1

    return coded, rostered, results, podiums


def _reread_podiums(event, code: str) -> bool:
    """Every scored final read again, or nothing changed: False if the
    timetable or any final would not load, or a stored final is no longer on
    the timetable. For `record-results --refresh-podiums`, which then rewrites
    the medals from them - a partial read must not cost the medals it missed.
    A final with no results link keeps the podium stored for it.
    """
    table = iwwfea_mod.finals(code)
    if table is None:
        return False
    stored = {entry["division"]: entry for entry in event.iwwf_ea_podiums or []}
    missing = set(stored) - {final.division for final in table}
    if missing:
        _log(f"{event.name}: stored final(s) not on the timetable: {', '.join(sorted(missing))}")
        return False
    fresh: list[dict] = []
    for final in table:
        if final.page is None:
            if final.division in stored:
                fresh.append(stored[final.division])
            continue
        placings = iwwfea_mod.podium(code, final.page)
        if placings is None:
            _log(f"{event.name}: {final.division} final would not load")
            return False
        fresh.append(
            {"division": final.division, "placings": [p.stored() for p in placings]}
        )
    if not fresh:
        return False
    event.iwwf_ea_podiums = fresh
    _log(f"{event.name}: {len(fresh)} final(s) re-read")
    return True


def _read_podiums(event, code: str, *, refresh: bool) -> bool:
    """Bring `events.iwwf_ea_podiums` up to date. True if it changed.

    One GET for the timetable, then one per scored final not yet stored (every
    scored final with `refresh`). A stored podium is only replaced by a new
    reading, never by a failed one.
    """
    table = iwwfea_mod.finals(code)
    if table is None:
        return False

    stored = {entry["division"]: entry for entry in event.iwwf_ea_podiums or []}
    fresh: list[dict] = []
    for final in table:
        known = stored.get(final.division)
        if final.page is None or (known and not refresh):
            if known:
                fresh.append(known)
            continue
        placings = iwwfea_mod.podium(code, final.page)
        if placings is None:
            if known:
                fresh.append(known)
            continue
        fresh.append(
            {
                "division": final.division,
                "placings": [placing.stored() for placing in placings],
            }
        )

    if not fresh or fresh == (event.iwwf_ea_podiums or []):
        return False
    event.iwwf_ea_podiums = fresh
    _log(f"{event.name}: {len(fresh)} final(s) with a podium")
    return True


def cmd_iwwfea(cfg: Config, args: argparse.Namespace) -> int:
    """Read today's competitions off iwwfed-ea.net. No agent, no cost.

    Fills the IWWF code, the start-list counts, the results link and the podiums
    the day-of post prints (`_probe_iwwfea`). Runs every quarter hour beside the
    post refresh, so a start list published mid-morning reaches the post on the
    next tick.

    **Always exits 0.** It sits in a chain whose real job is posting, and a site
    having a bad afternoon must not cost the tick its posts.
    """
    day = dt.date.fromisoformat(args.day) if args.day else _now().date()
    now = _now()

    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        # Deliberately not run through `_apply_ban`. This command sends nothing,
        # and BANNED_COUNTRIES keeps a competition out of the channel, not out of
        # the catalogue - filtering here would quietly stop collecting its data.
        # One day past the run, for a venue whose last evening is already the
        # next day in UTC (`_in_results_window` reads the venue's clock).
        events = publish_mod.select_events_on(session, day, settle=1)
        if not events:
            _log(f"no event runs on {day.isoformat()}; nothing to read")
            return EXIT_OK

        coded, rostered, results, podiums = _probe_iwwfea(
            events, now=now, results_hour=cfg.iwwf_results_hour
        )

        if args.dry_run:
            session.rollback()
            _log("dry run: nothing written")
        else:
            session.commit()

    _log(
        f"{coded} coded, {rostered} start list(s), {results} results, "
        f"{podiums} podium update(s) ({day.isoformat()})"
    )
    return EXIT_OK


def cmd_stream_times(cfg: Config, args: argparse.Namespace) -> int:
    """Ask the YouTube Data API when each stored broadcast began and ended.

    No agent. One `videos.list` request - a quota unit per fifty videos - for
    the broadcasts of every event near its run that are not known to be over
    (`streams.select_to_sync`), and then every row that knows when it began is
    put on the day it aired (`streams.sync_times`). That is what files a
    broadcast under its real day rather than the day its title names, and what
    a post's LIVE NOW rests on (`render.is_live`). A broadcast read live with
    no viewers is asked twice more, five minutes apart, and if nobody is
    watching at any of the three it is not on air (`streams.empty_broadcasts`).

    `--since` reaches back to events that ended on or after a date: the
    backfill, once, for the rows stored before there was a key.

    **Always exits 0**, like `iwwfea`: it sits in front of the post refresh, and
    a spent quota must not cost the tick its posts. Without `YOUTUBE_API_KEY`
    it asks nothing and still checks the days.
    """
    now = _now()
    since = dt.date.fromisoformat(args.since) if args.since else None

    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        pairs = streams_mod.select_to_sync(session, today=now.date(), since=since)
        if not pairs:
            _log("no stored broadcast near its run; nothing to ask")
            return EXIT_OK

        ids = streams_mod.ids_to_ask(pairs)
        answered = None
        if not cfg.youtube_api_key:
            _log("YOUTUBE_API_KEY is unset: nothing asked, days checked only")
        elif ids:
            answered = youtube_api_mod.videos(ids, key=cfg.youtube_api_key)
            if answered is None:
                _log("the YouTube Data API did not answer; days checked only")

        def pause(seconds: float) -> None:
            session.commit()  # nothing written yet: ends the read transaction
            time.sleep(seconds)

        empty = streams_mod.empty_broadcasts(
            answered,
            ask=lambda wanted: youtube_api_mod.videos(wanted, key=cfg.youtube_api_key),
            sleep=pause,
        )
        counts = streams_mod.sync_times(session, pairs, answered, now=now, empty=empty)
        if args.dry_run:
            session.rollback()
            _log("dry run: nothing written")
        else:
            session.commit()

    _log(
        f"{counts.answered} of {counts.asked} broadcast(s) answered for: "
        f"{counts.live} live, {counts.started} newly started, {counts.ended} newly ended"
    )
    for line in counts.moves:
        _log(f"  moved {line}")
    for line in counts.outside:
        _log(f"  began outside its run, left where it is: {line}")
    for line in counts.gone:
        _log(f"  no longer public: {line}")
    for line in counts.empty:
        _log(f"  live with no audience for {streams_mod.AUDIENCE_READS} reads: {line}")
    return EXIT_OK


def cmd_stream_forget(cfg: Config, args: argparse.Namespace) -> int:
    """Delete one stored broadcast. The escape hatch for a wrong link.

    `streams.record_check` is additive - a part reported yesterday and not
    mentioned today is history rather than a correction, and nothing walks a row
    backwards - so a link the agent got wrong stays in the post for the life of
    the event unless somebody removes it. This is how.

    Deliberately one URL at a time and named for what it does. There is no
    `--all`, because "delete every stream this event has" is not a thing an
    operator should be one flag away from.
    """
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            event = publish_mod.load_event(session, args.event_id)
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        if not streams_mod.forget(session, event.id, args.url):
            _log(f"{event.name} has no stored broadcast at {args.url}")
            return EXIT_FAILED

        session.commit()
    _log(f"forgot {args.url} for {event.name}")
    return EXIT_OK


def cmd_stream_review(cfg: Config, args: argparse.Namespace) -> int:
    """Set one link's review state by hand: the fallback for the card's Undo.

    The chat bot's card undoes one step. Anything older - a Verify that turns
    out wrong a day later - is this, with the same rule as the buttons: Verify
    and Decline act on a pending link, `pending` takes a reviewed one back.
    `stream-reviews` (every tick) then re-opens the search and edits the post.
    """
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            outcome = stream_review_mod.review(session, args.stream_id, args.state)
        except stream_review_mod.ReviewError as exc:
            _log(str(exc))
            return EXIT_FAILED
    stream = outcome["stream"]
    if stream is None:
        _log(f"no stream #{args.stream_id}")
        return EXIT_FAILED
    verb = "moved to" if outcome["changed"] else "unchanged, still"
    _log(
        f"#{stream['id']} {stream['event']['name']} day {stream['day_number']}: "
        f"{verb} {stream['review_state']} ({stream['url']})"
    )
    _log(f"{outcome['pending']} link(s) pending")
    return EXIT_OK if outcome["changed"] else EXIT_FAILED


def cmd_stream_reviews(cfg: Config, args: argparse.Namespace) -> int:
    """Act on the last day's reviews: re-open the search, edit the posts.

    Every tick, before `live-due`, so a search re-opened here is due in the
    same tick. A declined link that was the day's only one opens the day's
    watch again (`stream_review.reopen_search`); every reviewed event's post is
    re-rendered, which drops a declined link and puts an undone one back. Both
    are no-ops the second time, so the 24-hour window costs nothing.
    """
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        done = stream_review_mod.follow_up(cfg, session)
        session.commit()
    for line in done.reopened:
        _log(f"search re-opened: {line}")
    for line in done.refreshed:
        _log(f"post {line}")
    for line in done.failed:
        _log(f"failed {line}")
    if not (done.reopened or done.refreshed or done.failed):
        _log("no reviews to act on")
    return EXIT_FAILED if done.failed else EXIT_OK


def cmd_stream_channels(cfg: Config, args: argparse.Namespace) -> int:
    """Fill `resources.youtube_channels_url` from every stream already stored.

    One oEmbed read per stored YouTube URL. Idempotent; `--dry-run` rolls back.
    """
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        added = streams_mod.backfill_channels(session)
        for name, channel in added:
            _log(f"{name}: + {channel}")
        if args.dry_run:
            session.rollback()
            _log(f"dry run: {len(added)} channel(s) would be added")
            return EXIT_OK
        session.commit()
    _log(f"{len(added)} channel(s) added")
    return EXIT_OK


def _broadcast_for(session, event, day: int, url: str | None):
    """The one `event_streams` row both timecode commands mean, or None.

    Logs why when there is not exactly one. A day that dropped and restarted is
    several videos with several zeroes, and there is no right one to pick on the
    operator's behalf.
    """
    stored = streams_mod.select_for_events(session, [event.id]).get(event.id, [])
    broadcasts = [row for row in stored if row.url and row.day_number == day]
    if not broadcasts:
        _log(f"{event.name} has no stored broadcast with a URL on day {day}")
        return None
    if url:
        found = next((row for row in broadcasts if row.url == url), None)
        if found is None:
            _log(f"day {day} has no broadcast at {url}")
        return found
    if len(broadcasts) > 1:
        _log(f"day {day} went out as {len(broadcasts)} parts; name one with --url:")
        for row in broadcasts:
            _log(f"  {row.url}")
        return None
    return broadcasts[0]


def cmd_timecodes(cfg: Config, args: argparse.Namespace) -> int:
    """Chapters for one broadcast, out of its own commentary.

    One event, one day, one video, one answer - so unlike the three cron
    pipelines there is nothing here to run in stages: read the captions, fetch
    the start list, hand both to the skill, validate, replace the broadcast's
    rows.

    **The captions come from a file first, the network second.** YouTube serves
    the production host a bot-wall rather than subtitles, so `wsnotifier
    transcripts` fetches them where that works and they are copied here
    (`docs/deploy.md`, *Captions come from a laptop*). The fetch stays as the
    fallback because on a machine YouTube will talk to it makes this one command
    end to end again - and where it fails, it now says which file to bring.

    **A broadcast with no captions exits 0.** Two in three carry none - YouTube
    declines ASR on some long live archives and never revisits it - so "no
    transcript" is the expected answer far more often than it is a fault, and a
    non-zero exit would make a normal outcome look like a broken run.

    **`--post` sends the comment, and only after the rows are committed.** A
    send that fails leaves the chapters stored, so the retry is `post-timecodes`
    alone and costs no second skill run.
    """
    if not args.dry_run and _parked(cfg, "timecodes"):
        return EXIT_FAILED
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            event = publish_mod.load_event(session, args.event_id)
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        broadcast = _broadcast_for(session, event, args.day, args.url)
        if broadcast is None:
            return EXIT_FAILED

        video_id = transcript_mod.video_id_of(broadcast.url)
        stored = cfg.stored_transcript(video_id) if video_id else None
        if stored is not None and stored.exists():
            text = stored.read_text(encoding="utf-8")
            _log(f"read {stored} - {len(text.splitlines())} line(s)")
        else:
            cues = transcript_mod.fetch(broadcast.url)
            if cues is None:
                _log(f"no transcript for {broadcast.url} - nothing to read")
                if stored is not None:
                    # The difference between "this video has no captions" and
                    # "this host is not allowed to have them" is not visible
                    # from here, and only one of them has a fix. Name it.
                    _log(f"fetch it where YouTube answers: wsnotifier transcripts {broadcast.url}")
                    _log(f"then copy it to {stored} - `wsnotifier transcript-check` says which case this is")
                return EXIT_OK
            text = transcript_mod.to_text(cues)
            _log(f"{len(cues)} cue(s), {transcript_mod.stamp(cues[-1].start)} of commentary")

        code = iwwfea_mod.code_from_source(event.source_url)
        entered = iwwfea_mod.entrants(code) if code else None
        if entered:
            _log(f"{len(entered)} entrant(s) from {code}")
        else:
            # Not a failure: plenty of competitions are scored on other
            # software. It costs the run its rider names, not its chapters.
            _log("no start list: segments will carry no rider names")

        cfg.transcript_path.write_text(text, encoding="utf-8")
        cfg.entrants_path.write_text(
            json.dumps(
                [entrant._asdict() for entrant in entered or []],
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _log(f"wrote {cfg.transcript_path} and {cfg.entrants_path}")

        if args.dry_run:
            _log("dry run: skill not invoked")
            return EXIT_OK

        result = agent_mod.run_timecodes_agent(cfg, cfg.agent_log_path("timecodes"))
        _log(_agent_log(result))
        if result.failure is not None:
            _agent_failed(cfg, "timecodes", result.failure)
            return EXIT_FAILED

        try:
            payload = load_and_validate(
                cfg.timecodes_output_path, cfg.timecodes_schema_path
            )
        except ValidationFailed as exc:
            _log(str(exc))
            _agent_failed(
                cfg,
                "timecodes",
                agent_mod.output_failure(exc, cfg.timecodes_output_path, result.log_path),
                status="failed_validation",
            )
            return EXIT_FAILED
        _agent_ok(cfg, "timecodes")

        segments = timecodes_mod.parse(payload.get("segments") or [])
        written = timecodes_mod.replace(session, broadcast, segments)
        session.commit()

        _log(f"{written} timecode(s) for {event.name} day {args.day}")
        for segment in segments:
            rider = f" - {segment.rider}" if segment.rider else ""
            _log(f"  {transcript_mod.stamp(segment.offset_seconds)}  {segment.label}{rider}")

        if not args.post:
            return EXIT_OK
        # Committed above, so a send that fails from here costs the rows
        # nothing: `post-timecodes` picks them up without paying the agent again.
        return _post_timecodes(
            cfg,
            session,
            event,
            broadcast,
            chat_id=args.chat_id,
            force=args.force,
        )


def _fetch_transcript(cfg: Config, url: str, *, label: str, timeout: float) -> Path | None:
    """One broadcast's captions into `transcripts_dir`. The file, or None.

    Named by video id rather than by row, because the machine that fetches and
    the machine that reads are looking at different databases - see
    `Config.stored_transcript`.

    Returns the path rather than a flag because the caller uploads exactly what
    this run wrote, and nothing else sitting in the directory.
    """
    video_id = transcript_mod.video_id_of(url)
    if video_id is None:
        _log(f"{label}not a YouTube video: {url}")
        return None

    cues = transcript_mod.fetch(url, timeout=timeout)
    if cues is None:
        _log(f"{label}no captions: {url}")
        return None

    path = cfg.stored_transcript(video_id)
    path.write_text(transcript_mod.to_text(cues), encoding="utf-8")
    _log(
        f"{label}wrote {path} - {len(cues)} cue(s), "
        f"{transcript_mod.stamp(cues[-1].start)}"
    )
    return path


#: Where the upload-only account's chroot puts the files. Fixed by the sshd
#: `Match User` block in docs/deploy.md, not a path anything here may choose.
CAPTIONS_REMOTE_DIR = "/transcripts/"


def _upload_transcripts(cfg: Config, paths: Sequence[Path]) -> int:
    """Copy this run's files to the server, in one scp. Returns an exit code.

    The whole of the laptop's business with the server: the account it lands in
    has no shell and can write one directory (docs/deploy.md, *The upload-only
    account*), so there is nothing else this could be asked to do.
    """
    if not cfg.captions_ssh:
        _log(
            "WSN_CAPTIONS_SSH is unset - see docs/deploy.md, The upload-only "
            "account"
        )
        return EXIT_CONFIG

    target = f"{cfg.captions_ssh}:{CAPTIONS_REMOTE_DIR}"
    command = ["scp", *(str(path) for path in paths), target]
    _log(" ".join(command))
    try:
        completed = subprocess.run(command, check=False)
    except OSError as exc:
        _log(f"scp failed to start: {exc}")
        return EXIT_FAILED
    if completed.returncode != 0:
        _log(f"scp exited {completed.returncode} - nothing was uploaded")
        return EXIT_FAILED
    _log(f"uploaded {len(paths)} file(s) to {target}")
    return EXIT_OK


def _timecodes_commands(written: Sequence[tuple[Event, EventStream]]) -> None:
    """What to run on the server for each broadcast that got captions.

    Always with `--url`: a day that dropped and restarted is several rows, and
    `_broadcast_for` refuses to pick one on the operator's behalf.
    """
    if not written:
        return
    _log("then, on the server:")
    for event, stream in written:
        _log(
            "  docker compose --profile cron exec app wsnotifier timecodes "
            f"{event.id} --day {stream.day_number} --url {stream.url} --post"
        )


def cmd_transcripts(cfg: Config, args: argparse.Namespace) -> int:
    """Fetch broadcasts' captions to files, on a host YouTube will still serve.

    The first half of the timecodes chain, split off so it can run somewhere
    else. The production host is answered with a bot-wall rather than subtitles
    (`wsnotifier/transcript.py`), so this runs where an operator is and the files
    are carried over - `docs/deploy.md`, *Captions come from a laptop*.

    **The last `--days` of broadcasts, and no skip-if-present.** A video YouTube
    declined ASR on a fortnight ago may carry it now, so a run re-asks about
    every row in the window; what the window buys is not asking about three
    seasons of finished broadcasts to find the one that changed. `--days 0` is
    the whole table. Name URLs to fetch only those - the escape hatch for a
    broadcast this database does not carry, since the machine running this is
    not the one that will read the answer.

    **`--upload` is the rest of the job.** One scp of exactly the files this run
    wrote, into the upload-only account, followed by the `timecodes` command
    each of them makes possible on the server.

    **Exits 0 when most have nothing**, exactly as `timecodes` does: absence is
    this pipeline's ordinary answer, and a non-zero exit would make a normal
    sweep look like a broken one. A URL the operator named that is not a YouTube
    video at all is the exception - that is a typo, and it should say so.
    """
    cfg.transcripts_dir.mkdir(parents=True, exist_ok=True)

    if args.urls:
        written = [
            path
            for url in args.urls
            if (path := _fetch_transcript(cfg, url, label="", timeout=args.timeout))
        ]
        named = [url for url in args.urls if transcript_mod.video_id_of(url) is None]
        _log(
            f"{len(written)} of {len(args.urls)} named broadcast(s) written to "
            f"{cfg.transcripts_dir}"
        )
        code = _finish_transcripts(cfg, args, written, [])
        return EXIT_FAILED if named else code

    since = _since_day(args)
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        broadcasts = streams_mod.select_with_url(session, since=since)
        window = f" on or after {since.isoformat()}" if since else ""
        if not broadcasts:
            _log(f"no stored broadcast has a URL{window} - nothing to fetch")
            return EXIT_OK

        _log(f"{len(broadcasts)} broadcast(s) with a URL{window}")
        written: list[Path] = []
        got: list[tuple[Event, EventStream]] = []
        for event, stream in broadcasts:
            path = _fetch_transcript(
                cfg,
                stream.url,
                label=f"{event.name} day {stream.day_number}: ",
                timeout=args.timeout,
            )
            if path is not None:
                written.append(path)
                got.append((event, stream))

        _log(f"{len(written)} of {len(broadcasts)} written to {cfg.transcripts_dir}")
        return _finish_transcripts(cfg, args, written, got)


def _since_day(args: argparse.Namespace) -> dt.date | None:
    """The `stream_day` floor this run asks about. None is the whole table."""
    if args.days <= 0:
        return None
    return _now().date() - dt.timedelta(days=args.days)


def _finish_transcripts(
    cfg: Config,
    args: argparse.Namespace,
    written: Sequence[Path],
    got: Sequence[tuple[Event, EventStream]],
) -> int:
    """Upload what was written, or say how - and print the server's next step."""
    if not written:
        return EXIT_OK
    if not args.upload:
        _log("copy them to the server: docs/deploy.md, Captions come from a laptop")
        _timecodes_commands(got)
        return EXIT_OK

    code = _upload_transcripts(cfg, written)
    if code == EXIT_OK:
        _timecodes_commands(got)
    return code


def cmd_transcript_check(cfg: Config, args: argparse.Namespace) -> int:
    """Say which stage of the caption fetch failed, when `timecodes` found none.

    `transcript.fetch` answers None to a video with no captions, a refused
    request, an aged-out client version and an empty track alike, because every
    caller does the same thing with all four. An operator does not: those are a
    shrug, a blocked host, a line to bump and a bug. This walks the same four
    steps and prints each, so the answer is visible without a Python prompt.

    Reads nothing and writes nothing. Safe on any host, and the point is to run
    it on the one that failed.
    """
    video_id = transcript_mod.video_id_of(args.url)
    if video_id is None:
        _log(f"not a YouTube video: {args.url}")
        return EXIT_FAILED
    _log(f"video        {video_id}")

    try:
        payload = transcript_mod._player(video_id, timeout=args.timeout)
    except Exception as exc:  # noqa: BLE001 - the diagnosis is the exception
        _log(f"player       failed: {exc.__class__.__name__}: {exc}")
        return EXIT_FAILED

    status = youtube_mod._section(payload, "playabilityStatus")
    reason = status.get("reason") or status.get("messages") or ""
    _log(f"playable     {status.get('status')} {reason}".rstrip())

    tracks = youtube_mod._section(
        payload, "captions", "playerCaptionsTracklistRenderer"
    ).get("captionTracks")
    if not isinstance(tracks, list) or not tracks:
        # The ordinary answer for two broadcasts in three, and also what a
        # refused request looks like - which is why the line above matters.
        _log("tracks       none offered")
        return EXIT_OK
    named = ", ".join(
        f"{track.get('languageCode')}/{track.get('kind') or 'manual'}"
        for track in tracks
        if isinstance(track, dict)
    )
    _log(f"tracks       {len(tracks)}: {named}")

    url = transcript_mod.caption_url(payload)
    if url is None:
        _log("track        offered but carries no baseUrl")
        return EXIT_OK
    _log(f"track        {url[:70]}...")

    try:
        body = transcript_mod._fetch_track(url, timeout=args.timeout)
    except Exception as exc:  # noqa: BLE001
        _log(f"fetch        failed: {exc.__class__.__name__}: {exc}")
        return EXIT_FAILED

    cues = transcript_mod.parse(body)
    _log(f"body         {len(body)} byte(s), {len(cues)} cue(s)")
    if cues:
        _log(f"first        {transcript_mod.stamp(cues[0].start)}  {cues[0].text}")
        _log(f"last         {transcript_mod.stamp(cues[-1].start)}  {cues[-1].text}")
    return EXIT_OK


def _post_timecodes(
    cfg: Config,
    session: Session,
    event,
    broadcast,
    *,
    chat_id: str | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> int:
    """Send one broadcast's stored chapters as a comment under that event's post.

    The categories, the pauses and the ceremony - `timecodes.COMMENT_KINDS`. The
    per-rider runs stay in the table and out of the channel.

    Shared by `post-timecodes` and by `timecodes --post`, and it reads rows and
    sends: it never invokes the skill. That is what keeps a retry after a failed
    send free, and it is why the two commands were split in the first place.
    """
    stored = timecodes_mod.select_for_stream(session, broadcast.id)
    if not stored:
        # Two broadcasts in three carry no captions at all, so an empty set
        # is the ordinary answer rather than a fault.
        _log(f"no chapters stored for {broadcast.url} - run `wsnotifier timecodes` first")
        return EXIT_OK

    chapters = timecodes_mod.for_comment(stored)
    if not chapters:
        # Rider runs and nothing else: real chapters, but none of them the
        # answer to "which category is on", which is all a comment carries.
        _log(f"{len(stored)} chapter(s) for {broadcast.url}, none worth a comment")
        return EXIT_OK

    bodies = render_mod.render_timecodes(event, broadcast, chapters)
    if dry_run:
        for body in bodies:
            _log(body)
        return EXIT_OK

    try:
        posts, sent = publish_mod.publish_timecodes(
            session,
            cfg,
            broadcast,
            event,
            chapters,
            chat_id=chat_id,
            force=force,
        )
    except (publish_mod.PublishError, telegram_mod.TelegramError) as exc:
        _log(str(exc))
        return EXIT_FAILED

    verb = "sent" if sent else "already posted"
    where = posts[0].chat_id if posts else "-"
    _log(f"{verb}: {len(chapters)} chapter(s) in {len(posts)} message(s) under {where}")
    return EXIT_OK


def cmd_post_timecodes(cfg: Config, args: argparse.Namespace) -> int:
    """Post one broadcast's stored chapters. The skill is not involved."""
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            event = publish_mod.load_event(session, args.event_id)
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        broadcast = _broadcast_for(session, event, args.day, args.url)
        if broadcast is None:
            return EXIT_FAILED

        return _post_timecodes(
            cfg,
            session,
            event,
            broadcast,
            chat_id=args.chat_id,
            force=args.force,
            dry_run=args.dry_run,
        )


def _linked_group(cfg: Config, chat: str) -> str | None:
    """The discussion group `chat` is linked to, as Telegram reports it."""
    token, _ = require_telegram(cfg)
    linked = telegram_mod.get_chat(token, chat).get("linked_chat_id")
    return str(linked) if isinstance(linked, int) else None


def cmd_link_discussion(cfg: Config, args: argparse.Namespace) -> int:
    """Record where one event post's comments live - the escape hatch.

    A comment is a message in the channel's linked discussion group, replying to
    the copy Telegram auto-forwards there. That copy's id never comes back from
    `sendMessage`; it arrives once as an update and leaves the queue after 24
    hours, so `publish.send_text` catches it at send time and stores it. This is
    for the posts that capture could not reach: everything published before the
    feature existed, and anything sent while the bot was out of the group.

    Two modes. With no `--message-id` it drains the update queue and looks - a
    post sent earlier the same day is still findable that way, and any other
    auto-forwards seen are stored against their own rows rather than discarded.
    With `--message-id` it takes the operator's word: open the post's comments in
    Telegram, copy a link to the *first* message of the thread, and the trailing
    number is the id.

    The group is `getChat`'s `linked_chat_id` unless `--discussion-chat-id` names
    it, for the case where the bot cannot read the channel's chat object.
    """
    try:
        _, configured = require_telegram(cfg)
    except ConfigError as exc:
        _log(f"config error: {exc}")
        return EXIT_CONFIG
    chat = args.chat_id or configured

    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            event = publish_mod.load_event(session, args.event_id)
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        post = None
        if args.kind in ("auto", "daily"):
            post = publish_mod.day_post_for(session, chat, event.id)
        if post is None and args.kind in ("auto", "event"):
            post = publish_mod.already_posted(session, chat, event.id, "event")
        if post is None:
            _log(f"{event.name} has no live {args.kind} post in {chat}")
            return EXIT_FAILED

        what = f"{post.kind} message {post.message_id} in {chat}"
        if args.message_id is None:
            try:
                found = publish_mod.link_discussion(session, cfg, post)
            except telegram_mod.TelegramError as exc:
                _log(f"getUpdates failed: {exc}")
                return EXIT_FAILED
            if not found:
                # The ordinary outcome for an old post, and the reason
                # --message-id exists. Not an error worth a stack trace.
                _log(
                    f"no auto-forward for {what} in the update queue - it has "
                    f"expired, or the bot is not in the discussion group. Pass "
                    f"--message-id to set it by hand"
                )
                return EXIT_FAILED
        else:
            group = args.discussion_chat_id
            if not group:
                try:
                    group = _linked_group(cfg, chat)
                except telegram_mod.TelegramError as exc:
                    _log(f"getChat {chat} failed: {exc}")
                    return EXIT_FAILED
            if not group:
                _log(
                    f"{chat} reports no linked discussion group - name it with "
                    f"--discussion-chat-id"
                )
                return EXIT_FAILED
            publish_mod.set_discussion(session, post, group, args.message_id)

        _log(
            f"{what} comments on {post.discussion_message_id} "
            f"in {post.discussion_chat_id}"
        )
    return EXIT_OK


def cmd_retire_banned(cfg: Config, args: argparse.Namespace) -> int:
    """Take down the posts BANNED_COUNTRIES would not send today.

    The one-off half of the ban. Adding a country to BANNED_COUNTRIES stops the
    next post about it and says nothing about the ones already in the channel;
    this deletes those. Run it once after changing the setting.

    Not scheduled, and not folded into a posting command. Deleting published
    messages is an operator action - the same reasoning as `stream-forget` - and
    a cron that quietly removed posts whenever an env var changed would be a
    hard thing to explain after the fact.

    Only per-event posts are reachable: the roundups carry no event id, because
    they belong to a period rather than to a competition. Those rewrite
    themselves on the next `post-week` / `post-month`, which now select through
    the ban.

    Nothing is removed from the catalogue. The events stay stored, stay in
    `known-events.json` and keep having their stream links collected; only what
    is in the channel changes.

    One channel per run - the configured one, or `--chat-id`. `telegram_posts`
    outlives any single configuration: a development machine restored from
    production's database holds rows for a channel its bot was never added to,
    and reaching for those could only ever fail. Run it where the bot is.
    """
    if not cfg.banned_countries:
        _log("BANNED_COUNTRIES is empty: no country is banned, nothing to retire")
        return EXIT_OK

    listed = ", ".join(sorted(cfg.banned_countries))
    try:
        _, configured = require_telegram(cfg)
    except ConfigError as exc:
        _log(f"config error: {exc}")
        return EXIT_CONFIG
    chat = args.chat_id or configured

    factory = make_session_factory(make_engine(cfg))
    retired = failed = 0
    with factory() as session:
        pairs = publish_mod.select_banned_posts(session, chat, cfg.banned_countries)
        if not pairs:
            _log(f"no live post in {chat} is about a banned country ({listed})")
            return EXIT_OK

        for post, event in pairs:
            what = f"{post.kind} message {post.message_id} in {post.chat_id}"
            where = f"{event.name} ({event.country})"
            if args.dry_run:
                _log(f"would retire {what}: {where}")
                continue

            try:
                publish_mod.supersede(session, cfg, post)
            except ConfigError as exc:
                _log(f"config error: {exc}")
                return EXIT_CONFIG
            except telegram_mod.TelegramError as exc:
                # One message Telegram will not delete must not strand the rest.
                # Leaving half the banned posts up because the first row failed
                # is worse than doing nothing.
                _log(f"failed {what}: {exc}")
                failed += 1
                continue
            retired += 1
            _log(f"retired {what}: {where}")

    if args.dry_run:
        _log(f"dry run: {len(pairs)} post(s) in {chat} about {listed}, nothing removed")
        return EXIT_OK
    _log(f"{retired} retired, {failed} failed in {chat} ({listed})")
    return EXIT_FAILED if failed else EXIT_OK


def cmd_post_today(cfg: Config, args: argparse.Namespace) -> int:
    """One post per event running, moved through its run and left as its record.

    A three-day championship is one message rather than three: it carries the day
    counter, moves with the run, and becomes the record of the whole run once
    that run is over (`render.run_is_over`). `post_day` records which day the one
    message is currently showing rather than which post it is, so the same event
    is a reported no-op however often this runs, and a cron can call it on every
    tick.

    This replaced the standalone stream notice `post-livestream` sent: two
    messages about one competition on one day is one too many.

    "Today" is each event's own: the date at its venue (`publish.local_day`),
    so a post arrives, and moves to the next day, at midnight there. `--day`
    names one date for every event instead, which is how a day is rehearsed.
    """
    now = _now()
    asked = dt.date.fromisoformat(args.day) if args.day else None
    day = asked or now.date()
    refresh = getattr(args, "refresh", False)

    # Only a refresh reaches past the run: `--refresh` moves a post that already
    # exists, and the day after the run is when it turns into its final version
    # (`render.run_is_over`), unless iwwfed-ea.net's results file turned it on
    # the last evening. A plain `post-today` keeps the default 0, because
    # sending a *first* post about a finished event is not healing anything - it
    # is announcing yesterday.
    settle = 1 if refresh else 0

    factory = make_session_factory(make_engine(cfg))
    sent = already = failed = replaced = edited = skipped = recorded = 0
    with factory() as session:
        if asked is not None:
            found = [
                (event, asked)
                for event in publish_mod.select_events_on(session, asked, settle=settle)
            ]
        else:
            found = publish_mod.select_events_today(session, now=now, settle=settle)
        days = {event.id: local for event, local in found}
        events = _apply_ban(cfg, [event for event, _ in found])
        if not events:
            _log(f"nothing to post: no event runs on {day.isoformat()}")
            return EXIT_OK

        if cfg.telegram_comments and not args.dry_run:
            # Before anything is replaced: whether a post has reader comments
            # decides if its message is deleted (`publish.supersede`).
            try:
                publish_mod.collect_comments(session, cfg)
            except ConfigError as exc:
                _log(f"config error: {exc}")
                return EXIT_CONFIG

        # Every stored broadcast of every event running today - not just today's.
        # The post is one message for the whole run and carries the days already
        # gone as replays, and those days exist nowhere else: the check's output
        # file is overwritten every morning.
        stored = streams_mod.select_for_events(session, [e.id for e in events])

        for event in events:
            streams = stored.get(event.id, [])

            # Which day this post is *about*, which past the end of a run is no
            # longer today. Clamping matters for two reasons, and both are a
            # visible bug without it: `_day_line` would print "2 days" for a
            # date the event is not running, and `update_day` would see a day
            # later than the one the post is showing and *send it again* -
            # putting a competition that is over back at the foot of the channel.
            #
            # A no-op while the event is running, which is every call that is not
            # a late refresh.
            last = publish_mod.last_day_of(event)
            local = days[event.id]
            render_at = min(local, last) if last is not None else local

            if args.dry_run:
                _log(
                    render_day(
                        event,
                        today=render_at,
                        streams=streams,
                        banned=cfg.banned_countries,
                    )
                )
                _log("")
                continue

            # The final version is when results are settled: record them. A CWSA
            # page is read once an hour, not every tick: its results usually come
            # days later, and `record-results --all` (daily) picks them up then.
            if (
                render_mod.run_is_over(event, today=render_at)
                and athletes_mod.ready(event)
                and ((event.iwwf_ea_code or "").strip() or _now().minute < 15)
            ):
                recorded += _record_athletes(cfg, session, event)

            try:
                if refresh:
                    # Edited in place; a new day of the run, or a roundup below
                    # the post, sends it again. See publish.update_day.
                    post, outcome = publish_mod.update_day(
                        session,
                        cfg,
                        event.id,
                        day=render_at,
                        streams=streams,
                        chat_id=args.chat_id,
                    )
                else:
                    post, was_new = publish_mod.publish_day(
                        session,
                        cfg,
                        event.id,
                        day=render_at,
                        streams=streams,
                        chat_id=args.chat_id,
                        force=args.force,
                    )
                    outcome = "sent" if was_new else "unchanged"
            except ConfigError as exc:
                _log(f"config error: {exc}")
                return EXIT_CONFIG
            except (publish_mod.PublishError, telegram_mod.TelegramError) as exc:
                # One bad send must not cost the rest of the day's events.
                _log(f"failed {event.name}: {exc}")
                failed += 1
                continue

            if outcome == "skipped":
                # Past its run and never posted. Saying nothing is the answer;
                # see `publish.update_day`.
                skipped += 1
                _log(f"skipped {event.name}: finished, and it was never posted")
            elif outcome == "sent":
                sent += 1
                _log(f"posted {event.name} as message {post.message_id}")
                if post.error:
                    # Only a `--force` re-send carries chapters, and can fail to.
                    _log(f"  {post.error}")
            elif outcome == "replaced":
                replaced += 1
                _log(
                    f"replaced {event.name}: the post changed since it was sent "
                    f"(now message {post.message_id})"
                )
                if post.error:
                    # The post went out; what did not follow it was its chapter
                    # comments (`publish.carry_timecodes`).
                    _log(f"  {post.error}")
            elif outcome == "edited":
                edited += 1
                _log(f"edited {event.name} in place (message {post.message_id})")
            else:
                already += 1
                # Under --refresh this is the overwhelmingly common outcome and
                # the one worth being quiet about, so it stays a single line.
                _log(f"unchanged {event.name} (message {post.message_id})")

    streamed = sum(1 for event in events if stored.get(event.id))
    if args.dry_run:
        _log(
            f"dry run: {len(events)} post(s) for {day.isoformat()}, "
            f"{streamed} with a stored broadcast, nothing sent"
        )
        return EXIT_OK
    tally = f"{sent} posted, {already} unchanged, {failed} failed"
    if refresh or replaced or edited:
        tally = (
            f"{sent} posted, {edited} edited, {replaced} replaced, "
            f"{already} unchanged, {skipped} skipped, {failed} failed"
        )
    if recorded:
        tally += f", results recorded for {recorded}"
    _log(f"{tally} ({day.isoformat()})")
    return EXIT_FAILED if failed else EXIT_OK


def _record_athletes(
    cfg: Config,
    session: Session,
    event,
    *,
    url: str | None = None,
    rideline: str | None = None,
) -> int:
    """`athletes.record_results` in its own savepoint and commit. 1 if written.

    IWWF events from their start list and stored podiums; a WWA event from its
    Rideline id (`rideline`, else one stored in `results_url`); any other event
    from its CWSA page (`url`, else the one `cwsa.page_for` knows without a
    lookup). A failure is logged and rolls back only this: it must never cost
    the post.
    """
    found = None
    source = "IWWF start list"
    try:
        if not (event.iwwf_ea_code or "").strip():
            rideline = rideline or (None if url else rideline_mod.page_for(cfg, event, lookup=False))
            if rideline:
                source, kind, url = "Rideline", "rideline", rideline_mod.page_url(rideline)
                found = rideline_mod.client(cfg).results(rideline)
                where = f"Rideline ({rideline})"
            else:
                source, kind = "CWSA page", "cwsa"
                url = url or cwsa_mod.page_for(event, lookup=False)
                found = cwsa_mod.results(url) if url else None
                where = url or "thecwsa.org"
            if found is None:
                _log(f"{event.name}: no results on {where} yet")
                return 0
        with session.begin_nested():
            if found is None:
                outcome = athletes_mod.record_results(session, event)
            else:
                outcome = athletes_mod.record_results(
                    session,
                    event,
                    entrants=found.entrants,
                    podiums=found.podiums,
                    source=kind,
                )
                if outcome is not None:
                    event.results_url = url
        session.commit()
    except athletes_mod.RefusedRiders as exc:
        # Nothing was written: the event stays unrecorded and is asked about
        # again next run, once whatever read the names is fixed or a person
        # has settled the namesakes.
        _log(f"could not record results: {exc}")
        alerts_mod.notify_bad_rider_names(cfg, [exc], source=source)
        return 0
    except Exception as exc:  # noqa: BLE001
        _log(f"{event.name}: could not record results: {exc!r}")
        return 0
    if outcome is None:
        _log(f"{event.name}: start list unreadable; results not recorded yet")
        return 0
    gaps = outcome.gaps()
    if gaps:
        _log(f"{event.name}: participants and podiums disagree: {'; '.join(gaps)}")
        alerts_mod.notify_roster_mismatch(cfg, [(event.name, gaps)], source=source)
    if outcome.namesakes:
        _log(f"{event.name}: namesakes stored: {'; '.join(outcome.namesakes)}")
        alerts_mod.notify_namesakes(cfg, [(event.name, list(outcome.namesakes))], source=source)
    _log(
        f"{event.name}: recorded {outcome.riders} rider(s) "
        f"({outcome.new_riders} new) and {outcome.medals} medal(s)"
    )
    return 1


def cmd_record_results(cfg: Config, args: argparse.Namespace) -> int:
    """Riders and medals of finished IWWF, CWSA and Rideline (WWA) events: backfill,
    `--force`, and the daily pass that picks up CWSA results and Rideline scores
    finalized after the final post, the latter replacing an agent's podium."""
    factory = make_session_factory(make_engine(cfg))
    written = 0
    with factory() as session:
        iwwf = select(Event).where(
            Event.iwwf_ea_code.is_not(None), Event.iwwf_ea_results_at.is_not(None)
        )
        if args.event_ids:
            ids = [uuid.UUID(i) for i in args.event_ids]
            events = list(
                session.scalars(select(Event).where(Event.id.in_(ids)).order_by(Event.start_date))
            )
        elif args.all:
            events = list(session.scalars(iwwf.order_by(Event.start_date)))
            events += _cwsa_pending(session, _now().date(), force=args.force)
            events += _rideline_pending(cfg, session, _now().date(), force=args.force)
        else:
            _log("name event ids, or pass --all")
            return EXIT_FAILED
        cwsa_ids = cwsa_mod.resource_ids(session)
        for event in events:
            # An agent's podium is a stand-in: Rideline's replaces it unasked.
            upgrade = event.results_source == "agent" and not (event.iwwf_ea_code or "").strip()
            if not args.force and event.athletes_recorded_at is not None and not upgrade:
                _log(f"{event.name}: already recorded (--force to redo)")
                continue
            code = (event.iwwf_ea_code or "").strip()
            if code:
                if event.iwwf_ea_results_at is None:
                    _log(f"{event.name}: {code} has no results file yet")
                    continue
                if args.dry_run:
                    _log(f"{event.name}: would record results for {code}")
                    continue
                if args.refresh_podiums:
                    if not _reread_podiums(event, code):
                        _log(f"{event.name}: podiums not re-read in full; not recorded")
                        continue
                    session.commit()
                elif not event.iwwf_ea_podiums and _read_podiums(event, code, refresh=True):
                    session.commit()
                written += _record_athletes(cfg, session, event)
                continue

            # A CWSA event by its page; any other on Rideline, else a CWSA page
            # after all (a named event the season lists know).
            found = None
            if cwsa_mod.looks_cwsa(event, cwsa_ids):
                url = cwsa_mod.page_for(event)
            else:
                found = rideline_mod.page_for(cfg, event)
                url = None if found else cwsa_mod.page_for(event)
            if url is None and found is None:
                if upgrade and not args.force:
                    _log(f"{event.name}: already recorded ({event.results_source}), not on Rideline")
                else:
                    _log(f"{event.name}: no IWWF code, no CWSA page, no Rideline event found")
                continue
            if args.dry_run:
                _log(f"{event.name}: would read {url or f'Rideline event {found}'}")
                continue
            if _record_athletes(cfg, session, event, url=url, rideline=found):
                written += 1
                _log(f"{event.name}: post {_refresh_final(session, cfg, event)}")
    _rideline_health(cfg)
    _log(f"results recorded for {written} of {len(events)} event(s)")
    return EXIT_OK


def _cwsa_pending(session: Session, today: dt.date, *, force: bool = False) -> list[Event]:
    """CWSA events whose run ended in the last `results.MAX_DAYS` days, unrecorded.

    Its results land days to weeks after the run, after `post-today --refresh`
    has stopped looking, so the daily `record-results --all` asks for them.
    """
    last = func.coalesce(Event.end_date, Event.start_date)
    query = select(Event).where(
        Event.cancelled.is_(False),
        Event.iwwf_ea_code.is_(None),
        last < today,
        last >= today - dt.timedelta(days=results_mod.MAX_DAYS),
    )
    if not force:
        query = query.where(Event.athletes_recorded_at.is_(None))
    resource_ids = cwsa_mod.resource_ids(session)
    return [
        e
        for e in session.scalars(query.order_by(last))
        if cwsa_mod.looks_cwsa(e, resource_ids)
    ]


def _rideline_pending(
    cfg: Config, session: Session, today: dt.date, *, force: bool = False
) -> list[Event]:
    """Events that ended in the last `results.MAX_DAYS` days with no results, or
    only the agent's, that are on Rideline (WWA's scoring app).

    Rideline finalizes its scores days after an event; the daily
    `record-results --all` reads them then, replacing an agent's podium (a
    press recap names only some riders) with the full table. Never IWWF or
    CWSA events: their own sources cover them. Empty without credentials.
    """
    if not rideline_mod.client(cfg).configured:
        return []
    last = func.coalesce(Event.end_date, Event.start_date)
    query = select(Event).where(
        Event.cancelled.is_(False),
        func.coalesce(func.btrim(Event.iwwf_ea_code), "") == "",
        last < today,
        last >= today - dt.timedelta(days=results_mod.MAX_DAYS),
    )
    if not force:
        query = query.where(
            or_(Event.results_source.is_(None), Event.results_source == "agent")
        )
    cwsa_ids = cwsa_mod.resource_ids(session)
    return [
        e
        for e in session.scalars(query.order_by(last))
        if not cwsa_mod.looks_cwsa(e, cwsa_ids) and rideline_mod.page_for(cfg, e)
    ]


def _rideline_health(cfg: Config) -> None:
    """Alert a refused Rideline login once per run; clear it once one works."""
    found = rideline_mod.client(cfg)
    if found.login_error is not None:
        _log(f"rideline login failed: {found.login_error}")
        alerts_mod.notify_source_failure(cfg, "rideline-source", f"login failed: {found.login_error}")
    elif found.signed_in:
        alerts_mod.notify_success(cfg, "rideline-source")


def _refresh_final(session: Session, cfg: Config, event) -> str:
    """`publish.refresh_final` and commit; a failure is the outcome, never raised."""
    try:
        outcome = publish_mod.refresh_final(session, cfg, event)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - the results are already stored
        session.rollback()
        outcome = f"failed ({exc!r})"
    return outcome


def _results_by_agent(
    cfg: Config, session: Session, events: list, *, from_output: bool = False
) -> tuple[bool, dict[str, str]]:
    """Export, one lane per event, assemble, record, re-post.

    Returns whether it went through, and each `not_found` note by event id.
    `from_output` re-ingests the last run's output without the agent.
    """
    allowed = {str(e.id) for e in events}
    if not from_output:
        results_mod.export(session, events, cfg.results_events_path)
        exported = json.loads(cfg.results_events_path.read_text(encoding="utf-8"))
        result, failed = _results_agent(cfg, exported)
        _log(_agent_log(result))
        if result.failure is not None:
            _agent_failed(cfg, "results", result.failure)
            return False, {}
        lanes, problems = results_mod.read_findings(cfg.results_findings_dir)
        for line in problems:
            _log(f"findings dropped: {line}")
        cfg.results_output_path.write_text(
            json.dumps(results_mod.assemble(exported, lanes, failed), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )

    try:
        payload = load_and_validate(cfg.results_output_path, cfg.results_schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        if not from_output:
            _agent_failed(
                cfg,
                "results",
                agent_mod.output_failure(exc, cfg.results_output_path),
                status="failed_validation",
            )
        return False, {}
    if not from_output:
        _agent_ok(cfg, "results")

    done = results_mod.ingest(session, payload, allowed=allowed)
    session.commit()
    notes = {item["event_id"]: item["note"] for item in payload["not_found"]}
    for event_id, note in notes.items():
        _log(f"not found: {event_id}: {note}")
    for line in done.unknown:
        _log(f"skipped (not pending): {line}")
    for line in done.failed:
        _log(f"could not record: {line}")
    alerts_mod.notify_bad_rider_names(cfg, done.refused, source="results agent")
    for name, lines in done.namesakes:
        _log(f"{name}: namesakes stored: {'; '.join(lines)}")
    alerts_mod.notify_namesakes(cfg, done.namesakes, source="results agent")
    for name, gaps in done.mismatched:
        _log(f"{name}: participants and podiums disagree: {'; '.join(gaps)}")
    alerts_mod.notify_roster_mismatch(cfg, done.mismatched, source="results agent")
    for event in done.recorded:
        outcome = _refresh_final(session, cfg, event)
        _log(f"{event.name}: recorded ({event.results_source}), post {outcome}")
    _log(
        f"results recorded for {len(done.recorded)} of {len(allowed)} event(s): "
        f"{done.riders} rider(s), {done.medals} medal(s), {done.clubs} new club(s)"
    )
    return not done.failed, notes


def cmd_results(cfg: Config, args: argparse.Namespace) -> int:
    """Finished events no scraper covers: export, one lane per event, assemble, record, re-post.

    `--from-output` re-ingests the last run's output without the agent;
    `--yesterday` is the midday check (`_results_yesterday`).
    """
    if getattr(args, "yesterday", False):
        if args.event_ids or args.all or args.from_output:
            _log("--yesterday takes no event ids, --all or --from-output")
            return EXIT_FAILED
        return _results_yesterday(cfg, args)
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        ids = [uuid.UUID(i) for i in args.event_ids] or None
        if ids is None and not args.all:
            _log("name event ids, or pass --all or --yesterday")
            return EXIT_FAILED
        events = results_mod.select_pending(
            session, _now().date(), event_ids=ids, force=args.force
        )
        if not args.from_output:
            for event in events:
                _log(f"pending: {event.name} ({publish_mod.last_day_of(event)})")
            if not events:
                _log("no events pending results")
                return EXIT_OK
            if args.dry_run:
                return EXIT_OK
        ok, _ = _results_by_agent(cfg, session, events, from_output=args.from_output)
    return EXIT_OK if ok else EXIT_FAILED


def _results_yesterday(cfg: Config, args: argparse.Namespace) -> int:
    """The midday check: results for every event that ended yesterday (UTC).

    Recorded ones are skipped. IWWF-coded events get one more read of
    iwwfed-ea.net and never the agent; CWSA events their page; events on
    Rideline its scores, else the agent; the rest the agent. Whatever is still missing is one alert (`alerts.notify_results_missing`).
    """
    day = _now().date() - dt.timedelta(days=1)
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        last = func.coalesce(Event.end_date, Event.start_date)
        ended = list(
            session.scalars(
                select(Event)
                .where(Event.cancelled.is_(False), last == day)
                .order_by(Event.start_date, Event.name)
            )
        )
        pending = []
        for event in ended:
            if event.results_source is not None:
                _log(f"{event.name}: already recorded ({event.results_source})")
            else:
                pending.append(event)
        if not pending:
            _log(f"no event that ended {day.isoformat()} is missing results")
            return EXIT_OK

        cwsa_ids = cwsa_mod.resource_ids(session)
        iwwf = [e for e in pending if (e.iwwf_ea_code or "").strip()]
        cwsa = [e for e in pending if e not in iwwf and cwsa_mod.looks_cwsa(e, cwsa_ids)]
        rest = [e for e in pending if e not in iwwf and e not in cwsa]
        on_rideline = {e.id: rideline_mod.page_for(cfg, e) for e in rest}
        wwa = [e for e in rest if on_rideline[e.id]]
        if args.dry_run:
            groups = (
                ("iwwfed-ea.net", iwwf),
                ("thecwsa.org", cwsa),
                ("Rideline", wwa),
                ("agent", [e for e in rest if e not in wwa]),
            )
            for label, group in groups:
                for event in group:
                    _log(f"pending: {event.name} ({label})")
            return EXIT_OK

        reasons: dict[uuid.UUID, str] = {}
        ok = True
        if iwwf:
            _probe_iwwfea(iwwf, now=_now(), results_hour=None)
            session.commit()
        for event in iwwf:
            if event.iwwf_ea_results_at is None:
                reasons[event.id] = "IWWF results file not published"
            elif _record_athletes(cfg, session, event):
                _log(f"{event.name}: post {_refresh_final(session, cfg, event)}")
            else:
                reasons[event.id] = "IWWF start list unreadable"
        for event in cwsa:
            url = cwsa_mod.page_for(event)
            if url is None:
                reasons[event.id] = "no CWSA page found"
            elif _record_athletes(cfg, session, event, url=url):
                _log(f"{event.name}: post {_refresh_final(session, cfg, event)}")
            else:
                reasons[event.id] = f"no CWSA results yet on {url}"
        # Rideline first; what it has no final scores for yet still goes to the
        # agent today, and `record-results --all` replaces that once they are.
        for event in wwa:
            if _record_athletes(cfg, session, event, rideline=on_rideline[event.id]):
                _log(f"{event.name}: post {_refresh_final(session, cfg, event)}")
        _rideline_health(cfg)
        rest = [e for e in rest if e.results_source is None]
        if rest:
            agent_events = results_mod.select_pending(
                session, _now().date(), event_ids=[e.id for e in rest]
            )
            ok, notes = _results_by_agent(cfg, session, agent_events)
            for event in agent_events:
                reasons[event.id] = notes.get(str(event.id), "agent run failed")

        missing = [
            (e.name, reasons.get(e.id, "not found")) for e in pending if e.results_source is None
        ]
        for name, reason in missing:
            _log(f"missing: {name}: {reason}")
        alerts_mod.notify_results_missing(cfg, day, missing)
        _log(
            f"{len(pending) - len(missing)} of {len(pending)} event(s) that ended "
            f"{day.isoformat()} recorded"
        )
    return EXIT_OK if ok else EXIT_FAILED


def _log_applied(result: dedupe_mod.Applied) -> None:
    _log(
        f"merged {result.events_merged} event(s), {result.riders_merged} rider(s) and "
        f"{result.places_merged} place(s), {result.aliases} club alias(es), "
        f"{result.distinct} new distinct pair(s), {result.clubs_linked} rider(s) given a club"
    )
    for line in result.lines:
        _log(f"  {line}")
    for line in result.skipped:
        _log(f"  skipped {line}")


def _delete_retired(cfg: Config, retired: list[tuple[str, int]]) -> None:
    """Delete the channel messages an event merge retired. Never raises.

    After commit, unlike `publish.supersede`, which deletes first: a merge is
    one transaction and a Telegram call cannot roll back with it. A message
    that failed to go is logged by id, to delete by hand.
    """
    if not retired:
        return
    if not cfg.telegram_bot_token:
        _log(f"no TELEGRAM_BOT_TOKEN: delete by hand {retired}")
        return
    for chat_id, message_id in retired:
        try:
            telegram_mod.delete_message(cfg.telegram_bot_token, chat_id, message_id)
        except telegram_mod.TelegramError as exc:
            if telegram_mod.NOT_DELETED not in str(exc).lower():
                _log(f"could not delete message {message_id} in {chat_id}: {exc}")
                continue
        _log(f"deleted duplicate post {message_id} in {chat_id}")


def _dedupe_agent(cfg: Config, found: list[dict]) -> agent_mod.AgentResult:
    """Judge the candidates: one `dedupe` job on agent-no-web (docs/workers.md).

    The verdicts land in dedupe-output.json, so everything after this -
    validation, `--review`, `--from-output`, the merge - reads one file.
    """
    # A stale answer from a previous run must never be read as this one's if
    # the worker gives none.
    cfg.dedupe_output_path.unlink(missing_ok=True)
    payload, result = workers_mod.run_job(
        cfg,
        "dedupe",
        found,
        model=cfg.dedupe_model,
        timeout=cfg.run_timeout_seconds,
        log_path=cfg.agent_log_path("dedupe"),
        log=_log,
    )
    if payload is not None:
        cfg.dedupe_output_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return result


def _dedupe_comment(
    trigger: str,
    review: bool,
    found: list[dict],
    verdicts: list[dict] | None = None,
    applied: dedupe_mod.Applied | None = None,
) -> str:
    """The dedupe row's `comment`: who asked, whether it applies, and what came of it."""
    text = f"{trigger} {'review' if review else 'apply'}: {len(found)} candidate(s)"
    if verdicts is not None:
        same = sum(1 for v in verdicts if v["same"])
        text += f", {len(verdicts)} verdict(s) ({same} same, {len(verdicts) - same} distinct)"
    if applied is not None:
        text += (
            f"; merged {applied.events_merged} event(s), {applied.riders_merged} rider(s), "
            f"{applied.places_merged} place(s), {applied.aliases} alias(es), "
            f"{applied.distinct} new distinct, {applied.clubs_linked} club(s) linked"
        )
    return text


def _dedupe(
    cfg: Config,
    session: Session,
    *,
    factory: sessionmaker[Session],
    kinds: tuple[str, ...],
    flagged: list[tuple[str, str]] | None = None,
    dry_run: bool = False,
    review: bool = False,
    from_output: bool = False,
    trigger: str = "dedupe",
) -> int:
    """Python pairs, the agent judges, Python merges. Shared by `dedupe` and
    by `review-feed`, which hands over the event pairs it found.

    A run that calls the agent keeps a `kind='dedupe'` row, opened just before
    the call and closed through `factory`, so a failure survives a rollback.
    `--from-output` calls no agent and keeps none.
    """
    report_id: int | None = None
    result: agent_mod.AgentResult | None = None
    if from_output:
        found = json.loads(cfg.dedupe_candidates_path.read_text(encoding="utf-8"))
    else:
        found = dedupe_mod.candidates(session, kinds, flagged)
        cfg.dedupe_candidates_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.dedupe_candidates_path.write_text(
            json.dumps(found, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        _log(f"{len(found)} candidate(s) written to {cfg.dedupe_candidates_path}")
        if not found or dry_run:
            return EXIT_OK
        report = _open_report(session, cfg, kind="dedupe")
        report.known_exported = len(found)
        report.comment = _dedupe_comment(trigger, review, found)
        session.commit()
        report_id = report.id
        try:
            result = _dedupe_agent(cfg, found)
        except agent_mod.AgentError as exc:
            _agent_failed(
                cfg,
                "dedupe",
                agent_mod.failure_from_error(exc),
                factory=factory,
                report_id=report_id,
            )
            return EXIT_FAILED
        _stamp_agent(factory, report_id, result)
        _log(_agent_log(result))
        if result.failure is not None:
            _agent_failed(cfg, "dedupe", result.failure, factory=factory, report_id=report_id)
            return EXIT_FAILED

    try:
        payload = load_and_validate(cfg.dedupe_output_path, cfg.dedupe_schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        if result is not None:
            _agent_failed(
                cfg,
                "dedupe",
                agent_mod.output_failure(exc, cfg.dedupe_output_path, result.log_path),
                factory=factory,
                report_id=report_id,
                status="failed_validation",
            )
        return EXIT_FAILED
    if not from_output:
        _agent_ok(cfg, "dedupe")
    verdicts = payload["verdicts"]
    by_id = {c["id"]: c for c in found}
    for verdict in verdicts:
        candidate = by_id.get(verdict["id"])
        label = dedupe_mod.describe(candidate) if candidate else "not a candidate"
        _log(f"  {verdict['id']} {'SAME' if verdict['same'] else 'distinct'}: {label}")
    if review:
        if report_id is not None:
            _close_report(
                factory, report_id, "ok", comment=_dedupe_comment(trigger, review, found, verdicts)
            )
        _log("review: nothing applied (--from-output applies these verdicts)")
        return EXIT_OK

    try:
        applied = dedupe_mod.apply(session, found, verdicts)
        session.commit()
    except Exception as exc:
        session.rollback()
        if report_id is not None:
            _close_report(factory, report_id, "failed_ingest", error=repr(exc))
        raise
    if report_id is not None:
        _close_report(
            factory,
            report_id,
            "ok",
            comment=_dedupe_comment(trigger, review, found, verdicts, applied),
        )
    _log_applied(applied)
    _delete_retired(cfg, applied.retired)
    alerts_mod.notify_dedupe(cfg, applied, trigger=trigger, report_id=report_id)
    return EXIT_OK


def cmd_dedupe(cfg: Config, args: argparse.Namespace) -> int:
    """Duplicate riders, places and events: Python pairs, the agent judges, Python merges.

    `--riders`, `--places`, `--events` pick what is asked about; none of them
    is all three. `--from-output` re-reads the candidates file the last run
    wrote, since the verdicts' ids (`c1`...) mean nothing against a freshly
    numbered list.
    """
    kinds = tuple(k for k in dedupe_mod.KINDS if getattr(args, k, False)) or dedupe_mod.KINDS
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        return _dedupe(
            cfg,
            session,
            factory=factory,
            kinds=kinds,
            dry_run=args.dry_run,
            review=args.review,
            from_output=args.from_output,
        )


def cmd_merge(cfg: Config, args: argparse.Namespace) -> int:
    """Fold rows into KEEP by hand, exactly as a `same` verdict would."""
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        model, key = {
            "sportsmen": (Sportsman, int),
            "locations": (Location, uuid.UUID),
            "events": (Event, uuid.UUID),
        }[args.kind]
        retired: list[tuple[str, int]] = []
        try:
            keep = session.get(model, key(args.keep))
            dups = [session.get(model, key(d)) for d in args.dups]
            if keep is None or None in dups:
                raise LookupError("no such row")
            for dup in dups:
                if model is Sportsman:
                    dedupe_mod.merge_sportsmen(session, keep, dup)
                elif model is Location:
                    dedupe_mod.merge_locations(session, keep, dup)
                else:
                    retired += dedupe_mod.merge_events(session, keep, dup)
        except (LookupError, ValueError) as exc:
            _log(f"not merged: {exc}")
            return EXIT_FAILED
        linked = athletes_mod.relink_clubs(session)
        session.commit()
        if model is Event:
            _log(f"merged {len(dups)} into {args.keep}; source URLs kept {keep.merged_source_urls}")
            _delete_retired(cfg, retired)
        else:
            _log(f"merged {len(dups)} into {args.keep}; aliases now {keep.aliases}")
        if linked:
            _log(f"{linked} rider(s) given a club")
    return EXIT_OK


def _duplicate_pairs(issues: list[dict]) -> list[tuple[str, str]]:
    """Every pair of event ids a `duplicate` issue names together."""
    pairs: list[tuple[str, str]] = []
    for issue in issues:
        if issue.get("cause") != "duplicate":
            continue
        ids = list(dict.fromkeys(issue.get("event_ids") or []))
        pairs += [(a, b) for i, a in enumerate(ids) for b in ids[i + 1 :]]
    return pairs


def _review_agent(
    cfg: Config, feed_payload: dict, report_id: int
) -> agent_mod.AgentResult:
    """Judge the feed: one `feed_review` job on agent-no-web.

    The verdict lands in review-output.json, for validation and everything
    after it.
    """
    log_path = cfg.agent_log_path(report_id)
    # A stale verdict from a previous run must never be read as this one's if
    # the worker gives none.
    cfg.review_output_path.unlink(missing_ok=True)
    verdict, result = workers_mod.run_job(
        cfg,
        "feed_review",
        feed_payload,
        model=cfg.review_model,
        timeout=cfg.run_timeout_seconds,
        log_path=log_path,
        log=_log,
    )
    if verdict is not None:
        cfg.review_output_path.write_text(
            json.dumps(verdict, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return result


def cmd_review_feed(cfg: Config, args: argparse.Namespace) -> int:
    """Read the channel's last days and judge them: duplicates, drift from
    `telegram_posts`, and sanity.

    Skipped, without the agent, when nothing was posted in the last 24 hours
    and the channel still matches the database, so a quiet day costs nothing
    but a post deleted by hand is still caught. Every check `feed.checks`
    found reaches the verdict (`feed.enforce`), whatever the reviewer said. A
    failed review alerts the chat; a `duplicate` issue naming two events hands
    them to the event dedupe, which judges them with the database's evidence
    and merges if they are one.
    """
    try:
        _, chat_id = require_telegram(cfg)
    except ConfigError as exc:
        _log(f"config error: {exc}")
        return EXIT_CONFIG
    now = _now()
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        recent = feed_mod.changed_since(session, chat_id, now - dt.timedelta(hours=24))
        feed = feed_mod.build(
            session,
            chat_id,
            now=now,
            days=args.days,
            limit=args.max_posts,
            link_status=feed_mod.link_status,
        )
        feed_mod.write(feed, cfg.feed_path, today=now.date())
        found = feed.checks or []
        _log(
            f"{len(feed.posts)} post(s) since {feed.since:%Y-%m-%d %H:%M} from {feed.source}"
            + (f" ({feed.left_out} older left out by --max-posts)" if feed.left_out else "")
            + (f" ({feed.fallback_reason})" if feed.fallback_reason else "")
            + (
                f", {len(found)} check(s) from message {feed.preview_reached} up"
                if feed.checks is not None
                else ", not compared with the database"
            )
            + f", written to {cfg.feed_path}"
        )
        for check in found:
            _log(f"  {check['check']} {check['message_ids']}: {check['note']}")
        if not recent and not found and not args.force:
            _log("nothing posted or edited in the last 24 hours and the channel matches; nothing to review")
            return EXIT_OK
        if args.dry_run or not (feed.posts or found):
            return EXIT_OK
        report = _open_report(session, cfg, kind="review")
        report.known_exported = len(feed.posts)
        session.commit()
        report_id = report.id

    try:
        result = _review_agent(cfg, feed_mod.payload(feed, today=now.date()), report_id)
    except agent_mod.AgentError as exc:
        _agent_failed(cfg, "review", agent_mod.failure_from_error(exc), factory, report_id)
        return EXIT_FAILED
    _stamp_agent(factory, report_id, result)
    _log(_agent_log(result))
    if result.failure is not None:
        _agent_failed(cfg, "review", result.failure, factory, report_id)
        return EXIT_FAILED
    try:
        payload = load_and_validate(cfg.review_output_path, cfg.review_schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        _agent_failed(
            cfg,
            "review",
            agent_mod.output_failure(exc, cfg.review_output_path, result.log_path),
            factory,
            report_id,
            status="failed_validation",
        )
        return EXIT_FAILED
    payload, added = feed_mod.enforce(payload, feed.checks)
    for check in added:
        _log(f"the reviewer left out {check['check']} {check['message_ids']}; added")
    _agent_ok(cfg, "review")

    with factory() as session:
        report = session.get(Report, report_id)
        assert report is not None
        report.review_passed = payload["review_passed"]
        report.review_cause = payload["cause"]
        report.review_issues = payload["issues"]
        report.comment = payload["comment"]
        session.commit()
    _close_report(factory, report_id, "ok")

    if payload["review_passed"]:
        _log(f"review #{report_id} passed: {payload['comment']}")
        return EXIT_OK
    _log(f"review #{report_id} FAILED ({payload['cause']}):")
    for issue in payload["issues"]:
        _log(f"  {issue['cause']} {issue['message_ids']}: {issue['note']}")
    alerts_mod.notify_review(cfg, payload, report_id=report_id, channel=chat_id)

    pairs = _duplicate_pairs(payload["issues"])
    if pairs and not args.no_dedupe:
        _log(f"handing {len(pairs)} event pair(s) to the event dedupe")
        with factory() as session:
            return _dedupe(
                cfg, session, factory=factory, kinds=(), flagged=pairs, trigger="review-feed"
            )
    return EXIT_OK


def _audit_agent(cfg: Config, job_input: dict, report_id: int) -> agent_mod.AgentResult:
    """One `wsdb_audit` job on agent-no-web; the answer lands in audit-output.json."""
    # A stale answer from a previous run must never be read as this one's.
    cfg.audit_output_path.unlink(missing_ok=True)
    answer, result = workers_mod.run_job(
        cfg,
        "wsdb_audit",
        job_input,
        model=cfg.audit_model,
        timeout=cfg.run_timeout_seconds,
        log_path=cfg.agent_log_path(report_id),
        log=_log,
        # agent-no-web has one slot, and the 06:00 live-due tick may hold it.
        queue=True,
    )
    if answer is not None:
        cfg.audit_output_path.write_text(
            json.dumps(answer, indent=2, ensure_ascii=False), encoding="utf-8"
        )
    return result


def cmd_wsdb_audit(cfg: Config, args: argparse.Namespace) -> int:
    """Write a random rider's bio from wsdb alone, find the rider most like
    them, and report whatever in wsdb read wrong on the way.

    The agent reads wsdb through the read-only MCP server, as any client
    does; the app picks the rider (one no audit has covered yet) and checks
    the ids the answer names. Every run reaches the notifications chat: the
    bio when all was well, the problems under a warning when not.
    """
    now = _now()
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        sportsman_id = args.sportsman_id or audit_mod.pick_sportsman(session)
        if sportsman_id is None:
            _log("no riders stored; nothing to audit")
            return EXIT_OK
        subject = audit_mod.subject(session, sportsman_id)
        if subject is None:
            _log(f"no sportsman {sportsman_id}")
            return EXIT_FAILED
        _log(f"auditing rider #{subject['id']} {subject['name']} ({subject['country']})")
        if args.dry_run:
            return EXIT_OK
        report = _open_report(session, cfg, kind="audit")
        # The pick is stored up front, so a failed run still counts as having
        # covered this rider and the next run picks another.
        report.audit = {"sportsman_id": sportsman_id}
        session.commit()
        report_id = report.id

    job_input = {"sportsman_id": sportsman_id, "today": now.date().isoformat()}
    try:
        result = _audit_agent(cfg, job_input, report_id)
    except agent_mod.AgentError as exc:
        _agent_failed(cfg, "audit", agent_mod.failure_from_error(exc), factory, report_id)
        return EXIT_FAILED
    _stamp_agent(factory, report_id, result)
    _log(_agent_log(result))
    if result.failure is not None:
        _agent_failed(cfg, "audit", result.failure, factory, report_id)
        return EXIT_FAILED
    try:
        answer = load_and_validate(cfg.audit_output_path, cfg.audit_schema_path)
    except ValidationFailed as exc:
        _log(str(exc))
        _agent_failed(
            cfg,
            "audit",
            agent_mod.output_failure(exc, cfg.audit_output_path, result.log_path),
            factory,
            report_id,
            status="failed_validation",
        )
        return EXIT_FAILED
    if answer["rows_read"] == 0:
        # No rows means no wsdb: a bio then could only be made up. Usually the
        # mcp container is down or agent-no-web cannot reach it.
        failure = agent_mod.AgentFailure(
            kind="no_output",
            summary="no_output: the agent read nothing from wsdb. Is the mcp container up "
            "and reachable from agent-no-web (worker_checks tools --kind wsdb_audit)?",
            detail=f"comment: {answer['comment']}\nlog {result.log_path}",
        )
        _agent_failed(cfg, "audit", failure, factory, report_id, status="failed_validation")
        return EXIT_FAILED
    _agent_ok(cfg, "audit")

    with factory() as session:
        unverified = audit_mod.unverified(session, answer, sportsman_id)
        report = session.get(Report, report_id)
        assert report is not None
        report.audit = {
            "sportsman_id": sportsman_id,
            "bio": answer["bio"],
            "similar": answer["similar"],
            "issues": answer["issues"],
            "rows_read": answer["rows_read"],
            "unverified": unverified,
        }
        report.comment = answer["comment"]
        session.commit()
    _close_report(factory, report_id, "ok")

    _log(answer["bio"])
    similar = answer["similar"]
    _log(
        f"most similar: #{similar['sportsman_id']} {similar['name']} - {similar['reason']}"
        if similar
        else "most similar: none found"
    )
    for issue in answer["issues"]:
        _log(f"  {issue['kind']} {issue['table']} {issue['row_ids']}: {issue['note']}")
    for line in unverified:
        _log(f"  unverified: {line}")
    alerts_mod.notify_audit(cfg, subject, answer, unverified, report_id=report_id)
    return EXIT_OK


def cmd_alias(cfg: Config, args: argparse.Namespace) -> int:
    """Add other spellings to one rider or place."""
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        if args.kind == "sportsman":
            row = session.get(Sportsman, int(args.id))
            add = dedupe_mod.add_sportsman_alias
        else:
            row = session.get(Location, uuid.UUID(args.id))
            add = dedupe_mod.add_location_alias
        if row is None:
            _log(f"no {args.kind} {args.id}")
            return EXIT_FAILED
        try:
            for name in args.names:
                add(session, row, name)
        except dedupe_mod.AliasError as exc:
            _log(f"not added: {exc}")
            return EXIT_FAILED
        session.flush()
        linked = athletes_mod.relink_clubs(session)
        session.commit()
        _log(f"aliases now {row.aliases}")
        if linked:
            _log(f"{linked} rider(s) given a club")
    return EXIT_OK


def cmd_post_week(cfg: Config, args: argparse.Namespace) -> int:
    """The Monday roundup: every competition on the water this week.

    Everything *running* between Monday and Sunday, not only what starts then - a
    championship that began last Friday is part of this week for a reader, and
    its header says `(already running)` so the dates are not misreported.

    Keyed on the week rather than on any event, so a cron that fires twice on a
    Monday, or a retry after a failure, sends nothing the second time. `--week`
    renders any other week, which is how you rehearse next Monday's post today.
    """
    today = dt.date.fromisoformat(args.week) if args.week else _now().date()

    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        events, monday = publish_mod.select_week_events(session, today=today)
        events = _apply_ban(cfg, events)
        if not events:
            _log(f"nothing to post: no event runs in the week of {monday.isoformat()}")
            return EXIT_OK

        if args.dry_run:
            try:
                bodies = render_week(events, monday=monday)
            except ValueError as exc:
                _log(str(exc))
                return EXIT_FAILED
            for index, body in enumerate(bodies, start=1):
                if len(bodies) > 1:
                    _log(f"--- part {index}/{len(bodies)} ---")
                _log(body)
                _log("")
            _log(
                f"dry run: {len(events)} event(s) in {len(bodies)} part(s) "
                f"for the week of {monday.isoformat()}, nothing sent"
            )
            return EXIT_OK

        try:
            posts, was_new = publish_mod.publish_week(
                session,
                cfg,
                events,
                monday=monday,
                chat_id=args.chat_id,
                force=args.force,
            )
        except ConfigError as exc:
            _log(f"config error: {exc}")
            return EXIT_CONFIG
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED
        except ValueError as exc:
            _log(str(exc))
            return EXIT_FAILED

    if not was_new:
        _log(
            f"already posted the week of {monday.isoformat()} "
            f"({len(posts)} part(s), message {posts[0].message_id})"
        )
        return EXIT_OK

    sent = [post for post in posts if post.status == "sent"]
    for index, post in enumerate(sent, start=1):
        _log(f"posted part {index} as message {post.message_id}")
    if len(sent) != len(posts):
        _log(f"part {len(posts)} failed: {posts[-1].error}")
        _log(f"{len(sent)} part(s) posted before the failure; re-run to send it whole")
        return EXIT_FAILED
    _log(
        f"posted {len(sent)} part(s) covering {len(events)} event(s) "
        f"(week of {monday.isoformat()})"
    )
    return EXIT_OK



def _month_plan(
    session: Session, chat: str, bodies: list[str], *, monday: dt.date, force: bool
) -> str:
    """What `post-month` would do, as one line. Reads the database only."""
    try:
        action, posts = publish_mod.plan_month(
            session, chat, bodies, monday=monday, force=force
        )
    except publish_mod.PublishError as exc:
        return f"would refuse: {exc}"
    if action == "already":
        return f"would do nothing: already posted as message {posts[0].message_id}"
    if action == "send":
        return "would send a new roundup"
    same = all(
        post.content_hash == content_hash(body)
        for post, body in zip(posts, bodies, strict=True)
    )
    return f"would {'keep' if same else 'edit'} message {posts[0].message_id}"


def _unpin_previous(cfg: Config, session: Session, post: publish_mod.TelegramPost) -> str | None:
    """Unpin the roundup `post` replaces. Never raises, like `_pin_digest`."""
    try:
        unpinned = publish_mod.unpin_others(session, cfg, post)
    except (ConfigError, telegram_mod.TelegramError) as exc:
        return f"posted, but the previous roundup is still pinned: {exc}"
    return f"unpinned {len(unpinned)} before it" if unpinned else None


def cmd_post_month(cfg: Config, args: argparse.Namespace) -> int:
    """The pinned Monday roundup: everything on the water in the next 30 days.

    The longest view the channel carries, and the only pinned post. A rolling
    window issued every Monday rather than a calendar month issued on the 1st:
    a post pinned on the 1st is describing five days by the 25th, while "the next
    30 days" is worth the same to a reader whichever Monday they find it on.

    Keyed on the week's Monday, so the Monday cron firing twice posts once, and
    `--week` renders any other week - which is how you rehearse next Monday's
    post today. It renders that Monday's window, not this one's.

    When the channel's last post is the previous roundup, that message is edited
    and stays pinned. Otherwise a new one is sent and pinned, and the previous
    one is unpinned and left as it was (publish.plan_month). Nothing is deleted:
    Telegram refuses to after 48 hours.
    """
    today = dt.date.fromisoformat(args.week) if args.week else _now().date()
    monday, _ = publish_mod.week_bounds(today)
    # The window opens on the Monday the post is keyed to. On the scheduled run
    # that is today; rehearsing next Monday's post, it is what next Monday sees.
    window_start = monday
    days = args.days if args.days is not None else cfg.digest_days

    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        try:
            events = _apply_ban(
                cfg,
                publish_mod.select_upcoming_events(session, days, today=window_start),
            )
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED

        if not events:
            # The previous roundup is deliberately left alone. An empty window is
            # not a reason to leave the channel with nothing pinned at all.
            _log(
                f"nothing to post: no event runs in the {days}d "
                f"from {window_start.isoformat()}"
            )
            return EXIT_OK

        if args.dry_run:
            try:
                bodies = render_digest(events, days=days, today=window_start)
            except ValueError as exc:
                _log(str(exc))
                return EXIT_FAILED
            for index, body in enumerate(bodies, start=1):
                if len(bodies) > 1:
                    _log(f"--- part {index}/{len(bodies)} ---")
                _log(body)
                _log("")
            _log(
                f"dry run: {len(events)} event(s) in {len(bodies)} part(s) "
                f"for the week of {monday.isoformat()}, nothing sent"
            )
            chat = args.chat_id or cfg.telegram_chat_id
            if chat:
                _log(_month_plan(session, chat, bodies, monday=monday, force=args.force))
            return EXIT_OK

        try:
            posts, outcome = publish_mod.publish_month(
                session,
                cfg,
                events,
                monday=monday,
                days=days,
                today=window_start,
                chat_id=args.chat_id,
                force=args.force,
            )
        except ConfigError as exc:
            _log(f"config error: {exc}")
            return EXIT_CONFIG
        except publish_mod.PublishError as exc:
            _log(str(exc))
            return EXIT_FAILED
        except ValueError as exc:
            # render_digest refuses a date it cannot fit rather than dropping the
            # overflow. Nothing has been sent when it does.
            _log(str(exc))
            return EXIT_FAILED
        except telegram_mod.TelegramError as exc:
            _log(f"could not update the roundup, nothing posted: {exc}")
            return EXIT_FAILED

        if outcome == "already":
            _log(
                f"already posted the month ahead for the week of "
                f"{monday.isoformat()} ({len(posts)} part(s), "
                f"message {posts[0].message_id})"
            )
            return EXIT_OK

        pin_note = None
        pin = cfg.pin_digest if args.pin is None else args.pin
        # A half-sent roundup is not pinned and takes no pin away: last week's
        # complete one is better at the top.
        if posts and posts[-1].status == "sent":
            if pin and (outcome == "sent" or posts[0].pinned_at is None):
                pin_note = _pin_digest(cfg, session, posts[0])
            elif not pin and outcome == "sent":
                pin_note = _unpin_previous(cfg, session, posts[0])

    if outcome != "sent":
        _log(
            f"the month ahead is {outcome}: message {posts[0].message_id} now covers "
            f"{len(events)} event(s) (next {days}d, week of {monday.isoformat()})"
        )
        if pin_note:
            _log(pin_note)
        return EXIT_OK

    sent = [post for post in posts if post.status == "sent"]
    for index, post in enumerate(sent, start=1):
        _log(f"posted part {index} as message {post.message_id}")
    if len(sent) != len(posts):
        _log(f"part {len(posts)} failed: {posts[-1].error}")
        _log(f"{len(sent)} part(s) posted before the failure; re-run to send it whole")
        return EXIT_FAILED
    _log(
        f"posted {len(sent)} part(s) covering {len(events)} event(s) "
        f"(next {days}d, week of {monday.isoformat()})"
    )
    if pin_note:
        _log(pin_note)
    return EXIT_OK


# --- parser --------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="wsnotifier", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_migrate = sub.add_parser("migrate", help="alembic upgrade head")
    p_migrate.add_argument("--revision", default="head")
    p_migrate.add_argument("--config", help="path to alembic.ini")
    p_migrate.set_defaults(func=cmd_migrate)

    p_export = sub.add_parser("export", help="write known-events.json")
    p_export.add_argument("--output", help="override the known-events path")
    p_export.set_defaults(func=cmd_export)

    p_status = sub.add_parser(
        "status",
        help="what is running now, how far it has got, and what ran before",
    )
    p_status.add_argument(
        "--limit",
        type=int,
        default=5,
        help="how many finished runs to list (default 5)",
    )
    p_status.set_defaults(func=cmd_status)

    p_registry = sub.add_parser(
        "registry", help="write registry.json: the resources table as lanes"
    )
    p_registry.add_argument("--output", help="override the registry path")
    p_registry.set_defaults(func=cmd_registry)

    p_iwwf = sub.add_parser(
        "iwwf-research", help="IWWF's EMS calendar into the events table, no skill"
    )
    p_iwwf.add_argument(
        "--dry-run",
        action="store_true",
        help="print the payload it would ingest and write nothing",
    )
    p_iwwf.set_defaults(func=cmd_iwwf_research)

    p_cwsa = sub.add_parser(
        "cwsa-research", help="thecwsa.org's season lists into the events table, no skill"
    )
    p_cwsa.add_argument(
        "--dry-run",
        action="store_true",
        help="print the payload it would ingest and write nothing",
    )
    p_cwsa.set_defaults(func=cmd_cwsa_research)

    p_agent = sub.add_parser(
        "agent", help="the research skill alone, without ingest (see `research`)"
    )
    p_agent.set_defaults(func=cmd_agent)

    p_ping = sub.add_parser(
        "agent-ping",
        help="one trivial agent call: alert if it fails (expired token, limits)",
    )
    p_ping.set_defaults(func=cmd_agent_ping)

    p_alert = sub.add_parser(
        "alert-test", help="send one test message to the alert chats"
    )
    p_alert.set_defaults(func=cmd_alert_test)

    p_validate = sub.add_parser("validate", help="schema-check an agent output file")
    p_validate.add_argument("--input", help="override the output path")
    p_validate.set_defaults(func=cmd_validate)

    p_ingest = sub.add_parser("ingest", help="validate and ingest an output file")
    p_ingest.add_argument("--input", help="override the output path")
    p_ingest.set_defaults(func=cmd_ingest)

    p_research = sub.add_parser(
        "research",
        help="iwwf-research, export, registry, agent, validate, ingest, report",
    )
    p_research.set_defaults(func=cmd_research)

    # The three live stages and the whole chain all take the same optional
    # event ids, so each stage stays watchable on its own for a targeted run.
    def _add_event_ids(parser_: argparse.ArgumentParser) -> None:
        parser_.add_argument(
            "event_ids",
            nargs="*",
            metavar="EVENT_ID",
            help="check exactly these events, whatever their dates "
            "(default: every event running today)",
        )

    p_live_export = sub.add_parser(
        "live-export",
        help="write todays-events.json and live-events/ (one lane input per event)",
    )
    _add_event_ids(p_live_export)
    p_live_export.add_argument("--output", help="override the todays-events path")
    p_live_export.set_defaults(func=cmd_live_export)

    p_live_agent = sub.add_parser(
        "live-agent", help="run the livestream lanes on the last export and assemble"
    )
    _add_event_ids(p_live_agent)
    p_live_agent.set_defaults(func=cmd_live_agent)

    p_live_validate = sub.add_parser(
        "live-validate", help="schema-check a livestream output file"
    )
    p_live_validate.add_argument("--input", help="override the livestream output path")
    p_live_validate.add_argument("--events", help="override the todays-events path")
    p_live_validate.set_defaults(func=cmd_live_validate)

    p_live_due = sub.add_parser(
        "live-due",
        help="re-check the events whose livestream watches have come due",
    )
    p_live_due.set_defaults(func=cmd_live_due)

    p_iwwfea = sub.add_parser(
        "iwwfea",
        help="read today's competitions off iwwfed-ea.net: code, start list, "
        "results, podiums (no agent)",
    )
    p_iwwfea.add_argument("--day", help="ISO date to read instead of today (UTC)")
    p_iwwfea.add_argument(
        "--dry-run", action="store_true", help="print what was found, write nothing"
    )
    p_iwwfea.set_defaults(func=cmd_iwwfea)

    p_stream_channels = sub.add_parser(
        "stream-channels",
        help="add every stored YouTube stream's channel to its event's resource",
    )
    p_stream_channels.add_argument(
        "--backfill", action="store_true", required=True, help="read every stored stream"
    )
    p_stream_channels.add_argument(
        "--dry-run", action="store_true", help="print what would be added, write nothing"
    )
    p_stream_channels.set_defaults(func=cmd_stream_channels)

    p_stream_times = sub.add_parser(
        "stream-times",
        help="ask the YouTube Data API when each stored broadcast began and "
        "ended, and file it under that day (no agent)",
    )
    p_stream_times.add_argument(
        "--since", help="ISO date: also events that ended on or after it (a backfill)"
    )
    p_stream_times.add_argument(
        "--dry-run", action="store_true", help="print what would change, write nothing"
    )
    p_stream_times.set_defaults(func=cmd_stream_times)

    p_stream_forget = sub.add_parser(
        "stream-forget", help="delete one stored broadcast URL from an event"
    )
    p_stream_forget.add_argument("event_id", help="the event's UUID")
    p_stream_forget.add_argument("url", help="the stored stream URL to remove")
    p_stream_forget.set_defaults(func=cmd_stream_forget)

    p_stream_review = sub.add_parser(
        "stream-review",
        help="set one stream link's review state by hand (verified, declined, or pending to undo)",
    )
    p_stream_review.add_argument("stream_id", type=int, help="the event_streams row id")
    p_stream_review.add_argument("state", choices=("verified", "declined", "pending"))
    p_stream_review.set_defaults(func=cmd_stream_review)

    p_stream_reviews = sub.add_parser(
        "stream-reviews",
        help="after reviews: re-open the search for declined links and edit the posts",
    )
    p_stream_reviews.set_defaults(func=cmd_stream_reviews)

    p_timecodes = sub.add_parser(
        "timecodes",
        help="chapter one broadcast from its own auto-captions",
    )
    p_timecodes.add_argument("event_id", help="the event's UUID")
    p_timecodes.add_argument(
        "--day", type=int, default=1, help="which day of the run (default 1)"
    )
    p_timecodes.add_argument(
        "--url",
        help="which broadcast, when the day went out as several parts",
    )
    p_timecodes.add_argument(
        "--dry-run",
        action="store_true",
        help="write the handoff files, do not invoke the skill",
    )
    p_timecodes.add_argument(
        "--post",
        action="store_true",
        help="send the chapters as a comment once the rows are stored",
    )
    p_timecodes.add_argument(
        "--chat-id", help="override the configured chat id, with --post"
    )
    p_timecodes.add_argument(
        "--force",
        action="store_true",
        help="replace the chapters already posted, with --post",
    )
    p_timecodes.set_defaults(func=cmd_timecodes)

    p_transcripts = sub.add_parser(
        "transcripts",
        help="fetch broadcasts' captions to files, to copy to the server",
    )
    p_transcripts.add_argument(
        "urls",
        nargs="*",
        metavar="URL",
        help="which broadcasts (default: every stored one with a URL in --days)",
    )
    p_transcripts.add_argument(
        "--days",
        type=int,
        default=30,
        help="how far back to look at stream_day (default 30); 0 is every row",
    )
    p_transcripts.add_argument(
        "--upload",
        action="store_true",
        help="scp the files this run wrote to WSN_CAPTIONS_SSH:/transcripts/",
    )
    p_transcripts.add_argument(
        "--timeout", type=float, default=transcript_mod.DEFAULT_TIMEOUT
    )
    p_transcripts.set_defaults(func=cmd_transcripts)

    p_post_timecodes = sub.add_parser(
        "post-timecodes",
        help="post one broadcast's stored chapters under that event's post",
    )
    p_post_timecodes.add_argument("event_id", help="the event's UUID")
    p_post_timecodes.add_argument(
        "--day", type=int, default=1, help="which day of the run (default 1)"
    )
    p_post_timecodes.add_argument(
        "--url", help="which broadcast, when the day went out as several parts"
    )
    p_post_timecodes.add_argument("--chat-id", help="override the configured chat id")
    p_post_timecodes.add_argument(
        "--force", action="store_true", help="replace the chapters already posted"
    )
    p_post_timecodes.add_argument(
        "--dry-run", action="store_true", help="print the message, send nothing"
    )
    p_post_timecodes.set_defaults(func=cmd_post_timecodes)

    p_link_discussion = sub.add_parser(
        "link-discussion",
        help="record where one event post's comments live, for `post-timecodes`",
    )
    p_link_discussion.add_argument("event_id", help="the event's UUID")
    p_link_discussion.add_argument(
        "--message-id",
        type=int,
        help=(
            "the post's first message in the discussion group, taken by hand; "
            "omit to drain the update queue and look for it"
        ),
    )
    p_link_discussion.add_argument(
        "--discussion-chat-id",
        help="the linked group, when getChat cannot report it",
    )
    p_link_discussion.add_argument(
        "--kind",
        choices=("auto", "daily", "event"),
        default="auto",
        help="which post to link (default: the day-of one, else the announcement)",
    )
    p_link_discussion.add_argument("--chat-id", help="override the configured chat id")
    p_link_discussion.set_defaults(func=cmd_link_discussion)

    p_retire_banned = sub.add_parser(
        "retire-banned",
        help="delete the live posts about countries BANNED_COUNTRIES excludes",
    )
    p_retire_banned.add_argument(
        "--chat-id", help="override the configured chat id"
    )
    p_retire_banned.add_argument(
        "--dry-run", action="store_true", help="list them, delete nothing"
    )
    p_retire_banned.set_defaults(func=cmd_retire_banned)

    p_live = sub.add_parser(
        "live",
        help="today's events (or the ones named), livestream agent, validate, print",
    )
    _add_event_ids(p_live)
    p_live.set_defaults(func=cmd_live)

    p_source_export = sub.add_parser(
        "source-export", help="write known-resources.json"
    )
    p_source_export.add_argument("--output", help="override the known-resources path")
    p_source_export.set_defaults(func=cmd_source_export)

    p_source_agent = sub.add_parser(
        "source-agent", help="run the resource-research skill headless"
    )
    p_source_agent.add_argument(
        "targets",
        nargs="*",
        metavar="URL",
        help="platform URLs to survey; none means let the skill choose",
    )
    p_source_agent.set_defaults(func=cmd_source_agent)

    p_source_validate = sub.add_parser(
        "source-validate", help="schema-check a resource output file"
    )
    p_source_validate.add_argument("--input", help="override the resource output path")
    p_source_validate.set_defaults(func=cmd_source_validate)

    p_source_ingest = sub.add_parser(
        "source-ingest", help="validate and upsert a resource output file"
    )
    p_source_ingest.add_argument("--input", help="override the resource output path")
    p_source_ingest.set_defaults(func=cmd_source_ingest)

    p_source = sub.add_parser(
        "source", help="survey the platforms: export, agent, validate, upsert, report"
    )
    p_source.add_argument(
        "targets",
        nargs="*",
        metavar="URL",
        help=(
            "the platform(s) to research, e.g. https://ems.iwwf.sport/ - each "
            "becomes that row's source_url, so pass the calendar's own URL. "
            "With none, sweeps the stored rows that are thin or stale."
        ),
    )
    p_source.add_argument(
        "--from-live",
        action="store_true",
        help=(
            "also survey every pending lead - the platforms the day-of check "
            "found a broadcast on and nobody has described (wsnotifier leads)"
        ),
    )
    p_source.add_argument(
        "--limit",
        type=int,
        default=10,
        help="with --from-live, how many leads to take (default 10)",
    )
    p_source.set_defaults(func=cmd_source)

    p_leads = sub.add_parser(
        "leads", help="platforms the day-of check found that nobody has surveyed"
    )
    p_leads.add_argument(
        "--all", action="store_true", help="include surveyed and dismissed leads"
    )
    p_leads.add_argument(
        "--dismiss", metavar="URL", help="mark one lead as not worth surveying"
    )
    p_leads.add_argument("--limit", type=int, default=50, help="how many to show")
    p_leads.set_defaults(func=cmd_leads)

    p_tg_check = sub.add_parser(
        "telegram-check", help="verify the bot token, the channel and posting rights"
    )
    p_tg_check.add_argument("--chat-id", help="override the configured chat id")
    p_tg_check.set_defaults(func=cmd_telegram_check)

    p_tr_check = sub.add_parser(
        "transcript-check",
        help="say which stage of a broadcast's caption fetch fails",
    )
    p_tr_check.add_argument("url", help="the broadcast's URL, or a bare video id")
    p_tr_check.add_argument(
        "--timeout", type=float, default=transcript_mod.DEFAULT_TIMEOUT
    )
    p_tr_check.set_defaults(func=cmd_transcript_check)

    p_post = sub.add_parser("post", help="post a message to the channel")
    p_post.add_argument("--text", help="the message; omit to read stdin")
    p_post.add_argument("--chat-id", help="override the configured chat id")
    p_post.add_argument(
        "--dry-run", action="store_true", help="print it, send nothing, store nothing"
    )
    p_post.set_defaults(func=cmd_post)

    p_post_event = sub.add_parser(
        "post-event", help="publish one stored event, at most once per channel"
    )
    p_post_event.add_argument("event_id", help="the event's uuid")
    p_post_event.add_argument("--chat-id", help="override the configured chat id")
    p_post_event.add_argument(
        "--dry-run", action="store_true", help="print it, send nothing, store nothing"
    )
    p_post_event.add_argument(
        "--force",
        action="store_true",
        help="replace an existing post: delete the old message and send a new one",
    )
    p_post_event.set_defaults(func=cmd_post_event)

    p_post_new = sub.add_parser(
        "post-new",
        help="publish every event first seen within POST_RECENT_HOURS",
    )
    p_post_new.add_argument(
        "--hours", type=int, help="override POST_RECENT_HOURS for this run"
    )
    p_post_new.add_argument("--chat-id", help="override the configured chat id")
    p_post_new.add_argument(
        "--dry-run", action="store_true", help="print them, send nothing, store nothing"
    )
    p_post_new.add_argument(
        "--force",
        action="store_true",
        help="replace existing posts: delete the old messages and send new ones",
    )
    p_post_new.set_defaults(func=cmd_post_new)

    p_post_digest = sub.add_parser(
        "post-digest",
        help="post one rolling DIGEST_DAYS roundup by hand; repeats freely",
    )
    p_post_digest.add_argument(
        "--days", type=int, help="override DIGEST_DAYS for this rolling window"
    )
    p_post_digest.add_argument("--chat-id", help="override the configured chat id")
    p_post_digest.add_argument(
        "--dry-run", action="store_true", help="print it, send nothing, store nothing"
    )
    p_post_digest.add_argument(
        "--pin",
        dest="pin",
        action="store_true",
        help="pin this roundup and unpin the one before it. Off by default even "
        "when PIN_DIGEST is set: the pin belongs to post-month",
    )
    p_post_digest.set_defaults(func=cmd_post_digest)

    p_post_month = sub.add_parser(
        "post-month",
        help="post and pin the Monday roundup of the next DIGEST_DAYS",
    )
    p_post_month.add_argument(
        "--week", help="any date in the week to render, as YYYY-MM-DD"
    )
    p_post_month.add_argument(
        "--days", type=int, help="override DIGEST_DAYS for this window"
    )
    p_post_month.add_argument("--chat-id", help="override the configured chat id")
    p_post_month.add_argument(
        "--dry-run", action="store_true", help="print it, send nothing, store nothing"
    )
    p_post_month.add_argument(
        "--force",
        action="store_true",
        help="replace this week's roundup: delete the old messages and send new ones",
    )
    p_post_month.add_argument(
        "--pin",
        dest="pin",
        action="store_true",
        default=None,
        help="pin the roundup and unpin the one before it (overrides PIN_DIGEST)",
    )
    p_post_month.add_argument(
        "--no-pin",
        dest="pin",
        action="store_false",
        help="leave the channel's pinned message alone",
    )
    p_post_month.set_defaults(func=cmd_post_month)

    p_post_today = sub.add_parser(
        "post-today",
        help="post one message per event running, moved through its run",
    )
    p_post_today.add_argument("--day", help="render another date, as YYYY-MM-DD")
    p_post_today.add_argument("--chat-id", help="override the configured chat id")
    p_post_today.add_argument(
        "--dry-run", action="store_true", help="print them, send nothing, store nothing"
    )
    # Mutually exclusive: --force replaces every post of the day whether or not
    # anything about it moved, --refresh moves only the ones whose text has
    # changed. Asking for both is asking for two different things.
    p_today_mode = p_post_today.add_mutually_exclusive_group()
    p_today_mode.add_argument(
        "--force",
        action="store_true",
        help="replace existing posts: delete the old messages and send new ones",
    )
    p_today_mode.add_argument(
        "--refresh",
        action="store_true",
        help="move only the posts that changed: edit in place, re-send on a new day",
    )
    p_post_today.set_defaults(func=cmd_post_today)

    p_record = sub.add_parser(
        "record-results",
        help="write finished IWWF and CWSA competitions' riders and medals into the database",
    )
    p_record.add_argument("event_ids", nargs="*", help="events to record, by id")
    p_record.add_argument(
        "--all",
        action="store_true",
        help="every event with an IWWF code whose results file is out, and CWSA "
        f"events that ended in the last {results_mod.MAX_DAYS} days",
    )
    p_record.add_argument(
        "--force", action="store_true", help="record again events already recorded"
    )
    p_record.add_argument(
        "--refresh-podiums",
        action="store_true",
        help="IWWF: read every final again first (bibs included); skip the event if any "
        "will not load",
    )
    p_record.add_argument(
        "--dry-run", action="store_true", help="say what would be recorded, write nothing"
    )
    p_record.set_defaults(func=cmd_record_results)

    p_results = sub.add_parser(
        "results",
        help="find riders and podiums of finished events no scraper covers (agent)",
    )
    p_results.add_argument("event_ids", nargs="*", help="events to look up, by id")
    p_results.add_argument(
        "--all",
        action="store_true",
        help=f"every event that ended {results_mod.MIN_DAYS}-{results_mod.MAX_DAYS} days ago"
        " (not IWWF-coded ones)",
    )
    p_results.add_argument(
        "--yesterday",
        action="store_true",
        help="the midday check: every event that ended yesterday, IWWF and CWSA by their "
        "sites, the rest by the agent; alert on any still missing",
    )
    p_results.add_argument(
        "--force",
        action="store_true",
        help="no 30-day limit; named events are looked up again even if recorded",
    )
    p_results_mode = p_results.add_mutually_exclusive_group()
    p_results_mode.add_argument(
        "--dry-run", action="store_true", help="list the pending events, run nothing"
    )
    p_results_mode.add_argument(
        "--from-output",
        action="store_true",
        help="record the last run's output without running the agent again",
    )
    p_results.set_defaults(func=cmd_results)

    p_dedupe = sub.add_parser(
        "dedupe",
        help="find duplicate riders, places and events, have the agent judge them, merge",
    )
    p_dedupe.add_argument("--riders", action="store_true", help="ask about riders")
    p_dedupe.add_argument(
        "--places", action="store_true", help="ask about places and start-list teams"
    )
    p_dedupe.add_argument("--events", action="store_true", help="ask about events")
    p_dedupe_mode = p_dedupe.add_mutually_exclusive_group()
    p_dedupe_mode.add_argument(
        "--dry-run", action="store_true", help="write the candidates file only"
    )
    p_dedupe_mode.add_argument(
        "--review", action="store_true", help="run the agent, print verdicts, apply nothing"
    )
    p_dedupe_mode.add_argument(
        "--from-output",
        action="store_true",
        help="apply the last run's verdicts without running the agent again",
    )
    p_dedupe.set_defaults(func=cmd_dedupe)

    p_merge = sub.add_parser("merge", help="fold duplicate rows into one, by hand")
    p_merge.add_argument("kind", choices=("sportsmen", "locations", "events"))
    p_merge.add_argument("keep", help="the id that stays")
    p_merge.add_argument("dups", nargs="+", help="ids folded into it and deleted")
    p_merge.set_defaults(func=cmd_merge)

    p_review = sub.add_parser(
        "review-feed",
        help="have the agent read the channel's last days for duplicates and mistakes",
    )
    p_review.add_argument(
        "--days",
        type=int,
        default=feed_mod.DEFAULT_DAYS,
        help=f"how many days of posts to read (default {feed_mod.DEFAULT_DAYS})",
    )
    p_review.add_argument(
        "--max-posts",
        type=int,
        default=feed_mod.MAX_POSTS,
        help=f"at most this many posts to the reviewer, the newest (default {feed_mod.MAX_POSTS})",
    )
    p_review.add_argument(
        "--dry-run", action="store_true", help="write the feed file only, no agent"
    )
    p_review.add_argument(
        "--force", action="store_true", help="review even if nothing was posted or edited in 24 hours"
    )
    p_review.add_argument(
        "--no-dedupe",
        action="store_true",
        help="do not hand duplicate events to the event dedupe",
    )
    p_review.set_defaults(func=cmd_review_feed)

    p_audit = sub.add_parser(
        "wsdb-audit",
        help="have the agent write a random rider's bio from wsdb and report what reads wrong",
    )
    p_audit.add_argument(
        "--sportsman-id", type=int, help="audit this rider instead of a random one"
    )
    p_audit.add_argument(
        "--dry-run", action="store_true", help="print the rider it would pick, no agent"
    )
    p_audit.set_defaults(func=cmd_wsdb_audit)

    p_alias = sub.add_parser("alias", help="add other spellings to a rider or place")
    p_alias.add_argument("kind", choices=("sportsman", "location"))
    p_alias.add_argument("id")
    p_alias.add_argument("names", nargs="+")
    p_alias.set_defaults(func=cmd_alias)

    p_post_week = sub.add_parser(
        "post-week",
        help="post one roundup of every event running this week",
    )
    p_post_week.add_argument(
        "--week", help="any date in the week to render, as YYYY-MM-DD"
    )
    p_post_week.add_argument("--chat-id", help="override the configured chat id")
    p_post_week.add_argument(
        "--dry-run", action="store_true", help="print it, send nothing, store nothing"
    )
    p_post_week.add_argument(
        "--force",
        action="store_true",
        help="replace this week's roundup: delete the old messages and send new ones",
    )
    p_post_week.set_defaults(func=cmd_post_week)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        summary_mod.use_utf8_stdout()
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    return args.func(cfg, args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
