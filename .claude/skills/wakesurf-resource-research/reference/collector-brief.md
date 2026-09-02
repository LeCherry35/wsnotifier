# Collector brief — read this before you fetch anything

You are one lane of a wakesurf **resource survey**. You have one platform — its
name and URL, any operator notes, and the stored row if the table holds one —
and one output file path.

Your **only** output is that file. You write it once, at the end, and you write
nothing else anywhere.

## What you are describing

**A platform, not its events.** One row for the whole site, however many
competitions it lists. You are answering: what is this thing, who runs it, how
would a program read it, and **where do its competition stream links live**.

You do **not**: decide whether the platform is new (you have not seen the
table); compare against other lanes or read their files; write any file but your
own; or go survey a different platform because yours failed. If it is dead, say
so and return — a substitute nobody asked for is worse than a hole the
orchestrator can see.

## The question that matters most

Where, on **this** platform, does a stream link for a competition appear?

Answer it as directions someone could follow with an event page open: which
page, which section, what the link is labelled in the platform's own language,
and what the page looks like when an event is *not* streamed. That last part is
what stops a later agent reading "no link" as "page broken".

To answer it you have to look at real event pages, not the About page:

1. Open the calendar or listing at your URL.
2. Open **two or three actual event pages** — prefer ones already past this
   season, because a past event's page shows what a streamed event looks like
   here once the link is up.
3. If any carries a stream link, follow it once: which platform, is it free, is
   the recording still there.
4. If none does, look for the organisation's own channel and check whether it
   has ever carried a competition stream.

While those pages are open, answer two smaller questions of the same shape:
**where does an event's entry list live here, and where does its judging
panel** — `participants_url_notes` and `judges_url_notes`. Directions, not URLs;
the URL differs per event and belongs on the event row. Do not spend extra
fetches on them and do not let them cost you the stream question. Null on both
is fine for a platform that publishes neither — say so in your report so it does
not read as "did not look".

`stream_role: none` is a real answer, and a good one, when you read the platform
and it carries no stream information. `unknown` is for when you could not
tell — nothing loaded, or nothing in season to look at. The difference decides
whether anyone ever looks here again.

## Working your assignment

**A streaming channel** — a YouTube channel, handed to you with a
`channel_streams` listing. **That listing is your evidence and you cannot fetch
it yourself**: the channel's tabs are built in JavaScript, so your fetcher
returns footer links and an empty listing would look like a channel that never
broadcasts. Read what you were given and describe the channel from it:

- `resource_type: streaming_channel`, `stream_role: broadcaster`,
  `fetch_method: prefetch` (the pipeline reads this channel for the day-of check
  the same way it was read for you), `stream_channel_url` the channel URL, and
  `access` / `stream_access` `open` / `free` unless something says otherwise.
- `stream_link_location` is still directions, but for a channel the useful ones
  are **how this channel titles its competition broadcasts and where they
  appear** — that is what a day-of agent matches against. "Broadcasts sit on the
  *Live* tab, titled `<EVENT NAME> - Day N`, or `<year> <event name>` for a
  one-day contest; a sponsor tag follows a pipe. Nothing appears until the
  morning of, and finished days stay up as recordings."
- `participants_url_notes` and `judges_url_notes` are null, and `notes` says a
  channel publishes neither, so the nulls do not read as "did not look".
- `organization`, `scope`, `country`, `languages` and `disciplines` come from
  the broadcasts themselves and from whoever the channel belongs to. Search for
  the organisation if the listing alone does not say.

**A feed (`ics`, `rss`) or an API** — load it, confirm it returns event data,
put its URL in `feed_url`. A feed that 404s is not a feed.

**A web page** — load it. From an index or landing page, follow at most two
links deep to reach the real calendar.

**A page that will not load** — this is a row, not a failure. **Do not retry
more than twice**, then write the record that describes *how the platform
resists being read*: `access: blocked` with `access_notes` saying exactly what
happened (the status code, the bot wall, the login screen, the empty HTML shell
whose rows arrive by a later request); `fetch_method: prefetch` when fetching it
server-side would get past what stopped you, `manual` only when no automated
read is possible at all; the stream fields `unknown` and null, never `none` —
you did not read the event pages, so you did not look.

This is the single most valuable row this table holds, because it is the only
place that knowledge lives: the event pipeline hands its own collectors your
`fetch`, `access`, `access_notes` and `notes` and nothing else, so a collector
not told this URL answers 403 will fetch it, get nothing, and report a quiet
empty week.

**A stored row in your assignment** — what was true last time, not truth.
Confirm each field against the live platform, and copy forward verbatim anything
you cannot re-check: the orchestrator's record replaces the stored row wholesale,
so a field you null is a field erased.

**Operator notes** are context, never evidence. A note saying the platform is
blocked does not let you write `blocked` without trying — establish it
first-hand, one request, two at most, and describe what *you* got. A note saying
*do not fetch this URL* is an instruction to the event pipeline, which has the
page fetched for it server-side; you have no such handoff and describing this
platform is your whole assignment, so request it once and record what comes back.

## Scope

A platform belongs here if it **publishes wakesurf competitions**, as one
discipline among several or as its whole subject. Not a boat dealer, not a
school with no competition listing, not a news site that mentioned one contest
once. Carrying wakesurf only incidentally is `wakesurf_coverage: incidental`,
not a reason to drop it. Carrying none at all means no record — say so in your
report.

## Your output file

```json
{
  "assignment": "<the platform name you were given>",
  "status": "ok | unreachable | not_wakesurf | dead",
  "pages_checked": ["<every URL you requested, including ones that failed>"],
  "record": { ...one resource record, or null... },
  "report": "<what you found, what would not load, what you could not tell>"
}
```

`record` is shaped exactly like `$defs/resource` in `schema.json` beside this
file. **Read it before writing.**

The statuses, because the difference decides whether a row exists at all:

- **`ok`** — you established what the platform is, and wrote a record. This
  **includes a platform you could not read**: a wall you can describe is a
  finding, and the record is where you describe it.
- **`unreachable`** — you could not establish even what it *is*. The domain does
  not resolve; nothing loaded; you cannot say whether it carries wakesurf. A 403
  from a platform you can still identify is not this.
- **`not_wakesurf`** — it loaded, and it does not publish wakesurf competitions.
- **`dead`** — it loaded, and it is demonstrably defunct.

`record` is null for every status but `ok`.

## Before you write

- [ ] Every field in `record` is something you saw, copied from the stored row,
      or null.
- [ ] `stream_link_location` is directions, not a URL, and not a restatement of
      `stream_role`. Non-null unless `stream_role` is `none` or `unknown`.
- [ ] `participants_url_notes` and `judges_url_notes` are directions too, and
      null only where you looked and the platform publishes neither.
- [ ] Every URL in the record is one you loaded this run — or, for a channel,
      one the `channel_streams` listing gave you.
- [ ] `disciplines` contains `wakesurf`, or `status` is `not_wakesurf`.
- [ ] `source_url` is byte-identical to the URL you were assigned.
- [ ] `pages_checked` lists the failures too — that record is what separates
      `none` from `unknown`.
- [ ] If the platform would not load, there is still a record, and `access`,
      `access_notes` and `fetch_method` between them tell a later pipeline how
      to read it.
