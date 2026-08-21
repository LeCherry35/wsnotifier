"""Command line entry point: each stage alone, or `run` for the whole chain."""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from wsnotifier import agent as agent_mod
from wsnotifier import iwwf as iwwf_mod
from wsnotifier import summary as summary_mod
from wsnotifier.config import Config, ConfigError, load_config
from wsnotifier.db import advisory_lock, make_engine, make_session_factory
from wsnotifier.export import export_known_events
from wsnotifier.ingest import ingest
from wsnotifier.models import Report
from wsnotifier.validate import ValidationFailed, load_and_validate

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _open_report(session: Session, cfg: Config) -> Report:
    """Insert the run's report row up front and commit it.

    It has to exist before ingest - events.first_seen_report_id points at it -
    and committing now means a crash mid-run still leaves the row behind.
    """
    report = Report(status="running", lookahead_days=cfg.lookahead_days)
    session.add(report)
    session.commit()
    return report


def _close_report(
    factory: sessionmaker[Session],
    report_id: int,
    status: str,
    error: str | None = None,
) -> Report:
    """Stamp the outcome in a fresh session, so it survives a rolled-back ingest."""
    with factory() as session:
        report = session.get(Report, report_id)
        assert report is not None
        report.status = status
        report.finished_at = _now()
        if error:
            report.error = error[:8000]
        session.commit()
        return report


def _log(message: str) -> None:
    summary_mod.use_utf8_stdout()
    print(message, flush=True)


def _agent_log(result: agent_mod.AgentResult) -> str:
    head = (
        f"agent exit={result.exit_code} timed_out={result.timed_out} "
        f"seconds={result.duration_seconds:.1f} cost_usd={result.cost_usd}"
    )
    tail = result.result_text or result.stderr
    return f"{head}\n{tail}" if tail else head


def _prefetch_iwwf(cfg: Config) -> str:
    """Fetch the IWWF leads and write them for the agent. Never raises.

    Deliberately non-fatal, unlike the known-events export. A missing export
    makes the agent re-emit every stored event as new; a missing prefetch file
    only costs the run its IWWF leads, and the WWA feed and the open search are
    still worth running without them.
    """
    # A stale file from yesterday would be read as today's leads, and its events
    # have had a day to move or be cancelled.
    cfg.prefetch_path.unlink(missing_ok=True)
    try:
        payload = iwwf_mod.fetch_leads(
            dt.datetime.now(dt.timezone.utc).date(), cfg.lookahead_days
        )
    except iwwf_mod.IwwfError as exc:
        return f"iwwf prefetch failed, continuing without it: {exc}"

    count = iwwf_mod.write_prefetch(cfg.prefetch_path, payload)
    dropped = payload["dropped"]
    return (
        f"iwwf prefetch: {count} lead(s) -> {cfg.prefetch_path} "
        f"(rows={payload['rows_returned']} cancelled={dropped['cancelled']} "
        f"out_of_window={dropped['out_of_window']} "
        f"details_failed={payload['details_failed']})"
    )


def _record_agent_result(report: Report, result: agent_mod.AgentResult) -> None:
    report.agent_exit_code = result.exit_code
    report.agent_duration_seconds = Decimal(f"{result.duration_seconds:.3f}")
    report.agent_cost_usd = result.cost_usd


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
    _log(f"exported {count} known event(s) to {path}")
    return EXIT_OK


def cmd_prefetch(cfg: Config, args: argparse.Namespace) -> int:
    _log(_prefetch_iwwf(cfg))
    return EXIT_OK


def cmd_agent(cfg: Config, args: argparse.Namespace) -> int:
    result = agent_mod.run_agent(cfg)
    _log(_agent_log(result))
    return EXIT_OK if result.ok else EXIT_FAILED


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
            ingest(session, payload, report)
            session.commit()
        except Exception as exc:  # noqa: BLE001 - recorded on the report row
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", repr(exc))
            )
            return EXIT_FAILED

    summary_mod.print_summary(_close_report(factory, report_id, "ok"))
    return EXIT_OK


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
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

        # 1. Export. Fatal on failure: it is the only thing preventing the agent
        #    from re-emitting every known event as new.
        try:
            report.known_exported = export_known_events(session, cfg.known_events_path)
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", f"export failed: {exc!r}")
            )
            return EXIT_FAILED
        _log(f"exported {report.known_exported} known event(s)")

        # 2. IWWF prefetch. Best-effort: see _prefetch_iwwf.
        _log(_prefetch_iwwf(cfg))

        # 3. Agent.
        try:
            result = agent_mod.run_agent(cfg)
        except agent_mod.AgentError as exc:
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_agent", str(exc))
            )
            return EXIT_FAILED
        _record_agent_result(report, result)
        session.commit()
        _log(_agent_log(result))
        if not result.ok:
            reason = (
                "agent timed out" if result.timed_out else f"agent exit {result.exit_code}"
            )
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_agent", reason)
            )
            return EXIT_FAILED

        # 4. Validate. Nothing partial reaches the database.
        try:
            payload = load_and_validate(cfg.output_path, cfg.schema_path)
        except ValidationFailed as exc:
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_validation", str(exc))
            )
            return EXIT_FAILED

        # 5. Ingest, in one transaction.
        try:
            ingest(session, payload, report)
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            summary_mod.print_summary(
                _close_report(factory, report_id, "failed_ingest", repr(exc))
            )
            return EXIT_FAILED

    # 6. Report row.
    summary_mod.print_summary(_close_report(factory, report_id, "ok"))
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

    p_prefetch = sub.add_parser("prefetch", help="write iwwf-prefetch.json")
    p_prefetch.set_defaults(func=cmd_prefetch)

    p_agent = sub.add_parser("agent", help="run the research skill headless")
    p_agent.set_defaults(func=cmd_agent)

    p_validate = sub.add_parser("validate", help="schema-check an agent output file")
    p_validate.add_argument("--input", help="override the output path")
    p_validate.set_defaults(func=cmd_validate)

    p_ingest = sub.add_parser("ingest", help="validate and ingest an output file")
    p_ingest.add_argument("--input", help="override the output path")
    p_ingest.set_defaults(func=cmd_ingest)

    p_run = sub.add_parser(
        "run", help="export, prefetch, agent, validate, ingest, report"
    )
    p_run.set_defaults(func=cmd_run)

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
