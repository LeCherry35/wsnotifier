"""Schema validation of the agent's output. Nothing partial reaches the DB."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker


class ValidationFailed(Exception):
    """Raised with every error found, not just the first."""

    def __init__(self, path: Path, errors: list[str]) -> None:
        self.path = path
        self.errors = errors
        joined = "\n".join(f"  - {e}" for e in errors)
        super().__init__(f"{path} failed validation ({len(errors)} error(s)):\n{joined}")


def _location(error: Any) -> str:
    pointer = "/".join(str(part) for part in error.absolute_path)
    return pointer or "<root>"


def load_and_validate(path: Path, schema_path: Path) -> dict[str, Any]:
    """Parse and validate the agent's output file, or raise ValidationFailed."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValidationFailed(path, ["file does not exist"]) from exc
    except json.JSONDecodeError as exc:
        raise ValidationFailed(path, [f"not valid JSON: {exc}"]) from exc
    return validate_payload(payload, schema_path, path)


def validate_payload(
    payload: Any, schema_path: Path, path: Path | str = "<payload>"
) -> dict[str, Any]:
    """Validate an already-parsed payload, or raise ValidationFailed.

    For a payload Python built itself (`wsnotifier/iwwf_research.py`), which
    crosses the same contract as the agent's file and gets no easier ride.
    """
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    # format_checker is what makes "format": "uri" assert rather than annotate.
    # It only bites with the jsonschema[format] extra installed - without
    # rfc3986-validator every URI in the file passes silently.
    validator = Draft202012Validator(schema, format_checker=FormatChecker())

    errors = [
        f"{_location(error)}: {error.message}"
        for error in sorted(validator.iter_errors(payload), key=lambda e: list(e.absolute_path))
    ]
    if errors:
        raise ValidationFailed(Path(path), errors)
    return payload
