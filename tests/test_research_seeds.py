from __future__ import annotations

import datetime as dt
import json

from tests.test_export import _event, _report, _today
from wsnotifier import iwwf_owned, research_seeds
from wsnotifier.models import Report

EMS = "https://ems.iwwf.sport/Competitions/Details?Id=abc"
CWSA = "https://thecwsa.org/events/2026/world-championship"


def test_event_pages_first_then_calendars_once_each_none_owned():
    found = research_seeds.seeds(
        ["https://jwsa.example/final", EMS, None, "https://jwsa.example/final", CWSA],
        ["https://wwa.example/events", "ftp://odd", "https://jwsa.example/final"],
    )
    assert found == ["https://jwsa.example/final", "https://wwa.example/events"]


def test_cwsa_is_a_seed_when_this_run_does_not_own_it():
    found = research_seeds.seeds([EMS, CWSA], [], exclude_hosts=iwwf_owned.IWWF_HOSTS)
    assert found == [CWSA]


def test_seeds_stop_at_the_limit():
    urls = [f"https://site{n}.example/" for n in range(30)]
    assert research_seeds.seeds(urls, [], limit=3) == urls[:3]


def test_a_limit_of_zero_is_no_seeds():
    assert research_seeds.seeds(["https://a.example/"], ["https://b.example/"], limit=0) == []


def test_select_reads_upcoming_then_recent_past_then_suggestions(session, tmp_path):
    report = _report(session)
    today = _today()
    session.add_all(
        [
            _event(report, name="Next", start_date=today + dt.timedelta(days=20), source_url="https://a.example/next"),
            _event(report, name="Soon", start_date=today + dt.timedelta(days=5), source_url="https://a.example/soon"),
            _event(report, name="Last", start_date=today - dt.timedelta(days=3), source_url="https://a.example/last"),
            _event(report, name="Older", start_date=today - dt.timedelta(days=90), source_url="https://a.example/older"),
            _event(report, name="Ancient", start_date=today - dt.timedelta(days=500), source_url="https://a.example/ancient"),
            _event(report, name="Owned", start_date=today + dt.timedelta(days=1), source_url=EMS),
        ]
    )
    report.kind = "research"
    report.suggested_sources = [{"name": "WWA", "url": "https://wwa.example/events", "note": ""}]
    session.add(Report(status="ok", kind="dedupe", lookahead_days=28, suggested_sources=[{"url": "https://not.research/"}]))
    session.flush()

    assert research_seeds.select_seeds(session, today=today) == [
        "https://a.example/soon",
        "https://a.example/next",
        "https://a.example/last",
        "https://a.example/older",
        "https://wwa.example/events",
    ]
    path = tmp_path / "seeds.json"
    assert research_seeds.write_seeds(session, path) == 5
    assert json.loads(path.read_text(encoding="utf-8"))[0] == "https://a.example/soon"
    assert research_seeds.write_seeds(session, path, limit=2) == 2
    assert research_seeds.write_seeds(session, path, limit=0) == 0
    assert json.loads(path.read_text(encoding="utf-8")) == []
