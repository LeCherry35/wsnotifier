# Diagrams

What runs when, and what it touches. The sources of truth are
`wsnotifier/cli.py`, `docker/crontab` and `compose.yaml`; the reasoning is in the
docs linked from each section.

## The shape every pipeline shares

Plain Python on both sides, one agent in the middle, one JSON file between
them. Shaded boxes are the only ones that cost money.

```mermaid
flowchart LR
    db[("Postgres")] --> ex["export step<br/>plain Python"]
    ex --> inp["input JSON<br/>in WORK_DIR"]
    inp --> orch["claude -p<br/>skill orchestrator"]
    orch --> lanes["collector subagents<br/>findings/*.json<br/>six in flight"]
    lanes --> orch
    orch --> out["one output JSON"]
    out --> val["validate<br/>against schema.json"]
    val --> fin["ingest, or print<br/>plain Python"]
    fin --> db
    orch -.-> log["agent-[report id].log"]

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class orch,lanes llm
```

`timecodes` is the exception: one agent, no collectors, no network.

## The processes

No bare `docker compose up -d` starts more than the database. What faces the
internet holds neither the write credential nor the agent token
(`docs/mcp.md`, `docs/bot.md`).

```mermaid
flowchart TB
    internet(("the internet"))

    subgraph host["one host, docker compose"]
        direction TB
        db[("db<br/>postgres:17-alpine")]
        app["app · profile cron<br/>supercronic as PID 1<br/>the wsnotifier CLI"]
        mcp["mcp · profile mcp<br/>read-only MCP server"]
        caddy["caddy · profile mcp-tls<br/>TLS terminator"]
        bot["bot · profile bot<br/>wsnotifier-bot"]
    end

    tg["Telegram Bot API"]
    claude["Claude Code CLI"]
    web["organizer sites,<br/>YouTube watch pages"]

    app -->|"read + write"| db
    mcp -->|"SELECT only<br/>the wsn_ro role"| db
    app -->|"channel token"| tg
    app -->|"subscription token"| claude
    app --> web
    caddy --> mcp
    internet --> caddy
    bot -->|"MCP over HTTP"| mcp
    bot -->|"second bot token<br/>private chat only"| tg
    bot --> claude

    classDef exposed fill:#fee2e2,stroke:#b91c1c,color:#000
    class caddy,mcp exposed
```

## The research pipeline

`docs/commands.md` § *Research*.

```mermaid
flowchart TD
    start["research"] --> lock{"advisory lock free?"}
    lock -->|no| out0["report: locked_out<br/>exit 0"]
    lock -->|yes| row["open the reports row<br/>committed up front"]

    row --> e0["iwwf-research<br/>EMS → parse → diff → ingest"]
    e0 -.->|"best effort"| e1
    e0 --> e1["export → known-events.json<br/>+ iwwf-covered.json"]
    e1 -->|"fails"| dead["report: failed<br/>exit 1"]
    e1 --> e2["registry → registry.json"]
    e2 -->|"fails, or empty"| dead
    e2 --> e4

    e4["agent<br/>bounded by RUN_TIMEOUT_SECONDS"] -->|"non-zero exit, or timeout"| dead2["report: failed_agent<br/>nothing ingested"]
    e4 --> out["research-output.json"]
    out --> val{"validate"}
    val -->|"invalid"| dead
    val --> ing["ingest, one transaction<br/>IWWF-owned records dropped"]

    ing --> ev[("events<br/>new_events inserted<br/>changed_events applied")]
    ing --> close["close the reports row<br/>in a fresh session"]

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class e4 llm
```

## The livestream check and its retry ladder

`docs/schedule.md` § *The retry ladder*.

```mermaid
flowchart TD
    subgraph sweep["07:02 — wsnotifier live"]
        s1["live-export<br/>todays-events.json + live-events/ + platforms.json"] --> s2["agent<br/>one lane per event"]
        s2 --> s3["livestream-output.json"]
        s3 --> s4["live-validate"]
        s4 --> s5["store every broadcast reported,<br/>for any day of the run"]
        s5 --> es[("event_streams")]
        s5 --> s6["open a watch on every<br/>event still unresolved"]
        s6 --> sw[("stream_watches<br/>unique on event_id, watch_day")]
        s5 --> leads[("resource_leads")]
    end

    subgraph ladder["every 15 min — wsnotifier live-due"]
        d1{"any watch due?<br/>asked before the lock"} -->|no| d0["exit — no lock,<br/>no agent, no row"]
        d1 -->|yes| d2["take the lock the sweep shares"]
        d2 --> d3["agent — those events only"]
        d3 -->|"a stream is found"| d4["close the watch"]
        d3 -->|"nothing yet"| d5{"a start time stored<br/>for this day?"}
        d5 -->|"yes, still ahead"| d6["ask again when it starts"]
        d5 -->|"no, or already past"| d7["ask again in STREAM_RETRY_HOURS"]
        d6 --> d8{"past STREAM_DEADLINE_HOUR<br/>at the venue?"}
        d7 --> d8
        d8 -->|yes| d9["give the day up"]
        d8 -->|no| sw
    end

    sw --> d1
    d4 --> es

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class s2,d3 llm
```

## The day-of loop

`&&` where the next job reads what the previous one wrote; `;` after the only job
that can fail because the agent failed (`docs/schedule.md`).

```mermaid
flowchart LR
    subgraph morning["2 7 * * *"]
        direction LR
        m1["live"] -->|"&&"| m2["live-state"] -->|"&&"| m3["post-today"]
    end

    subgraph tick["*/15 * * * *"]
        direction LR
        t1["live-due"] -->|";"| t2["live-state"] -->|"&&"| t3["post-today --refresh"]
    end
```

What `live-state` does: no agent, a few HTTP requests.

```mermaid
flowchart TD
    ls["live-state"] --> ea["every event running today"]
    ea --> code{"an IWWF code stored?"}
    code -->|no| learn["read it off the event's EMS page"]
    learn -->|"none"| stamp["stamp iwwf_ea_checked_at,<br/>leave it a day"]
    learn -->|found| lists
    code -->|yes| lists["count the start list;<br/>HEAD the results file"]
    lists --> ev[("events<br/>iwwf_ea_*")]

    ls --> rows["every open event_streams row"]
    rows --> probe["youtube.probe_page<br/>one GET"]
    probe --> rec["streams.record_broadcast<br/>live_at, ended_at written once"]
    rec --> es[("event_streams")]

    rec --> miss{"missed?"}
    miss -->|no| done["done"]
    miss -->|yes| ch["ytchannel.aired_on<br/>read the channel's tab once"]
    ch --> keep["keep what aired that day,<br/>matched on channel and time"]
    keep --> es
```

## The broadcast lifecycle

Recomputed every tick from `starts_at`, `live_at`, `ended_at`. Only
`telegram_posts.stream_phase` remembers the previous phase.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> scheduled: the check stores a row
    scheduled --> starting_soon: within an hour of a known start
    scheduled --> live: the probe sees it running
    starting_soon --> live: the probe sees it running
    starting_soon --> missed: hours late, never live, page read since
    live --> finished: the probe reads endTimestamp
    finished --> [*]
    missed --> [*]: the link is dropped
```

## What a post does when something changes

`post-today --refresh`, per event (`publish.update_day`).

```mermaid
flowchart TD
    p["post-today --refresh"] --> q{"a post for this event<br/>already?"}
    q -->|no| send["sendMessage"]
    q -->|yes| c{"text, phase or day changed?"}
    c -->|no| skip["unchanged — no API call"]
    c -->|yes| x{"going live, or a new day,<br/>and the run not over?"}
    x -->|no| edit["editMessageText<br/>notifies nobody"]
    x -->|yes| re["delete + re-send<br/>then re-post its chapter comments"]
```

## The resource survey

`docs/resources.md`.

```mermaid
flowchart LR
    urls["source [URL ...]<br/>or the leads queue"] --> t["resource-targets.json"]
    known["source-export<br/>→ known-resources.json"] --> ag
    t --> ag["agent<br/>one collector per platform"]
    ag --> out["resource-output.json"]
    out --> v["source-validate"]
    v --> i["source-ingest"]
    i --> res[("resources")]
    res --> reg["registry.json<br/>— research's lanes"]
    live["every live run"] -.->|"proposes the platforms<br/>it found broadcasts on"| leads[("resource_leads")]
    leads --> urls

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class ag llm
```

## Who writes which table

```mermaid
flowchart LR
    research["research"] --> events[("events")]
    research --> reports[("reports")]
    research --> locations[("locations")]
    live["live / live-due"] --> streams[("event_streams")]
    live --> watches[("stream_watches")]
    live --> leads[("resource_leads")]
    live --> reports
    live -->|"resource_id only"| events
    lstate["live-state"] --> streams
    lstate -->|"iwwf_ea_* only"| events
    timecodes["timecodes"] --> chapters[("stream_timecodes")]
    source["source"] --> resources[("resources")]
    source --> reports
    posts["post-*"] --> tp[("telegram_posts")]
    posts -->|"final post only"| riders[("sportsmen, medals")]
    results["results (agent)"] --> riders
    results -->|"podiums, results_*"| events
    dedupe["dedupe / merge / alias"] --> riders
    dedupe --> locations
    dedupe --> nd[("not_duplicates")]
    readers["the MCP server<br/>and the chat bot"] -.->|"SELECT only"| ten[("ten of the tables")]
```

Every event points at a `locations` row (`events.location_id`, NOT NULL). Each
ingest matches venue, city and country against the stored places, ignoring case
and outer whitespace, and inserts only new ones; a corrected place moves the
event and keeps the old row (`wsnotifier/locations.py`). A place whose venue and
city are both among one stored row's names or `aliases` is that row, so a merged
duplicate is not recreated (docs/iwwf.md § *Duplicates and aliases*).

Only `research` writes an event's catalogue fields. The day-of jobs write
pipeline-owned columns only (`resource_id`, `iwwf_ea_*`,
`athletes_recorded_at`), which are not in
`Event.SCHEMA_FIELDS`, so no research pass can clear them.
