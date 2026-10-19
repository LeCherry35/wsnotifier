# Diagrams

What runs when, and what it touches. The sources of truth are
`wsnotifier/cli.py`, `docker/crontab` and `compose.yaml`; the reasoning is in the
docs linked from each section.

## The shape every pipeline shares

Plain Python on both sides, agent jobs on the workers in the middle, JSON
between them. Shaded boxes are the only ones that cost money.

```mermaid
flowchart LR
    db[("Postgres")] --> ex["export step<br/>plain Python, in app"]
    ex --> inp["input JSON<br/>in WORK_DIR"]
    inp --> jobs["one job per lane or event<br/>HTTP to a worker"]
    jobs --> lanes["claude -p on agent-web<br/>or agent-no-web"]
    lanes --> ans["answers, written by app<br/>findings/*.json"]
    ans --> merge["research only:<br/>one merge job"]
    ans --> out["one output JSON<br/>assembled by Python"]
    merge --> out
    out --> val["validate<br/>against schema.json"]
    val --> fin["ingest, or print<br/>plain Python"]
    fin --> db
    lanes -.-> log["agent-*.log<br/>fetched back from the worker"]

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class lanes,merge llm
```

`dedupe`, `review-feed` and `wsdb-audit` send one job and get one answer; no
lanes. `wsdb-audit`'s agent reads wsdb through the MCP server instead of being
handed data.
`docs/workers.md` has the kinds.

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
        app["app · profile cron<br/>supercronic as PID 1<br/>the wsnotifier CLI, no Claude CLI"]
        nw["agent-no-web · profile cron<br/>claude -p, no tools"]
        aw["agent-web · profile cron<br/>claude -p, WebFetch + WebSearch"]
        mcp["mcp · profile mcp<br/>read-only MCP server"]
        caddy["caddy · profile mcp-tls<br/>TLS terminator"]
        bot["bot · profile bot<br/>wsnotifier-bot"]
    end

    tg["Telegram Bot API"]
    claude["Anthropic API"]
    web["organizer sites,<br/>YouTube watch pages"]

    app -->|"read + write"| db
    mcp -->|"SELECT only<br/>the wsn_ro role"| db
    app -->|"channel token"| tg
    app -->|"jobs over HTTP<br/>internal networks"| nw
    app -->|"jobs over HTTP<br/>internal networks"| aw
    nw -->|"anthropic-egress<br/>Anthropic hosts only"| claude
    aw -->|"web-egress<br/>public addresses only"| claude
    aw -->|"web-egress"| web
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
    e0 -.->|"best effort"| c0
    e0 --> c0["cwsa-research<br/>thecwsa.org → parse → diff → ingest"]
    c0 -.->|"fails: alert,<br/>CWSA lane forced back"| e1
    c0 --> e1["export → known-events.json<br/>+ iwwf-covered.json + seeds.json"]
    e1 -->|"fails"| dead["report: failed<br/>exit 1"]
    e1 --> e2["registry → registry.json<br/>[] is search only"]
    e2 -->|"no active row"| dead
    e2 --> e4

    e4["agent: lanes + merge on the workers<br/>(docs/workers.md)"] -->|"agent failure or timeout"| dead2["report: failed_agent<br/>nothing ingested"]
    e4 --> mj["findings/ + merge.json"]
    mj --> asm["assemble → research-output.json"]
    asm --> val{"validate"}
    val -->|"invalid"| dead
    val --> chk["research_checks<br/>window, no-op corrections"]
    chk --> ing["ingest, one transaction<br/>prefetched records dropped"]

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
        s1["live-export: read YouTube<br/>todays-events.json + live-events/"] --> s2["one lane per event<br/>with a video to judge"]
        s2 --> s3["livestream.assemble<br/>livestream-output.json"]
        s3 --> s4["live-validate"]
        s4 --> s5["store every broadcast reported,<br/>for any day of the run;<br/>placeholder starts ignored"]
        s5 --> es[("event_streams")]
        s5 --> s6["open a watch on every<br/>event still unresolved"]
        s6 --> sw[("stream_watches<br/>unique on event_id, watch_day")]
        s5 --> leads[("resource_leads,<br/>resources.youtube_channels_url")]
    end

    subgraph ladder["every 15 min — wsnotifier live-due"]
        dn["open a watch, due now, on each event<br/>whose day at the venue has no stream link"] --> d1
        dn --> sw
        d1{"any watch due?<br/>asked before the lock"} -->|no| d0["exit — no lock,<br/>no agent, no row"]
        d1 -->|yes| d2["take the lock the sweep shares"]
        d2 --> d3["lanes — due events with a new video;<br/>the rest keep their answer"]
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
        m1["live"] -->|"&&"| m2["iwwfea"] -->|"&&"| m3["post-today"]
    end

    subgraph tick["*/15 * * * *"]
        direction LR
        t1["live-due"] -->|";"| t2["iwwfea"] -->|"&&"| t3["post-today --refresh"]
    end

    subgraph times["13,43 * * * *"]
        direction LR
        s1["stream-times"]
    end
```

What `iwwfea` does: no agent, a few HTTP requests.

```mermaid
flowchart TD
    ls["iwwfea"] --> ea["every event running today"]
    ea --> code{"an IWWF code stored?"}
    code -->|no| learn["read it off the event's EMS page"]
    learn -->|"none"| stamp["stamp iwwf_ea_checked_at,<br/>leave it a day"]
    learn -->|found| lists
    code -->|yes| lists["count the start list;<br/>HEAD the results file"]
    lists --> ev[("events<br/>iwwf_ea_*")]
```

## What a post does when something changes

`post-today --refresh`, per event (`publish.update_day`). The event's day is the
date at its venue.

```mermaid
flowchart TD
    p["post-today --refresh"] --> q{"a post for this event<br/>already?"}
    q -->|no| send["sendMessage"]
    q -->|yes| x{"a new day at the venue,<br/>or a roundup below the post?"}
    x -->|yes| k{"readers commented<br/>under it?"}
    k -->|no| del["delete it"] --> re
    k -->|yes| keep["leave it up (kept_at)"] --> re
    re["sendMessage<br/>then re-post its chapter comments"]
    x -->|no| c{"text changed?"}
    c -->|no| skip["unchanged — no API call"]
    c -->|yes| edit["editMessageText"]
```

## The resource survey

`docs/resources.md`. Parked: it runs only where the Claude CLI is installed,
not in `app` (`docs/workers.md` § *Parked*).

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
    iwwfea["iwwfea"] -->|"iwwf_ea_* only"| events
    times["stream-times"] -->|"started_at, ended_at, live_seen_at, day"| streams
    timecodes["timecodes"] --> chapters[("stream_timecodes")]
    source["source"] --> resources[("resources")]
    source --> reports
    posts["post-*"] --> tp[("telegram_posts")]
    posts -->|"final post only"| riders[("sportsmen, medals")]
    results["results (agent)"] --> riders
    results -->|"podiums, results_*"| events
    dedupe["dedupe / merge / alias"] --> riders
    dedupe --> locations
    dedupe -->|"merges duplicates"| events
    dedupe -->|"retires the duplicate's posts"| tp
    dedupe --> nd[("not_duplicates")]
    review["review-feed"] --> reports
    audit["wsdb-audit"] --> reports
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
