# Diagrams

The same system the other files argue in prose, drawn. Nothing here is a source
of truth — `wsnotifier/cli.py`, `docker/crontab` and `compose.yaml` are — but a
picture answers *what runs when, and what does it touch* faster than any of them.

Mermaid, so GitHub renders it in place and it stays a text file that diffs.

- [The shape all three pipelines share](#the-shape-all-three-pipelines-share)
- [The processes](#the-processes)
- [The research pipeline](#the-research-pipeline)
- [The livestream check and its retry ladder](#the-livestream-check-and-its-retry-ladder)
- [The day-of loop](#the-day-of-loop)
- [The broadcast lifecycle](#the-broadcast-lifecycle)
- [What a post does when something changes](#what-a-post-does-when-something-changes)
- [The resource survey](#the-resource-survey)
- [Who writes which table](#who-writes-which-table)

---

## The shape all three pipelines share

Deterministic Python on both sides, one LLM in the middle, and a **single JSON
file** as the whole of the contract between them. Every chain in this project is
this drawing with different nouns.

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

The shaded boxes are the only ones that cost money. The orchestrator never
fetches anything itself — it plans lanes and reads their files back, so the raw
pages stay out of the context that does the merge (`docs/commands.md` §
*The fan-out*).

## The processes

Five services and four compose profiles, so no bare `docker compose up -d` starts
more than the database. What faces the internet holds neither the write
credential nor the agent token — that split is the point of the drawing.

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

`app` is the only writer. `mcp` gets three named environment variables rather
than `env_file: .env`, so the channel token, the agent token and the read-write
`DATABASE_URL` are simply absent from the environment of the process reachable
from outside (`docs/mcp.md`). The bot is a second bot from a second process,
sharing no credential with the publisher (`docs/bot.md`).

## The research pipeline

`wsnotifier research`, Thursday and Sunday at 06:00. The only job on a fixed
schedule that calls the agent, and the only one that costs anything.

```mermaid
flowchart TD
    start["research"] --> lock{"advisory lock free?"}
    lock -->|no| out0["report: locked_out<br/>exit 0"]
    lock -->|yes| row["open the reports row<br/>committed up front"]

    row --> e1["export → known-events.json"]
    e1 -->|"fails — the only dedup guard there is"| dead["report: failed<br/>exit 1"]
    e1 --> e2["registry → registry.json"]
    e2 -->|"fails, or comes back empty"| dead
    e2 --> e3["prefetch → iwwf-prefetch.json"]
    e3 -.->|"best effort: a failure costs the run<br/>its IWWF leads and nothing else"| e4
    e3 --> e4

    e4["agent<br/>bounded by RUN_TIMEOUT_SECONDS"] -->|"non-zero exit, or timeout"| dead2["report: failed_agent<br/>nothing ingested"]
    e4 --> out["research-output.json"]
    out --> val{"validate against<br/>the skill's schema.json"}
    val -->|"invalid — every error, not the first"| dead
    val --> ing["ingest, one transaction"]

    ing --> ev[("events<br/>new_events inserted<br/>changed_events applied")]
    ing --> close["close the reports row in a fresh<br/>session, so it survives a<br/>rolled-back ingest"]

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class e4 llm
```

Three guards live inside that ingest and none of them is expressible in the
schema — an unmatched `id`, an unrecognised timezone, a correction that would
leave an event with neither city nor venue. `docs/commands.md` § *research*
states each and why.

This run posts nothing. The Monday roundups do that, off data fetched the day
before.

## The livestream check and its retry ladder

A stream link is the one fact about a competition that reliably does not exist in
the morning, so the check is allowed to come back and ask again. The sweep runs
once; the ladder walks whatever it could not answer.

```mermaid
flowchart TD
    subgraph sweep["07:02 — wsnotifier live"]
        s1["live-export<br/>todays-events.json + platforms.json"] --> s2["agent<br/>one lane per event of the day"]
        s2 --> s3["livestream-output.json"]
        s3 --> s4["live-validate"]
        s4 --> s5["store every broadcast reported,<br/>days it was not asked about included"]
        s5 --> es[("event_streams")]
        s5 --> s6["then open a watch on every<br/>event still unresolved"]
        s6 --> sw[("stream_watches<br/>unique on event_id, watch_day")]
        s5 --> leads[("resource_leads<br/>the platforms it met")]
    end

    subgraph ladder["every 15 min — wsnotifier live-due"]
        d1{"any watch due?<br/>one indexed query, asked<br/>before the lock is touched"} -->|no| d0["exit — no lock,<br/>no agent, no row"]
        d1 -->|yes| d2["take the lock the sweep shares"]
        d2 --> d3["agent — those events only<br/>due-events.json → livestream-due-output.json"]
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

The order inside the sweep is load-bearing: the check's answer is stored
**before** the watches are seeded, because an event nothing was resolved for can
still have had a start time found for it this very run — and that hour is exactly
when it is worth looking again.

An event starting at or after the deadline hour keeps its look, or an evening
final would be given up on before the first heat.

## The day-of loop

Two lines in `docker/crontab`, and the separators between the jobs differ on
purpose: `&&` where the next job renders what the previous one has just written,
`;` after the only job that can fail because an agent failed.

```mermaid
flowchart LR
    subgraph morning["2 7 * * * — the sweep, once"]
        direction LR
        m1["live"] -->|"&&"| m2["live-state"] -->|"&&"| m3["post-today"]
    end

    subgraph tick["*/15 * * * * — the ladder, then the probe"]
        direction LR
        t1["live-due"] -->|";"| t2["live-state"] -->|"&&"| t3["post-today --refresh"]
    end

    m1 -.-> n1["a sweep that never won the lock exits<br/>non-zero, so the day loses its posts<br/>rather than publishing yesterday's links"]
    t1 -.-> n2["the only job here that calls the agent.<br/>Under && a lapsed token took the probe and<br/>the refresh with it, and could leave a<br/>finished broadcast posted as LIVE NOW"]
    t2 -.-> n3["always exits 0, which is what<br/>makes the && after it safe"]
```

What that middle job actually does — no agent, a handful of HTTP requests, and on
most days no broadcast to probe at all. Two passes, and the order matters: the
competition's own lifecycle is read first, because an event with no stream still
has a start list.

```mermaid
flowchart TD
    ls["live-state"] --> ea["every event running today<br/>— the competition's own lifecycle"]
    ea --> code{"an IWWF code stored?"}
    code -->|no| learn["read it off the EMS detail page<br/>events.source_url points at"]
    learn -->|"none, or not on that platform"| stamp["stamp iwwf_ea_checked_at,<br/>leave it a day"]
    learn -->|found| lists
    code -->|yes| lists["count the start list;<br/>HEAD the combined results file"]
    lists --> ev[("events<br/>iwwf_ea_riders / _countries,<br/>iwwf_ea_results_at once")]

    ls --> rows["every event_streams row for today<br/>that is not already closed"]
    rows --> probe["youtube.probe_page<br/>one GET: the page and its channel"]
    probe --> read["read the JSON the watch page embeds"]
    read --> f1["startTimestamp<br/>— once a stream exists"]
    read --> f2["the offline slate's scheduledStartTime<br/>— the scheduled hour before one does"]
    read --> f3["isLiveNow"]
    read --> f4["endTimestamp"]
    f1 --> rec["streams.record_broadcast<br/>writes live_at and ended_at once<br/>each, and never clears them"]
    f2 --> rec
    f3 --> rec
    f4 --> rec
    rec --> es[("event_streams")]

    rec --> miss{"a known start, no live_at,<br/>STREAM_MISSED_AFTER_HOURS past it, and<br/>read by a probe since that deadline?"}
    miss -->|no| done["done"]
    miss -->|yes| rescue["the channel stood the video up and<br/>streamed to its default key instead"]
    rescue --> ch["ytchannel.aired_on<br/>one request: that channel's tab"]
    ch --> keep["keep whatever ran inside the day at<br/>the venue — live/ended only, matched<br/>on the channel and the clock, never<br/>on the title"]
    keep --> es
```

Reading only `startTimestamp` returned nothing for every broadcast that had not
started, which is precisely when a day-of post needs an hour: `starts_at` is what
orders the parts of a day and tells a mirror from a part. The slate is the second
read, and it is what lets the recovery above fire at all — `missed` is a verdict
about a **known** start that nothing was ever seen behind.

## The broadcast lifecycle

Recomputed on every tick from three columns — `starts_at`, `live_at`, `ended_at`
— and never stored as a transition. The only thing that remembers a *previous*
phase is `telegram_posts.stream_phase`, which is what makes going live a crossing
rather than a state.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> scheduled: the check stores a row
    scheduled --> starting_soon: within an hour of a known start
    scheduled --> live: the probe sees it running
    starting_soon --> live: the probe sees it running
    starting_soon --> missed: STREAM_MISSED_AFTER_HOURS past its hour, never seen live,
        and a probe read the page since
    live --> finished: the probe reads endTimestamp
    finished --> [*]
    missed --> [*]: the link is dropped from the post

    note right of missed
        Concluded, not read — the one
        verdict built on an absence.
        So it is asked only of a stored
        row, and only of a permanent
        YouTube URL.
    end note
```

Only the two phases the probe *watched happen* carry any copy — 🔴 LIVE NOW and
✅ Finished. `scheduled` means nothing has been learned yet, and `starting_soon`
means a published hour came round, which is not a broadcast starting. A post
makes no predictions, which is why it carries no start times either.

Per broadcast, not per day: a feed that drops and restarts is several videos with
a row each. The day's phase is then an answer about the set
(`render.phase_of_day`) — live while any part is running, finished only once
every part has ended.

## What a post does when something changes

One message per event for the whole run, edited in place. Two crossings delete
and re-send, so the channel is actually told.

```mermaid
flowchart TD
    p["post-today --refresh"] --> q{"a post for this event<br/>in this chat already?"}
    q -->|no| send["sendMessage — the first post"]
    q -->|yes| c{"has the rendered text<br/>actually changed?"}
    c -->|no| skip["skipped — no API call"]
    c -->|yes| x{"crossing into live,<br/>or reaching a new day?"}
    x -->|no| edit["editMessageText. Keeps the message id,<br/>its place in the channel and every link<br/>shared to it. Notifies nobody."]
    x -->|yes| re["delete + re-send,<br/>so the channel is told"]
    x -.->|"once the run is over,<br/>both crossings are refused"| edit
```

`post_day` is clamped to the run's last day and `going_live` is refused outright
past it, so the final version — 📼 All days, one line per day of the run — is
always an edit, never a fresh notification about a competition that is over.

## The resource survey

`wsnotifier source`, the one chain with no schedule. Platforms enter the table
when an operator decides they should.

```mermaid
flowchart LR
    urls["source [URL ...]<br/>or what the leads queue holds"] --> t["resource-targets.json"]
    known["source-export<br/>→ known-resources.json"] --> ag
    t --> ag["agent<br/>one collector per platform"]
    ag --> out["resource-output.json"]
    out --> v["source-validate"]
    v --> i["source-ingest"]
    i --> res[("resources")]
    res --> reg["registry.json<br/>— the lanes research searches"]
    live["every live sweep"] -.->|"proposes the platforms it<br/>found broadcasts on"| leads[("resource_leads")]
    leads --> urls

    classDef llm fill:#fde68a,stroke:#b45309,color:#000
    class ag llm
```

The loop is the point: the survey feeds the registry, the registry is what
research searches, and the day-of check — the only pass that ever opens a live
event page, and so the only thing that meets a federation's own channel —
proposes what it met back into the queue.

## Who writes which table

```mermaid
flowchart LR
    research["research"] --> events[("events")]
    research --> reports[("reports")]
    live["live / live-due"] --> streams[("event_streams")]
    live --> watches[("stream_watches")]
    live --> leads[("resource_leads")]
    live --> reports
    live -->|"resource_id only"| events
    lstate["live-state"] --> streams
    lstate -->|"iwwf_ea_* only"| events
    source["source"] --> resources[("resources")]
    source --> reports
    posts["post-today, post-week,<br/>post-month, post-digest,<br/>post-event, post-new"] --> tp[("telegram_posts")]
    readers["the MCP server<br/>and the chat bot"] -.->|"SELECT and nothing else"| all[("the six tables<br/>it exposes")]
```

`event_streams` is **the one table an agent's answer reaches directly**. The
catalogue stays research's: a day-of check that corrected a date would be
re-verifying the event, which is explicitly not its job.

The two arrows into `events` from the day-of jobs are not exceptions to that.
Both write pipeline-owned columns only — `resource_id`, matched by URL host, and
the `iwwf_ea_*` group, read deterministically off a status code and a table of
flags. Neither is in `Event.SCHEMA_FIELDS`, so neither is a claim an agent made
or a research pass can clear.

---

Where the reasoning behind each of these lives: `docs/commands.md` for every
command and flag, `docs/schedule.md` for the hours and the broadcast lifecycle,
`docs/telegram.md` for what a post says, `docs/resources.md` for the registry,
`docs/mcp.md` and `docs/bot.md` for the two read-only processes, and
`docs/deploy.md` for standing it all up.
