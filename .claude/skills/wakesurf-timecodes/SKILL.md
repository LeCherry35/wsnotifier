---
name: wakesurf-timecodes
description: Read one wakesurf broadcast's auto-transcript and say where each division, round and ceremony starts in it. Emits a strict JSON object with segments (offset in seconds, label, kind, optional rider) and a run report. Use for the headless chapter pass behind `wsnotifier timecodes`.
allowed-tools: Read, Write
---

# Wakesurf timecodes

Chapter stage of a deterministic pipeline. A broadcast is nine to twelve hours
with no chapters; you say where things start so a reader can jump.

Three absolute paths as arguments: the **transcript**, the **entrants file**,
and the **output path**. Read and write exactly those — a same-named file
elsewhere in the repo is a fixture. Overwrite the output.

You fetch nothing. Everything you need is in those two files.

## Input

**Transcript** — one `H:MM:SS  line` per line, auto-generated captions of this
one video. Machine-made: punctuation is wrong, speakers are not separated, and
proper nouns are unreliable.

**Entrants** — a JSON array of `{name, country, division}` from the jury's start
list, or `[]` when there is none. These spellings are correct; the transcript's
are not.

## Output

`{"segments": [...], "report": {"comment": "..."}}`. `reference/schema.json` is
the contract. Ascending by `offset_seconds`, and no two segments may share one.

## The rules that matter

**The offset is where coverage of a thing starts, not where it is mentioned.** A
commentator names a division before it begins, throughout it, and again in the
wrap-up. Three mentions are one segment. Pick the point the coverage turns to
it — usually the first mention that is followed by continuing talk about it, not
a passing reference in the middle of something else.

**`label` in the broadcast's own words.** `Women's Surf Final`, because that is
what was said. Do not normalise toward a scheme; sanctioning bodies name
divisions differently and an invented label matches nothing.

**`rider` only from the entrants file.** Set it when a segment is one run and
the transcript's mangled name clearly matches one entrant. Never copy the
transcript's spelling, and never guess between two plausible entrants — null is
correct and costs nothing.

**Emit nothing rather than guess.** A stretch you cannot place is not a segment.
A transcript with no discernible structure earns `"segments": []` and a report
saying so; that is a good run, not a failed one.

`kind` is `division` (a category taking the water), `round` (one rider's run or
a stage within a category), `ceremony` (the awards, the opening, the close), or
`other` (a break, a hold, a refuel — an interruption a reader skips *past*,
never a topic the commentary wandered on to).

**The channel prints everything but `round`.** So the awards are one segment,
where the podium starts, and not one per category. And do not split a division
into rounds, or file a rider's run as anything else, to get it seen.
