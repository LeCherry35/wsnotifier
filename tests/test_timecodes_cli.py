"""`wsnotifier transcripts` and `wsnotifier timecodes`, at the command seam.

The store, the rendering and the send are tested in `test_timecodes.py`,
`test_render.py` and `test_publish.py`; what was never covered is the command
that ties them together - which is exactly where the caption fetch moved out to
another machine, so it is covered now.

Every test here stubs `transcript.fetch`. The suite's autouse guards refuse
`youtube.read` and `iwwfea._read`, but `transcript.py` opens its own connection
through `urllib`, so an unstubbed test would reach YouTube for real.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import subprocess
from decimal import Decimal
from pathlib import Path

import pytest

from wsnotifier import agent as agent_mod
from wsnotifier import cli
from wsnotifier import publish as publish_mod
from wsnotifier import telegram as telegram_mod
from wsnotifier import timecodes as timecodes_mod
from wsnotifier import transcript as transcript_mod
from wsnotifier.agent import AgentResult
from wsnotifier.config import Config
from wsnotifier.models import Event, EventStream, Report

PROJECT_DIR = Path(__file__).resolve().parents[1]

#: A real id, so `video_id_of` reads it the way production will.
VIDEO_ID = "_QnlNruTv2U"
WATCH_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=PROJECT_DIR,
        work_dir=tmp_path,
    )


@pytest.fixture(autouse=True)
def no_captions(monkeypatch):
    """No test reaches YouTube for captions. Stub above this line to allow one."""

    def refuse(url_or_id, **kwargs):
        raise AssertionError(f"test reached YouTube for captions: {url_or_id}")

    monkeypatch.setattr(transcript_mod, "fetch", refuse)


def _today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def _event(session, name: str = "Test Cup") -> Event:
    report = Report(status="running", lookahead_days=28)
    session.add(report)
    session.flush()
    event = Event(
        name=name,
        name_en=None,
        level="local",
        start_date=_today(),
        end_date=None,
        date_confidence="announced",
        country="Poland",
        city=None,
        venue=None,
        organizer=None,
        sanctioning_body=None,
        registration_deadline=None,
        registration_url=None,
        participants_url=None,
        judges_url=None,
        categories=[],
        # Deliberately not an EMS page: `code_from_source` answers None, so no
        # start list is fetched and the suite's iwwfed-ea guard is never tripped.
        source_url="https://example.org/test-cup",
        notes=None,
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    session.add(event)
    session.flush()
    return event


def _broadcast(session, event: Event, url: str = WATCH_URL, day: int = 1) -> EventStream:
    stream = EventStream(
        event_id=event.id,
        day_number=day,
        stream_day=event.start_date + dt.timedelta(days=day - 1),
        url=url,
    )
    session.add(stream)
    session.flush()
    return stream


@pytest.fixture
def wired(monkeypatch, engine, session):
    """The commands' database plumbing, pointed at the test's transaction."""
    monkeypatch.setattr(cli, "make_engine", lambda cfg: engine)

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return session

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "make_session_factory", lambda eng: _Factory())
    monkeypatch.setattr(session, "commit", session.flush)
    return session


def _cues(*pairs) -> list[transcript_mod.Cue]:
    return [transcript_mod.Cue(start, text) for start, text in pairs]


def _stub_fetch(monkeypatch, answer):
    """Answer the caption fetch, and record what it was asked."""
    asked = []

    def fetch(url_or_id, **kwargs):
        asked.append(url_or_id)
        return answer(url_or_id) if callable(answer) else answer

    monkeypatch.setattr(transcript_mod, "fetch", fetch)
    return asked


def _stub_agent(monkeypatch, cfg, segments):
    """Stand in for the skill run, writing the output file it would have written."""
    calls = []

    def run(config, log_path=None):
        calls.append(log_path)
        config.timecodes_output_path.write_text(
            json.dumps(
                {"segments": segments, "report": {"comment": "stub run"}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return AgentResult(
            exit_code=0,
            duration_seconds=1.0,
            timed_out=False,
            cost_usd=Decimal("0"),
            result_text="ok",
            stderr="",
            log_path=log_path,
        )

    monkeypatch.setattr(agent_mod, "run_timecodes_agent", run)
    return calls


def _args(**overrides) -> argparse.Namespace:
    base = dict(
        event_id=None,
        day=1,
        url=None,
        dry_run=False,
        post=False,
        chat_id=None,
        force=False,
    )
    base.update(overrides)
    return argparse.Namespace(**base)


# --- where the transcript comes from ---


def test_a_copied_file_is_read_and_youtube_is_never_asked(cfg, wired, capsys):
    """The server's whole path: the file is there, so nothing is fetched.

    `no_captions` is the assertion - an attempted fetch raises.
    """
    event = _event(wired)
    _broadcast(wired, event)
    cfg.transcripts_dir.mkdir(parents=True)
    cfg.stored_transcript(VIDEO_ID).write_text(
        "0:00:01  first\n0:00:04  second\n", encoding="utf-8"
    )

    code = cli.cmd_timecodes(cfg, _args(event_id=str(event.id), dry_run=True))

    assert code == cli.EXIT_OK
    assert cfg.transcript_path.read_text(encoding="utf-8") == (
        "0:00:01  first\n0:00:04  second\n"
    )
    out = capsys.readouterr().out
    assert str(cfg.stored_transcript(VIDEO_ID)) in out
    assert "2 line(s)" in out


def test_no_copied_file_falls_back_to_the_fetch(cfg, wired, monkeypatch, capsys):
    """A machine YouTube still answers stays one command end to end."""
    event = _event(wired)
    _broadcast(wired, event)
    asked = _stub_fetch(monkeypatch, _cues((1.0, "first"), (4.0, "second")))

    code = cli.cmd_timecodes(cfg, _args(event_id=str(event.id), dry_run=True))

    assert code == cli.EXIT_OK
    assert asked == [WATCH_URL]
    assert cfg.transcript_path.read_text(encoding="utf-8") == (
        "0:00:01  first\n0:00:04  second"
    )
    assert "2 cue(s)" in capsys.readouterr().out


def test_neither_available_exits_zero_and_names_the_file_to_copy(
    cfg, wired, monkeypatch, capsys
):
    """The bot-walled server's message. Exit 0, because absence is ordinary."""
    event = _event(wired)
    _broadcast(wired, event)
    _stub_fetch(monkeypatch, None)

    code = cli.cmd_timecodes(cfg, _args(event_id=str(event.id)))

    assert code == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "no transcript" in out
    assert f"wsnotifier transcripts {WATCH_URL}" in out
    assert str(cfg.stored_transcript(VIDEO_ID)) in out


def test_a_broadcast_that_is_not_a_youtube_video_does_not_look_for_a_file(
    cfg, wired, monkeypatch, capsys
):
    """No video id means no filename to look up - and no crash on the lookup."""
    event = _event(wired)
    _broadcast(wired, event, url="https://vimeo.com/12345")
    _stub_fetch(monkeypatch, None)

    code = cli.cmd_timecodes(cfg, _args(event_id=str(event.id)))

    assert code == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "no transcript" in out
    # Nothing to copy, so nothing is suggested.
    assert "wsnotifier transcripts" not in out


def test_the_copied_file_reaches_the_skill_and_its_segments_reach_the_table(
    cfg, wired, monkeypatch
):
    """The whole server-side chain, with the file standing in for the fetch."""
    event = _event(wired)
    stream = _broadcast(wired, event)
    cfg.transcripts_dir.mkdir(parents=True)
    cfg.stored_transcript(VIDEO_ID).write_text("0:00:01  go\n", encoding="utf-8")
    _stub_agent(
        monkeypatch,
        cfg,
        [
            {"offset_seconds": 60, "label": "Women's Surf", "kind": "division"},
            {"offset_seconds": 900, "label": "Awards", "kind": "ceremony"},
        ],
    )

    code = cli.cmd_timecodes(cfg, _args(event_id=str(event.id)))

    assert code == cli.EXIT_OK
    stored = timecodes_mod.select_for_stream(wired, stream.id)
    assert [(row.offset_seconds, row.kind) for row in stored] == [
        (60, "division"),
        (900, "ceremony"),
    ]


# --- --post ---


def test_post_sends_the_comment_once_the_rows_are_stored(cfg, wired, monkeypatch):
    event = _event(wired)
    stream = _broadcast(wired, event)
    cfg.transcripts_dir.mkdir(parents=True)
    cfg.stored_transcript(VIDEO_ID).write_text("0:00:01  go\n", encoding="utf-8")
    _stub_agent(
        monkeypatch,
        cfg,
        [{"offset_seconds": 60, "label": "Women's Surf", "kind": "division"}],
    )

    sent = []

    def publish(session, config, broadcast, ev, chapters, *, chat_id=None, force=False):
        # The rows must already be there when the send runs: that is what makes
        # a failed send free to retry.
        assert timecodes_mod.select_for_stream(session, broadcast.id)
        sent.append((chapters, chat_id, force))
        return [argparse.Namespace(chat_id="-100123")], True

    monkeypatch.setattr(publish_mod, "publish_timecodes", publish)

    code = cli.cmd_timecodes(
        cfg, _args(event_id=str(event.id), post=True, chat_id="-100123")
    )

    assert code == cli.EXIT_OK
    assert len(sent) == 1
    chapters, chat_id, force = sent[0]
    assert chat_id == "-100123"
    assert force is False
    assert [row.label for row in chapters] == ["Women's Surf"]
    assert timecodes_mod.select_for_stream(wired, stream.id)


def test_a_failed_send_leaves_the_chapters_stored(cfg, wired, monkeypatch):
    """The reason the commit comes first: the retry is `post-timecodes` alone."""
    event = _event(wired)
    stream = _broadcast(wired, event)
    cfg.transcripts_dir.mkdir(parents=True)
    cfg.stored_transcript(VIDEO_ID).write_text("0:00:01  go\n", encoding="utf-8")
    _stub_agent(
        monkeypatch,
        cfg,
        [{"offset_seconds": 60, "label": "Women's Surf", "kind": "division"}],
    )

    def refuse(*args, **kwargs):
        raise telegram_mod.TelegramError("bot is not an administrator")

    monkeypatch.setattr(publish_mod, "publish_timecodes", refuse)

    code = cli.cmd_timecodes(cfg, _args(event_id=str(event.id), post=True))

    assert code == cli.EXIT_FAILED
    assert timecodes_mod.select_for_stream(wired, stream.id)


def test_without_post_nothing_is_sent(cfg, wired, monkeypatch):
    event = _event(wired)
    _broadcast(wired, event)
    cfg.transcripts_dir.mkdir(parents=True)
    cfg.stored_transcript(VIDEO_ID).write_text("0:00:01  go\n", encoding="utf-8")
    _stub_agent(
        monkeypatch,
        cfg,
        [{"offset_seconds": 60, "label": "Women's Surf", "kind": "division"}],
    )

    def refuse(*args, **kwargs):
        raise AssertionError("sent without --post")

    monkeypatch.setattr(publish_mod, "publish_timecodes", refuse)

    assert cli.cmd_timecodes(cfg, _args(event_id=str(event.id))) == cli.EXIT_OK


# --- the local bulk fetch ---


def _transcripts_args(
    urls=None, timeout=30.0, days=30, upload=False
) -> argparse.Namespace:
    return argparse.Namespace(
        urls=urls or [], timeout=timeout, days=days, upload=upload
    )


def test_every_stored_broadcast_is_fetched_and_named_by_its_video_id(
    cfg, wired, monkeypatch
):
    event = _event(wired)
    _broadcast(wired, event, url=WATCH_URL, day=1)
    _broadcast(wired, event, url="https://youtu.be/abcdefghijk", day=2)
    asked = _stub_fetch(monkeypatch, _cues((1.0, "go")))

    code = cli.cmd_transcripts(cfg, _transcripts_args())

    assert code == cli.EXIT_OK
    assert len(asked) == 2
    assert cfg.stored_transcript(VIDEO_ID).read_text(encoding="utf-8") == "0:00:01  go"
    assert cfg.stored_transcript("abcdefghijk").exists()


def test_a_broadcast_with_no_captions_writes_nothing_and_still_exits_zero(
    cfg, wired, monkeypatch, capsys
):
    """Two in three, so this is the sweep's ordinary shape and not a failure."""
    event = _event(wired)
    _broadcast(wired, event)
    _stub_fetch(monkeypatch, None)

    code = cli.cmd_transcripts(cfg, _transcripts_args())

    assert code == cli.EXIT_OK
    assert list(cfg.transcripts_dir.iterdir()) == []
    assert "no captions" in capsys.readouterr().out


def test_a_row_without_a_url_is_not_asked_about(cfg, wired, monkeypatch):
    event = _event(wired)
    placeholder = EventStream(
        event_id=event.id,
        day_number=1,
        stream_day=event.start_date,
        url=None,
        starts_at=dt.datetime.now(dt.timezone.utc),
    )
    wired.add(placeholder)
    wired.flush()
    asked = _stub_fetch(monkeypatch, None)

    assert cli.cmd_transcripts(cfg, _transcripts_args()) == cli.EXIT_OK
    assert asked == []


def test_named_urls_fetch_only_those_and_need_no_database(cfg, monkeypatch):
    """The escape hatch: this machine's database is not the server's."""
    asked = _stub_fetch(monkeypatch, _cues((1.0, "go")))

    def refuse(cfg_):
        raise AssertionError("named URLs should not open the database")

    monkeypatch.setattr(cli, "make_engine", refuse)

    code = cli.cmd_transcripts(cfg, _transcripts_args(urls=[WATCH_URL]))

    assert code == cli.EXIT_OK
    assert asked == [WATCH_URL]
    assert cfg.stored_transcript(VIDEO_ID).exists()


def test_a_named_url_that_is_not_a_video_exits_one(cfg, monkeypatch, capsys):
    """A typo an operator typed, which is worth failing on."""
    _stub_fetch(monkeypatch, None)

    code = cli.cmd_transcripts(cfg, _transcripts_args(urls=["https://example.org/nope"]))

    assert code == cli.EXIT_FAILED
    assert "not a YouTube video" in capsys.readouterr().out


def test_a_bare_video_id_is_accepted(cfg, monkeypatch):
    """`video_id_of` takes both, and an operator holds both."""
    _stub_fetch(monkeypatch, _cues((1.0, "go")))

    assert cli.cmd_transcripts(cfg, _transcripts_args(urls=[VIDEO_ID])) == cli.EXIT_OK
    assert cfg.stored_transcript(VIDEO_ID).exists()


# --- the window ---


def _old_broadcast(session, event, url: str, days_ago: int) -> EventStream:
    stream = EventStream(
        event_id=event.id,
        day_number=1,
        stream_day=_today() - dt.timedelta(days=days_ago),
        url=url,
    )
    session.add(stream)
    session.flush()
    return stream


def test_a_broadcast_older_than_the_window_is_not_asked_about(cfg, wired, monkeypatch):
    """Re-asking about three seasons every run is the cost the window removes."""
    event = _event(wired)
    _broadcast(wired, event)
    _old_broadcast(wired, event, "https://youtu.be/abcdefghijk", days_ago=90)
    asked = _stub_fetch(monkeypatch, None)

    assert cli.cmd_transcripts(cfg, _transcripts_args()) == cli.EXIT_OK
    assert asked == [WATCH_URL]


def test_days_zero_is_the_whole_table(cfg, wired, monkeypatch):
    event = _event(wired)
    _old_broadcast(wired, event, "https://youtu.be/abcdefghijk", days_ago=400)
    asked = _stub_fetch(monkeypatch, None)

    assert cli.cmd_transcripts(cfg, _transcripts_args(days=0)) == cli.EXIT_OK
    assert asked == ["https://youtu.be/abcdefghijk"]


# --- the upload ---


def _stub_scp(monkeypatch, returncode: int = 0) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(command, **kwargs):
        calls.append(list(command))
        return subprocess.CompletedProcess(command, returncode)

    monkeypatch.setattr(cli.subprocess, "run", run)
    return calls


def test_upload_copies_exactly_what_this_run_wrote_and_names_the_next_command(
    cfg, wired, monkeypatch, capsys
):
    """The whole of the laptop's business with the server, in one command."""
    uploading = dataclasses.replace(cfg, captions_ssh="wsn-captions")
    event = _event(wired)
    stream = _broadcast(wired, event)
    _broadcast(wired, event, url="https://youtu.be/abcdefghijk", day=2)
    # A file already sitting in the directory, which this run did not write.
    uploading.transcripts_dir.mkdir(parents=True, exist_ok=True)
    uploading.stored_transcript("leftoverxxxx").write_text("old", encoding="utf-8")
    monkeypatch.setattr(
        transcript_mod,
        "fetch",
        lambda url, **kw: _cues((1.0, "go")) if url == WATCH_URL else None,
    )
    calls = _stub_scp(monkeypatch)

    code = cli.cmd_transcripts(uploading, _transcripts_args(upload=True))

    assert code == cli.EXIT_OK
    assert calls == [
        [
            "scp",
            str(uploading.stored_transcript(VIDEO_ID)),
            f"wsn-captions:{cli.CAPTIONS_REMOTE_DIR}",
        ]
    ]
    out = capsys.readouterr().out
    assert f"timecodes {event.id} --day {stream.day_number} --url {WATCH_URL} --post" in out


def test_upload_without_the_ssh_alias_is_a_config_error(cfg, wired, monkeypatch):
    """The files are written either way; only the copy is refused."""
    event = _event(wired)
    _broadcast(wired, event)
    _stub_fetch(monkeypatch, _cues((1.0, "go")))
    calls = _stub_scp(monkeypatch)

    code = cli.cmd_transcripts(cfg, _transcripts_args(upload=True))

    assert code == cli.EXIT_CONFIG
    assert calls == []
    assert cfg.stored_transcript(VIDEO_ID).exists()


def test_a_failed_scp_reports_it_and_names_no_server_command(
    cfg, wired, monkeypatch, capsys
):
    """Nothing arrived, so `timecodes` on the server would find no transcript."""
    uploading = dataclasses.replace(cfg, captions_ssh="wsn-captions")
    event = _event(wired)
    _broadcast(wired, event)
    _stub_fetch(monkeypatch, _cues((1.0, "go")))
    _stub_scp(monkeypatch, returncode=1)

    code = cli.cmd_transcripts(uploading, _transcripts_args(upload=True))

    assert code == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "scp exited 1" in out
    assert "on the server" not in out


def test_nothing_written_uploads_nothing(cfg, wired, monkeypatch):
    """Two broadcasts in three, and an scp of no files is an error to ssh."""
    uploading = dataclasses.replace(cfg, captions_ssh="wsn-captions")
    event = _event(wired)
    _broadcast(wired, event)
    _stub_fetch(monkeypatch, None)
    calls = _stub_scp(monkeypatch)

    assert cli.cmd_transcripts(uploading, _transcripts_args(upload=True)) == cli.EXIT_OK
    assert calls == []
