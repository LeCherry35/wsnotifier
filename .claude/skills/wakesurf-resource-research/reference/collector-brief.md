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
- write anything but your output path;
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

While you have those event pages open, answer two smaller questions of the same
shape, for `participants_url_notes` and `judges_url_notes`: **where does an
event's entry list live here, and where does its judging panel live.** A tab on
the event page, a link out to a timing provider, a PDF under the federation's
own section, a portal that shows the field only to entrants — every platform
files these somewhere different, and describing the route once here is what
stops an event collector hunting for it on every event. Directions, not URLs:
the URL is different for every event and belongs on the event row.

Answer them from the same two or three pages. Do not spend extra fetches on
them, and do not let them cost you the stream question — that is the one the
table exists for. Null on both is a fine answer for a platform that publishes
neither; say so in your report so it does not read as "did not look".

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

**A page that will not load** — this is a row, not a failure. **Do not retry
more than twice**, then write the record that describes *how the platform
resists being read*:

- `access: blocked`, with `access_notes` saying exactly what happened — the
  status code, the bot wall, the login screen, the empty HTML shell whose rows
  arrive by a later request.
- `fetch_method: prefetch` when fetching it server-side would get past what
  stopped you: a 403 served to an agent's fetcher, a page that renders its rows
  client-side. `manual` only when no automated read is possible at all.
- the stream fields `unknown` and null — never `none`. You did not read the
  event pages, so you did not look.

This is the single most valuable row this table holds, because it is the only
place that knowledge lives. The event pipeline hands its own collectors your
`fetch`, `access`, `access_notes` and `notes` and nothing else — so a collector
not told that this URL answers 403 will fetch it, get nothing, and report a
quiet empty week.

**A stored row in your assignment** — treat it as what was true last time, not
as truth. Confirm each field against the live platform. Anything you cannot
re-check this run, copy forward verbatim: the orchestrator's record replaces the
stored row wholesale, so a field you null out is a field that gets erased.

Read the operator notes if you were given any. They carry what is already known:
login walls, stale sections, which disciplines dominate, local-language pages.

They are context, never evidence. Two consequences:

- A note saying the platform is blocked does not let you write `blocked` without
  trying. **Establish it first-hand** — one request, two at most — and describe
  what *you* got.
- A note saying **do not fetch this URL** is an instruction to the event
  pipeline, which has the page fetched for it server-side. You have no such
  handoff, and describing this platform is your entire assignment. Request it
  once, and record what comes back — a 403 is the finding.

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

The statuses, because the difference between them decides whether a row exists
at all:

- **`ok`** — you established what the platform is, and wrote a record. This
  **includes a platform you could not read**: a wall you can describe is a
  finding, and the record is where you describe it.
- **`unreachable`** — you could not establish even what the platform *is*. The
  domain does not resolve; nothing anywhere loaded; you cannot say whether it
  carries wakesurf. A 403 from a platform you can still identify is not this.
- **`not_wakesurf`** — it loaded, and it does not publish wakesurf competitions.
- **`dead`** — it loaded, and it is demonstrably defunct: the organisation
  folded, the newest thing on the calendar is years old.

`record` is null for every status but `ok`.

## Before you write

- [ ] Every field in `record` is something you saw on the platform, copied from
      the stored row, or null.
- [ ] `stream_link_location` is directions, not a URL, and not a restatement of
      `stream_role`. It is non-null unless `stream_role` is `none` or `unknown`.
- [ ] `participants_url_notes` and `judges_url_notes` are directions too, not
      URLs, and null only where you looked and the platform publishes no entry
      list or no panel.
- [ ] Every URL in the record is one you loaded this run.
- [ ] `disciplines` contains `wakesurf`, or `status` is `not_wakesurf`.
- [ ] `source_url` is byte-identical to the URL you were assigned.
- [ ] `pages_checked` lists the failures too — that record is what separates
      `none` from `unknown`.
- [ ] If the platform would not load, there is still a record, and `access`,
      `access_notes` and `fetch_method` between them tell a later pipeline how
      to read it.
