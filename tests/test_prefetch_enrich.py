"""The model's answer for the four IWWF fields: shape-checked, never trusted blind."""

from __future__ import annotations

import json

from wsnotifier import prefetch_enrich


def test_a_fenced_answer_parses_and_bad_values_become_null():
    text = "```json\n" + json.dumps(
        {
            "a": {"name_en": " French Wakesurf Championship ", "city": "Aix-les-Bains",
                  "timezone": "Europe/Paris", "towboats": ["Tige", ""]},
            "b": {"name_en": None, "city": 7, "timezone": "CET", "towboats": "Tige"},
        }
    ) + "\n```"

    answer = prefetch_enrich.parse_answer(text, ["a", "b", "c"])

    assert answer["a"] == {
        "name_en": "French Wakesurf Championship",
        "city": "Aix-les-Bains",
        "timezone": "Europe/Paris",
        "towboats": ["Tige"],
    }
    # An abbreviation is not a zone, a number is not a city, a string is not a list.
    assert answer["b"] == {"name_en": None, "city": None, "timezone": None, "towboats": None}
    # A key the model skipped is absent, not invented.
    assert "c" not in answer


def test_prose_is_no_answer():
    assert prefetch_enrich.parse_answer("Sure! Here are the fields.", ["a"]) is None
    assert prefetch_enrich.parse_answer(None, ["a"]) is None


def test_the_call_carries_no_tools_and_the_configured_model(tmp_path):
    from wsnotifier.config import Config

    cfg = Config(
        database_url="postgresql+psycopg://unused/unused", lookahead_days=28,
        run_timeout_seconds=60, claude_bin="claude", project_dir=tmp_path, work_dir=tmp_path,
    )
    command = prefetch_enrich.build_command(cfg, "prompt")
    assert command[command.index("--model") + 1] == "haiku"
    assert "WebFetch" in command[command.index("--disallowedTools") + 1]
    assert "--allowedTools" not in command


# The suite refuses `enrich` everywhere (tests/conftest.py); these tests need
# the real one, taken before that fixture runs.
ENRICH = prefetch_enrich.enrich
ITEMS = [{"key": "a", "name": "Campionato", "country": "ITA", "location": None,
          "area": "Rome", "towboat": None}]


def _cfg(tmp_path, **overrides):
    from wsnotifier.config import Config

    return Config(
        database_url="postgresql+psycopg://unused/unused", lookahead_days=28,
        run_timeout_seconds=60, claude_bin="no-such-claude", project_dir=tmp_path,
        work_dir=tmp_path, **overrides,
    )


def test_the_brief_is_the_packaged_one():
    from wsnotifier.agents import load_prompt

    assert prefetch_enrich.build_prompt(ITEMS).startswith(load_prompt("prefetch_enrich"))


def test_on_the_worker_the_answer_is_cleaned_and_no_cli_is_needed(tmp_path, monkeypatch):
    from wsnotifier.agent import AgentResult

    sent = []

    def run_job(cfg, kind, input, **kwargs):
        sent.append((kind, input, kwargs["model"]))
        answer = {"a": {"name_en": "Italian Championship", "city": "Rome",
                        "timezone": "CET", "towboats": []}}
        return answer, AgentResult(0, 1.0, False, None, None, "")

    monkeypatch.setattr(prefetch_enrich.workers, "run_job", run_job)
    result = ENRICH(_cfg(tmp_path, prefetch_enrich_via_worker=True), ITEMS)

    assert sent == [("prefetch_enrich", ITEMS, "haiku")]
    assert result.called and result.failure is None
    assert result.answer == {"a": {"name_en": "Italian Championship", "city": "Rome",
                                   "timezone": None, "towboats": []}}


def test_a_failed_worker_job_is_no_answer_and_says_why(tmp_path, monkeypatch):
    from wsnotifier.agent import AgentResult

    failed = AgentResult(-1, 0.0, False, None, None, "down", failure_kind="worker_unreachable")
    monkeypatch.setattr(prefetch_enrich.workers, "run_job", lambda *a, **k: (None, failed))
    result = ENRICH(_cfg(tmp_path, prefetch_enrich_via_worker=True), ITEMS)

    assert result.answer is None and result.called
    assert result.failure.kind == "worker_unreachable"
