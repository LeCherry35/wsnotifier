from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from wsnotifier import agent, worker

TOKEN = "worker-token-with-enough-randomness"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _run(**overrides):
    fields = {
        "exit_code": 0,
        "duration_seconds": 1.0,
        "timed_out": False,
        "cost_usd": None,
        "result_text": None,
        "stderr": "",
        "is_error": False,
        "subtype": "success",
        "envelope": True,
        "structured_output": {"verdicts": []},
        "session_id": "session-1",
    }
    fields.update(overrides)
    return agent.AgentResult(**fields)


@pytest.fixture
def state(tmp_path):
    digest = hashlib.sha256(TOKEN.encode()).hexdigest()
    return worker.WorkerState(tmp_path, digest)


@pytest.fixture
def client(state):
    with TestClient(worker.build_app(state)) as value:
        yield value


def _payload(job_id="job-1", **overrides):
    payload = {
        "job_id": job_id,
        "kind": "dedupe",
        "model": "sonnet",
        "timeout_seconds": 60,
        "input": [],
    }
    payload.update(overrides)
    return payload


def _wait(client, job_id="job-1"):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        response = client.get(f"/jobs/{job_id}", headers=AUTH)
        if response.json()["state"] != "running":
            return response
        time.sleep(0.01)
    raise AssertionError("job did not finish")


def test_auth_and_health(client, monkeypatch):
    monkeypatch.setattr(worker.agent, "invoke", lambda *args, **kwargs: _run())
    assert client.get("/healthz").status_code == 200
    assert client.post("/jobs", json=_payload()).status_code == 401
    assert client.post("/jobs", json=_payload(), headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/jobs", json=_payload(), headers=AUTH).status_code == 202


def test_repeated_job_runs_once(client, monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return _run()

    monkeypatch.setattr(worker.agent, "invoke", fake)
    assert client.post("/jobs", json=_payload(), headers=AUTH).status_code == 202
    assert _wait(client).json()["state"] == "done"
    repeated = client.post("/jobs", json=_payload(), headers=AUTH)
    assert repeated.status_code == 200
    assert repeated.json()["state"] == "done"
    assert len(calls) == 1
    lost = client.post(
        "/jobs",
        json=_payload("unknown-job"),
        headers={**AUTH, "X-WSN-Job-Retry": "1"},
    )
    assert lost.status_code == 404
    assert lost.json()["error"] == "job_lost"


def test_busy_and_cancellation(client, state, monkeypatch):
    entered = threading.Event()

    def fake(*args, cancel_event, **kwargs):
        entered.set()
        cancel_event.wait(3)
        return _run(exit_code=-1, is_error=True)

    monkeypatch.setattr(worker.agent, "invoke", fake)
    assert client.post("/jobs", json=_payload(), headers=AUTH).status_code == 202
    assert entered.wait(1)
    assert client.post("/jobs", json=_payload("job-2"), headers=AUTH).status_code == 429
    cancelled = client.delete("/jobs/job-1", headers=AUTH)
    assert cancelled.json()["state"] == "cancelled"
    assert _wait(client).json()["state"] == "cancelled"
    deadline = time.monotonic() + 1
    while state.active and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not state.active


def test_a_setup_failure_frees_the_slot(client, state, monkeypatch):
    def full_disk(directory, *_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(worker, "_child_env", full_disk)
    assert client.post("/jobs", json=_payload(), headers=AUTH).status_code == 202
    failed = _wait(client).json()
    assert (failed["state"], failed["failure"]) == ("failed", "worker_error")
    assert "No space left" in failed["agent"]["stderr"]
    assert not state.active

    monkeypatch.undo()
    monkeypatch.setattr(worker.agent, "invoke", lambda *args, **kwargs: _run())
    assert client.post("/jobs", json=_payload("job-2"), headers=AUTH).status_code == 202
    assert _wait(client, "job-2").json()["state"] == "done"
    assert not state.tasks or all(task.done() for task in state.tasks)


def test_delete_finished_job_is_noop(client, monkeypatch):
    monkeypatch.setattr(worker.agent, "invoke", lambda *args, **kwargs: _run())
    client.post("/jobs", json=_payload(), headers=AUTH)
    assert _wait(client).json()["state"] == "done"
    assert client.delete("/jobs/job-1", headers=AUTH).json()["state"] == "done"


@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "unknown"},
        {"model": "--dangerous"},
        {"timeout_seconds": 0},
        {"input": "x" * (worker.MAX_INPUT_BYTES + 1)},
    ],
)
def test_invalid_jobs_get_400(client, changes):
    assert client.post("/jobs", json=_payload(**changes), headers=AUTH).status_code == 400


def test_command_schema_stdin_and_environment(client, monkeypatch):
    calls = []

    def fake(command, **kwargs):
        calls.append((command, kwargs))
        return _run()

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-secret")
    monkeypatch.setenv("WSN_WORKER_TOKEN_SHA256", "must-not-reach-child")
    monkeypatch.setattr(worker.agent, "invoke", fake)
    client.post("/jobs", json=_payload(input=[{"id": "c1"}]), headers=AUTH)
    assert _wait(client).json()["state"] == "done"
    command, kwargs = calls[0]
    schema_index = command.index("--json-schema") + 1
    passed = json.loads(command[schema_index])
    assert passed["title"] == "Wakesurf dedupe output"
    # The CLI refuses a schema naming the 2020-12 meta-schema.
    assert "$schema" not in passed
    assert command == [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--model",
        "sonnet",
        "--restricted",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--append-system-prompt-file",
        command[-3],
        "--json-schema",
        command[-1],
    ]
    assert json.loads(kwargs["stdin"]) == [{"id": "c1"}]
    assert kwargs["base_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-secret"
    assert kwargs["base_env"]["NO_PROXY"] == ""
    assert not any(name.startswith("WSN_") for name in kwargs["base_env"])


def test_invalid_output_gets_one_repair(client, monkeypatch):
    calls = []

    def fake(command, **kwargs):
        calls.append((command, kwargs))
        if len(calls) == 1:
            return _run(structured_output={"wrong": True})
        return _run(structured_output={"verdicts": [{"id": "c1", "same": True}]})

    monkeypatch.setattr(worker.agent, "invoke", fake)
    client.post("/jobs", json=_payload(), headers=AUTH)
    response = _wait(client)
    assert response.json()["state"] == "done"
    assert response.json()["result"]["verdicts"][0]["same"] is True
    assert len(calls) == 2
    assert "--resume" in calls[1][0]
    assert calls[1][0][calls[1][0].index("--tools") + 1] == ""


def test_result_and_log_limits_are_enforced(client, monkeypatch):
    monkeypatch.setattr(worker, "MAX_RESULT_BYTES", 20)
    monkeypatch.setattr(worker, "MAX_LOG_BYTES", 64)

    def fake(*args, log_path, **kwargs):
        log_path.write_text("x" * 200, encoding="utf-8")
        return _run(structured_output={"verdicts": [{"id": "c1", "same": True}]})

    monkeypatch.setattr(worker.agent, "invoke", fake)
    client.post("/jobs", json=_payload(), headers=AUTH)
    response = _wait(client)
    assert response.json()["state"] == "failed"
    assert response.json()["failure"] == "result_too_large"
    log = client.get("/jobs/job-1/log", headers=AUTH)
    assert log.status_code == 200
    assert len(log.content) <= 64


def test_second_invalid_output_fails(client, monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append(None)
        return _run(structured_output={"wrong": True})

    monkeypatch.setattr(worker.agent, "invoke", fake)
    client.post("/jobs", json=_payload(), headers=AUTH)
    response = _wait(client)
    assert response.json()["state"] == "failed"
    assert response.json()["failure"] == "invalid_output"
    assert len(calls) == 2


def test_cancellable_invoke_terminates_the_process(tmp_path):
    cancelled = threading.Event()
    finished = threading.Event()
    result = []

    def run():
        result.append(
            agent.invoke(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=tmp_path,
                timeout=60,
                cancel_event=cancelled,
            )
        )
        finished.set()

    thread = threading.Thread(target=run)
    thread.start()
    time.sleep(0.1)
    cancelled.set()
    assert finished.wait(5)
    thread.join()
    assert result[0].exit_code != 0


def test_envelope_reads_structured_output_and_session_id():
    envelope = agent._parse_envelope(
        json.dumps(
            {
                "result": "text",
                "structured_output": {"verdicts": []},
                "session_id": "session-7",
            }
        )
    )
    assert envelope.structured_output == {"verdicts": []}
    assert envelope.session_id == "session-7"


def test_invoke_passes_stdin_and_exact_base_environment(tmp_path, monkeypatch):
    captured = {}

    def fake_run(*args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(args[0], 0, '{"result":"ok"}', "")

    monkeypatch.setattr(agent.subprocess, "run", fake_run)
    result = agent.invoke(
        ["claude"],
        cwd=tmp_path,
        timeout=10,
        stdin="input-json",
        base_env={"ONLY": "this", "ANTHROPIC_API_KEY": "removed"},
    )
    assert result.ok
    assert captured["input"] == "input-json"
    assert captured["env"] == {"ONLY": "this"}


# --- slots, kinds and per-kind commands -----------------------------------

DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
LANE_INPUT = {"assignment": {"search": True, "regions": ["Japan"]}, "window": {}, "covered": []}
MERGE_INPUT = {"lanes": [], "known": [], "window": {}}


def _client_for(tmp_path, **options):
    return TestClient(worker.build_app(worker.WorkerState(tmp_path, DIGEST, **options)))


def test_two_slots_run_two_jobs_and_refuse_a_third(tmp_path, monkeypatch):
    release = threading.Event()
    entered = threading.Semaphore(0)

    def fake(*args, **kwargs):
        entered.release()
        release.wait(3)
        return _run(structured_output={"source": {}, "candidates": []})

    monkeypatch.setattr(worker.agent, "invoke", fake)
    with _client_for(tmp_path, kinds=frozenset({"ping", "event_lane"}), slots=2) as client:
        for job_id in ("lane-1", "lane-2"):
            response = client.post(
                "/jobs", json=_payload(job_id, kind="event_lane", input=LANE_INPUT), headers=AUTH
            )
            assert response.status_code == 202
        assert entered.acquire(timeout=1) and entered.acquire(timeout=1)
        assert client.get("/healthz").json() == {
            "ok": True, "active": 2, "slots": 2, "kinds": ["event_lane", "ping"],
        }
        third = client.post("/jobs", json=_payload("lane-3", kind="event_lane", input=LANE_INPUT), headers=AUTH)
        assert third.status_code == 429
        release.set()
        _wait(client, "lane-1")
        _wait(client, "lane-2")
        again = client.post("/jobs", json=_payload("lane-3", kind="event_lane", input=LANE_INPUT), headers=AUTH)
        assert again.status_code == 202


def test_a_kind_this_container_is_not_for_is_refused(tmp_path):
    with _client_for(tmp_path, kinds=frozenset({"ping", "event_lane"})) as client:
        refused = client.post("/jobs", json=_payload(), headers=AUTH)
        assert refused.status_code == 400
        assert refused.json()["error"] == "unknown kind"
    assert not any(tmp_path.iterdir())


@pytest.mark.parametrize(
    "raw",
    ["event_lane,event_merge", "event_lane,dedupe", "results_lane,event_merge", "ping,teleport", " , "],
)
def test_a_bad_kind_list_stops_startup(raw):
    with pytest.raises(worker.ConfigError):
        worker.check_kinds(frozenset(p.strip() for p in raw.split(",") if p.strip()))


def test_unset_kinds_are_the_pilots():
    assert worker.parse_kinds(None) == {"dedupe", "ping"}
    assert worker.parse_kinds("ping, event_lane") == {"ping", "event_lane"}


def test_the_enrichment_takes_a_list_and_runs_with_no_tools(tmp_path, monkeypatch):
    answer = {"a": {"name_en": None, "city": "Rome", "timezone": "Europe/Rome", "towboats": []}}
    calls = []

    def fake(command, **kwargs):
        calls.append(command)
        return _run(structured_output=answer)

    monkeypatch.setattr(worker.agent, "invoke", fake)
    body = _payload(kind="prefetch_enrich", input=[{"key": "a"}])
    del body["model"]
    with _client_for(tmp_path, kinds=frozenset({"ping", "dedupe", "prefetch_enrich"})) as client:
        refused = client.post("/jobs", json=_payload("job-2", kind="prefetch_enrich", input={}), headers=AUTH)
        assert refused.json()["error"] == "prefetch_enrich input must be a list"
        client.post("/jobs", json=body, headers=AUTH)
        assert _wait(client).json()["result"] == answer

    (command,) = calls
    assert command[command.index("--tools") + 1] == "" and "--allowedTools" not in command
    assert command[command.index("--model") + 1] == "haiku"


def test_the_live_lane_runs_haiku_with_no_tools_and_takes_its_three_keys():
    spec = worker.KIND_SPECS["live_lane"]
    assert (spec.tools, spec.model) == ("", "haiku")
    assert spec.check_input({"event": {}, "channels": [], "search": []}) is None
    assert spec.check_input([]) is not None
    assert spec.check_input({"event": {}}) is not None
    # It is handed stored data, so it may never share a container with a web kind.
    assert "live_lane" in worker.DATA_KINDS


def test_the_feed_review_runs_sonnet_with_no_tools_on_its_feed():
    spec = worker.KIND_SPECS["feed_review"]
    assert (spec.tools, spec.model) == ("", "sonnet")
    feed = {"today": "2026-10-08", "since": "x", "source": "t.me", "posts": [], "checks": None}
    assert spec.check_input(feed) is None
    assert spec.check_input({k: v for k, v in feed.items() if k != "checks"}) is not None
    # It is handed stored events, so it may never share a container with a web kind.
    assert "feed_review" in worker.DATA_KINDS
    with pytest.raises(worker.ConfigError):
        worker.check_kinds(frozenset({"feed_review", "event_lane"}))


MCP = worker.McpTarget("http://mcp:8000/mcp", "mcp-secret-token")
AUDIT_INPUT = {"sportsman_id": 7, "today": "2026-10-19"}
AUDIT_ANSWER = {"bio": "A rider.", "similar": None, "issues": [], "rows_read": 3, "comment": "read 3 rows"}


def test_the_audit_reads_wsdb_and_nothing_else(tmp_path, monkeypatch):
    calls = []

    def fake(command, **kwargs):
        config = Path(command[command.index("--mcp-config") + 1])
        calls.append((command, kwargs, json.loads(config.read_text(encoding="utf-8"))))
        return _run(structured_output=AUDIT_ANSWER)

    def repair(command, **kwargs):
        # The repair turn fixes its answer with no tools: an empty MCP config.
        assert command[command.index("--mcp-config") + 1] == worker.EMPTY_MCP_CONFIG
        return _run(structured_output=AUDIT_ANSWER)

    monkeypatch.setattr(worker.agent, "invoke", fake)
    body = _payload(kind="wsdb_audit", input=AUDIT_INPUT)
    with _client_for(tmp_path, kinds=frozenset({"ping", "wsdb_audit"}), mcp=MCP) as client:
        client.post("/jobs", json=body, headers=AUTH)
        done = _wait(client).json()
    assert (done["state"], done["result"]) == ("done", AUDIT_ANSWER)

    command, kwargs, config = calls[0]
    assert len(calls) == 1
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--allowedTools") + 1] == "mcp__wsdb"
    assert "--strict-mcp-config" in command
    # The token reaches the CLI in a file, never on the command line.
    assert not any("mcp-secret-token" in part for part in command)
    server = config["mcpServers"]["wsdb"]
    assert (server["type"], server["url"]) == ("http", "http://mcp:8000/mcp")
    assert server["headers"] == {"Authorization": "Bearer mcp-secret-token"}
    # Direct to the server; the model calls still take the proxy.
    assert kwargs["base_env"]["NO_PROXY"] == "mcp"
    assert json.loads(kwargs["stdin"]) == AUDIT_INPUT

    # An answer off the schema gets the usual repair turn, without wsdb.
    answers = iter([_run(structured_output={"bio": "x"}), None])

    def first_then_repair(command, **kwargs):
        run = next(answers)
        return run if run is not None else repair(command, **kwargs)

    monkeypatch.setattr(worker.agent, "invoke", first_then_repair)
    with _client_for(tmp_path / "again", kinds=frozenset({"ping", "wsdb_audit"}), mcp=MCP) as client:
        client.post("/jobs", json=body, headers=AUTH)
        assert _wait(client).json()["result"] == AUDIT_ANSWER


def test_no_other_kind_gets_an_mcp_server(tmp_path):
    for kind, spec in worker.KIND_SPECS.items():
        if not spec.mcp:
            command = worker.kind_command(kind, None, "claude", None, None)
            assert command[command.index("--mcp-config") + 1] == worker.EMPTY_MCP_CONFIG
            assert "mcp__wsdb" not in ",".join(command)
            with pytest.raises(ValueError):
                worker.kind_command(kind, None, "claude", None, None, tmp_path / "mcp.json")
    with pytest.raises(ValueError):
        worker.kind_command("wsdb_audit", None, "claude", None, None)
    assert [kind for kind, spec in worker.KIND_SPECS.items() if spec.mcp] == ["wsdb_audit"]
    # It reads stored data, so it may never share a container with a web kind.
    assert "wsdb_audit" in worker.DATA_KINDS


def test_the_child_env_proxies_everything_but_wsdb(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert worker._child_env(tmp_path / "a")["NO_PROXY"] == ""
    assert worker._child_env(tmp_path / "b", "mcp")["NO_PROXY"] == "mcp"


def test_the_audit_kind_needs_its_target(tmp_path, monkeypatch):
    monkeypatch.delenv("WSN_WORKER_MCP_URL", raising=False)
    monkeypatch.delenv("WSN_WORKER_MCP_TOKEN", raising=False)
    assert worker.resolve_mcp(frozenset({"dedupe", "ping"})) is None
    with pytest.raises(worker.ConfigError, match="WSN_WORKER_MCP_URL, WSN_WORKER_MCP_TOKEN"):
        worker.resolve_mcp(frozenset({"wsdb_audit"}))
    with pytest.raises(worker.ConfigError, match="not an http"):
        worker.resolve_mcp(frozenset({"wsdb_audit"}), url="mcp:8000", token="t")
    target = worker.resolve_mcp(frozenset({"wsdb_audit"}), url=" http://mcp:8000/mcp ", token="t")
    assert (target.url, target.host) == ("http://mcp:8000/mcp", "mcp")
    with pytest.raises(worker.ConfigError):
        worker.WorkerState(tmp_path, DIGEST, kinds=frozenset({"wsdb_audit"}))


def test_the_mcp_config_file_is_private(tmp_path):
    path = worker.write_mcp_config(tmp_path, MCP)
    assert json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["wsdb"]["url"] == MCP.url
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_a_lane_gets_the_web_tools_and_no_model(tmp_path, monkeypatch):
    calls = []

    def fake(command, **kwargs):
        calls.append((command, kwargs))
        return _run(structured_output={"wrong": True})

    monkeypatch.setattr(worker.agent, "invoke", fake)
    body = _payload(kind="event_lane", input=LANE_INPUT)
    del body["model"]
    with _client_for(tmp_path, kinds=frozenset({"ping", "event_lane"})) as client:
        client.post("/jobs", json=body, headers=AUTH)
        assert _wait(client).json()["failure"] == "invalid_output"

    command, kwargs = calls[0]
    assert "--model" not in command
    assert command[command.index("--tools") + 1] == "WebFetch,WebSearch"
    assert command[command.index("--allowedTools") + 1] == "WebFetch,WebSearch"
    assert "--restricted" in command and "--strict-mcp-config" in command
    assert "event_lane" in command[command.index("--append-system-prompt-file") + 1]
    assert json.loads(kwargs["stdin"]) == LANE_INPUT
    # The repair turn has no tools: it fixes its answer, it does not fetch.
    repair = calls[1][0]
    assert repair[repair.index("--tools") + 1] == "" and "--allowedTools" not in repair


def test_no_model_named_passes_no_model(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(worker.agent, "invoke", lambda command, **kw: calls.append(command) or _run(structured_output={"groups": [], "comment": ""}))
    with _client_for(tmp_path, kinds=frozenset({"ping", "event_merge"})) as client:
        body = _payload(kind="event_merge", input=MERGE_INPUT)
        del body["model"]
        client.post("/jobs", json=body, headers=AUTH)
        assert _wait(client).json()["state"] == "done"
    assert "--model" not in calls[0]
    assert calls[0][calls[0].index("--tools") + 1] == "" and "--allowedTools" not in calls[0]


def test_dedupe_keeps_sonnet_when_none_is_named(client, monkeypatch):
    calls = []
    monkeypatch.setattr(worker.agent, "invoke", lambda command, **kw: calls.append(command) or _run())
    body = _payload()
    del body["model"]
    client.post("/jobs", json=body, headers=AUTH)
    _wait(client)
    assert calls[0][calls[0].index("--model") + 1] == "sonnet"


@pytest.mark.parametrize(
    "kind, job_input",
    [
        ("event_lane", {**LANE_INPUT, "covered": ["x" * 300_000]}),
        ("event_merge", {**MERGE_INPUT, "known": ["x" * 1_000_001]}),
    ],
)
def test_an_oversized_input_is_refused(tmp_path, kind, job_input):
    with _client_for(tmp_path, kinds=frozenset({kind})) as client:
        refused = client.post("/jobs", json=_payload(kind=kind, input=job_input), headers=AUTH)
    assert refused.status_code == 400
    assert refused.json()["error"] in ("input_too_large", "request too large")


def test_a_lane_input_without_its_keys_is_refused(tmp_path):
    with _client_for(tmp_path, kinds=frozenset({"event_lane"})) as client:
        refused = client.post("/jobs", json=_payload(kind="event_lane", input={"window": {}}), headers=AUTH)
    assert refused.status_code == 400
    assert "assignment" in refused.json()["error"]


# --- the schema the CLI is handed -----------------------------------------

from jsonschema import Draft7Validator, Draft202012Validator  # noqa: E402

from wsnotifier.agents import load_schema as load_kind_schema  # noqa: E402

LATER_KEYWORDS = ("prefixItems", "unevaluatedProperties", "$schema")


def _event(**overrides):
    from wsnotifier.models import Event

    record = {name: None for name in Event.SCHEMA_FIELDS}
    record |= {
        "name": "Lake Cup", "level": "local", "start_date": "2026-11-01",
        "date_confidence": "announced", "country": "Italy", "city": "Como",
        "categories": [], "towboats": [], "source_url": "https://lake.example/cup",
        "wakesurf_only": True,
    }
    return record | overrides


def _findings(*candidates):
    return {
        "source": {"name": "x", "url": None, "status": "ok"},
        "candidates": list(candidates),
        "report": {"comment": "", "suggested_sources": []},
    }


@pytest.mark.parametrize(
    "kind",
    [
        "dedupe", "event_lane", "event_merge", "feed_review", "live_lane", "prefetch_enrich",
        "results_lane", "wsdb_audit",
    ],
)
def test_the_cli_copy_has_no_keyword_the_cli_refuses(kind):
    text = worker.cli_schema(load_kind_schema(kind))
    assert not [keyword for keyword in LATER_KEYWORDS if f'"{keyword}"' in text]
    # The CLI checks it as draft-07, and the API checks the same copy against
    # the draft 2020-12 meta-schema (run 78: a draft-07 tuple got HTTP 400).
    Draft7Validator.check_schema(json.loads(text))
    Draft202012Validator.check_schema(json.loads(text))


@pytest.mark.parametrize(
    "kind, answer",
    [
        ("event_lane", _findings(_event())),
        ("event_lane", _findings(_event(colour="red"))),
        ("event_lane", _findings(_event(city=None, venue=None))),
        ("event_lane", _findings({k: v for k, v in _event().items() if k != "notes"})),
        ("event_merge", {"groups": [{"members": [["search", 0]], "match": None}], "comment": ""}),
        ("event_merge", {"groups": [{"members": [["search", 0, 1]], "match": None}], "comment": ""}),
        ("event_merge", {"groups": [{"members": [["search"]], "match": None}], "comment": ""}),
    ],
)
def test_the_cli_copy_says_what_the_schema_says(kind, answer):
    schema = load_kind_schema(kind)
    full = Draft202012Validator(schema).is_valid(answer)
    copy = Draft7Validator(json.loads(worker.cli_schema(schema))).is_valid(answer)
    assert copy == full


def test_the_cli_copy_of_a_pair_is_looser_and_the_worker_catches_the_rest():
    """[index, key] passes the copy (order is not checked there), never the worker."""
    schema = load_kind_schema("event_merge")
    swapped = {"groups": [{"members": [[0, "search"]], "match": None}], "comment": ""}
    assert Draft7Validator(json.loads(worker.cli_schema(schema))).is_valid(swapped)
    assert not Draft202012Validator(schema).is_valid(swapped)
