# Preview architecture

What exists after the pilot. Everything not shown here — the other pipelines, `wsdb-mcp`, `caddy`, `bot` — is unchanged.

```mermaid
flowchart LR
    anthropic[Anthropic API]
    telegram[Telegram API]

    db[(db)]
    app["app (cron)"]
    worker[agent-no-web]
    proxy[anthropic-egress]

    app <-->|domain read/write| db
    app -->|"HTTP jobs (agents network)"| worker
    worker -->|"HTTPS via proxy (agents network)"| proxy
    proxy -->|egress network| anthropic

    app --> telegram
    app -->|legacy claude -p, all other pipelines| anthropic
```

- `app` is unchanged except for one branch in `_dedupe` and a small HTTP client. It still runs the legacy agent for every other pipeline, and for dedupe when the flag is off.
- `agent-no-web` runs `claude -p` with no tools, one job at a time. It has no database credentials, no Telegram token, no project files and no route to `db`.
- `anthropic-egress` is the worker's only way out, and it allows only the Anthropic API.

## One dedupe run

```mermaid
sequenceDiagram
    participant cron as cron (app)
    participant app as app: _dedupe
    participant files as /work files (app only)
    participant w as agent-no-web
    participant c as claude -p (no tools)

    cron->>app: wsnotifier dedupe / review-feed
    app->>app: dedupe.candidates()
    app->>files: dedupe-candidates.json
    app->>w: POST /jobs {job_id, kind: dedupe, input: candidates}
    w-->>app: 202
    w->>c: system prompt = dedupe brief, stdin = candidates
    c-->>w: JSON envelope with structured verdicts
    w->>w: validate against schema (one repair turn if invalid)
    loop every 15 s until done or deadline
        app->>w: GET /jobs/{job_id}
    end
    w-->>app: done, verdicts, agent fields
    app->>w: GET /jobs/{job_id}/log
    app->>files: agent-dedupe.log, dedupe-output.json
    app->>app: load_and_validate → dedupe.apply → commit
    app->>app: _delete_retired → notify_dedupe
```

From the moment `dedupe-output.json` is written, the run is identical to today's: the same validation, the same `--review` and `--from-output` behaviour, the same merge transaction, Telegram cleanup and alerts.

## Trust rule

The worker returns a proposal. `app` validates it against the package-owned schema and against the candidates it sent, then applies it in its own transaction. The worker cannot change anything.
