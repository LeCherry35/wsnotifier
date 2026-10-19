from __future__ import annotations

import json
from importlib.resources import as_file, files
from pathlib import Path
from typing import Any, Iterator
from contextlib import contextmanager

#: The agent kinds whose brief and schema the package ships, one directory each.
AGENT_KINDS = (
    "dedupe", "event_lane", "event_merge", "feed_review", "live_lane", "prefetch_enrich",
    "results_lane", "wsdb_audit",
)


def load_schema(kind: str) -> dict[str, Any]:
    """A kind's output schema, parsed."""
    return json.loads(files(__package__).joinpath(f"{kind}/schema.json").read_text(encoding="utf-8"))


def load_prompt(kind: str) -> str:
    """A kind's brief, as text."""
    return files(__package__).joinpath(f"{kind}/prompt.md").read_text(encoding="utf-8")


@contextmanager
def agent_resources(kind: str) -> Iterator[tuple[Path, Path, dict[str, Any]]]:
    """A kind's brief and schema as files on disk, and the schema parsed."""
    if kind not in AGENT_KINDS:
        raise ValueError(f"no packaged brief for kind {kind!r}")
    prompt = files(__package__).joinpath(f"{kind}/prompt.md")
    schema = files(__package__).joinpath(f"{kind}/schema.json")
    parsed = json.loads(schema.read_text(encoding="utf-8"))
    with as_file(prompt) as prompt_path, as_file(schema) as schema_path:
        yield prompt_path, schema_path, parsed


@contextmanager
def dedupe_resources() -> Iterator[tuple[Path, Path, dict[str, Any]]]:
    with agent_resources("dedupe") as resources:
        yield resources
