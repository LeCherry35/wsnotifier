from __future__ import annotations

import json

import pytest

from tests.conftest import FIXTURES
from wsnotifier.models import Event
from wsnotifier.validate import ValidationFailed, load_and_validate


def test_the_schema_covers_every_skill_facing_column(schema_path):
    """The contract and the table cannot drift apart silently.

    `event_fields` types every field and `event` requires every one of them, so
    both sets are the column list. The resource side has had this guard since it
    was written (`test_resource_pipeline`); events went without one, and a column
    added to the model but not to the schema shows up only as a run that ingests
    nulls forever.
    """
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert set(schema["$defs"]["event_fields"]["properties"]) == set(Event.SCHEMA_FIELDS)
    assert set(schema["$defs"]["event"]["required"]) == set(Event.SCHEMA_FIELDS)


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
