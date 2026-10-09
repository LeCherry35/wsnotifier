from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1]


def test_dedupe_resources_load_from_installed_package(tmp_path):
    target = tmp_path / "installed"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-deps",
            "--no-build-isolation",
            "--target",
            str(target),
            str(ROOT),
        ],
        check=True,
        cwd=tmp_path,
    )
    script = f"""
import json
import sys
sys.path.insert(0, {str(target)!r})
from importlib.resources import files
root = files('wsnotifier.agents')
prompt = root.joinpath('dedupe/prompt.md').read_text(encoding='utf-8')
schema = json.loads(root.joinpath('dedupe/schema.json').read_text(encoding='utf-8'))
assert 'Wakesurf dedupe' in prompt
assert schema['title'] == 'Wakesurf dedupe output'
for name in ('event_lane', 'event_merge', 'feed_review', 'live_lane', 'prefetch_enrich', 'research', 'results_lane'):
    json.loads(root.joinpath(name + '/schema.json').read_text(encoding='utf-8'))
for name in ('event_lane', 'event_merge', 'feed_review', 'live_lane', 'results_lane'):
    assert '<!-- shared:' + name + ' -->' in root.joinpath(name + '/prompt.md').read_text(encoding='utf-8')
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True, cwd=tmp_path)


def _bytes(path: Path) -> bytes:
    """A file's bytes with line endings as git stores them.

    `core.autocrlf` checks text out as CRLF on Windows, and only for files git
    has written: one written since keeps LF. Both are the same file.
    """
    return path.read_bytes().replace(b"\r\n", b"\n")


AGENTS = ROOT / "wsnotifier" / "agents"
SKILL = ROOT / ".claude" / "skills" / "wakesurf-event-research"
RESULTS_SKILL = ROOT / ".claude" / "skills" / "wakesurf-results-research"
LIVE_SKILL = ROOT / ".claude" / "skills" / "wakesurf-livestream-check"
REVIEW_SKILL = ROOT / ".claude" / "skills" / "wakesurf-feed-review"


@pytest.mark.parametrize(
    "package, legacy",
    [
        (AGENTS / "dedupe" / "schema.json", ROOT / ".claude/skills/wakesurf-dedupe/reference/schema.json"),
        (AGENTS / "event_lane" / "schema.json", SKILL / "reference" / "findings-schema.json"),
        (AGENTS / "event_merge" / "schema.json", SKILL / "reference" / "merge-schema.json"),
        (AGENTS / "results_lane" / "schema.json", RESULTS_SKILL / "reference" / "findings-schema.json"),
        (AGENTS / "live_lane" / "schema.json", LIVE_SKILL / "reference" / "findings-schema.json"),
        (AGENTS / "feed_review" / "schema.json", REVIEW_SKILL / "reference" / "schema.json"),
    ],
)
def test_package_and_legacy_schema_are_identical(package, legacy):
    assert json.loads(package.read_text(encoding="utf-8")) == json.loads(legacy.read_text(encoding="utf-8"))
    assert _bytes(package) == _bytes(legacy)


def test_the_event_defs_match_across_lane_and_research_schemas():
    """`--json-schema` cannot follow an external `$ref`, so the lane schema inlines them."""
    lane = json.loads((AGENTS / "event_lane" / "schema.json").read_text(encoding="utf-8"))
    research = json.loads((AGENTS / "research" / "schema.json").read_text(encoding="utf-8"))
    assert lane["$defs"]["event"] == research["$defs"]["event"]
    assert lane["$defs"]["event_fields"] == research["$defs"]["event_fields"]


def test_the_live_lane_link_is_the_output_link_less_its_label():
    lane = json.loads((AGENTS / "live_lane" / "schema.json").read_text(encoding="utf-8"))
    output = json.loads((LIVE_SKILL / "reference" / "schema.json").read_text(encoding="utf-8"))
    link, out = lane["$defs"]["link"], output["$defs"]["link"]
    assert set(out["properties"]) - set(link["properties"]) == {"label"}
    assert set(lane["properties"]["stream_status"]["enum"]) | {"unreachable"} == set(
        output["$defs"]["check"]["properties"]["stream_status"]["enum"]
    )


def test_the_results_lane_defs_are_the_output_schema_defs():
    lane = json.loads((AGENTS / "results_lane" / "schema.json").read_text(encoding="utf-8"))
    output = json.loads((RESULTS_SKILL / "reference" / "schema.json").read_text(encoding="utf-8"))
    assert lane["$defs"] == output["$defs"]


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    "path, budget",
    [
        (AGENTS / "event_lane" / "prompt.md", 40),
        (AGENTS / "event_merge" / "prompt.md", 20),
        (SKILL / "SKILL.md", 50),
        (AGENTS / "results_lane" / "prompt.md", 30),
        (RESULTS_SKILL / "SKILL.md", 20),
        (AGENTS / "live_lane" / "prompt.md", 30),
        (LIVE_SKILL / "SKILL.md", 20),
        (AGENTS / "feed_review" / "prompt.md", 30),
        (REVIEW_SKILL / "SKILL.md", 40),
    ],
)
def test_the_research_briefs_stay_within_budget(path, budget):
    assert len(_lines(path)) <= budget


def _shared(path: Path, name: str) -> list[str]:
    lines = _lines(path)
    start = lines.index(f"<!-- shared:{name} -->")
    return lines[start : lines.index("<!-- /shared -->", start) + 1]


@pytest.mark.parametrize(
    "name, package, legacy",
    [
        ("event_lane", AGENTS / "event_lane" / "prompt.md", SKILL / "reference" / "collector-brief.md"),
        ("event_merge", AGENTS / "event_merge" / "prompt.md", SKILL / "SKILL.md"),
        ("results_lane", AGENTS / "results_lane" / "prompt.md", RESULTS_SKILL / "reference" / "collector-brief.md"),
        ("live_lane", AGENTS / "live_lane" / "prompt.md", LIVE_SKILL / "reference" / "collector-brief.md"),
        ("feed_review", AGENTS / "feed_review" / "prompt.md", REVIEW_SKILL / "SKILL.md"),
    ],
)
def test_the_shared_rule_blocks_are_identical(name, package, legacy):
    assert _shared(package, name) == _shared(legacy, name)


@pytest.mark.parametrize(
    "skill, name",
    [(SKILL, "event_lane"), (RESULTS_SKILL, "results_lane"), (LIVE_SKILL, "live_lane")],
)
def test_the_collector_brief_is_the_lane_block_and_a_short_header(skill, name):
    brief = skill / "reference" / "collector-brief.md"
    assert len(_lines(brief)) - len(_shared(brief, name)) <= 3
