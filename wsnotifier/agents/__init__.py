from __future__ import annotations

import json
from importlib.resources import as_file, files
from pathlib import Path
from typing import Any, Iterator
from contextlib import contextmanager


@contextmanager
def dedupe_resources() -> Iterator[tuple[Path, Path, dict[str, Any]]]:
    prompt = files(__package__).joinpath("dedupe/prompt.md")
    schema = files(__package__).joinpath("dedupe/schema.json")
    parsed = json.loads(schema.read_text(encoding="utf-8"))
    with as_file(prompt) as prompt_path, as_file(schema) as schema_path:
        yield prompt_path, schema_path, parsed
