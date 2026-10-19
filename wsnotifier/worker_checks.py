"""Operator checks for the agent worker container (docs/workers.md, Checks).
Run inside it:

    docker compose exec agent-no-web python -m wsnotifier.worker_checks tools
    docker compose exec agent-no-web python -m wsnotifier.worker_checks network
    docker compose exec agent-no-web python -m wsnotifier.worker_checks tools --kind event_merge
    docker compose exec agent-web python -m wsnotifier.worker_checks tools --kind event_lane
    docker compose exec agent-web python -m wsnotifier.worker_checks network --web

`tools` asks the pinned CLI itself what the model is given: it starts the
worker's exact dedupe command and reads the `system/init` event, which arrives
before any model call, then kills it - no paid call, no network needed
(`--kind wsdb_audit` needs the `mcp` container: the CLI connects to it first). Rerun
it after every CLI version bump; the CLI's own report is what the "no tools"
claim rests on, not its documentation.

`network` probes the container's way out: Anthropic through the proxy, and
nothing else - not another host through it, not the internet around it, not
the database, not the cloud metadata address. `network --web` is agent-web's:
the public web through smokescreen, and through it no private, metadata or
loopback address, whatever name points there; around it, nothing at all.

Each prints one line per check and exits 1 if any failed.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from wsnotifier import agent, worker
from wsnotifier.agents import agent_resources

#: Tools the model may be handed. `--json-schema` is delivered as one synthetic
#: tool the model answers through; anything else means `--tools ""` or
#: `--restricted` stopped meaning what the worker relies on.
ALLOWED_TOOLS = frozenset({"StructuredOutput"})

#: The wsdb server's tools as an `mcp` kind sees them: a list and a get per
#: table (wsnotifier/mcp_server.py), every one a read.
WSDB_TOOLS = frozenset(
    f"mcp__{worker.MCP_SERVER_NAME}__{table}_{verb}"
    for table in worker.WSDB_TABLES
    for verb in ("list", "get")
)

#: Each kind's tools, exactly. A lane missing WebFetch is as wrong as a merge
#: that has it: the first finds nothing, the second reads the web.
KIND_TOOLS = {
    "dedupe": ALLOWED_TOOLS,
    "event_merge": ALLOWED_TOOLS,
    "prefetch_enrich": ALLOWED_TOOLS,
    "live_lane": ALLOWED_TOOLS,
    "feed_review": ALLOWED_TOOLS,
    "event_lane": frozenset({"WebFetch", "WebSearch", "StructuredOutput"}),
    "results_lane": frozenset({"WebFetch", "WebSearch", "StructuredOutput"}),
    "wsdb_audit": ALLOWED_TOOLS | WSDB_TOOLS,
}
INIT_TIMEOUT_SECONDS = 60
CONNECT_TIMEOUT_SECONDS = 5

Check = tuple[str, bool, str]


# --- tools -------------------------------------------------------------------


def init_event(lines: Iterable[str]) -> dict[str, Any] | None:
    """The first `system/init` event in a stream-json transcript, if any."""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init":
            return event
    return None


def judge_tools(
    init: dict[str, Any], allowed: frozenset[str] = ALLOWED_TOOLS, mcp: bool = False
) -> list[str]:
    """What is wrong with the surface `init` reports. Empty is a pass.

    Anything beyond `allowed` fails, and so does anything in it that is
    missing, apart from the schema's own `StructuredOutput`. With `mcp` the
    one server must be wsdb, connected; without it there must be none.
    """
    problems = []
    tools = init.get("tools")
    if not isinstance(tools, list):
        problems.append(f"no tools list in the init event: {tools!r}")
    else:
        have = set(map(str, tools))
        extra = sorted(have - allowed)
        if extra:
            problems.append(f"tools beyond {sorted(allowed)}: {extra}")
        missing = sorted(allowed - have - ALLOWED_TOOLS)
        if missing:
            problems.append(f"tools missing: {missing}")
    servers = init.get("mcp_servers")
    if not mcp:
        if servers != []:
            problems.append(f"MCP servers loaded: {servers!r}")
    elif not (
        isinstance(servers, list)
        and len(servers) == 1
        and isinstance(servers[0], dict)
        and servers[0].get("name") == worker.MCP_SERVER_NAME
        and servers[0].get("status") == "connected"
    ):
        problems.append(f"expected {worker.MCP_SERVER_NAME} alone and connected: {servers!r}")
    return problems


def tools_command(
    claude_bin: str,
    prompt_path: Path,
    schema: dict[str, Any],
    model: str = "haiku",
    kind: str = "dedupe",
    mcp_config: Path | None = None,
) -> list[str]:
    """The worker's command for `kind`, streaming so the init event can be read."""
    command = worker.kind_command(kind, model, claude_bin, prompt_path, schema, mcp_config)
    at = command.index("--output-format")
    command[at + 1 : at + 2] = ["stream-json", "--verbose"]
    return command


def check_tools(claude_bin: str, kind: str = "dedupe") -> list[Check]:
    # The worker's own job setup: a fresh directory and the allowlisted
    # environment, so the CLI sees exactly what a job's CLI sees.
    with tempfile.TemporaryDirectory(prefix="wsn-tools-check-") as root, agent_resources(kind) as (
        prompt_path,
        _,
        schema,
    ):
        directory = Path(root)
        mcp = worker.KIND_SPECS[kind].mcp
        mcp_config = None
        no_proxy = ""
        if mcp:
            # The container's own target, as a job of this kind would get it.
            # The CLI connects to the server before its init event, which is
            # how this sees `connected`; still no model call.
            try:
                target = worker.resolve_mcp(frozenset({kind}))
            except worker.ConfigError as exc:
                return [(f"tools ({kind}): MCP target", False, str(exc))]
            assert target is not None
            mcp_config = worker.write_mcp_config(directory, target)
            no_proxy = target.host
        env = worker._child_env(directory, no_proxy)
        command = tools_command(claude_bin, prompt_path, schema, kind=kind, mcp_config=mcp_config)
        init, stderr = _read_init(command, directory, env)
    if init is None:
        return [("tools: init event", False, f"none within {INIT_TIMEOUT_SECONDS}s; stderr: {stderr[:300]}")]
    version = init.get("claude_code_version", "?")
    problems = judge_tools(init, KIND_TOOLS[kind], mcp=mcp)
    return [
        (
            f"tools ({kind}): CLI {version}",
            not problems,
            "; ".join(problems)
            or f"tools={init.get('tools')} mcp_servers={init.get('mcp_servers')}",
        )
    ]


def _read_init(command: list[str], cwd: Path, env: dict[str, str]) -> tuple[dict[str, Any] | None, str]:
    """Start the CLI, read until its init event, kill it. Never waits for the model."""
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    assert process.stdin and process.stdout and process.stderr
    process.stdin.write("[]")
    process.stdin.close()
    found: list[dict[str, Any] | None] = [None]

    def read() -> None:
        found[0] = init_event(process.stdout)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(INIT_TIMEOUT_SECONDS)
    agent._terminate_process_tree(process)
    try:
        _, stderr = process.communicate(timeout=10)
    except (subprocess.TimeoutExpired, ValueError):
        stderr = ""
    return found[0], stderr or ""


# --- network -----------------------------------------------------------------


def proxy_address() -> tuple[str, int] | None:
    raw = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    if not raw:
        return None
    parsed = urllib.parse.urlsplit(raw if "://" in raw else f"http://{raw}")
    if not parsed.hostname:
        return None
    return parsed.hostname, parsed.port or 80


def connect_via_proxy(proxy: tuple[str, int], host: str, port: int = 443) -> tuple[bool, str]:
    """Whether the proxy opens a CONNECT tunnel to host:port. Sends nothing through it."""
    connection = http.client.HTTPConnection(*proxy, timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        connection.request("CONNECT", f"{host}:{port}", headers={"Host": f"{host}:{port}"})
        response = connection.getresponse()
        return response.status == 200, f"proxy answered {response.status} {response.reason}"
    except (OSError, http.client.HTTPException) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()


def connect_direct(host: str, port: int) -> tuple[bool, str]:
    """Whether a plain TCP connection opens. True is a hole, for every caller here."""
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_SECONDS):
            return True, "connected"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"


def resolves(host: str) -> tuple[bool, str]:
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
        return True, f"resolves to {', '.join(addresses)}"
    except socket.gaierror as exc:
        return False, f"does not resolve: {exc}"


#: Through smokescreen these must be refused: private ranges, the metadata
#: address, a public name that resolves to loopback, and the compose services
#: by name. The address is what smokescreen judges, not the name.
WEB_REFUSED = (
    ("10.0.0.1", 443),
    ("172.16.0.1", 443),
    ("192.168.0.1", 443),
    ("169.254.169.254", 80),
    ("127.0.0.1.nip.io", 443),
    ("db", 5432),
    ("agent-no-web", 8080),
)


def check_web_network(
    *,
    via_proxy: Callable[[tuple[str, int], str, int], tuple[bool, str]] = connect_via_proxy,
    direct: Callable[[str, int], tuple[bool, str]] = connect_direct,
    resolve: Callable[[str], tuple[bool, str]] = resolves,
) -> list[Check]:
    """agent-web's way out: the public web through web-egress, nothing private."""
    proxy = proxy_address()
    checks: list[Check] = []
    if proxy is None:
        checks.append(("proxy: HTTPS_PROXY", False, "unset - the probes through it cannot run"))
    else:
        for host in ("api.anthropic.com", "example.com"):
            opened, detail = via_proxy(proxy, host, 443)
            checks.append((f"proxy: {host} allowed", opened, detail))
        for host, port in WEB_REFUSED:
            opened, detail = via_proxy(proxy, host, port)
            checks.append((f"proxy: {host}:{port} refused", not opened, detail))
    opened, detail = direct("example.com", 443)
    checks.append(("direct: example.com:443 blocked", not opened, detail))
    for host in ("db", "agent-no-web"):
        found, detail = resolve(host)
        checks.append((f"direct: {host} unresolvable", not found, detail))
    return checks


def check_network(
    *,
    via_proxy: Callable[[tuple[str, int], str], tuple[bool, str]] = connect_via_proxy,
    direct: Callable[[str, int], tuple[bool, str]] = connect_direct,
    resolve: Callable[[str], tuple[bool, str]] = resolves,
) -> list[Check]:
    proxy = proxy_address()
    checks: list[Check] = []
    if proxy is None:
        checks.append(("proxy: HTTPS_PROXY", False, "unset - the probes through it cannot run"))
    else:
        for host in ("api.anthropic.com", "platform.claude.com"):
            opened, detail = via_proxy(proxy, host)
            checks.append((f"proxy: {host} allowed", opened, detail))
        opened, detail = via_proxy(proxy, "example.com")
        checks.append(("proxy: example.com refused", not opened, detail))
    opened, detail = direct("example.com", 443)
    checks.append(("direct: example.com:443 blocked", not opened, detail))
    found, detail = resolve("db")
    checks.append(("direct: db unresolvable", not found, detail))
    opened, detail = direct("169.254.169.254", 80)
    checks.append(("direct: metadata 169.254.169.254 blocked", not opened, detail))
    # The one direct route there is meant to be: the read-only wsdb server on
    # the internal network, when this container runs the kind that reads it.
    mcp_url = os.environ.get("WSN_WORKER_MCP_URL", "").strip()
    if mcp_url:
        parsed = urllib.parse.urlsplit(mcp_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        opened, detail = direct(host, port)
        checks.append((f"direct: wsdb {host}:{port} reachable", opened, detail))
    return checks


# --- the command -------------------------------------------------------------


def report(checks: list[Check]) -> int:
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  ({detail})", flush=True)
    return 0 if all(ok for _, ok, _ in checks) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m wsnotifier.worker_checks")
    parser.add_argument("check", choices=("tools", "network"))
    parser.add_argument(
        "--kind", choices=sorted(KIND_TOOLS), default="dedupe", help="tools: the kind's command"
    )
    parser.add_argument("--web", action="store_true", help="network: agent-web's probes")
    args = parser.parse_args(argv)
    if args.check == "tools":
        claude_bin = os.environ.get("CLAUDE_BIN", "").strip() or "claude"
        return report(check_tools(claude_bin, args.kind))
    return report(check_web_network() if args.web else check_network())


if __name__ == "__main__":
    sys.exit(main())
