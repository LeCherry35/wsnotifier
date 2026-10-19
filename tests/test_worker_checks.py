"""The operator checks for the worker container (wsnotifier/worker_checks.py).

The real runs - against the pinned CLI and inside compose - are in
docs/workers.md (Checks); these pin the judging."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from wsnotifier import worker, worker_checks


def _init(**overrides) -> str:
    event = {
        "type": "system",
        "subtype": "init",
        "tools": ["StructuredOutput"],
        "mcp_servers": [],
        "claude_code_version": "2.1.289",
    }
    event.update(overrides)
    return json.dumps(event)


def test_the_init_event_is_found_among_other_lines():
    lines = ["not json", json.dumps({"type": "system", "subtype": "hook"}), _init(), _init(tools=["Bash"])]
    assert worker_checks.init_event(lines)["tools"] == ["StructuredOutput"]
    assert worker_checks.init_event(["{}", "nope"]) is None


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({}, None),
        ({"tools": []}, None),
        ({"tools": ["StructuredOutput", "Bash"]}, "Bash"),
        ({"tools": ["WebFetch"]}, "WebFetch"),
        ({"mcp_servers": [{"name": "wsdb", "status": "connected"}]}, "MCP"),
        ({"tools": None}, "no tools list"),
    ],
)
def test_judge_tools(overrides, problem):
    problems = worker_checks.judge_tools(json.loads(_init(**overrides)))
    if problem is None:
        assert problems == []
    else:
        assert any(problem in item for item in problems)


def test_the_checked_command_is_the_workers_own(tmp_path):
    prompt = tmp_path / "prompt.md"
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}
    command = worker_checks.tools_command("claude", prompt, schema)

    assert command[command.index("--output-format") + 1 : command.index("--output-format") + 3] == [
        "stream-json",
        "--verbose",
    ]
    assert command[command.index("--tools") + 1] == ""
    assert "--restricted" in command and "--strict-mcp-config" in command
    passed = json.loads(command[command.index("--json-schema") + 1])
    assert passed == {"type": "object"}


def test_the_child_environment_is_an_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth")
    monkeypatch.setenv("WSN_WORKER_TOKEN_SHA256", "secret-hash")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    env = worker._child_env(tmp_path)

    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth"
    assert Path(env["HOME"]).is_relative_to(tmp_path)
    assert Path(env["CLAUDE_CONFIG_DIR"]).is_relative_to(tmp_path)
    assert "DATABASE_URL" not in env
    assert not any(name.startswith("WSN_") for name in env)


# --- network ------------------------------------------------------------------


@pytest.fixture
def proxy():
    """A CONNECT proxy that tunnels to nothing: 200 for one host, 403 for the rest."""

    class Handler(BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            self.send_response(200 if self.path == "api.anthropic.com:443" else 403)
            self.end_headers()
            self.close_connection = True

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield ("127.0.0.1", server.server_address[1])
    server.shutdown()
    server.server_close()


def test_connect_via_proxy_tells_a_tunnel_from_a_refusal(proxy):
    opened, detail = worker_checks.connect_via_proxy(proxy, "api.anthropic.com")
    assert opened and "200" in detail
    opened, detail = worker_checks.connect_via_proxy(proxy, "example.com")
    assert not opened and "403" in detail


def test_proxy_address(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://anthropic-egress:4750")
    assert worker_checks.proxy_address() == ("anthropic-egress", 4750)
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.delenv("https_proxy", raising=False)
    assert worker_checks.proxy_address() is None


def _network(monkeypatch, *, allowed, direct_open, db_resolves):
    monkeypatch.setenv("HTTPS_PROXY", "http://anthropic-egress:4750")
    return worker_checks.check_network(
        via_proxy=lambda proxy, host: (host in allowed, "fake"),
        direct=lambda host, port: (direct_open, "fake"),
        resolve=lambda host: (db_resolves, "fake"),
    )


def test_the_isolated_container_passes(monkeypatch):
    checks = _network(
        monkeypatch,
        allowed={"api.anthropic.com", "platform.claude.com"},
        direct_open=False,
        db_resolves=False,
    )
    assert worker_checks.report(checks) == 0
    assert len(checks) == 6


@pytest.mark.parametrize(
    ("changes", "failing"),
    [
        ({"allowed": {"api.anthropic.com", "platform.claude.com", "example.com"}}, "example.com refused"),
        ({"allowed": {"platform.claude.com"}}, "api.anthropic.com allowed"),
        ({"direct_open": True}, "blocked"),
        ({"db_resolves": True}, "db unresolvable"),
    ],
)
def test_each_hole_fails_the_check(monkeypatch, changes, failing):
    settings = dict(
        allowed={"api.anthropic.com", "platform.claude.com"}, direct_open=False, db_resolves=False
    )
    settings.update(changes)
    checks = _network(monkeypatch, **settings)
    assert worker_checks.report(checks) == 1
    assert any(failing in name for name, ok, _ in checks if not ok)


# --- the research kinds ---------------------------------------------------

LANE_TOOLS = worker_checks.KIND_TOOLS["event_lane"]


@pytest.mark.parametrize(
    ("tools", "problem"),
    [
        (["WebFetch", "WebSearch", "StructuredOutput"], None),
        (["WebFetch", "StructuredOutput"], "missing"),
        (["WebFetch", "WebSearch", "StructuredOutput", "Bash"], "Bash"),
    ],
)
def test_a_lane_needs_exactly_the_web_tools(tools, problem):
    problems = worker_checks.judge_tools(json.loads(_init(tools=tools)), LANE_TOOLS)
    if problem is None:
        assert problems == []
    else:
        assert any(problem in item for item in problems)


def test_the_merge_has_no_web():
    problems = worker_checks.judge_tools(
        json.loads(_init(tools=["WebFetch", "StructuredOutput"])),
        worker_checks.KIND_TOOLS["event_merge"],
    )
    assert any("WebFetch" in item for item in problems)


def test_every_worker_kind_has_its_tools_listed():
    from wsnotifier import worker

    assert set(worker_checks.KIND_TOOLS) == set(worker.KIND_SPECS) - {"ping"}
    for kind, spec in worker.KIND_SPECS.items():
        if kind != "ping":
            expected = set(filter(None, spec.tools.split(",")))
            if spec.mcp:
                expected |= worker_checks.WSDB_TOOLS
            assert worker_checks.KIND_TOOLS[kind] - {"StructuredOutput"} == expected


def test_the_wsdb_tools_are_the_servers_own():
    from wsnotifier.mcp_tools import SPECS

    assert len(worker_checks.WSDB_TOOLS) == 2 * len(SPECS) == 20
    assert "mcp__wsdb__sportsmen_get" in worker_checks.WSDB_TOOLS


WSDB = [{"name": "wsdb", "status": "connected"}]


@pytest.mark.parametrize(
    ("servers", "mcp", "ok"),
    [
        ([], False, True),
        (WSDB, False, False),
        (WSDB, True, True),
        ([], True, False),
        ([{"name": "wsdb", "status": "failed"}], True, False),
        (WSDB + [{"name": "other", "status": "connected"}], True, False),
    ],
)
def test_only_the_audit_may_load_wsdb(servers, mcp, ok):
    tools = sorted(worker_checks.KIND_TOOLS["wsdb_audit"] if mcp else {"StructuredOutput"})
    init = json.loads(_init(tools=tools, mcp_servers=servers))
    allowed = worker_checks.KIND_TOOLS["wsdb_audit"] if mcp else worker_checks.ALLOWED_TOOLS
    assert (worker_checks.judge_tools(init, allowed, mcp=mcp) == []) is ok


def test_the_audit_may_not_have_a_built_in():
    tools = sorted(worker_checks.KIND_TOOLS["wsdb_audit"] | {"Bash"})
    init = json.loads(_init(tools=tools, mcp_servers=WSDB))
    problems = worker_checks.judge_tools(init, worker_checks.KIND_TOOLS["wsdb_audit"], mcp=True)
    assert any("Bash" in item for item in problems)


def test_the_network_check_expects_the_wsdb_route(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://anthropic-egress:4750")
    monkeypatch.setenv("WSN_WORKER_MCP_URL", "http://mcp:8000/mcp")
    tried = []

    def direct(host, port):
        tried.append((host, port))
        return (host == "mcp"), "x"

    checks = worker_checks.check_network(
        via_proxy=lambda proxy, host: (host != "example.com", "x"),
        direct=direct,
        resolve=lambda host: (False, "x"),
    )
    assert ("mcp", 8000) in tried
    assert all(ok for _, ok, _ in checks)


def test_the_lane_command_is_the_workers_own(tmp_path):
    command = worker_checks.tools_command("claude", tmp_path / "p.md", {"type": "object"}, kind="event_lane")
    assert command[command.index("--tools") + 1] == "WebFetch,WebSearch"
    assert "stream-json" in command


def _web(monkeypatch, *, allowed, direct_open=False, resolvable=()):
    monkeypatch.setenv("HTTPS_PROXY", "http://web-egress:4750")
    return worker_checks.check_web_network(
        via_proxy=lambda proxy, host, port: (host in allowed, "fake"),
        direct=lambda host, port: (direct_open, "fake"),
        resolve=lambda host: (host in resolvable, "fake"),
    )


def test_the_web_container_passes(monkeypatch):
    checks = _web(monkeypatch, allowed={"api.anthropic.com", "example.com"})
    assert worker_checks.report(checks) == 0
    assert len(checks) == 2 + len(worker_checks.WEB_REFUSED) + 3


@pytest.mark.parametrize(
    ("changes", "failing"),
    [
        ({"allowed": {"api.anthropic.com"}}, "example.com allowed"),
        ({"allowed": {"api.anthropic.com", "example.com", "169.254.169.254"}}, "169.254.169.254:80 refused"),
        ({"allowed": {"api.anthropic.com", "example.com", "127.0.0.1.nip.io"}}, "nip.io:443 refused"),
        ({"allowed": {"api.anthropic.com", "example.com", "db"}}, "db:5432 refused"),
        ({"direct_open": True}, "blocked"),
        ({"resolvable": ("agent-no-web",)}, "agent-no-web unresolvable"),
    ],
)
def test_each_web_hole_fails_the_check(monkeypatch, changes, failing):
    settings = dict(allowed={"api.anthropic.com", "example.com"})
    settings.update(changes)
    checks = _web(monkeypatch, **settings)
    assert worker_checks.report(checks) == 1
    assert any(failing in name for name, ok, _ in checks if not ok)
