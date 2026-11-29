"""The crontab template filled from CRON_* variables (wsnotifier/schedule.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from wsnotifier import schedule

TEMPLATE = (Path(__file__).resolve().parents[1] / "docker" / "crontab").read_text(
    encoding="utf-8"
)

# The schedule before it became configurable; the defaults must reproduce it.
DEFAULT_LINES = [
    "0 6 * * THU,SUN wsnotifier research",
    "0 6 * * MON,FRI wsnotifier wsdb-audit",
    "40 4 * * * wsnotifier record-results --all",
    "0 21 * * SUN wsnotifier results --all",
    "0 12 * * * wsnotifier results --yesterday",
    "0 22 * * SUN wsnotifier dedupe",
    "50 5 * * * wsnotifier agent-ping",
    "1 0 * * MON wsnotifier post-month ; wsnotifier post-week",
    "2 7 * * * wsnotifier live && wsnotifier iwwfea && wsnotifier post-today",
    "*/15 * * * * wsnotifier stream-reviews ; wsnotifier live-due ; "
    "wsnotifier iwwfea && wsnotifier post-today --refresh",
    "13,43 * * * * wsnotifier stream-times",
    "30 8 * * * wsnotifier review-feed",
]


def _jobs(text: str) -> list[str]:
    return [
        " ".join(line.split())
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_defaults_reproduce_the_old_schedule():
    text, warnings = schedule.render(TEMPLATE, {})
    assert _jobs(text) == DEFAULT_LINES
    assert warnings == []


def test_override_moves_one_job():
    env = {"CRON_RESEARCH_DAYS": "fri", "CRON_RESEARCH_TIME": "07:30"}
    text, _ = schedule.render(TEMPLATE, env)
    jobs = _jobs(text)
    assert jobs[0] == "30 7 * * FRI wsnotifier research"
    assert jobs[1:] == DEFAULT_LINES[1:]


def test_days_in_week_order_and_daily():
    text, _ = schedule.render(
        TEMPLATE, {"CRON_DEDUPE_DAYS": "SUN, WED", "CRON_RESEARCH_DAYS": "DAILY"}
    )
    jobs = _jobs(text)
    assert jobs[0] == "0 6 * * * wsnotifier research"
    assert "0 22 * * WED,SUN wsnotifier dedupe" in jobs


def test_repeating_lines():
    text, _ = schedule.render(
        TEMPLATE, {"CRON_TICK_EVERY_MINUTES": "10", "CRON_STREAM_TIMES_MINUTES": "50,5"}
    )
    jobs = _jobs(text)
    assert jobs[9].startswith("*/10 * * * * ")
    assert jobs[10] == "5,50 * * * * wsnotifier stream-times"


@pytest.mark.parametrize(
    "var, value",
    [
        ("CRON_RESEARCH_DAYS", "FRY"),
        ("CRON_RESEARCH_DAYS", "FRI,FRI"),
        ("CRON_RESEARCH_DAYS", "DAILY,MON"),
        ("CRON_RESEARCH_TIME", "25:00"),
        ("CRON_RESEARCH_TIME", "6"),
        ("CRON_RESEARCH_TIME", "06:60"),
        ("CRON_TICK_EVERY_MINUTES", "7"),
        ("CRON_TICK_EVERY_MINUTES", "60"),
        ("CRON_TICK_EVERY_MINUTES", "0"),
        ("CRON_STREAM_TIMES_MINUTES", "13,60"),
        ("CRON_STREAM_TIMES_MINUTES", "13,13"),
    ],
)
def test_bad_values_name_the_variable(var, value):
    with pytest.raises(schedule.ScheduleError, match=var):
        schedule.render(TEMPLATE, {var: value})


def test_empty_value_is_the_default():
    text, _ = schedule.render(TEMPLATE, {"CRON_RESEARCH_DAYS": " "})
    assert _jobs(text) == DEFAULT_LINES


def test_warns_when_research_meets_wsdb_audit():
    _, warnings = schedule.render(TEMPLATE, {"CRON_RESEARCH_DAYS": "FRI"})
    assert any("wsdb-audit" in w for w in warnings)
    _, warnings = schedule.render(
        TEMPLATE, {"CRON_RESEARCH_DAYS": "FRI", "CRON_RESEARCH_TIME": "07:00"}
    )
    assert warnings == []


def test_warns_when_roundups_leave_monday():
    _, warnings = schedule.render(TEMPLATE, {"CRON_ROUNDUPS_DAYS": "FRI"})
    assert any("post-week" in w for w in warnings)


def test_template_placeholders_must_match():
    with pytest.raises(schedule.ScheduleError, match="unknown"):
        schedule.render(TEMPLATE + "{nope} wsnotifier x\n", {})
    with pytest.raises(schedule.ScheduleError, match="lacks"):
        schedule.render(TEMPLATE.replace("{dedupe}", "0 22 * * SUN"), {})


def test_main_writes_file_and_fails_on_bad_value(tmp_path, monkeypatch, capsys):
    template = tmp_path / "crontab.template"
    template.write_text(TEMPLATE, encoding="utf-8")
    out = tmp_path / "crontab"
    monkeypatch.setenv("CRON_RESEARCH_DAYS", "FRI")
    monkeypatch.setenv("CRON_RESEARCH_TIME", "07:00")
    assert schedule.main([str(template), str(out)]) == 0
    assert _jobs(out.read_text(encoding="utf-8"))[0] == "0 7 * * FRI wsnotifier research"

    monkeypatch.setenv("CRON_RESEARCH_TIME", "7am")
    out.unlink()
    assert schedule.main([str(template), str(out)]) == 1
    assert not out.exists()
    assert "CRON_RESEARCH_TIME" in capsys.readouterr().err
