from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import uvicorn
from jsonschema import Draft202012Validator, FormatChecker
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from wsnotifier import agent
from wsnotifier.agents import agent_resources
from wsnotifier.agents import load_schema as load_kind_schema
from wsnotifier.config import ConfigError
from wsnotifier.workers import INPUT_LIMITS

logger = logging.getLogger("wsnotifier.worker")
HEALTH_PATH = "/healthz"
MAX_REQUEST_BYTES = 1_200_000
#: Dedupe's input limit, and ping's. The research kinds have their own (KIND_SPECS).
MAX_INPUT_BYTES = 750_000
MAX_RESULT_BYTES = 1_000_000
MAX_LOG_BYTES = 2_000_000
MAX_AGENT_TEXT = 16_000
MAX_TIMEOUT_SECONDS = 3_600
DEFAULT_TTL_SECONDS = 86_400
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'
WEB_TOOLS = "WebFetch,WebSearch"


def _no_check(_: Any) -> str | None:
    return None


def _a_list(value: Any) -> str | None:
    return None if isinstance(value, list) else "input must be a list"


def _an_object_with(*keys: str) -> Callable[[Any], str | None]:
    def check(value: Any) -> str | None:
        if not isinstance(value, dict):
            return "input must be an object"
        missing = [key for key in keys if key not in value]
        return f"input lacks {', '.join(missing)}" if missing else None

    return check


@dataclass(frozen=True)
class KindSpec:
    """Everything that differs between kinds: one row per kind, not branches."""

    #: `--tools`. Empty is no tools at all.
    tools: str
    #: The model when the job names none. None passes no `--model`: the
    #: account default, as the legacy in-container run uses.
    model: str | None
    max_input_bytes: int
    check_input: Callable[[Any], str | None]
    #: Whether the package ships a brief and schema for it (`wsnotifier/agents/<kind>/`).
    packaged: bool = True
    #: Whether it reads the database through the read-only wsdb MCP server
    #: (`WSN_WORKER_MCP_URL`). Every other kind gets an empty MCP config.
    mcp: bool = False


KIND_SPECS: dict[str, KindSpec] = {
    "ping": KindSpec("", "haiku", MAX_INPUT_BYTES, _no_check, packaged=False),
    "dedupe": KindSpec("", "sonnet", MAX_INPUT_BYTES, _a_list),
    "event_lane": KindSpec(
        WEB_TOOLS,
        None,
        INPUT_LIMITS["event_lane"],
        _an_object_with("assignment", "window", "covered"),
    ),
    "event_merge": KindSpec(
        "", None, INPUT_LIMITS["event_merge"], _an_object_with("lanes", "known", "window")
    ),
    "results_lane": KindSpec(
        WEB_TOOLS, None, INPUT_LIMITS["results_lane"], _an_object_with("event")
    ),
    "prefetch_enrich": KindSpec("", "haiku", MAX_INPUT_BYTES, _a_list),
    "live_lane": KindSpec(
        "", "haiku", INPUT_LIMITS["live_lane"], _an_object_with("event", "channels", "search")
    ),
    "feed_review": KindSpec(
        "",
        "sonnet",
        INPUT_LIMITS["feed_review"],
        _an_object_with("today", "since", "source", "posts", "checks"),
    ),
    "wsdb_audit": KindSpec(
        "", "sonnet", INPUT_LIMITS["wsdb_audit"], _an_object_with("sportsman_id", "today"), mcp=True
    ),
}

#: Kinds that read the open web, and kinds that are handed stored data. One
#: container never takes both: a page that instructs a lane must find nothing
#: of the database's next to it. `prefetch_enrich` is neither: no tools,
#: and only calendar fields in.
WEB_KINDS = frozenset({"event_lane", "results_lane"})
DATA_KINDS = frozenset({"dedupe", "event_merge", "live_lane", "feed_review", "wsdb_audit"})
#: The one MCP server an `mcp` kind is given, under this name: its tools are
#: `mcp__wsdb__<table>_list` and `mcp__wsdb__<table>_get` for these tables.
#: Listed here, not read off `mcp_tools.SPECS`: that module needs pydantic,
#: which the worker image lacks. A test keeps the two in step.
MCP_SERVER_NAME = "wsdb"
WSDB_TABLES = (
    "events", "resources", "reports", "telegram_posts", "stream_watches",
    "event_streams", "locations", "sportsmen", "medals", "not_duplicates",
)
#: `WSN_WORKER_KINDS` unset: what `agent-no-web` ran before kinds were listed.
DEFAULT_KINDS = frozenset({"dedupe", "ping"})


def check_kinds(kinds: frozenset[str]) -> frozenset[str]:
    """The container's kinds, or ConfigError for an unknown or mixed list."""
    unknown = sorted(kinds - set(KIND_SPECS))
    if unknown:
        raise ConfigError(f"WSN_WORKER_KINDS names unknown kind(s): {', '.join(unknown)}")
    if not kinds:
        raise ConfigError("WSN_WORKER_KINDS names no kind")
    if kinds & WEB_KINDS and kinds & DATA_KINDS:
        raise ConfigError(
            "WSN_WORKER_KINDS mixes web kinds with kinds that receive stored data "
            f"({', '.join(sorted(kinds))}); a web container lists only web kinds and ping"
        )
    return kinds


def parse_kinds(raw: str | None) -> frozenset[str]:
    if not (raw or "").strip():
        return DEFAULT_KINDS
    return check_kinds(frozenset(part.strip() for part in raw.split(",") if part.strip()))


def load_schemas(kinds: frozenset[str]) -> dict[str, dict[str, Any]]:
    """Each packaged kind's output schema, checked."""
    schemas = {}
    for kind in sorted(kinds):
        if KIND_SPECS[kind].packaged:
            schema = load_kind_schema(kind)
            Draft202012Validator.check_schema(schema)
            schemas[kind] = schema
    return schemas


def load_schema() -> dict[str, Any]:
    """Dedupe's schema, for callers from before kinds had their own."""
    return load_schemas(frozenset({"dedupe"}))["dedupe"]


@dataclass
class Job:
    job_id: str
    kind: str
    model: str | None
    timeout_seconds: int
    input: Any
    directory: Path
    created_at: float = field(default_factory=time.time)
    state: str = "running"
    result: dict[str, Any] | None = None
    run: agent.AgentResult | None = None
    failure: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)


@dataclass(frozen=True)
class McpTarget:
    """Where an `mcp` kind's wsdb server is, and the bearer token it takes."""

    url: str
    token: str

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.url).hostname or ""

    def config_json(self) -> str:
        return json.dumps(
            {
                "mcpServers": {
                    MCP_SERVER_NAME: {
                        "type": "http",
                        "url": self.url,
                        "headers": {"Authorization": f"Bearer {self.token}"},
                    }
                }
            }
        )


def resolve_mcp(
    kinds: frozenset[str], url: str | None = None, token: str | None = None
) -> McpTarget | None:
    """The wsdb target when a listed kind reads it, or ConfigError when it is missing.

    None when no listed kind reads wsdb: such a container needs no MCP token.
    """
    if not any(KIND_SPECS[kind].mcp for kind in kinds):
        return None
    url = (url if url is not None else os.environ.get("WSN_WORKER_MCP_URL", "")).strip()
    token = (token if token is not None else os.environ.get("WSN_WORKER_MCP_TOKEN", "")).strip()
    missing = [
        name
        for name, value in (("WSN_WORKER_MCP_URL", url), ("WSN_WORKER_MCP_TOKEN", token))
        if not value
    ]
    if missing:
        raise ConfigError(
            f"{', '.join(missing)} unset, and WSN_WORKER_KINDS lists a kind that reads wsdb"
        )
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError(f"WSN_WORKER_MCP_URL is not an http(s) URL: {url!r}")
    return McpTarget(url, token)


class WorkerState:
    def __init__(
        self,
        root: Path,
        token_sha256: str,
        *,
        kinds: frozenset[str] = DEFAULT_KINDS,
        slots: int = 1,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        claude_bin: str = "claude",
        mcp: McpTarget | None = None,
    ) -> None:
        self.kinds = check_kinds(frozenset(kinds))
        if mcp is None and any(KIND_SPECS[kind].mcp for kind in self.kinds):
            raise ConfigError("a kind that reads wsdb is listed, but no MCP target is set")
        self.mcp = mcp
        if slots < 1:
            raise ConfigError("WSN_WORKER_SLOTS must be at least 1")
        self.root = root
        self.token_sha256 = token_sha256
        self.schemas = load_schemas(self.kinds)
        self.validators = {
            kind: Draft202012Validator(schema, format_checker=FormatChecker())
            for kind, schema in self.schemas.items()
        }
        self.slots = slots
        self.ttl_seconds = ttl_seconds
        self.claude_bin = claude_bin
        self.jobs: dict[str, Job] = {}
        #: Running jobs, at most `slots` of them. Each is one `claude` process.
        self.active: set[str] = set()
        self.lock = threading.Lock()
        #: The running jobs' tasks. The event loop keeps only a weak reference
        #: to a task, so one nobody holds can be collected mid-run.
        self.tasks: set[asyncio.Task[None]] = set()

    def sweep(self) -> None:
        cutoff = time.time() - self.ttl_seconds
        with self.lock:
            expired = [
                job_id
                for job_id, job in self.jobs.items()
                if job_id not in self.active
                and job.state != "running"
                and job.created_at < cutoff
            ]
            directories = [self.jobs.pop(job_id).directory for job_id in expired]
        for directory in directories:
            shutil.rmtree(directory, ignore_errors=True)

    def create(self, payload: dict[str, Any]) -> tuple[Job, bool, bool]:
        job_id, kind, model, timeout_seconds, input_payload = _validate_job(payload, self.kinds)
        with self.lock:
            known = self.jobs.get(job_id)
            if known is not None:
                return known, False, False
            if len(self.active) >= self.slots:
                raise BusyError
            directory = self.root / job_id
            directory.mkdir(parents=True, exist_ok=False)
            job = Job(job_id, kind, model, timeout_seconds, input_payload, directory)
            self.jobs[job_id] = job
            self.active.add(job_id)
            return job, True, True

    def health(self) -> dict[str, Any]:
        with self.lock:
            active = len(self.active)
        return {"ok": True, "active": active, "slots": self.slots, "kinds": sorted(self.kinds)}

    def get(self, job_id: str) -> Job | None:
        with self.lock:
            return self.jobs.get(job_id)

    def cancel(self, job_id: str) -> Job | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is not None and job.state == "running":
                job.state = "cancelled"
                job.cancel_event.set()
            return job

    def finish(
        self,
        job: Job,
        *,
        state: str,
        run: agent.AgentResult,
        result: dict[str, Any] | None = None,
        failure: str | None = None,
    ) -> None:
        with self.lock:
            if job.state != "cancelled":
                job.state = state
                job.result = result
                job.failure = failure
            job.run = run
            self.active.discard(job.job_id)


class BusyError(Exception):
    pass


class TokenHashAuth:
    def __init__(self, app: Any, token_sha256: str) -> None:
        self.app = app
        self.token_sha256 = token_sha256

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") == HEALTH_PATH:
            await self.app(scope, receive, send)
            return
        authorization = Headers(scope=scope).get("authorization", "")
        prefix = "Bearer "
        supplied = authorization[len(prefix) :] if authorization.startswith(prefix) else ""
        digest = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
        if not supplied or not secrets.compare_digest(digest, self.token_sha256):
            response = PlainTextResponse(
                "unauthorized",
                401,
                headers={"WWW-Authenticate": 'Bearer realm="wsnotifier-worker"'},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def resolve_token_hash(override: str | None = None) -> str:
    value = (override or os.environ.get("WSN_WORKER_TOKEN_SHA256", "")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ConfigError("WSN_WORKER_TOKEN_SHA256 must be a 64-character SHA-256 hex digest")
    return value


def _validate_job(
    payload: dict[str, Any], kinds: frozenset[str] = DEFAULT_KINDS
) -> tuple[str, str, str | None, int, Any]:
    job_id = payload.get("job_id")
    kind = payload.get("kind")
    timeout_seconds = payload.get("timeout_seconds")
    if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
        raise ValueError("invalid job_id")
    # A kind this container is not for is refused before any directory exists.
    if kind not in kinds:
        raise ValueError("unknown kind")
    spec = KIND_SPECS[kind]
    model = payload.get("model") or spec.model
    if model is not None and (not isinstance(model, str) or MODEL_RE.fullmatch(model) is None):
        raise ValueError("invalid model")
    if (
        not isinstance(timeout_seconds, int)
        or isinstance(timeout_seconds, bool)
        or not 1 <= timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(f"timeout_seconds must be between 1 and {MAX_TIMEOUT_SECONDS}")
    input_payload = payload.get("input")
    encoded = json.dumps(input_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > spec.max_input_bytes:
        raise ValueError("input_too_large")
    problem = spec.check_input(input_payload)
    if problem:
        raise ValueError(f"{kind} {problem}")
    return job_id, kind, model, timeout_seconds, input_payload


def _child_env(directory: Path, no_proxy: str = "") -> dict[str, str]:
    """The claude child's whole environment: an allowlist, never a copy.

    Creates `home` and `config` under `directory`, so each job starts with an
    empty CLI state of its own. `no_proxy` is the wsdb host for an `mcp` kind:
    that server is on the internal network, and the egress proxy refuses it.
    """
    source = os.environ
    home = directory / "home"
    config = directory / "config"
    home.mkdir()
    config.mkdir()
    env = {
        "PATH": source.get("PATH", ""),
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(config),
        "LANG": source.get("LANG", "C.UTF-8"),
        "CLAUDE_CODE_OAUTH_TOKEN": source.get("CLAUDE_CODE_OAUTH_TOKEN", ""),
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DO_NOT_TRACK": "1",
        "NO_PROXY": no_proxy,
    }
    for name in ("HTTPS_PROXY", "HTTP_PROXY"):
        if source.get(name):
            env[name] = source[name]
    if os.name == "nt":
        # A local run on Windows only; the container never takes this branch.
        # The CLI's runtime refuses to make network requests without
        # SystemRoot, and the profile and temp directories point into the job
        # like HOME does, not at the operator's own.
        for name in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
            if source.get(name):
                env[name] = source[name]
        temp = directory / "tmp"
        temp.mkdir()
        env.update(USERPROFILE=str(home), TEMP=str(temp), TMP=str(temp))
    return env


def cli_schema(schema: dict[str, Any]) -> str:
    """The schema as `--json-schema` takes it: inline JSON, minus `$schema`.

    The CLI's validator knows no draft 2020-12 meta-schema and refuses the
    whole flag over that one key ("no schema with key or ref ..."), which
    fails every run before the model is called. The worker still validates
    the answer against the full schema; only the copy handed to the CLI drops it.
    """
    stripped = {key: value for key, value in schema.items() if key != "$schema"}
    return json.dumps(_for_cli(stripped, stripped), ensure_ascii=False, separators=(",", ":"))


def _for_cli(node: Any, root: dict[str, Any]) -> Any:
    """The draft 2020-12 keywords the CLI's validator refuses, in the draft-07 shape it knows.

    Its strict mode stops the whole run at `prefixItems` ("unknown keyword")
    and at `unevaluatedProperties`, before the model is called (2.1.291,
    `worker_checks tools --kind event_lane`). The answer is still validated
    against the full schema by the worker, so this copy only guides the model.

    The copy must also be valid draft 2020-12: the API checks the tool's
    `input_schema` against that meta-schema and answers 400 otherwise (run 78,
    where a draft-07 tuple `items: [...]` failed the merge). So each rewrite
    uses only keywords both drafts share:

    - `prefixItems` becomes `items: {anyOf: [...]}`, plus `maxItems` at the
      tuple's length when `items` was false. That is looser, since the order
      is not checked, and the full schema catches the rest;
    - `unevaluatedProperties: false` over an `allOf` of local `$ref`s is those
      definitions' properties inlined with `additionalProperties: false`.
    """
    if isinstance(node, list):
        return [_for_cli(item, root) for item in node]
    if not isinstance(node, dict):
        return node
    out = {key: _for_cli(value, root) for key, value in node.items()}
    if "prefixItems" in out:
        tail = out.pop("items", None)
        positions = out.pop("prefixItems")
        out["items"] = {"anyOf": positions}
        if tail is False:
            out["maxItems"] = len(positions)
    if "unevaluatedProperties" in out:
        closed = out.pop("unevaluatedProperties")
        refs = out.get("allOf") or []
        targets = [_local_def(item, root) for item in refs]
        if targets and all(target is not None for target in targets):
            out.pop("allOf")
            properties: dict[str, Any] = {}
            for target in targets:
                target = _for_cli(target, root)
                properties.update(target.get("properties") or {})
                if "type" in target:
                    out.setdefault("type", target["type"])
            out["properties"] = {**properties, **(out.get("properties") or {})}
            out["additionalProperties"] = closed
    return out


def _local_def(item: Any, root: dict[str, Any]) -> dict[str, Any] | None:
    """The definition a `{"$ref": "#/$defs/name"}` names, or None for anything else."""
    if not isinstance(item, dict) or set(item) != {"$ref"}:
        return None
    ref = item["$ref"]
    if not isinstance(ref, str) or not ref.startswith("#/$defs/"):
        return None
    found = (root.get("$defs") or {}).get(ref.removeprefix("#/$defs/"))
    return found if isinstance(found, dict) else None


def brief_flags(prompt_path: Path, schema: dict[str, Any]) -> list[str]:
    """What turns the base command into one kind's run: its brief, its schema."""
    return [
        "--append-system-prompt-file",
        str(prompt_path),
        "--json-schema",
        cli_schema(schema),
    ]


#: The name the dedupe pilot gave it; `worker_checks` still uses it.
dedupe_flags = brief_flags


def _base_command(
    model: str | None, claude_bin: str, tools: str = "", mcp_config: Path | None = None
) -> list[str]:
    command = [claude_bin, "-p", "--output-format", "json"]
    if model:
        command += ["--model", model]
    command += ["--restricted", "--tools", tools]
    # `--tools` fixes what exists; this lets a non-interactive run use it
    # without a permission prompt it could never answer. An MCP server's tools
    # are not built-ins, so `--tools` does not name them; naming the server
    # allows all of its tools, and every one of wsdb's is a read.
    allowed = [part for part in (tools, f"mcp__{MCP_SERVER_NAME}" if mcp_config else "") if part]
    if allowed:
        command += ["--allowedTools", ",".join(allowed)]
    # A file, never inline JSON: the config carries the server's token, and
    # argv is readable by every process in the container.
    config = str(mcp_config) if mcp_config is not None else EMPTY_MCP_CONFIG
    return command + ["--strict-mcp-config", "--mcp-config", config]


def write_mcp_config(directory: Path, target: McpTarget) -> Path:
    """The job's MCP config file, readable by this user alone."""
    path = directory / "mcp.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(target.config_json())
    return path


def kind_command(
    kind: str,
    model: str | None,
    claude_bin: str,
    prompt_path: Path | None,
    schema: dict[str, Any] | None,
    mcp_config: Path | None = None,
) -> list[str]:
    """One kind's first-turn command: its tools, and its brief and schema if it has them.

    `mcp_config` is the job's wsdb config file: required for an `mcp` kind,
    refused for any other.
    """
    if KIND_SPECS[kind].mcp != (mcp_config is not None):
        raise ValueError(f"{kind}: an MCP config is for the kinds that read wsdb, and only those")
    command = _base_command(model, claude_bin, KIND_SPECS[kind].tools, mcp_config)
    if prompt_path is not None and schema is not None:
        command += brief_flags(prompt_path, schema)
    return command


@contextmanager
def _resources(kind: str) -> Iterator[tuple[Path | None, dict[str, Any] | None]]:
    if not KIND_SPECS[kind].packaged:
        yield None, None
        return
    with agent_resources(kind) as (prompt_path, _, schema):
        yield prompt_path, schema


def _result_payload(run: agent.AgentResult) -> Any:
    if run.structured_output is not None:
        return run.structured_output
    if not run.result_text:
        return None
    try:
        return json.loads(run.result_text)
    except json.JSONDecodeError:
        return None


def _validation_errors(state: WorkerState, kind: str, payload: Any) -> list[str]:
    validator = state.validators[kind]
    return [
        f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in sorted(validator.iter_errors(payload), key=lambda item: list(item.absolute_path))
    ]


def _limit_file(path: Path, limit: int = MAX_LOG_BYTES) -> None:
    try:
        content = path.read_bytes()
        if len(content) > limit:
            marker = b"\n--- log truncated by worker limit ---\n"
            path.write_bytes(content[: limit - len(marker)] + marker)
    except OSError:
        pass


def _finalize_log(source: Path, target: Path) -> None:
    if source != target:
        try:
            source.replace(target)
        except OSError:
            pass
    _limit_file(target)


def _merge_logs(first: Path, second: Path, target: Path) -> None:
    chunks = []
    for path in (first, second):
        try:
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    try:
        target.write_text("\n\n".join(chunks), encoding="utf-8", errors="replace")
    except OSError:
        pass
    _limit_file(target)


def _combine_runs(first: agent.AgentResult, second: agent.AgentResult, log_path: Path) -> agent.AgentResult:
    cost = None
    if first.cost_usd is not None or second.cost_usd is not None:
        cost = (first.cost_usd or Decimal(0)) + (second.cost_usd or Decimal(0))
    return replace(
        second,
        duration_seconds=first.duration_seconds + second.duration_seconds,
        cost_usd=cost,
        stderr="\n".join(part for part in (first.stderr, second.stderr) if part),
        log_path=log_path,
    )


def _run_job(state: WorkerState, job: Job) -> None:
    started = time.monotonic()
    log_path = job.directory / "run.log"
    # Everything inside the try, setup included: whatever goes wrong must end
    # in `finish`, or the slot stays taken and every later job gets 429.
    try:
        cwd = job.directory / "cwd"
        cwd.mkdir()
        mcp_config = None
        no_proxy = ""
        if KIND_SPECS[job.kind].mcp:
            # WorkerState refuses an mcp kind without a target.
            assert state.mcp is not None
            mcp_config = write_mcp_config(job.directory, state.mcp)
            no_proxy = state.mcp.host
        env = _child_env(job.directory, no_proxy)
        with _resources(job.kind) as (prompt_path, schema):
            command = kind_command(
                job.kind, job.model, state.claude_bin, prompt_path, schema, mcp_config
            )
            if job.kind == "ping":
                stdin = "Reply with the single word ok."
            else:
                stdin = json.dumps(job.input, ensure_ascii=False, separators=(",", ":"))
            first_log = log_path if job.kind == "ping" else job.directory / "first.log"
            run = agent.invoke(
                command,
                cwd=cwd,
                timeout=job.timeout_seconds,
                log_path=first_log,
                stdin=stdin,
                base_env=env,
                cancel_event=job.cancel_event,
            )
            if job.cancel_event.is_set():
                _finalize_log(first_log, log_path)
                state.finish(job, state="cancelled", run=run)
                return
            if not run.ok:
                _finalize_log(first_log, log_path)
                run = replace(run, log_path=log_path)
                state.finish(job, state="failed", run=run, failure="agent_failed")
                return
            if job.kind == "ping":
                _limit_file(log_path)
                state.finish(job, state="done", run=run, result={"ok": True})
                return
            payload = _result_payload(run)
            errors = (
                ["no structured output"] if payload is None else _validation_errors(state, job.kind, payload)
            )
            remaining = int(job.timeout_seconds - (time.monotonic() - started))
            if errors and run.session_id and remaining > 0:
                repair_log = job.directory / "repair.log"
                # No tools, whatever the kind: the repair fixes its answer,
                # it does not fetch again.
                repair_command = _base_command(job.model, state.claude_bin) + [
                    "--resume",
                    run.session_id,
                    *brief_flags(prompt_path, schema),
                ]
                repair = agent.invoke(
                    repair_command,
                    cwd=cwd,
                    timeout=remaining,
                    log_path=repair_log,
                    stdin="Return a corrected object. Validation errors:\n" + "\n".join(errors),
                    base_env=env,
                    cancel_event=job.cancel_event,
                )
                _merge_logs(first_log, repair_log, log_path)
                run = _combine_runs(run, repair, log_path)
                if not repair.ok and not job.cancel_event.is_set():
                    state.finish(job, state="failed", run=run, failure="agent_failed")
                    return
                payload = _result_payload(repair)
                errors = (
                    ["no structured output"]
                    if payload is None
                    else _validation_errors(state, job.kind, payload)
                )
            else:
                _finalize_log(first_log, log_path)
            if job.cancel_event.is_set():
                state.finish(job, state="cancelled", run=run)
            elif payload is None:
                state.finish(job, state="failed", run=run, failure="no_output")
            elif errors:
                state.finish(job, state="failed", run=run, failure="invalid_output")
            elif len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) > MAX_RESULT_BYTES:
                state.finish(job, state="failed", run=run, failure="result_too_large")
            else:
                state.finish(job, state="done", run=run, result=payload)
    except Exception as exc:
        logger.exception("job failed job_id=%s", job.job_id)
        run = agent.AgentResult(-1, 0.0, False, None, None, str(exc))
        state.finish(job, state="failed", run=run, failure="worker_error")


def _agent_dict(run: agent.AgentResult) -> dict[str, Any]:
    return {
        "exit_code": run.exit_code,
        "duration_seconds": run.duration_seconds,
        "timed_out": run.timed_out,
        "cost_usd": str(run.cost_usd) if run.cost_usd is not None else None,
        "result_text": (run.result_text or "")[:MAX_AGENT_TEXT] or None,
        "stderr": (run.stderr or "")[:MAX_AGENT_TEXT],
        "is_error": run.is_error,
        "subtype": run.subtype,
        "api_error_status": run.api_error_status,
        "terminal_reason": run.terminal_reason,
        "envelope": run.envelope,
    }


def _job_dict(job: Job) -> dict[str, Any]:
    payload: dict[str, Any] = {"job_id": job.job_id, "state": job.state}
    if job.result is not None:
        payload["result"] = job.result
    if job.run is not None:
        payload["agent"] = _agent_dict(job.run)
    if job.failure is not None:
        payload["failure"] = job.failure
    return payload


def _task_done(state: WorkerState, job_id: str) -> Any:
    def done(task: asyncio.Task[None]) -> None:
        state.tasks.discard(task)
        # `_run_job` catches everything itself; this is only for what escapes
        # it, which would otherwise vanish without a word.
        if not task.cancelled() and task.exception() is not None:
            logger.error("job task crashed job_id=%s", job_id, exc_info=task.exception())

    return done


async def health(request: Request) -> Response:
    state: WorkerState = request.app.state.worker
    return JSONResponse(state.health())


async def create_job(request: Request) -> Response:
    state: WorkerState = request.app.state.worker
    state.sweep()
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_REQUEST_BYTES:
        return JSONResponse({"error": "request too large"}, 400)
    body = await request.body()
    if len(body) > MAX_REQUEST_BYTES:
        return JSONResponse({"error": "request too large"}, 400)
    try:
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("request must be an object")
        if request.headers.get("x-wsn-job-retry") == "1":
            job_id, _, _, _, _ = _validate_job(payload)
            known = state.get(job_id)
            if known is None:
                return JSONResponse({"error": "job_lost"}, 404)
            return JSONResponse(_job_dict(known), 200)
        job, created, _ = state.create(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, 400)
    except BusyError:
        return JSONResponse({"error": "worker busy"}, 429)
    if created:
        task = asyncio.create_task(asyncio.to_thread(_run_job, state, job))
        state.tasks.add(task)
        task.add_done_callback(_task_done(state, job.job_id))
    return JSONResponse(_job_dict(job), 202 if created else 200)


async def get_job(request: Request) -> Response:
    state: WorkerState = request.app.state.worker
    state.sweep()
    job = state.get(request.path_params["job_id"])
    if job is None:
        return JSONResponse({"error": "job_lost"}, 404)
    return JSONResponse(_job_dict(job))


async def get_log(request: Request) -> Response:
    state: WorkerState = request.app.state.worker
    state.sweep()
    job = state.get(request.path_params["job_id"])
    if job is None:
        return JSONResponse({"error": "job_lost"}, 404)
    path = job.directory / "run.log"
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return JSONResponse({"error": "log_unavailable"}, 404)
    return PlainTextResponse(content[:MAX_LOG_BYTES])


async def delete_job(request: Request) -> Response:
    state: WorkerState = request.app.state.worker
    state.sweep()
    job = state.cancel(request.path_params["job_id"])
    if job is None:
        return JSONResponse({"error": "job_lost"}, 404)
    return JSONResponse(_job_dict(job))


def build_app(state: WorkerState) -> Starlette:
    app = Starlette(
        routes=[
            Route(HEALTH_PATH, health),
            Route("/jobs", create_job, methods=["POST"]),
            Route("/jobs/{job_id}", get_job, methods=["GET"]),
            Route("/jobs/{job_id}", delete_job, methods=["DELETE"]),
            Route("/jobs/{job_id}/log", get_log, methods=["GET"]),
        ]
    )
    app.state.worker = state
    app.add_middleware(TokenHashAuth, token_sha256=state.token_sha256)
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wsnotifier-worker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    try:
        token_hash = resolve_token_hash()
        kinds = parse_kinds(os.environ.get("WSN_WORKER_KINDS"))
        slots = int(os.environ.get("WSN_WORKER_SLOTS", "").strip() or 1)
        default_root = Path(tempfile.gettempdir()) / "wsnotifier-worker" if os.name == "nt" else Path("/jobs")
        root = Path(os.environ.get("WSN_WORKER_JOBS_DIR", "").strip() or default_root)
        root.mkdir(parents=True, exist_ok=True)
        state = WorkerState(
            root,
            token_hash,
            kinds=kinds,
            slots=slots,
            ttl_seconds=int(os.environ.get("WSN_WORKER_TTL_SECONDS", DEFAULT_TTL_SECONDS)),
            claude_bin=os.environ.get("CLAUDE_BIN", "").strip() or "claude",
            mcp=resolve_mcp(kinds),
        )
    except (ConfigError, OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(build_app(state), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
