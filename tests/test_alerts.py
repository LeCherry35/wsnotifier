"""`alerts`: one message per kind of failure, a reminder while it lasts, one all-clear."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from pathlib import Path

import pytest

from wsnotifier import alerts, telegram
from wsnotifier.agent import AgentFailure
from wsnotifier.config import Config


@pytest.fixture
def cfg(tmp_path) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=Path(__file__).resolve().parents[1],
        work_dir=tmp_path,
        alert_bot_token="987:chat-bot",
        alert_chat_ids=("111",),
        alert_repeat_hours=6,
    )


@pytest.fixture
def sent(monkeypatch):
    messages: list[tuple[str, str]] = []

    def fake_send(token, chat_id, text, **kwargs):
        messages.append((chat_id, text))

    monkeypatch.setattr(telegram, "send_message", fake_send)
    return messages


@pytest.fixture
def clock(monkeypatch):
    now = [dt.datetime(2026, 10, 2, 6, 0, tzinfo=dt.timezone.utc)]
    monkeypatch.setattr(alerts, "_now", lambda: now[0])
    return now


def _failure(kind: str = "auth") -> AgentFailure:
    return AgentFailure(kind=kind, summary=f"{kind}: something <bad>.", detail="exit=1")


def test_the_first_failure_is_sent(cfg, sent, clock):
    assert alerts.notify_failure(cfg, "live-due", _failure(), report_id=7)
    assert len(sent) == 1
    chat, text = sent[0]
    assert chat == "111"
    assert "live-due" in text and "auth" in text and "report #7" in text
    assert "&lt;bad&gt;" in text, "the summary must be HTML-escaped"


def test_repeats_inside_the_window_are_quiet(cfg, sent, clock):
    alerts.notify_failure(cfg, "live-due", _failure())
    for minutes in (15, 30, 45):
        clock[0] += dt.timedelta(minutes=15)
        assert not alerts.notify_failure(cfg, "live-due", _failure())
    assert len(sent) == 1


def test_an_auth_failure_in_another_pipeline_is_the_same_alert(cfg, sent, clock):
    """An expired token fails everything; one message says so."""
    alerts.notify_failure(cfg, "live-due", _failure())
    assert not alerts.notify_failure(cfg, "research", _failure())
    assert len(sent) == 1


def test_a_reminder_after_the_window_counts_the_runs(cfg, sent, clock):
    alerts.notify_failure(cfg, "live-due", _failure())
    for _ in range(24):
        clock[0] += dt.timedelta(minutes=15)
        alerts.notify_failure(cfg, "live-due", _failure())
    assert len(sent) == 2
    assert "still failing" in sent[1][1]
    assert "25 failed runs" in sent[1][1]


def test_pipeline_specific_kinds_are_keyed_per_pipeline(cfg, sent, clock):
    alerts.notify_failure(cfg, "live", _failure("no_output"))
    alerts.notify_failure(cfg, "research", _failure("no_output"))
    assert len(sent) == 2


def test_success_sends_one_all_clear(cfg, sent, clock):
    alerts.notify_failure(cfg, "live-due", _failure())
    alerts.notify_failure(cfg, "live-due", _failure())
    assert alerts.notify_success(cfg, "agent-ping")
    assert "OK again" in sent[-1][1] and "2 failed run(s)" in sent[-1][1]
    assert not alerts.notify_success(cfg, "agent-ping"), "nothing left to clear"
    # And the next failure is news again.
    assert alerts.notify_failure(cfg, "live-due", _failure())


def test_success_leaves_another_pipelines_own_failure(cfg, sent, clock):
    alerts.notify_failure(cfg, "research", _failure("invalid_output"))
    assert not alerts.notify_success(cfg, "live")
    assert alerts.notify_success(cfg, "research")


def test_unset_chat_is_a_no_op_and_keeps_no_file(cfg, sent, clock):
    off = replace(cfg, alert_chat_ids=())
    assert not alerts.notify_failure(off, "live", _failure())
    assert not alerts.notify_success(off, "live")
    assert sent == []
    assert not (cfg.work_dir / alerts.STATE_NAME).exists()


def test_a_telegram_error_is_swallowed_and_retried_next_time(cfg, clock, monkeypatch):
    calls = []

    def broken(token, chat_id, text, **kwargs):
        calls.append(text)
        raise telegram.TelegramError("sendMessage failed: chat not found")

    monkeypatch.setattr(telegram, "send_message", broken)
    assert not alerts.notify_failure(cfg, "live", _failure())
    # Not marked sent, so the next failure tries again rather than waiting 6h.
    assert not alerts.notify_failure(cfg, "live", _failure())
    assert len(calls) == 2


def test_a_corrupt_state_file_means_send(cfg, sent, clock):
    (cfg.work_dir / alerts.STATE_NAME).write_text("{not json", encoding="utf-8")
    assert alerts.notify_failure(cfg, "live", _failure())


def test_a_chat_that_refuses_does_not_cost_the_others(cfg, clock, monkeypatch):
    """A user who blocked the bot; the other operator still hears about it."""
    got = []

    def picky(token, chat_id, text, **kwargs):
        assert token == "987:chat-bot"
        if chat_id == "111":
            raise telegram.TelegramError("sendMessage failed: bot was blocked by the user")
        got.append(chat_id)

    monkeypatch.setattr(telegram, "send_message", picky)
    two = replace(cfg, alert_chat_ids=("111", "222"))
    assert alerts.notify_failure(two, "live", _failure())
    assert got == ["222"]


def test_the_alert_invites_a_press_or_a_reply(cfg, sent, clock):
    alerts.notify_failure(replace(cfg, alert_buttons=True), "live", _failure())
    assert "Press Explain, or reply" in sent[0][1]


def test_no_invitation_where_no_bot_answers(cfg, sent, clock):
    """ALERT_CHAT_ID: the channel bot sends, and nothing answers presses or replies."""
    alerts.notify_failure(cfg, "live", _failure())
    assert "Press Explain" not in sent[0][1]


# --- where alerts go (config._alert_target) ----------------------------------
@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    monkeypatch.setenv("LOOKAHEAD_DAYS", "28")
    monkeypatch.setenv("ALERTS", "")
    for name in ("ALERT_CHAT_ID", "WSN_BOT_TOKEN", "WSN_BOT_ALLOWED_USER_IDS"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:publisher")
    return monkeypatch


def test_the_chat_bot_is_the_default_target(env):
    from wsnotifier.config import load_config

    env.setenv("WSN_BOT_TOKEN", "987:chat-bot")
    env.setenv("WSN_BOT_ALLOWED_USER_IDS", "111, 222")
    cfg = load_config()
    assert cfg.alert_bot_token == "987:chat-bot"
    assert cfg.alert_chat_ids == ("111", "222")
    assert cfg.alerts_enabled


def test_alert_chat_id_overrides_with_the_publisher(env):
    from wsnotifier.config import load_config

    env.setenv("WSN_BOT_TOKEN", "987:chat-bot")
    env.setenv("WSN_BOT_ALLOWED_USER_IDS", "111")
    env.setenv("ALERT_CHAT_ID", "@wsnotifier_dev")
    cfg = load_config()
    assert cfg.alert_bot_token == "123:publisher"
    assert cfg.alert_chat_ids == ("@wsnotifier_dev",)


def test_alerts_false_turns_everything_off(env):
    from wsnotifier.config import load_config

    env.setenv("WSN_BOT_TOKEN", "987:chat-bot")
    env.setenv("WSN_BOT_ALLOWED_USER_IDS", "111")
    env.setenv("ALERTS", "false")
    assert not load_config().alerts_enabled


def test_nothing_set_is_off(env):
    from wsnotifier.config import load_config

    assert not load_config().alerts_enabled


def test_a_chat_bot_alert_carries_explain(cfg, clock, monkeypatch):
    markups = []
    monkeypatch.setattr(
        telegram, "send_message", lambda *a, reply_markup=None, **k: markups.append(reply_markup)
    )
    buttons = replace(cfg, alert_buttons=True)
    alerts.notify_failure(buttons, "live", _failure(), report_id=412)
    alerts.notify_failure(buttons, "dedupe", _failure("no_output"))
    alerts.notify_success(buttons, "live")
    data = [m["inline_keyboard"][0][0]["callback_data"] if m else None for m in markups]
    assert data == ["explain:412", "explain", None], "the all-clear has no button"


def test_the_override_target_has_no_button(cfg, clock, monkeypatch):
    markups = []
    monkeypatch.setattr(
        telegram, "send_message", lambda *a, reply_markup=None, **k: markups.append(reply_markup)
    )
    alerts.notify_failure(cfg, "live", _failure())  # alert_buttons defaults False
    assert markups == [None]


def test_the_chat_bot_target_turns_buttons_on(env):
    from wsnotifier.config import load_config

    env.setenv("WSN_BOT_TOKEN", "987:chat-bot")
    env.setenv("WSN_BOT_ALLOWED_USER_IDS", "111")
    assert load_config().alert_buttons
    env.setenv("ALERT_CHAT_ID", "@wsnotifier_dev")
    assert not load_config().alert_buttons


# --- dedupe and feed review --------------------------------------------------
def test_a_dedupe_that_changed_something_says_what(cfg, sent):
    from wsnotifier.dedupe import Applied

    applied = Applied(events_merged=1, lines=["event Campeonato <x> (2026-10-03) a93bb0fc → 26f8cbac"])
    assert alerts.notify_dedupe(cfg, applied, trigger="review-feed")
    text = sent[0][1]
    assert "review-feed" in text and "merged 1 event(s)" in text
    assert "Campeonato &lt;x&gt;" in text


def test_a_dedupe_that_only_gave_riders_a_club_still_says_so(cfg, sent):
    from wsnotifier.dedupe import Applied

    assert alerts.notify_dedupe(cfg, Applied(clubs_linked=2), report_id=41)
    text = sent[0][1]
    assert "dedupe #41" in text and "2 rider(s) given a club" in text


def test_a_dedupe_that_changed_nothing_is_quiet(cfg, sent):
    from wsnotifier.dedupe import Applied

    assert not alerts.notify_dedupe(cfg, Applied())
    assert sent == []


def test_a_failed_review_links_its_posts(cfg, sent):
    payload = {
        "review_passed": False,
        "cause": "duplicate",
        "issues": [{"cause": "duplicate", "message_ids": [147, 148], "note": "posted twice"}],
        "comment": "two day-2 posts",
    }
    assert alerts.notify_review(cfg, payload, report_id=71, channel="@wsnotifier")
    text = sent[0][1]
    assert "duplicate" in text and "report #71" in text
    assert 'href="https://t.me/wsnotifier/148"' in text


def test_a_passed_review_sends_nothing(cfg, sent):
    payload = {"review_passed": True, "cause": None, "issues": [], "comment": ""}
    assert not alerts.notify_review(cfg, payload, report_id=1, channel="@wsnotifier")
    assert sent == []


def test_a_source_failure_is_its_own_alert_cleared_by_its_own_success(cfg, sent, clock):
    assert alerts.notify_source_failure(cfg, "cwsa-source", "parsed to no cards", report_id=7)
    assert "source unreadable" in sent[-1][1] and "parsed to no cards" in sent[-1][1]
    # The agent succeeding says nothing about thecwsa.org.
    assert not alerts.notify_success(cfg, "research")
    assert alerts.notify_success(cfg, "cwsa-source")
    assert "cwsa-source" in sent[-1][1] and "OK again" in sent[-1][1]


def test_missing_results_are_one_message_with_their_reasons(cfg, sent):
    missing = [("Lagonissi Cup", "IWWF results file not published"), ("A <b>", "not found")]
    assert alerts.notify_results_missing(cfg, dt.date(2026, 10, 7), missing)
    text = sent[0][1]
    assert "2 event(s) that ended 2026-10-07" in text
    assert "• Lagonissi Cup: IWWF results file not published" in text
    assert "A &lt;b&gt;" in text


def test_no_missing_results_send_nothing(cfg, sent):
    assert not alerts.notify_results_missing(cfg, dt.date(2026, 10, 7), [])
    assert sent == []


def test_refused_countries_are_one_message(cfg, sent):
    lines = ("new 'Asia <Wakefest>': country 'Atlantis'", "correction to 'B': country 'X'")
    assert alerts.notify_bad_countries(cfg, lines, report_id=98)
    text = sent[0][1]
    assert "unrecognised country</b> #98: 2 record(s) not stored" in text
    assert "• new 'Asia &lt;Wakefest&gt;': country 'Atlantis'" in text


def test_no_refused_country_sends_nothing(cfg, sent):
    assert not alerts.notify_bad_countries(cfg, ())
    assert sent == []


def test_refused_rider_names_name_the_event_and_the_names(cfg, sent):
    from wsnotifier.athletes import BadRiderNames

    refusal = BadRiderNames(
        "2026 IWWF World <Wakesurf>", [(f"({n})", "start list") for n in range(50, 57)]
    )

    assert alerts.notify_bad_rider_names(cfg, [refusal], source="IWWF start list")
    text = sent[0][1]
    assert "rider names refused</b> (IWWF start list): 1 event(s) not recorded" in text
    assert "• 2026 IWWF World &lt;Wakesurf&gt;: '(50)' (start list)" in text
    assert "and 2 more" in text


def test_no_refused_rider_names_sends_nothing(cfg, sent):
    assert not alerts.notify_bad_rider_names(cfg, [], source="results agent")
    assert sent == []


def test_a_roster_mismatch_names_each_event_and_its_gaps(cfg, sent):
    mismatches = [
        ("WWA Japan <Round 4>", ["3 podium rider(s) not among 0 participant(s): A, B, C"]),
        ("Lagonissi Cup", ["results page lists 31 rider(s), 15 given"]),
    ]

    assert alerts.notify_roster_mismatch(cfg, mismatches, source="results agent")
    text = sent[0][1]
    assert "participants and podiums disagree</b> (results agent): 2 event(s)" in text
    assert "• WWA Japan &lt;Round 4&gt;: 3 podium rider(s) not among 0 participant(s): A, B, C" in text
    assert "• Lagonissi Cup: results page lists 31 rider(s), 15 given" in text


def test_no_roster_mismatch_sends_nothing(cfg, sent):
    assert not alerts.notify_roster_mismatch(cfg, [], source="results agent")
    assert sent == []


def test_an_ambiguous_namesake_says_why_the_event_was_refused(cfg, sent):
    from wsnotifier.athletes import AmbiguousRiders

    refusal = AmbiguousRiders("Worlds", [("Solovev Andrei", "podium Grom Boys Wake Surf")])

    assert alerts.notify_bad_rider_names(cfg, [refusal], source="IWWF start list")
    assert (
        "• Worlds: ambiguous between namesakes: 'Solovev Andrei' (podium Grom Boys Wake Surf)"
        in sent[0][1]
    )


def test_stored_namesakes_are_named(cfg, sent):
    lines = ["Solovev Andrei (IWF, 1985) #722, beside #690 2014"]

    assert alerts.notify_namesakes(cfg, [("Worlds", lines)], source="IWWF start list")
    assert "namesakes stored</b> (IWWF start list): 1 event(s)" in sent[0][1]
    assert "Solovev Andrei (IWF, 1985) #722, beside #690 2014" in sent[0][1]
    assert not alerts.notify_namesakes(cfg, [], source="IWWF start list")
