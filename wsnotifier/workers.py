"""The `app` side of the agent worker (wsnotifier/worker.py).

One job over HTTP: submit it, poll until it is finished or the deadline
passes, fetch its log, and hand back the answer with an AgentResult, so the
caller treats a worker run exactly as it treats a local `claude -p` -
`classify()`, `_agent_failed`, the alerts. What only the worker can go wrong
with (unreachable, busy, restarted mid-job) arrives as
`AgentResult.failure_kind`.

Stdlib only: `app` gains no dependency for this.
"""

from __future__ import annotations

import datetime as dt
import http.client
import json
import socket
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from wsnotifier.agent import AgentResult
from wsnotifier.config import Config

#: Between polls. A dedupe run takes minutes; nothing is gained asking faster.
POLL_SECONDS = 15
#: On top of the job's own timeout before `app` gives up and cancels it: the
#: worker's clock started a little later, and a repair turn runs inside it.
DEADLINE_GRACE_SECONDS = 60
#: One HTTP request, not the job.
REQUEST_TIMEOUT_SECONDS = 30
#: Consecutive failed polls before the worker counts as gone. One dropped
#: request mid-run is not worth losing a paid run over.
MAX_POLL_ERRORS = 3
#: Before asking whether an unconfirmed submit arrived, so a worker still
#: handling the first request has registered the job by then.
RETRY_DELAY_SECONDS = 2
#: Marks a submit as a question, never a new job: the worker answers with the
#: job it knows under that id, or 404 (wsnotifier/worker.py, `create_job`).
RETRY_HEADER = "X-WSN-Job-Retry"

#: Worker-side failures, as the kinds `classify` names. `agent_failed` is
#: absent on purpose: the agent fields say what went wrong, as they would for
#: a local run.
_WORKER_FAILURES = {
    "no_output": "no_output",
    "invalid_output": "invalid_output",
    "result_too_large": "invalid_output",
}

# No proxy, ever. `app` and the worker share an internal network, and urllib
# would otherwise honour HTTP(S)_PROXY - or, on Windows, the system proxy
# settings - for a request that must never leave the host.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class WorkerUnreachable(Exception):
    """No HTTP response at all: refused, unresolvable, timed out, cut off.

    `ambiguous` is whether the request may have reached the worker anyway. A
    refused connection or an unresolvable name never sent it; a timeout or a
    connection dropped mid-answer may have, and for a submit that means a paid
    run may already be going.
    """

    def __init__(self, message: str, *, ambiguous: bool) -> None:
        super().__init__(message)
        self.ambiguous = ambiguous


Log = Callable[[str], None]


def run_job(
    cfg: Config,
    kind: str,
    input: Any,
    *,
    model: str | None,
    timeout: int,
    log_path: Path | None,
    log: Log | None = None,
) -> tuple[Any | None, AgentResult]:
    """Run one job on the worker. Never raises on a failed run - inspect .ok.

    Returns the job's validated result (None unless the job finished `done`)
    and an AgentResult rebuilt from the worker's account of the run. The log
    is written to `log_path` when the worker still has it; a missing log never
    fails a run.
    """
    say = log or (lambda _message: None)
    if not cfg.worker_no_web_url or not cfg.worker_no_web_token:
        return None, _failed(
            "worker_unreachable",
            "WSN_WORKER_NO_WEB_URL or WSN_WORKER_NO_WEB_TOKEN is unset",
            time.monotonic(),
        )

    started = time.monotonic()
    # Logged before anything is sent, so a run lost on the way can still be
    # found in the worker's own log by this id.
    job_id = f"{kind}-{uuid.uuid4().hex}"
    say(f"worker job {job_id} -> {cfg.worker_no_web_url}")
    body: dict[str, Any] = {
        "job_id": job_id,
        "kind": kind,
        "timeout_seconds": timeout,
        "input": input,
    }
    if model:
        body["model"] = model

    try:
        status, answer = _request(cfg, "POST", "/jobs", body)
    except WorkerUnreachable as exc:
        if not exc.ambiguous:
            return None, _failed(
                "worker_unreachable", f"worker unreachable: {exc}", started
            )
        # The job may be running already. A plain resubmit would be safe too
        # (the id is the idempotency key), but it would START the job if the
        # first request never arrived - this asks instead, and never creates.
        say(f"worker job {job_id}: submit unconfirmed ({exc}), asking whether it arrived")
        time.sleep(RETRY_DELAY_SECONDS)
        try:
            status, answer = _request(
                cfg, "POST", "/jobs", body, headers={RETRY_HEADER: "1"}
            )
        except WorkerUnreachable as again:
            return None, _failed(
                "worker_unreachable",
                f"worker unreachable: {exc}; asking again: {again}",
                started,
            )
        if status == 404:
            return None, _failed(
                "job_lost", f"worker never received job {job_id} (HTTP 404 on retry)", started
            )
    if status == 401:
        return None, _failed(
            "worker_unreachable", "worker refused the token (HTTP 401)", started
        )
    if status == 429:
        return None, _failed("worker_busy", "worker busy (HTTP 429)", started)
    if status not in (200, 202):
        return None, _failed(
            "unknown", f"worker refused the job: HTTP {status} {_short(answer)}", started
        )

    deadline = started + timeout + DEADLINE_GRACE_SECONDS
    errors = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _cancel(cfg, job_id)
            say(f"worker job {job_id}: no answer by the deadline, cancelled")
            return None, AgentResult(
                exit_code=-1,
                duration_seconds=time.monotonic() - started,
                timed_out=True,
                cost_usd=None,
                result_text=None,
                stderr=f"worker job {job_id} cancelled at the deadline",
                log_path=_fetch_log(cfg, job_id, log_path, say),
            )
        time.sleep(min(POLL_SECONDS, remaining))
        try:
            status, job = _request(cfg, "GET", f"/jobs/{job_id}")
        except WorkerUnreachable as exc:
            errors += 1
            if errors >= MAX_POLL_ERRORS:
                return None, _failed(
                    "worker_unreachable",
                    f"worker unreachable while polling {job_id}: {exc}",
                    started,
                )
            continue
        if status == 404:
            return None, _failed(
                "job_lost", f"worker no longer knows job {job_id} (HTTP 404)", started
            )
        if status == 401:
            return None, _failed(
                "worker_unreachable", "worker refused the token (HTTP 401)", started
            )
        if status != 200 or not isinstance(job, dict):
            errors += 1
            if errors >= MAX_POLL_ERRORS:
                return None, _failed(
                    "unknown", f"worker answered HTTP {status} {_short(job)}", started
                )
            continue
        errors = 0
        if job.get("state") != "running":
            break

    say(f"worker job {job_id}: {job.get('state')} {job.get('failure') or ''}".rstrip())
    run = _agent_result(job.get("agent"), started, _fetch_log(cfg, job_id, log_path, say))
    state = job.get("state")
    failure = job.get("failure")
    if state == "done" and job.get("result") is not None and run.ok:
        return job["result"], run
    if state == "failed" and failure == "agent_failed" and not run.ok:
        return None, run
    named = _WORKER_FAILURES.get(failure or "", "unknown")
    note = f"worker job {job_id} ended {state}" + (f" ({failure})" if failure else "")
    return None, replace(
        run,
        failure_kind=named,
        stderr="\n".join(part for part in (note, run.stderr) if part),
    )


def _request(
    cfg: Config,
    method: str,
    path: str,
    payload: Any = None,
    *,
    text: bool = False,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """One request. Any HTTP status comes back; no response at all raises."""
    assert cfg.worker_no_web_url and cfg.worker_no_web_token
    data = None
    sent = {"Authorization": f"Bearer {cfg.worker_no_web_token}"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        sent["Content-Type"] = "application/json"
    sent.update(headers or {})
    request = urllib.request.Request(
        cfg.worker_no_web_url.rstrip("/") + path,
        data=data,
        method=method,
        headers=sent,
    )
    try:
        with _OPENER.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        raise WorkerUnreachable(
            str(reason) or type(reason).__name__,
            ambiguous=not isinstance(reason, (ConnectionRefusedError, socket.gaierror)),
        ) from exc
    decoded = raw.decode("utf-8", errors="replace")
    if text:
        return status, decoded
    try:
        return status, json.loads(decoded)
    except json.JSONDecodeError:
        return status, decoded


def _cancel(cfg: Config, job_id: str) -> None:
    """Best effort: a worker that cannot be told to stop stops at its own timeout."""
    try:
        _request(cfg, "DELETE", f"/jobs/{job_id}")
    except WorkerUnreachable:
        pass


def _fetch_log(cfg: Config, job_id: str, log_path: Path | None, say: Log) -> Path | None:
    """The worker's log of the run, saved where a local run's would be."""
    if log_path is None:
        return None
    try:
        status, content = _request(cfg, "GET", f"/jobs/{job_id}/log", text=True)
    except WorkerUnreachable as exc:
        say(f"worker log for {job_id} not fetched: {exc}")
        return None
    if status != 200:
        say(f"worker log for {job_id} not fetched: HTTP {status}")
        return None
    header = (
        f"# worker job {job_id} at {cfg.worker_no_web_url}, "
        f"fetched {dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}\n"
    )
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(header + content, encoding="utf-8")
    except OSError as exc:
        say(f"worker log for {job_id} not saved: {exc}")
        return None
    return log_path


def _agent_result(agent: Any, started: float, log_path: Path | None) -> AgentResult:
    """The worker's `agent` fields, back into the AgentResult they came from."""
    if not isinstance(agent, dict):
        return AgentResult(
            -1, time.monotonic() - started, False, None, None, "", log_path=log_path
        )
    try:
        cost = agent.get("cost_usd")
        status = agent.get("api_error_status")
        return AgentResult(
            exit_code=int(agent.get("exit_code", -1)),
            duration_seconds=float(agent.get("duration_seconds") or 0.0),
            timed_out=bool(agent.get("timed_out")),
            cost_usd=Decimal(str(cost)) if cost is not None else None,
            result_text=_str_or_none(agent.get("result_text")),
            stderr=_str_or_none(agent.get("stderr")) or "",
            log_path=log_path,
            is_error=agent.get("is_error") if isinstance(agent.get("is_error"), bool) else None,
            subtype=_str_or_none(agent.get("subtype")),
            api_error_status=status if isinstance(status, int) and not isinstance(status, bool) else None,
            terminal_reason=_str_or_none(agent.get("terminal_reason")),
            envelope=bool(agent.get("envelope")),
        )
    except (TypeError, ValueError, InvalidOperation) as exc:
        return AgentResult(
            -1,
            time.monotonic() - started,
            False,
            None,
            None,
            f"worker sent unreadable agent fields: {exc}",
            log_path=log_path,
            failure_kind="unknown",
        )


def _failed(kind: str, message: str, started: float) -> AgentResult:
    return AgentResult(
        exit_code=-1,
        duration_seconds=time.monotonic() - started,
        timed_out=False,
        cost_usd=None,
        result_text=None,
        stderr=message,
        failure_kind=kind,
    )


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text[:limit]
