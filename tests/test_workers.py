"""The `app` side of the agent worker: wsnotifier/workers.py against a fake
worker on a real socket, and the config that switches dedupe onto it."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from wsnotifier import config as config_mod
from wsnotifier import workers
from wsnotifier.config import Config, ConfigError

TOKEN = "app-side-token"
AGENT_OK = {
    "exit_code": 0,
    "duration_seconds": 12.5,
    "timed_out": False,
    "cost_usd": "0.0123",
    "result_text": None,
    "stderr": "",
    "is_error": False,
    "subtype": "success",
    "api_error_status": None,
    "terminal_reason": None,
    "envelope": True,
}
VERDICTS = {"verdicts": [{"id": "c1", "same": True}]}


class FakeWorker:
    """A worker that answers whatever `respond(method, path, body)` says.

    An answer of None drops the connection without a response: the request
    arrived, and the client cannot tell whether it did.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None, object]] = []
        #: Each call's X-WSN-Job-Retry header, parallel to `calls`.
        self.retries: list[str | None] = []
        self.respond = lambda method, path, body: (500, {"error": "unscripted"})
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append(
                    (self.command, self.path, self.headers.get("Authorization"), body)
                )
                fake.retries.append(self.headers.get(workers.RETRY_HEADER))
                answer = fake.respond(self.command, self.path, body)
                if answer is None:
                    self.close_connection = True
                    return
                status, payload = answer
                raw = (payload if isinstance(payload, str) else json.dumps(payload)).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_DELETE = _handle

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def worker():
    fake = FakeWorker()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(workers, "POLL_SECONDS", 0)
    monkeypatch.setattr(workers, "RETRY_DELAY_SECONDS", 0)


def _cfg(tmp_path, url: str) -> Config:
    return Config(
        database_url="postgresql+psycopg://unused/unused",
        lookahead_days=28,
        run_timeout_seconds=60,
        claude_bin="claude",
        project_dir=tmp_path,
        work_dir=tmp_path,
        dedupe_via_worker=True,
        worker_no_web_url=url,
        worker_no_web_token=TOKEN,
    )


def _run(tmp_path, url: str, **overrides):
    kwargs = dict(model="sonnet", timeout=60, log_path=tmp_path / "agent-dedupe.log")
    kwargs.update(overrides)
    return workers.run_job(_cfg(tmp_path, url), "dedupe", [{"id": "c1"}], **kwargs)


def _scripted(states: list[tuple[int, object]], log=(200, "the run's log")):
    """POST accepted, then each GET of the job answers the next of `states`."""
    polls = iter(states)

    def respond(method, path, body):
        if method == "POST":
            return 202, {"job_id": body["job_id"], "state": "running"}
        if path.endswith("/log"):
            return log
        if method == "DELETE":
            return 200, {"state": "cancelled"}
        return next(polls)

    return respond


def test_a_finished_job_returns_its_verdicts_and_log(worker, tmp_path):
    worker.respond = _scripted(
        [
            (200, {"state": "running"}),
            (200, {"state": "done", "result": VERDICTS, "agent": AGENT_OK}),
        ]
    )

    payload, result = _run(tmp_path, worker.url)

    assert payload == VERDICTS
    assert result.ok and result.failure is None
    assert str(result.cost_usd) == "0.0123"
    assert result.log_path == tmp_path / "agent-dedupe.log"
    assert "the run's log" in result.log_path.read_text(encoding="utf-8")
    method, path, auth, body = worker.calls[0]
    assert (method, path, auth) == ("POST", "/jobs", f"Bearer {TOKEN}")
    assert body["kind"] == "dedupe" and body["input"] == [{"id": "c1"}]
    assert body["model"] == "sonnet" and body["timeout_seconds"] == 60
    assert body["job_id"].startswith("dedupe-")
    assert all(call[1].startswith(f"/jobs/{body['job_id']}") for call in worker.calls[1:])


def test_no_model_sends_none(worker, tmp_path):
    worker.respond = _scripted([(200, {"state": "done", "result": VERDICTS, "agent": AGENT_OK})])
    _run(tmp_path, worker.url, model=None)
    assert "model" not in worker.calls[0][3]


@pytest.mark.parametrize(
    ("status", "kind"),
    [(429, "worker_busy"), (401, "worker_unreachable"), (400, "unknown")],
)
def test_a_refused_submission_is_named(worker, tmp_path, status, kind):
    worker.respond = lambda method, path, body: (status, {"error": "no"})
    payload, result = _run(tmp_path, worker.url)
    assert payload is None
    assert result.failure.kind == kind
    assert len(worker.calls) == 1


def test_nothing_listening_is_unreachable(tmp_path):
    fake = FakeWorker()
    url = fake.url
    fake.server.shutdown()
    fake.server.server_close()

    payload, result = _run(tmp_path, url)

    assert payload is None
    assert result.failure.kind == "worker_unreachable"
    assert "WSN_WORKER_NO_WEB_TOKEN" in result.failure.summary


def _dropped_then(retry_answer):
    """The first POST arrives but its answer is lost; the retry gets `retry_answer`."""
    posts = []

    def respond(method, path, body):
        if method == "POST":
            posts.append(body)
            return None if len(posts) == 1 else retry_answer(body)
        if path.endswith("/log"):
            return 200, "the run's log"
        return 200, {"state": "done", "result": VERDICTS, "agent": AGENT_OK}

    return respond


def test_an_unconfirmed_submit_asks_and_finds_the_job(worker, tmp_path):
    worker.respond = _dropped_then(
        lambda body: (200, {"job_id": body["job_id"], "state": "running"})
    )

    payload, result = _run(tmp_path, worker.url)

    assert payload == VERDICTS and result.ok
    posts = [(call, retry) for call, retry in zip(worker.calls, worker.retries) if call[0] == "POST"]
    assert len(posts) == 2
    (first, first_retry), (second, second_retry) = posts
    assert (first_retry, second_retry) == (None, "1")
    # The same job, asked about - not a second one.
    assert first[3] == second[3]


def test_an_unconfirmed_submit_the_worker_never_got_is_lost(worker, tmp_path):
    worker.respond = _dropped_then(lambda body: (404, {"error": "job_lost"}))

    payload, result = _run(tmp_path, worker.url)

    assert payload is None and result.failure.kind == "job_lost"
    assert [call[0] for call in worker.calls] == ["POST", "POST"]


def test_an_unconfirmed_submit_is_asked_about_once(worker, tmp_path):
    worker.respond = _dropped_then(lambda body: None)

    payload, result = _run(tmp_path, worker.url)

    assert payload is None and result.failure.kind == "worker_unreachable"
    assert [call[0] for call in worker.calls] == ["POST", "POST"]


def test_a_job_the_worker_forgot_is_lost(worker, tmp_path):
    worker.respond = _scripted([(404, {"error": "job_lost"})])
    payload, result = _run(tmp_path, worker.url)
    assert payload is None and result.failure.kind == "job_lost"


def test_a_failed_agent_is_classified_from_its_own_fields(worker, tmp_path):
    refused = {
        **AGENT_OK,
        "exit_code": 1,
        "is_error": True,
        "api_error_status": 401,
        "terminal_reason": "api_error",
        "result_text": "Invalid bearer token",
    }
    worker.respond = _scripted(
        [(200, {"state": "failed", "failure": "agent_failed", "agent": refused})]
    )
    payload, result = _run(tmp_path, worker.url)
    assert payload is None and result.failure.kind == "auth"


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        ("invalid_output", "invalid_output"),
        ("no_output", "no_output"),
        ("result_too_large", "invalid_output"),
        ("worker_error", "unknown"),
    ],
)
def test_a_refused_answer_is_named(worker, tmp_path, failure, kind):
    worker.respond = _scripted(
        [(200, {"state": "failed", "failure": failure, "agent": AGENT_OK})]
    )
    payload, result = _run(tmp_path, worker.url)
    assert payload is None
    assert result.failure.kind == kind
    assert failure in result.stderr


def test_the_deadline_cancels_the_job(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "DEADLINE_GRACE_SECONDS", 0)
    worker.respond = _scripted([])

    payload, result = _run(tmp_path, worker.url, timeout=0)

    assert payload is None
    assert result.timed_out and result.failure.kind == "timeout"
    assert [call[0] for call in worker.calls] == ["POST", "DELETE", "GET"]
    assert result.log_path is not None


def test_passing_poll_errors_are_survived(worker, tmp_path):
    worker.respond = _scripted(
        [
            (500, "boom"),
            (502, "bad gateway"),
            (200, {"state": "done", "result": VERDICTS, "agent": AGENT_OK}),
        ]
    )
    payload, result = _run(tmp_path, worker.url)
    assert payload == VERDICTS and result.ok


def test_lasting_poll_errors_give_up(worker, tmp_path):
    worker.respond = _scripted([(500, "boom")] * workers.MAX_POLL_ERRORS)
    payload, result = _run(tmp_path, worker.url)
    assert payload is None and result.failure.kind == "unknown"


def test_a_missing_log_does_not_fail_the_run(worker, tmp_path):
    worker.respond = _scripted(
        [(200, {"state": "done", "result": VERDICTS, "agent": AGENT_OK})],
        log=(404, {"error": "log_unavailable"}),
    )
    payload, result = _run(tmp_path, worker.url)
    assert payload == VERDICTS and result.ok
    assert result.log_path is None


# --- the config ------------------------------------------------------------


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A minimal environment for load_config, with no .env to leak in."""
    monkeypatch.setattr(config_mod, "load_dotenv", lambda **_: None)
    for name in (
        "WSN_DEDUPE_VIA_WORKER",
        "WSN_PREFETCH_ENRICH_VIA_WORKER",
        "WSN_LIVE_VIA_WORKER",
        "WSN_REVIEW_VIA_WORKER",
        "WSN_PING_VIA_WORKER",
        "WSN_WORKER_NO_WEB_URL",
        "WSN_WORKER_NO_WEB_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    monkeypatch.setenv("LOOKAHEAD_DAYS", "28")
    monkeypatch.setenv("PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    return monkeypatch


def test_the_worker_is_off_by_default(env):
    cfg = config_mod.load_config()
    assert cfg.dedupe_via_worker is False


def test_the_flag_needs_an_address_and_a_token(env):
    env.setenv("WSN_DEDUPE_VIA_WORKER", "1")
    env.setenv("WSN_WORKER_NO_WEB_URL", "http://agent-no-web:8080")
    with pytest.raises(ConfigError, match="WSN_WORKER_NO_WEB_TOKEN"):
        config_mod.load_config()

    env.setenv("WSN_WORKER_NO_WEB_TOKEN", TOKEN)
    cfg = config_mod.load_config()
    assert cfg.dedupe_via_worker
    assert (cfg.worker_no_web_url, cfg.worker_no_web_token) == ("http://agent-no-web:8080", TOKEN)


def test_the_enrichment_flag_needs_the_no_web_worker_too(env):
    env.setenv("WSN_PREFETCH_ENRICH_VIA_WORKER", "1")
    with pytest.raises(ConfigError, match="WSN_PREFETCH_ENRICH_VIA_WORKER is set but WSN_WORKER_NO_WEB_URL"):
        config_mod.load_config()


def test_the_live_flag_needs_the_no_web_worker_too(env):
    env.setenv("WSN_LIVE_VIA_WORKER", "1")
    with pytest.raises(ConfigError, match="WSN_LIVE_VIA_WORKER is set but WSN_WORKER_NO_WEB_URL"):
        config_mod.load_config()


def test_the_review_flag_needs_the_no_web_worker_too(env):
    env.setenv("WSN_REVIEW_VIA_WORKER", "1")
    with pytest.raises(ConfigError, match="WSN_REVIEW_VIA_WORKER is set but WSN_WORKER_NO_WEB_URL"):
        config_mod.load_config()


def test_the_review_validates_against_the_package_schema(env):
    cfg = config_mod.load_config()
    assert cfg.review_via_worker is False
    assert cfg.review_schema_path == config_mod.REVIEW_SCHEMA_PATH
    assert cfg.review_schema_path.is_file()


def test_dedupe_validates_against_the_package_schema(env):
    cfg = config_mod.load_config()
    assert cfg.dedupe_schema_path == config_mod.DEDUPE_SCHEMA_PATH
    assert cfg.dedupe_schema_path.is_file()


# --- several jobs at once: submit and wait ---------------------------------


def _target(url):
    return config_mod.WorkerTarget(url, TOKEN, "WSN_WORKER_WEB_URL", "WSN_WORKER_WEB_TOKEN")


LANE = {"assignment": {"search": True, "regions": ["Italy"]}, "window": {}, "covered": []}
FINDINGS = {"source": {"name": "x", "url": None, "status": "ok"}, "candidates": [], "report": {}}


def test_wait_sees_three_jobs_through_done_timed_out_and_lost(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "DEADLINE_GRACE_SECONDS", 0)
    names: dict[str, str] = {}
    polls: dict[str, int] = {}

    def respond(method, path, body):
        if method == "POST":
            names[body["job_id"]] = body["input"]["assignment"]["regions"][0]
            return 202, {"job_id": body["job_id"], "state": "running"}
        job_id = path.split("/")[2]
        if path.endswith("/log"):
            return 200, f"log of {names[job_id]}"
        if method == "DELETE":
            return 200, {"state": "cancelled"}
        polls[job_id] = polls.get(job_id, 0) + 1
        name = names[job_id]
        if name == "done":
            if polls[job_id] < 2:
                return 200, {"state": "running"}
            return 200, {"state": "done", "result": FINDINGS, "agent": AGENT_OK}
        if name == "lost":
            return 404, {"error": "job_lost"}
        return 200, {"state": "running"}

    worker.respond = respond
    target = _target(worker.url)
    jobs = [
        workers.submit(
            target,
            "event_lane",
            {**LANE, "assignment": {"search": True, "regions": [name]}},
            model=None,
            timeout=0 if name == "slow" else 60,
            log_path=tmp_path / f"agent-{name}.log",
        )
        for name in ("done", "slow", "lost")
    ]
    assert all(isinstance(job, workers.Submitted) for job in jobs)

    (done, done_run), (slow, slow_run), (lost, lost_run) = workers.wait(jobs)

    assert done == FINDINGS and done_run.ok
    assert "log of done" in done_run.log_path.read_text(encoding="utf-8")
    assert slow is None and slow_run.timed_out and slow_run.failure.kind == "timeout"
    assert lost is None and lost_run.failure.kind == "job_lost"
    assert not any("model" in (call[3] or {}) for call in worker.calls if call[0] == "POST")


def test_a_busy_worker_queues_the_job_until_a_slot_frees(worker, tmp_path):
    posts: list[str] = []

    def respond(method, path, body):
        if method == "POST":
            posts.append(body["job_id"])
            if len(posts) <= 2:
                return 429, {"error": "worker busy"}
            return 202, {"job_id": body["job_id"], "state": "running"}
        if path.endswith("/log"):
            return 200, "log"
        return 200, {"state": "done", "result": FINDINGS, "agent": AGENT_OK}

    worker.respond = respond
    job = workers.submit(_target(worker.url), "event_lane", LANE, model=None, timeout=60, log_path=None)
    assert isinstance(job, workers.Submitted) and job.queued

    ((payload, run),) = workers.wait([job])

    assert payload == FINDINGS and run.ok
    assert len(posts) == 3 and len(set(posts)) == 1  # the same job id each time


def test_a_job_queued_past_its_timeout_fails_busy(worker, tmp_path):
    worker.respond = lambda method, path, body: (429, {"error": "worker busy"})
    job = workers.submit(_target(worker.url), "event_lane", LANE, model=None, timeout=0, log_path=None)
    ((payload, run),) = workers.wait([job])
    assert payload is None and run.failure.kind == "worker_busy"


def test_run_job_still_fails_busy_at_once(worker, tmp_path):
    worker.respond = lambda method, path, body: (429, {"error": "worker busy"})
    payload, result = _run(tmp_path, worker.url)
    assert payload is None and result.failure.kind == "worker_busy"
    assert len(worker.calls) == 1


def test_an_unset_target_names_its_variables(tmp_path):
    target = config_mod.WorkerTarget(None, None, "WSN_WORKER_WEB_URL", "WSN_WORKER_WEB_TOKEN")
    result = workers.submit(target, "event_lane", LANE, model=None, timeout=60, log_path=None)
    assert result.failure.kind == "worker_unreachable"
    assert "WSN_WORKER_WEB_URL" in result.stderr


def test_the_research_flag_needs_both_workers(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "load_dotenv", lambda **_: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u/d")
    monkeypatch.setenv("LOOKAHEAD_DAYS", "28")
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    monkeypatch.setenv("PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("WSN_RESEARCH_VIA_WORKER", "1")
    monkeypatch.setenv("WSN_WORKER_WEB_URL", "http://agent-web:8080")
    monkeypatch.setenv("WSN_WORKER_WEB_TOKEN", "web")
    for name in ("WSN_WORKER_NO_WEB_URL", "WSN_WORKER_NO_WEB_TOKEN", "WSN_DEDUPE_VIA_WORKER"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="WSN_WORKER_NO_WEB_URL"):
        config_mod.load_config()


@pytest.mark.parametrize(("raw", "limit"), [(None, 20), ("5", 5), ("0", 0)])
def test_the_seed_limit(tmp_path, monkeypatch, raw, limit):
    _minimal_env(tmp_path, monkeypatch)
    if raw is None:
        monkeypatch.delenv("WSN_SEED_LIMIT", raising=False)
    else:
        monkeypatch.setenv("WSN_SEED_LIMIT", raw)
    assert config_mod.load_config().seed_limit == limit


@pytest.mark.parametrize("raw", ["-1", "many"])
def test_a_bad_seed_limit_is_refused(tmp_path, monkeypatch, raw):
    _minimal_env(tmp_path, monkeypatch)
    monkeypatch.setenv("WSN_SEED_LIMIT", raw)
    with pytest.raises(ConfigError, match="WSN_SEED_LIMIT"):
        config_mod.load_config()


def _minimal_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "load_dotenv", lambda **_: None)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u/d")
    monkeypatch.setenv("LOOKAHEAD_DAYS", "28")
    monkeypatch.setenv("WORK_DIR", str(tmp_path))
    monkeypatch.setenv("PROJECT_DIR", str(tmp_path))
    for name in ("WSN_RESEARCH_VIA_WORKER", "WSN_DEDUPE_VIA_WORKER"):
        monkeypatch.delenv(name, raising=False)
