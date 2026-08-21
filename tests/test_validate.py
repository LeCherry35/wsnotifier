from __future__ import annotations

import pytest

from tests.conftest import FIXTURES
from wsnotifier.validate import ValidationFailed, load_and_validate


def test_accepts_the_real_run(schema_path):
    payload = load_and_validate(FIXTURES / "research-output.json", schema_path)
    assert len(payload["new_events"]) == 10
    assert payload["changed_events"] == []
    assert payload["verified_unchanged"] == []
    assert set(payload["report"]) == {"comment", "suggested_sources"}


@pytest.mark.parametrize(
    ("name", "needle"),
    [
        ("invalid-missing-source-url.json", "source_url"),
        ("invalid-bad-date.json", "start_date"),
        ("invalid-extra-key.json", "prize_money"),
        # Only fails with the jsonschema[format] extra installed.
        ("invalid-bad-uri.json", "registration_url"),
        ("invalid-bad-level.json", "level"),
    ],
)
def test_rejects_invalid(name, needle, schema_path):
    with pytest.raises(ValidationFailed) as excinfo:
        load_and_validate(FIXTURES / name, schema_path)
    assert needle in str(excinfo.value)


def test_collects_every_error_not_just_the_first(schema_path, tmp_path):
    import json

    payload = json.loads((FIXTURES / "research-output.json").read_text(encoding="utf-8"))
    payload["new_events"] = payload["new_events"][:2]
    del payload["new_events"][0]["source_url"]
    payload["new_events"][1]["start_date"] = "nope"
    path = tmp_path / "two-errors.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValidationFailed) as excinfo:
        load_and_validate(path, schema_path)
    assert len(excinfo.value.errors) >= 2


def test_missing_file_is_a_validation_failure(schema_path, tmp_path):
    with pytest.raises(ValidationFailed):
        load_and_validate(tmp_path / "nothing-here.json", schema_path)


def test_non_json_is_a_validation_failure(schema_path, tmp_path):
    path = tmp_path / "prose.json"
    path.write_text("Here is the output you asked for:\n{}", encoding="utf-8")
    with pytest.raises(ValidationFailed):
        load_and_validate(path, schema_path)
