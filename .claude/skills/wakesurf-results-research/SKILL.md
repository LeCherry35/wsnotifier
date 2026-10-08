---
name: wakesurf-results-research
description: Find the riders and podiums of finished wakesurf competitions on platforms without a scraper, one collector subagent per event, each writing one findings file. Use for the headless pass behind `wsnotifier results`.
allowed-tools: Read, Write, WebFetch, WebSearch, Task
---

# Wakesurf results research

Arguments: **events** and **findings directory**, absolute paths. Use only these.

1. Read the events file: an array of finished events.
2. One general-purpose subagent per event, at most 6 at once. Each gets only: read
   `reference/collector-brief.md` (under this skill) first; its event object, copied
   whole; its output path `<findings>/event-NN.json`, NN from 01 in file order.
3. An event with no file after one retry is failed; leave it to the pipeline.
4. Print one line per event: found, not found, or failed.

The pipeline builds the results from the findings files.
