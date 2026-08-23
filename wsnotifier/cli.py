"""Command line entry point: each stage alone, or `run` for the whole chain."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from wsnotifier import agent as agent_mod
from wsnotifier import iwwf as iwwf_mod
from wsnotifier import publish as publish_mod
from wsnotifier import summary as summary_mod
from wsnotifier import telegram as telegram_mod
from wsnotifier.config import Config, ConfigError, load_config, require_telegram
from wsnotifier.db import (
    LIVE_LOCK_KEY,
    advisory_lock,
    make_engine,
    make_session_factory,
)
from wsnotifier.export import export_known_events
from wsnotifier.ingest import ingest
from wsnotifier.livestream import export_todays_events, load_and_verify, render_summary
from wsnotifier.models import Report
from wsnotifier.render import POSTABLE_STATUSES, render_event, render_livestream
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


# --- livestream check ----------------------------------------------------
#
# The second pipeline: export today's events, ask the livestream-check skill
# where they are being streamed, print the answer. Read-only - it opens no
# report row and writes no events (docs/livestream.md).


def _log_live_export(count: int, fetched: int, failed: int, path: Path) -> None:
    message = f"exported {count} event(s) running today to {path}"
    if fetched:
        message += f" (iwwf source text: {fetched - failed}/{fetched} fetched)"
    _log(message)


def cmd_live_export(cfg: Config, args: argparse.Namespace) -> int:
    path = Path(args.output) if args.output else cfg.todays_events_path
    factory = make_session_factory(make_engine(cfg))
    with factory() as session:
        count, fetched, failed = export_todays_events(session, path)
    _log_live_export(count, fetched, failed, path)
    return EXIT_OK


def cmd_live_agent(cfg: Config, args: argparse.Namespace) -> int:
    result = agent_mod.run_live_agent(cfg)
    _log(_agent_log(result))
    return EXIT_OK if result.ok else EXIT_FAILED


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
    engine = make_engine(cfg)
    factory = make_session_factory(engine)

    # Its own lock key: two checks would fight over the handoff files, but this
    # pipeline reads only, so it must not queue behind a research run.
    with advisory_lock(engine, LIVE_LOCK_KEY) as acquired:
        if not acquired:
            _log("another livestream check holds the lock; exiting")
            return EXIT_OK

        with factory() as session:
            count, fetched, failed = export_todays_events(
                session, cfg.todays_events_path
            )
        _log_live_export(count, fetched, failed, cfg.todays_events_path)
        if count == 0:
            # Most days. Spending an agent run to be told so is waste.
            _log(render_summary({"checked": [], "report": {"comment": ""}}))
            return EXIT_OK

        try:
            result = agent_mod.run_live_agent(cfg)
        except agent_mod.AgentError as exc:
            _log(str(exc))
            return EXIT_FAILED
        _log(_agent_log(result))
        if not result.ok:
            return EXIT_FAILED

        try:
            payload = load_and_verify(
                cfg.livestream_output_path, cfg.live_schema_path, cfg.todays_events_path
            )
        except ValidationFailed as exc:
            _log(str(exc))
            return EXIT_FAILED

        _log(render_summary(payload))
        return EXIT_OK


# --- telegram ------------------------------------------------------------
#
# The sender the pipelines will call, exposed by hand first. Nothing in `run` or
# `live` posts anything yet - wiring them in is docs/todo.md.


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
                session, cfg, args.event_id, chat_id=args.chat_id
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


def cmd_post_livestream(cfg: Config, args: argparse.Namespace) -> int:
    """One post per streamed event, from the last livestream check.

    Deliberately one message per event rather than one digest per day: a digest
    of four events is one post nobody can forward, and it runs past Telegram's
    4096-character limit as soon as a day is busy.

    Events whose check came back `none_found` or `unreachable` are skipped -
    "we looked and found no stream" is operator information, and it is in the
    run summary already.
    """
    path = Path(args.input) if args.input else cfg.livestream_output_path
    if not path.exists():
        _log(f"{path} does not exist - run `wsnotifier live` first")
        return EXIT_FAILED

    payload = json.loads(path.read_text(encoding="utf-8"))
    checked = payload.get("checked") or []
    postable = [c for c in checked if c["stream_status"] in POSTABLE_STATUSES]
    skipped = len(checked) - len(postable)
    if not postable:
        _log(f"nothing to post: {len(checked)} event(s) checked, none with a stream")
        return EXIT_OK

    factory = make_session_factory(make_engine(cfg))
    sent = already = failed = 0
    with factory() as session:
        for check in postable:
            try:
                event = publish_mod.load_event(session, check["id"])
            except publish_mod.PublishError as exc:
                _log(f"skipped {check['name']}: {exc}")
                failed += 1
                continue

            if args.dry_run:
                _log(render_livestream(event, check))
                _log("")
                continue

            try:
                post, was_new = publish_mod.publish_livestream(
                    session, cfg, event.id, check, chat_id=args.chat_id
                )
            except ConfigError as exc:
                _log(f"config error: {exc}")
                return EXIT_CONFIG
            except (publish_mod.PublishError, telegram_mod.TelegramError) as exc:
                # One bad send must not cost the rest of the day's events.
                _log(f"failed {check['name']}: {exc}")
                failed += 1
                continue

            if was_new:
                sent += 1
                _log(f"posted {check['name']} as message {post.message_id}")
            else:
                already += 1
                _log(f"already posted {check['name']} (message {post.message_id})")

    if args.dry_run:
        _log(f"dry run: {len(postable)} post(s), {skipped} skipped, nothing sent")
        return EXIT_OK
    _log(f"{sent} posted, {already} already there, {failed} failed, {skipped} skipped")
    return EXIT_FAILED if failed else EXIT_OK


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

    p_live_export = sub.add_parser("live-export", help="write todays-events.json")
    p_live_export.add_argument("--output", help="override the todays-events path")
    p_live_export.set_defaults(func=cmd_live_export)

    p_live_agent = sub.add_parser("live-agent", help="run the livestream skill headless")
    p_live_agent.set_defaults(func=cmd_live_agent)

    p_live_validate = sub.add_parser(
        "live-validate", help="schema-check a livestream output file"
    )
    p_live_validate.add_argument("--input", help="override the livestream output path")
    p_live_validate.add_argument("--events", help="override the todays-events path")
    p_live_validate.set_defaults(func=cmd_live_validate)

    p_live = sub.add_parser(
        "live", help="today's events, livestream agent, validate, print"
    )
    p_live.set_defaults(func=cmd_live)

    p_tg_check = sub.add_parser(
        "telegram-check", help="verify the bot token, the channel and posting rights"
    )
    p_tg_check.add_argument("--chat-id", help="override the configured chat id")
    p_tg_check.set_defaults(func=cmd_telegram_check)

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
    p_post_event.set_defaults(func=cmd_post_event)

    p_post_live = sub.add_parser(
        "post-livestream",
        help="post one message per streamed event from the last livestream check",
    )
    p_post_live.add_argument("--input", help="override the livestream output path")
    p_post_live.add_argument("--chat-id", help="override the configured chat id")
    p_post_live.add_argument(
        "--dry-run", action="store_true", help="print them, send nothing, store nothing"
    )
    p_post_live.set_defaults(func=cmd_post_livestream)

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
