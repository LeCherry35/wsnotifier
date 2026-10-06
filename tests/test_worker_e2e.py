"""The real worker, the real `agent.invoke`, a stub `claude`: two lanes at once.

Nothing is faked inside the worker. The stub stands in for the CLI binary
only: it records its argv and stdin, waits until both lanes are running at the
same time, and prints a findings envelope. So this proves the slots, the
per-kind command and the subprocess plumbing together, with no token and no
network.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

from starlette.testclient import TestClient

from wsnotifier import worker

TOKEN = "e2e-token-with-enough-randomness"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

STUB = r'''
import json, os, sys, time
from pathlib import Path

seen = Path(sys.argv[1])
args = sys.argv[2:]
stdin = sys.stdin.read()
me = seen / f"{os.getpid()}.json"
me.write_text(json.dumps({"args": args, "stdin": stdin}), encoding="utf-8")
# Wait until the other lane has started too: proof both ran at once.
deadline = time.monotonic() + 10
while len(list(seen.glob("*.json"))) < 2 and time.monotonic() < deadline:
    time.sleep(0.05)
lane = json.loads(stdin)["assignment"].get("key", "?")
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "result": "done",
    "total_cost_usd": 0.01, "session_id": "s-" + lane,
    "structured_output": {
        "source": {"name": lane, "url": "https://example.org", "status": "ok"},
        "candidates": [],
        "report": {"comment": "", "suggested_sources": []},
    },
}))
'''


def _stub(tmp_path: Path) -> tuple[str, Path]:
    seen = tmp_path / "seen"
    seen.mkdir()
    script = tmp_path / "stub_claude.py"
    script.write_text(STUB, encoding="utf-8")
    if os.name == "nt":
        launcher = tmp_path / "claude.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" "{seen}" %*\n', encoding="utf-8")
    else:
        launcher = tmp_path / "claude"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "{seen}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    return str(launcher), seen


def _lane(job_id: str, key: str) -> dict:
    return {
        "job_id": job_id,
        "kind": "event_lane",
        "timeout_seconds": 60,
        "input": {
            "assignment": {"key": key, "search": True, "regions": ["Japan"]},
            "window": {"start": "2026-10-06", "end": "2026-11-03"},
            "covered": [],
        },
    }


def test_two_lanes_run_at_once_through_the_real_worker(tmp_path):
    claude_bin, seen = _stub(tmp_path)
    state = worker.WorkerState(
        tmp_path / "jobs",
        hashlib.sha256(TOKEN.encode()).hexdigest(),
        kinds=frozenset({"ping", "event_lane"}),
        slots=2,
        claude_bin=claude_bin,
    )
    with TestClient(worker.build_app(state)) as client:
        for job_id, key in (("lane-a", "a"), ("lane-b", "b")):
            assert client.post("/jobs", json=_lane(job_id, key), headers=AUTH).status_code == 202
        results = {}
        deadline = time.monotonic() + 30
        while len(results) < 2 and time.monotonic() < deadline:
            for job_id in ("lane-a", "lane-b"):
                job = client.get(f"/jobs/{job_id}", headers=AUTH).json()
                if job["state"] != "running":
                    results[job_id] = job
            time.sleep(0.05)

    assert {job_id: job["state"] for job_id, job in results.items()} == {
        "lane-a": "done",
        "lane-b": "done",
    }, results
    assert results["lane-a"]["result"]["source"]["name"] == "a"
    assert results["lane-b"]["agent"]["cost_usd"] == "0.01"

    calls = [json.loads(path.read_text(encoding="utf-8")) for path in seen.glob("*.json")]
    assert len(calls) == 2
    for call in calls:
        args = call["args"]
        assert args[args.index("--tools") + 1] == "WebFetch,WebSearch"
        assert "--model" not in args
        assert json.loads(call["stdin"])["window"]["end"] == "2026-11-03"
