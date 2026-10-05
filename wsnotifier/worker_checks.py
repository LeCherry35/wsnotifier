"""Operator checks for the agent worker container (docs/agent-isolation-preview/
04-verification.md). Run inside it:

    docker compose exec agent-no-web python -m wsnotifier.worker_checks tools
    docker compose exec agent-no-web python -m wsnotifier.worker_checks network

`tools` asks the pinned CLI itself what the model is given: it starts the
worker's exact dedupe command and reads the `system/init` event, which arrives
before any model call, then kills it - no paid call, no network needed. Rerun
it after every CLI version bump; the CLI's own report is what the "no tools"
claim rests on, not its documentation.

`network` probes the container's way out: Anthropic through the proxy, and
nothing else - not another host through it, not the internet around it, not
the database, not the cloud metadata address.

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
from wsnotifier.agents import dedupe_resources

#: Tools the model may be handed. `--json-schema` is delivered as one synthetic
#: tool the model answers through; anything else means `--tools ""` or
#: `--restricted` stopped meaning what the worker relies on.
ALLOWED_TOOLS = frozenset({"StructuredOutput"})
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


def judge_tools(init: dict[str, Any]) -> list[str]:
    """What is wrong with the surface `init` reports. Empty is a pass."""
    problems = []
    tools = init.get("tools")
    if not isinstance(tools, list):
        problems.append(f"no tools list in the init event: {tools!r}")
    else:
        extra = sorted(set(map(str, tools)) - ALLOWED_TOOLS)
        if extra:
            problems.append(f"tools beyond {sorted(ALLOWED_TOOLS)}: {extra}")
    servers = init.get("mcp_servers")
    if servers != []:
        problems.append(f"MCP servers loaded: {servers!r}")
    return problems


def tools_command(
    claude_bin: str, prompt_path: Path, schema: dict[str, Any], model: str = "haiku"
) -> list[str]:
    """The worker's dedupe command, streaming so the init event can be read."""
    command = worker._base_command(model, claude_bin) + worker.dedupe_flags(
        prompt_path, schema
    )
    at = command.index("--output-format")
    command[at + 1 : at + 2] = ["stream-json", "--verbose"]
    return command


def check_tools(claude_bin: str) -> list[Check]:
    # The worker's own job setup: a fresh directory and the allowlisted
    # environment, so the CLI sees exactly what a job's CLI sees.
    with tempfile.TemporaryDirectory(prefix="wsn-tools-check-") as root, dedupe_resources() as (
        prompt_path,
        _,
        schema,
    ):
        directory = Path(root)
        env = worker._child_env(directory)
        init, stderr = _read_init(tools_command(claude_bin, prompt_path, schema), directory, env)
    if init is None:
        return [("tools: init event", False, f"none within {INIT_TIMEOUT_SECONDS}s; stderr: {stderr[:300]}")]
    version = init.get("claude_code_version", "?")
    problems = judge_tools(init)
    return [
        (
            f"tools: CLI {version}",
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
    return checks


# --- the command -------------------------------------------------------------


def report(checks: list[Check]) -> int:
    for name, ok, detail in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  ({detail})", flush=True)
    return 0 if all(ok for _, ok, _ in checks) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m wsnotifier.worker_checks")
    parser.add_argument("check", choices=("tools", "network"))
    args = parser.parse_args(argv)
    if args.check == "tools":
        claude_bin = os.environ.get("CLAUDE_BIN", "").strip() or "claude"
        return report(check_tools(claude_bin))
    return report(check_network())


if __name__ == "__main__":
    sys.exit(main())
