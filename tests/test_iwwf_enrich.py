"""The model's answer for the four IWWF fields: shape-checked, never trusted blind."""

from __future__ import annotations

import json

from wsnotifier import iwwf_enrich


def test_a_fenced_answer_parses_and_bad_values_become_null():
    text = "```json\n" + json.dumps(
        {
            "a": {"name_en": " French Wakesurf Championship ", "city": "Aix-les-Bains",
                  "timezone": "Europe/Paris", "towboats": ["Tige", ""]},
            "b": {"name_en": None, "city": 7, "timezone": "CET", "towboats": "Tige"},
        }
    ) + "\n```"

    answer = iwwf_enrich.parse_answer(text, ["a", "b", "c"])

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
    assert iwwf_enrich.parse_answer("Sure! Here are the fields.", ["a"]) is None
    assert iwwf_enrich.parse_answer(None, ["a"]) is None


def test_the_call_carries_no_tools_and_the_configured_model(tmp_path):
    from wsnotifier.config import Config

    cfg = Config(
        database_url="postgresql+psycopg://unused/unused", lookahead_days=28,
        run_timeout_seconds=60, claude_bin="claude", project_dir=tmp_path, work_dir=tmp_path,
    )
    command = iwwf_enrich.build_command(cfg, "prompt")
    assert command[command.index("--model") + 1] == "haiku"
    assert "WebFetch" in command[command.index("--disallowedTools") + 1]
    assert "--allowedTools" not in command
