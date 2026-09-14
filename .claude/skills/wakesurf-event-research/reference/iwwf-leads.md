# Working an IWWF prefetch shard

Read `collector-brief.md` first. This file only covers what is different about
this lane.

You were given an absolute path to the **IWWF prefetch file** and a half-open
index range over its `leads` array — `0-10` means leads at indices 0 through 9,
in file order. Work only your range. Another subagent has the rest.

## Do not fetch `ems.iwwf.sport`

One registry platform, `ems.iwwf.sport`, must not be fetched. It runs a
User-Agent denylist that `Claude` is on, so your fetch tool gets 403 on every
path — the detail pages included — and its calendar page carries no event rows in
its HTML anyway. The pipeline fetched it before the run, from outside that
denylist, and wrote the result to the prefetch file.

If the file is missing, your lane's status is `unreachable`, your `candidates` is
empty, and you say so in the report. Do not go looking for the calendar yourself —
you will only collect a 403.

## What a lead is

The file is a JSON object: `window`, some counts, and `leads` — one entry per
wakesurf competition IWWF has sanctioned in the window. Each lead carries the grid
row's own fields (`name`, `start_date`, `end_date`, `country_code`, `site_name`,
`competition_type`, `competition_code`, `homologation`, `attachments`) plus
`detail_url` and `detail_text`, the text of that event's own EMS page.

Treat a lead exactly as you would a page you fetched:

- `detail_text` **is** the primary source. Extract `city`, `venue`, `organizer`,
  `categories`, `towboats` and `registration_deadline` from it, and use
  `detail_url` as `source_url` — it is a real page, fetched this run, by the
  pipeline on your behalf. This is the one exception to the "a page you actually
  fetched" rule. EMS prints the boat under a literal `Towboat` heading; the
  heading also appears with nothing under it, and `To Be Advised` is common
  months out. Both are `[]`.
- The dates are already resolved to calendar dates; do not recompute them.
  `dates_agree: true` means the pipeline cross-checked them against the site's
  own printed label. If it is `false`, set `date_confidence: tentative` and say
  so in `notes`. `null` only means the label could not be parsed.
- `country_code` is an IOC three-letter code (`FRA`, `TPE`, `UKR`). `detail_text`
  usually spells the country out under the site's own heading — prefer that.
  Falling back to rendering the code is a lookup, not an inference.
- `competition_type` is IWWF's own classification and is the best evidence for
  `level`. It usually arrives abbreviated, because the calendar grid leaves the
  long form empty: `WC` = World Championships, `NatCH` = National Championships,
  `NAT` = National competition, `INTER` = International competition, `RG` =
  Regional, `GSRT` = Grassroot. `detail_text` carries the unabbreviated name and
  wins if the two ever disagree. Map it: World Championships → `world`,
  Confederation Championships → `continental`, either national form →
  `national`, International competition → `international`, everything else →
  the most conservative level the detail page supports, usually `local`. An
  International competition is `international` even when its name says
  "European" or "World": only IWWF's own type grants a title.
- `sanctioning_body` is IWWF or the national federation named on the page — not
  "IWWF EMS", which is only the calendar system.
- Every lead is already wakesurf: the pipeline filtered on IWWF's own discipline
  field, so you do not need to re-confirm a wakesurf division. Multi-discipline
  events still need `categories` narrowed to the wakesurf divisions, and
  `wakesurf_only` set from the detail page.

Every lead in your range that clears `collector-brief.md`'s filter becomes a
candidate. The orchestrator handles the rest — an IWWF national championship that
also appears on another source is its problem to collapse, not yours.
