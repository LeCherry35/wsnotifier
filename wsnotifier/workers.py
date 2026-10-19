"""The `app` side of the agent worker (wsnotifier/worker.py).

Jobs over HTTP: submit them, poll until each is finished or past its
deadline, fetch the logs, and hand back each answer with an AgentResult, so the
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
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from wsnotifier.agent import AgentResult
from wsnotifier.config import Config, WorkerTarget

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

#: Each research kind's largest input, in bytes of compact JSON. The worker
#: refuses more (`worker.KIND_SPECS`); `app` checks first, so a job that
#: would be refused is never sent and never paid for.
INPUT_LIMITS = {
    "event_lane": 256_000,
    "event_merge": 1_000_000,
    "results_lane": 256_000,
    "live_lane": 128_000,
    "feed_review": 256_000,
    "wsdb_audit": 4_000,
}


def input_size(input: Any) -> int:
    """`input` as the worker measures it."""
    return len(json.dumps(input, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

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


@dataclass
class Submitted:
    """A job `submit` sent, or queued behind a busy worker, for `wait` to see through."""

    target: WorkerTarget
    job_id: str
    body: dict[str, Any]
    timeout: int
    log_path: Path | None
    started: float
    #: Refused with 429: `wait` submits it again as slots free up.
    queued: bool = False
    #: When `app` gives up on it: the job's own timeout plus the grace,
    #: counted from when the worker accepted it.
    deadline: float = 0.0
    errors: int = 0


def submit(
    target: WorkerTarget,
    kind: str,
    input: Any,
    *,
    model: str | None,
    timeout: int,
    log_path: Path | None,
    log: Log | None = None,
) -> Submitted | AgentResult:
    """Send one job. A handle for `wait`, or an AgentResult when it never started.

    A worker answering 429 gives a handle marked `queued`: `wait` asks again
    on every round until a slot frees or the job's own timeout passes.
    """
    say = log or (lambda _message: None)
    started = time.monotonic()
    if not target.url or not target.token:
        return _failed(
            "worker_unreachable", f"{target.url_var} or {target.token_var} is unset", started
        )
    # Logged before anything is sent, so a run lost on the way can still be
    # found in the worker's own log by this id.
    job_id = f"{kind}-{uuid.uuid4().hex}"
    say(f"worker job {job_id} -> {target.url}")
    body: dict[str, Any] = {
        "job_id": job_id,
        "kind": kind,
        "timeout_seconds": timeout,
        "input": input,
    }
    if model:
        body["model"] = model
    job = Submitted(target, job_id, body, timeout, log_path, started)
    failure = _post(job, say)
    return failure if failure is not None else job


def _post(job: Submitted, say: Log) -> AgentResult | None:
    """POST the job. None when it is running or queued; an AgentResult when it failed."""
    target, job_id, started = job.target, job.job_id, job.started
    try:
        status, answer = _request(target, "POST", "/jobs", job.body)
    except WorkerUnreachable as exc:
        if not exc.ambiguous:
            return _failed("worker_unreachable", f"worker unreachable: {exc}", started)
        # The job may be running already. A plain resubmit would be safe too
        # (the id is the idempotency key), but it would START the job if the
        # first request never arrived - this asks instead, and never creates.
        say(f"worker job {job_id}: submit unconfirmed ({exc}), asking whether it arrived")
        time.sleep(RETRY_DELAY_SECONDS)
        try:
            status, answer = _request(
                target, "POST", "/jobs", job.body, headers={RETRY_HEADER: "1"}
            )
        except WorkerUnreachable as again:
            return _failed(
                "worker_unreachable",
                f"worker unreachable: {exc}; asking again: {again}",
                started,
            )
        if status == 404:
            return _failed(
                "job_lost", f"worker never received job {job_id} (HTTP 404 on retry)", started
            )
    if status == 401:
        return _failed("worker_unreachable", "worker refused the token (HTTP 401)", started)
    if status == 429:
        job.queued = True
        return None
    if status not in (200, 202):
        return _failed(
            "unknown", f"worker refused the job: HTTP {status} {_short(answer)}", started
        )
    job.queued = False
    job.deadline = time.monotonic() + job.timeout + DEADLINE_GRACE_SECONDS
    return None


def wait(
    jobs: list[Submitted | AgentResult], *, log: Log | None = None
) -> list[tuple[Any | None, AgentResult]]:
    """Poll every job until each is finished, past its deadline, or gone. In order.

    An AgentResult in `jobs` (a job that never started) passes straight
    through. A queued job is submitted again each round until a slot frees,
    and fails `worker_busy` when its own timeout passes first.
    """
    say = log or (lambda _message: None)
    results: dict[int, tuple[Any | None, AgentResult]] = {
        n: (None, job) for n, job in enumerate(jobs) if isinstance(job, AgentResult)
    }
    while len(results) < len(jobs):
        # Sleep first: a job just accepted has nothing to report yet.
        nearest = min(
            (
                job.deadline - time.monotonic()
                for n, job in enumerate(jobs)
                if n not in results and isinstance(job, Submitted) and not job.queued
            ),
            default=POLL_SECONDS,
        )
        time.sleep(max(0.0, min(POLL_SECONDS, nearest)))
        for n, job in enumerate(jobs):
            if n in results:
                continue
            assert isinstance(job, Submitted)
            outcome = _step(job, say)
            if outcome is not None:
                results[n] = outcome
    return [results[n] for n in range(len(jobs))]


def _step(job: Submitted, say: Log) -> tuple[Any | None, AgentResult] | None:
    """One round for one job: None while it runs or waits for a slot."""
    if job.queued:
        if time.monotonic() - job.started > job.timeout:
            return None, _failed(
                "worker_busy",
                f"worker busy (HTTP 429) for {job.timeout}s; job {job.job_id} never started",
                job.started,
            )
        failure = _post(job, say)
        if failure is not None:
            return None, failure
        if not job.queued:
            say(f"worker job {job.job_id}: a slot freed, started")
        return None

    if time.monotonic() >= job.deadline:
        _cancel(job.target, job.job_id)
        say(f"worker job {job.job_id}: no answer by the deadline, cancelled")
        return None, AgentResult(
            exit_code=-1,
            duration_seconds=time.monotonic() - job.started,
            timed_out=True,
            cost_usd=None,
            result_text=None,
            stderr=f"worker job {job.job_id} cancelled at the deadline",
            log_path=_fetch_log(job.target, job.job_id, job.log_path, say),
        )
    try:
        status, state = _request(job.target, "GET", f"/jobs/{job.job_id}")
    except WorkerUnreachable as exc:
        job.errors += 1
        if job.errors >= MAX_POLL_ERRORS:
            return None, _failed(
                "worker_unreachable",
                f"worker unreachable while polling {job.job_id}: {exc}",
                job.started,
            )
        return None
    if status == 404:
        return None, _failed(
            "job_lost", f"worker no longer knows job {job.job_id} (HTTP 404)", job.started
        )
    if status == 401:
        return None, _failed(
            "worker_unreachable", "worker refused the token (HTTP 401)", job.started
        )
    if status != 200 or not isinstance(state, dict):
        job.errors += 1
        if job.errors >= MAX_POLL_ERRORS:
            return None, _failed(
                "unknown", f"worker answered HTTP {status} {_short(state)}", job.started
            )
        return None
    job.errors = 0
    if state.get("state") == "running":
        return None
    return _finished(job, state, say)


def _finished(
    job: Submitted, state: dict[str, Any], say: Log
) -> tuple[Any | None, AgentResult]:
    say(f"worker job {job.job_id}: {state.get('state')} {state.get('failure') or ''}".rstrip())
    run = _agent_result(
        state.get("agent"), job.started, _fetch_log(job.target, job.job_id, job.log_path, say)
    )
    ended = state.get("state")
    failure = state.get("failure")
    if ended == "done" and state.get("result") is not None and run.ok:
        return state["result"], run
    if ended == "failed" and failure == "agent_failed" and not run.ok:
        return None, run
    named = _WORKER_FAILURES.get(failure or "", "unknown")
    note = f"worker job {job.job_id} ended {ended}" + (f" ({failure})" if failure else "")
    return None, replace(
        run,
        failure_kind=named,
        stderr="\n".join(part for part in (note, run.stderr) if part),
    )


def run_job(
    cfg: Config,
    kind: str,
    input: Any,
    *,
    model: str | None,
    timeout: int,
    log_path: Path | None,
    log: Log | None = None,
    target: WorkerTarget | None = None,
    queue: bool = False,
) -> tuple[Any | None, AgentResult]:
    """Run one job on a worker: agent-no-web unless `target` names another.

    Never raises on a failed run - inspect .ok. Returns the job's validated
    result (None unless the job finished `done`) and an AgentResult rebuilt
    from the worker's account of the run. The log is written to `log_path`
    when the worker still has it; a missing log never fails a run. A busy
    worker fails at once as `worker_busy`: one job has nothing to queue behind.
    With `queue` it waits for a slot instead, up to `timeout`, as lanes do.
    """
    job = submit(
        target or cfg.worker_no_web_target,
        kind,
        input,
        model=model,
        timeout=timeout,
        log_path=log_path,
        log=log,
    )
    if isinstance(job, AgentResult):
        return None, job
    if job.queued and not queue:
        return None, _failed("worker_busy", "worker busy (HTTP 429)", job.started)
    return wait([job], log=log)[0]


def _request(
    target: WorkerTarget,
    method: str,
    path: str,
    payload: Any = None,
    *,
    text: bool = False,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    """One request. Any HTTP status comes back; no response at all raises."""
    assert target.url and target.token
    data = None
    sent = {"Authorization": f"Bearer {target.token}"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        sent["Content-Type"] = "application/json"
    sent.update(headers or {})
    request = urllib.request.Request(
        target.url.rstrip("/") + path,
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


def _cancel(target: WorkerTarget, job_id: str) -> None:
    """Best effort: a worker that cannot be told to stop stops at its own timeout."""
    try:
        _request(target, "DELETE", f"/jobs/{job_id}")
    except WorkerUnreachable:
        pass


def _fetch_log(target: WorkerTarget, job_id: str, log_path: Path | None, say: Log) -> Path | None:
    """The worker's log of the run, saved where a local run's would be."""
    if log_path is None:
        return None
    try:
        status, content = _request(target, "GET", f"/jobs/{job_id}/log", text=True)
    except WorkerUnreachable as exc:
        say(f"worker log for {job_id} not fetched: {exc}")
        return None
    if status != 200:
        say(f"worker log for {job_id} not fetched: HTTP {status}")
        return None
    header = (
        f"# worker job {job_id} at {target.url}, "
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
