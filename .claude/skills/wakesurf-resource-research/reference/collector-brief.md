# Collector brief — read this before you fetch anything

You are one lane of a wakesurf **resource survey**. An orchestrator split the
work across several subagents; you are one of them. You have been given one
platform — its name and URL, any operator notes, and the stored row if the table
already holds one — and one output file path.

Your **only** output is that file. You write it once, at the end, and you write
nothing else anywhere.

## What you are describing

**A platform, not its events.** One row for the whole site, however many
competitions it lists. You are not extracting dates, venues or divisions; a
different skill does that. You are answering: what is this thing, who runs it,
how would a program read it, and **where do its competition stream links live**.

You do **not**:

- decide whether the platform is new — you have not seen the table;
- compare against other lanes, or read their files;
- edit `sources.yaml` or anything but your output path;
- go survey a different platform because yours failed. If it is dead, say so and
  return. A substitute nobody asked for is worse than a hole the orchestrator
  can see.

## The question that matters most

Where, on **this** platform, does a stream link for a competition appear?

Answer it as directions someone could follow with an event page open: which
page, which section of it, what the link is labelled in the platform's own
language, and what the page looks like when an event is *not* streamed. That
last part is what stops a later agent from reading "no link" as "page broken".

To answer it you have to look at real event pages, not the About page:

1. Open the calendar or listing at your URL.
2. Open **two or three actual event pages** — prefer ones that have already
   happened this season, because a past event's page shows what a streamed event
   looks like here once the link is up.
3. If any of them carries a stream link, follow it once: which platform is it
   on, is it free, is the recording still there.
4. If none does, look for the organisation's own channel and check whether it
   has ever carried a competition stream.

`stream_role: none` is a real answer, and a good one, when you read the platform
and it genuinely carries no stream information. Use `unknown` only when you
could not tell — the pages would not load, or there was nothing in season to
look at. They are not interchangeable, and the difference decides whether anyone
ever looks here again.

## Working your assignment

**A feed (`ics`, `rss`) or an API** — load it, confirm it actually returns event
data, and put its URL in `feed_url`. A feed that 404s is not a feed.

**A web page** — load it. If it is an index or landing page, follow at most two
links deep to reach the real calendar.

**A page that will not load** — record what happened: the status code, the bot
wall, the login screen, the empty HTML shell whose rows arrive by a later
request. That goes in `access` and `access_notes`, and it is genuinely useful
output. **Do not retry more than twice.**

**A stored row in your assignment** — treat it as what was true last time, not
as truth. Confirm each field against the live platform. Anything you cannot
re-check this run, copy forward verbatim: the orchestrator's record replaces the
stored row wholesale, so a field you null out is a field that gets erased.

Read the operator notes if you were given any. They carry what is already known:
login walls, stale sections, which disciplines dominate, local-language pages.

## Scope — what belongs in this table

A platform belongs if it **publishes wakesurf competitions**, as one discipline
among several or as its whole subject. Not a boat dealer, not a wakesurf school
with no competition listing, not a general watersports news site that mentioned
one contest once.

If the platform carries wakesurf only incidentally, that is a row with
`wakesurf_coverage: incidental` — not a reason to drop it. If it carries no
wakesurf at all, say so in your report and return no record.

## Your output file

A single JSON object:

```json
{
  "assignment": "<the platform name you were given>",
  "status": "ok | unreachable | not_wakesurf | dead",
  "pages_checked": ["<every URL you requested, including ones that failed>"],
  "record": { ...one resource record, or null... },
  "report": "<what you found, what would not load, what you could not tell>"
}
```

`record` is one object shaped exactly like `$defs/resource` in
`../reference/schema.json`. **Read that file before writing** — every field's
rules are there, including which ones may be null and which may not.

`record` is null when `status` is anything but `ok`.

## Before you write

- [ ] Every field in `record` is something you saw on the platform, copied from
      the stored row, or null.
- [ ] `stream_link_location` is directions, not a URL, and not a restatement of
      `stream_role`. It is non-null unless `stream_role` is `none` or `unknown`.
- [ ] Every URL in the record is one you loaded this run.
- [ ] `disciplines` contains `wakesurf`, or `status` is `not_wakesurf`.
- [ ] `source_url` is byte-identical to the URL you were assigned.
- [ ] `pages_checked` lists the failures too — that record is what separates
      `none` from `unknown`.
