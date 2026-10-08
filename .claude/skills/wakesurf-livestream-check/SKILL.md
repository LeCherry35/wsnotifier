---
name: wakesurf-livestream-check
description: Find which of the YouTube videos the pipeline read for each wakesurf competition running today are its broadcasts, one collector subagent per event, each writing one findings file. Use for the headless pass behind `wsnotifier live` and `live-due`.
allowed-tools: Read, Write, Task
---

# Wakesurf livestream check

Arguments: **lane inputs** (a directory) and **findings directory**, absolute paths.
Use only these.

1. List the lane inputs: one `event-NN-<slug>.json` per event.
2. One general-purpose subagent per file, at most 6 at once. Each gets only: read
   `reference/collector-brief.md` (under this skill) first; its input file's path; its
   output path `<findings>/event-NN.json`, NN taken from the input's name.
3. An event with no file after one retry is failed; leave it to the pipeline.
4. Print one line per event: its `stream_status`, or failed.

The pipeline builds the answer from the findings files.
