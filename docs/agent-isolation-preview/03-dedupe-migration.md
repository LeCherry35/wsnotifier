# Step 3 — Dedupe migration

## Goal

Switch `_dedupe` to the worker behind a flag, changing nothing that happens after the agent's answer exists.

## Prompt and schema in the package

The worker image has no `.claude`, so the brief and the schema move into the package. `app` and the worker then read the same schema file.

```
wsnotifier/agents/__init__.py
wsnotifier/agents/dedupe/prompt.md     # the brief
wsnotifier/agents/dedupe/schema.json   # the contract
```

- `schema.json` is a copy of `.claude/skills/wakesurf-dedupe/reference/schema.json`.
- `prompt.md` is `SKILL.md` without the file-path paragraph. It says the input is the candidate list on stdin and the answer is the verdict object. The judgement rules are unchanged.
- `pyproject.toml` ships both:

  ```toml
  [tool.setuptools.package-data]
  "wsnotifier.agents" = ["*/*.md", "*/*.json"]
  ```

- `Config.dedupe_schema_path` points at the package file instead of `DEDUPE_SCHEMA_RELPATH`, so both paths validate against one schema.
- The legacy skill still tells its agent to read `reference/schema.json`, so that copy stays. A test asserts it is byte-identical to the package file, so the two cannot drift. The skill is deleted only when the legacy dedupe path is.

## The client: `wsnotifier/workers.py`

Stdlib `urllib` and `json`, so `app` gains no dependency.

```python
def run_job(cfg, kind, input, *, model, timeout, log_path) -> tuple[dict | None, AgentResult]
```

1. Generate `job_id` (`uuid4`) and log it, so a lost run can be found in the worker log.
2. `POST /jobs`. If no answer arrives and the request may still have reached the worker (a timeout, or a connection dropped mid-answer), ask once more with the same body and `X-WSN-Job-Retry: 1`. That request never creates a job. It returns the job if the worker has it, and polling carries on; `404` means the job never arrived, which is `job_lost`. A refused connection or a DNS failure never reached the worker, so it is `worker_unreachable` at once, with no retry.
3. Poll `GET /jobs/{job_id}` every 15 s until `done` or `failed`, or until the deadline (`timeout` plus 60 s). On the deadline, `DELETE` and report `timeout`.
4. `GET /jobs/{job_id}/log` and write it to `log_path`. A failure here is only noted; a missing log never fails a run.
5. Return the result, plus an `AgentResult` rebuilt from the job's `agent` fields.

Errors become `AgentResult`s whose `classify()` names them. A failure only the worker can know arrives as the new `AgentResult.failure_kind`, which `classify` takes as given and which makes `.ok` false:

- `agent_failed` from the worker is rebuilt from its `agent` fields and classified like a local run, so an expired token is still `auth`;
- `invalid_output`, `no_output` and `result_too_large` (counted as `invalid_output`) keep their names;
- the job's own deadline is `timeout`; anything else is `unknown`, with the worker's word in stderr;
- up to three failed polls in a row are tolerated, since one dropped request is not worth losing a paid run over.

The client never uses a proxy (`ProxyHandler({})`), so neither `HTTPS_PROXY` nor the Windows system proxy can route a call to the worker off the host.

The worker failures need three new entries in `FAILURE_KINDS` and `FAILURE_HINTS` in `agent.py`:

| Kind | When | Hint |
|---|---|---|
| `worker_unreachable` | connection refused, DNS failure, `401` | Is the `agents` profile up, and do the token and its hash match? |
| `worker_busy` | `429` | Another agent job is running on the worker; it retries next run. |
| `job_lost` | `404` while polling | The worker restarted mid-job; it retries next run. |

`reports.failure_kind` has a check constraint built from `FAILURE_KINDS` (`ck_reports_failure_kind` in `models.py`). The migration `a9c3e5f17b42_worker_failure_kinds` widens it, so a worker failure can close dedupe's `kind='dedupe'` row (`d3a7f1c58e20`) and a migrated database and a `create_all`-built one agree.

## Config

Three fields, read in `config.py` like their neighbours:

- `dedupe_via_worker: bool` from `WSN_DEDUPE_VIA_WORKER`;
- `worker_no_web_url: str | None`;
- `worker_no_web_token: str | None`.

If the flag is set and either of the other two is missing, raise `ConfigError` at startup, naming the variable.

## The switch in `_dedupe`

One branch, in a helper `_dedupe_agent(cfg, found)` that `_dedupe` calls where it used to call `agent_mod.run_dedupe_agent`:

```python
if not cfg.dedupe_via_worker:
    return agent_mod.run_dedupe_agent(cfg, cfg.agent_log_path("dedupe"))
cfg.dedupe_output_path.unlink(missing_ok=True)
payload, result = workers_mod.run_job(
    cfg, "dedupe", found,
    model=cfg.dedupe_model, timeout=cfg.run_timeout_seconds,
    log_path=cfg.agent_log_path("dedupe"), log=_log,
)
if payload is not None:
    cfg.dedupe_output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
return result
```

The `unlink` deletes any stale `dedupe-output.json` first, as `_run` does for the legacy agent. A stale file must never be read as this run's answer.

Everything after the call stays as it is:

- the `kind='dedupe'` report row, opened before the call and closed from the common `AgentResult`;
- `_log(_agent_log(result))`, `_agent_failed`, `_agent_ok`;
- `load_and_validate(cfg.dedupe_output_path, cfg.dedupe_schema_path)`;
- `--review` prints and applies nothing; `--from-output` re-reads both files without any agent;
- `dedupe.apply`, the commit, `_delete_retired` and `alerts.notify_dedupe`.

`review-feed` reaches the same branch through `_dedupe(..., flagged=pairs, trigger="review-feed")`, so it switches with the same flag.

## Acceptance

With the flag off, behaviour and tests are unchanged. With the flag on, `wsnotifier dedupe --review` prints verdicts from the worker, writes both files, and a following `--from-output` applies them.
