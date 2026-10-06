"""Replay the research merge on an archived run, offline: no web, one merge call.

    python scripts/replay_merge.py tests/fixtures/research/<date>
    python scripts/replay_merge.py tests/fixtures/research/<date> --judgement merge.json

A fixture directory holds what one production run had in `/work`:

    findings/*.json        the lanes' files
    known-events.json      the known events
    registry.json          the registry
    window.json            {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"}
    research-output.json   optional: what that run ingested, to compare against

The merge brief (`wsnotifier/agents/event_merge/prompt.md`) gets the same input
the worker path sends - `{lanes, known, window}` - with no tools, and
`research_merge.assemble` turns its judgement into the contract. With
`--judgement` no model is called: an existing `merge.json` is assembled.

Prints new, changed and verified side by side with the archived output, and
the merge's cost. Costs one merge call, about $0.3, unless `--judgement`.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wsnotifier import agent, iwwf_owned, research_merge  # noqa: E402
from wsnotifier.worker import _base_command, cli_schema  # noqa: E402

AGENTS = ROOT / "wsnotifier" / "agents"


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def merge_input(fixture: Path) -> tuple[dict, list, list]:
    registry = _read(fixture / "registry.json")
    known = _read(fixture / "known-events.json")
    findings, failed = research_merge.load_findings(fixture / "findings", registry)
    trust = {
        research_merge.lane_key(n, e.get("name") or ""): e.get("trust")
        for n, e in enumerate(registry, start=1)
    }
    lanes = [
        {"key": key, "trust": trust.get(key), "status": "ok", "findings": found}
        for key, found in findings.items()
    ] + [
        {"key": key, "trust": trust.get(key), "status": "failed", "reason": why}
        for key, why in failed.items()
    ]
    owned = [k for k in known if not iwwf_owned.is_prefetched_url(k.get("source_url"))]
    window = _read(fixture / "window.json")
    return {"lanes": lanes, "known": owned, "window": window}, registry, known


def judge(payload: dict, model: str, claude_bin: str) -> tuple[dict, object]:
    schema = _read(AGENTS / "event_merge" / "schema.json")
    command = _base_command(model, claude_bin) + [
        "--append-system-prompt-file",
        str(AGENTS / "event_merge" / "prompt.md"),
        "--json-schema",
        cli_schema(schema),
    ]
    with tempfile.TemporaryDirectory(prefix="wsn-replay-") as cwd:
        result = agent.invoke(
            command, cwd=Path(cwd), timeout=900, stdin=json.dumps(payload, ensure_ascii=False)
        )
    if not result.ok:
        raise SystemExit(f"merge failed: {result.failure.summary if result.failure else result.exit_code}")
    answer = result.structured_output
    if answer is None:
        answer = json.loads(result.result_text or "null")
    return answer, result.cost_usd


def summary(payload: dict) -> dict:
    return {
        "new": sorted(f"{e['start_date']} {e['name']}" for e in payload["new_events"]),
        "changed": sorted(
            f"{c['id']}: {', '.join(sorted(set(c) - {'id'}))}" for c in payload["changed_events"]
        ),
        "verified": sorted(payload["verified_unchanged"]),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--judgement", type=Path, help="assemble this merge.json; call no model")
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--claude-bin", default="claude")
    args = parser.parse_args()

    payload, registry, known = merge_input(args.fixture)
    if args.judgement:
        judgement, cost = _read(args.judgement), None
    else:
        judgement, cost = judge(payload, args.model, args.claude_bin)
        (args.fixture / "merge.replay.json").write_text(
            json.dumps(judgement, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    findings, failed = research_merge.load_findings(args.fixture / "findings", registry)
    new = summary(research_merge.assemble(findings, judgement, known, registry=registry, failed=failed))

    old_path = args.fixture / "research-output.json"
    old = summary(_read(old_path)) if old_path.exists() else None
    for key in ("new", "changed", "verified"):
        print(f"== {key}")
        if old is not None and old[key] == new[key]:
            print("  same")
            continue
        if old is not None:
            for line in old[key]:
                print(f"  {'  ' if line in new[key] else '- '}{line}")
            for line in new[key]:
                if line not in old[key]:
                    print(f"  + {line}")
        else:
            for line in new[key]:
                print(f"  {line}")
    print(f"merge cost_usd={cost}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
