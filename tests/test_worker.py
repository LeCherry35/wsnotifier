from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time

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
    return worker.WorkerState(tmp_path, digest, worker.load_schema())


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
    while state.active_job_id is not None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert state.active_job_id is None


def test_a_setup_failure_frees_the_slot(client, state, monkeypatch):
    def full_disk(directory):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(worker, "_child_env", full_disk)
    assert client.post("/jobs", json=_payload(), headers=AUTH).status_code == 202
    failed = _wait(client).json()
    assert (failed["state"], failed["failure"]) == ("failed", "worker_error")
    assert "No space left" in failed["agent"]["stderr"]
    assert state.active_job_id is None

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
