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
from wsnotifier.agents import dedupe_resources
from wsnotifier.config import ConfigError

logger = logging.getLogger("wsnotifier.worker")
HEALTH_PATH = "/healthz"
KINDS = frozenset(("dedupe", "ping"))
MAX_REQUEST_BYTES = 1_000_000
MAX_INPUT_BYTES = 750_000
MAX_RESULT_BYTES = 1_000_000
MAX_LOG_BYTES = 2_000_000
MAX_AGENT_TEXT = 16_000
MAX_TIMEOUT_SECONDS = 3_600
DEFAULT_TTL_SECONDS = 86_400
JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'


@dataclass
class Job:
    job_id: str
    kind: str
    model: str
    timeout_seconds: int
    input: Any
    directory: Path
    created_at: float = field(default_factory=time.time)
    state: str = "running"
    result: dict[str, Any] | None = None
    run: agent.AgentResult | None = None
    failure: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)


class WorkerState:
    def __init__(
        self,
        root: Path,
        token_sha256: str,
        schema: dict[str, Any],
        *,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        claude_bin: str = "claude",
    ) -> None:
        Draft202012Validator.check_schema(schema)
        self.root = root
        self.token_sha256 = token_sha256
        self.schema = schema
        self.validator = Draft202012Validator(schema, format_checker=FormatChecker())
        self.ttl_seconds = ttl_seconds
        self.claude_bin = claude_bin
        self.jobs: dict[str, Job] = {}
        self.active_job_id: str | None = None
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
                if job_id != self.active_job_id
                and job.state != "running"
                and job.created_at < cutoff
            ]
            directories = [self.jobs.pop(job_id).directory for job_id in expired]
        for directory in directories:
            shutil.rmtree(directory, ignore_errors=True)

    def create(self, payload: dict[str, Any]) -> tuple[Job, bool, bool]:
        job_id, kind, model, timeout_seconds, input_payload = _validate_job(payload)
        with self.lock:
            known = self.jobs.get(job_id)
            if known is not None:
                return known, False, False
            if self.active_job_id is not None:
                raise BusyError
            directory = self.root / job_id
            directory.mkdir(parents=True, exist_ok=False)
            job = Job(job_id, kind, model, timeout_seconds, input_payload, directory)
            self.jobs[job_id] = job
            self.active_job_id = job_id
            return job, True, True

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
            if self.active_job_id == job.job_id:
                self.active_job_id = None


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


def load_schema() -> dict[str, Any]:
    with dedupe_resources() as (_, _, schema):
        Draft202012Validator.check_schema(schema)
        return schema


def _validate_job(payload: dict[str, Any]) -> tuple[str, str, str, int, Any]:
    job_id = payload.get("job_id")
    kind = payload.get("kind")
    model = payload.get("model") or ("haiku" if kind == "ping" else "sonnet")
    timeout_seconds = payload.get("timeout_seconds")
    if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
        raise ValueError("invalid job_id")
    if kind not in KINDS:
        raise ValueError("unknown kind")
    if not isinstance(model, str) or MODEL_RE.fullmatch(model) is None:
        raise ValueError("invalid model")
    if (
        not isinstance(timeout_seconds, int)
        or isinstance(timeout_seconds, bool)
        or not 1 <= timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        raise ValueError(f"timeout_seconds must be between 1 and {MAX_TIMEOUT_SECONDS}")
    input_payload = payload.get("input")
    encoded = json.dumps(input_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_INPUT_BYTES:
        raise ValueError("input too large")
    if kind == "dedupe" and not isinstance(input_payload, list):
        raise ValueError("dedupe input must be a list")
    return job_id, kind, model, timeout_seconds, input_payload


def _child_env(directory: Path) -> dict[str, str]:
    """The claude child's whole environment: an allowlist, never a copy.

    Creates `home` and `config` under `directory`, so each job starts with an
    empty CLI state of its own.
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
        "NO_PROXY": "",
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
    return json.dumps(stripped, ensure_ascii=False, separators=(",", ":"))


def dedupe_flags(prompt_path: Path, schema: dict[str, Any]) -> list[str]:
    """What turns the base command into a dedupe run: the brief, the schema."""
    return [
        "--append-system-prompt-file",
        str(prompt_path),
        "--json-schema",
        cli_schema(schema),
    ]


def _base_command(model: str, claude_bin: str) -> list[str]:
    return [
        claude_bin,
        "-p",
        "--output-format",
        "json",
        "--model",
        model,
        "--restricted",
        "--tools",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        EMPTY_MCP_CONFIG,
    ]


def _result_payload(run: agent.AgentResult) -> Any:
    if run.structured_output is not None:
        return run.structured_output
    if not run.result_text:
        return None
    try:
        return json.loads(run.result_text)
    except json.JSONDecodeError:
        return None


def _validation_errors(state: WorkerState, payload: Any) -> list[str]:
    return [
        f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}"
        for error in sorted(state.validator.iter_errors(payload), key=lambda item: list(item.absolute_path))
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
        env = _child_env(job.directory)
        with dedupe_resources() as (prompt_path, _, schema):
            command = _base_command(job.model, state.claude_bin)
            stdin = json.dumps(job.input, ensure_ascii=False, separators=(",", ":"))
            if job.kind == "dedupe":
                command += dedupe_flags(prompt_path, schema)
            else:
                stdin = "Reply with the single word ok."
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
            errors = ["no structured output"] if payload is None else _validation_errors(state, payload)
            remaining = int(job.timeout_seconds - (time.monotonic() - started))
            if errors and run.session_id and remaining > 0:
                repair_log = job.directory / "repair.log"
                repair_command = _base_command(job.model, state.claude_bin) + [
                    "--resume",
                    run.session_id,
                    *dedupe_flags(prompt_path, schema),
                ]
                repair = agent.invoke(
                    repair_command,
                    cwd=cwd,
                    timeout=remaining,
                    log_path=repair_log,
                    stdin="Return a corrected verdict object. Validation errors:\n" + "\n".join(errors),
                    base_env=env,
                    cancel_event=job.cancel_event,
                )
                _merge_logs(first_log, repair_log, log_path)
                run = _combine_runs(run, repair, log_path)
                if not repair.ok and not job.cancel_event.is_set():
                    state.finish(job, state="failed", run=run, failure="agent_failed")
                    return
                payload = _result_payload(repair)
                errors = ["no structured output"] if payload is None else _validation_errors(state, payload)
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


async def health(_: Request) -> Response:
    return PlainTextResponse("ok")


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
        schema = load_schema()
        default_root = Path(tempfile.gettempdir()) / "wsnotifier-worker" if os.name == "nt" else Path("/jobs")
        root = Path(os.environ.get("WSN_WORKER_JOBS_DIR", "").strip() or default_root)
        root.mkdir(parents=True, exist_ok=True)
        state = WorkerState(
            root,
            token_hash,
            schema,
            ttl_seconds=int(os.environ.get("WSN_WORKER_TTL_SECONDS", DEFAULT_TTL_SECONDS)),
            claude_bin=os.environ.get("CLAUDE_BIN", "").strip() or "claude",
        )
    except (ConfigError, OSError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    uvicorn.run(build_app(state), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
