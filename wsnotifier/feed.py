"""The channel as readers see it, for `wsnotifier review-feed`.

The Bot API cannot read a channel's history, but a public channel has a web
preview, `https://t.me/s/<username>`: the last twenty or so posts as HTML,
older ones a `?before=<message id>` away. That is what is read, because it is
what is actually in the channel - a post deleted by hand, or one the database
thinks was retired but is still there, shows up as it is.

Both sources are read, and `checks` lists every way they disagree: a post
deleted from the channel, one added outside the pipeline, one left up after
it was retired, one whose text no longer matches its row, and one event's
day posted twice. It also lists a dead link and a podium line naming no
rider. Those are facts, not judgements, so `enforce` puts each
into the verdict whether or not the reviewer did.

A private channel (a numeric chat id) has no preview, and a preview that fails
to load is not a reason to skip the day: either way the posts come from
`telegram_posts` instead, the feed file says which source it used, and
`checks` is null - nothing was compared.

Each post is joined to its `telegram_posts` row by message id, which is what
names the event behind it - the reviewer judges events, not only text.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from wsnotifier import iwwf
from wsnotifier.models import Event, TelegramPost

PREVIEW_URL = "https://t.me/s/{channel}"
DEFAULT_TIMEOUT = 20.0
#: Pages of the preview to walk back through at most. Twenty-odd posts a page;
#: a week of this channel is one or two.
MAX_PAGES = 5
#: How far back the reviewer reads: a week, so the roundups that are still
#: current sit next to the day posts they list. Day-of posts replace one
#: another, so three days would often leave one post to read.
DEFAULT_DAYS = 7
#: At most this many posts go to the reviewer, the newest kept: a bound on
#: what a busy week costs. The drift checks are not bounded by it.
MAX_POSTS = 30
#: How much of a post a check quotes.
SNIPPET = 120
#: A failed review's cause, most serious first (`reports.review_cause`).
CAUSE_ORDER = ("duplicate", "drift", "other")
#: The statuses that say a link's target is gone. Anything else - a 403 bot
#: wall, a 5xx, a timeout - is about the request, not the link.
GONE = (404, 410)
LINK_TIMEOUT = 10.0
#: Links requested at once: a week of posts is a few dozen distinct URLs, most
#: of them on two or three sites that should not be hammered.
LINK_WORKERS = 6


@dataclass(slots=True)
class FeedPost:
    message_id: int
    date: dt.datetime
    text: str
    #: A Telegram notice ("… pinned «…»"), not a message anyone sent.
    service: bool = False
    #: The preview's "edited" mark. Day-of posts are edited by design.
    edited: bool = False
    #: The card Telegram shows under the text: url, site, title, description.
    link_preview: dict[str, str] | None = None
    #: Each link in the text as (label, url), in order.
    links: list[tuple[str, str]] = field(default_factory=list)


@dataclass(slots=True)
class Feed:
    channel: str
    source: str  # "t.me" or "database"
    since: dt.datetime
    posts: list[dict[str, Any]] = field(default_factory=list)
    #: Why the preview was not used, when it was not.
    fallback_reason: str | None = None
    #: The oldest message id the preview showed: the channel and the database
    #: are compared from there up. None when the preview was not read.
    preview_reached: int | None = None
    #: Where the channel and the database disagree. None when the preview was
    #: not read, so nothing could be compared.
    checks: list[dict[str, Any]] | None = None
    #: Posts in the window left out by the `limit`, the oldest ones.
    left_out: int = 0


def channel_username(chat_id: str | None) -> str | None:
    """`@wsnotifier` → `wsnotifier`; None for a numeric (private) chat id."""
    if chat_id and chat_id.startswith("@"):
        return chat_id[1:]
    return None


# --- the preview ---------------------------------------------------------------
def _read(url: str, *, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": iwwf.BROWSER_UA})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, "replace")


#: The link-preview card's text fields, by the class of the div holding each.
_CARD_FIELDS = {
    "link_preview_site_name": "site",
    "link_preview_title": "title",
    "link_preview_description": "description",
}


class _Preview(HTMLParser):
    """Each message's id (`data-post="channel/148"`), time and text, whether it
    is a service notice or was edited, and its link-preview card."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[FeedPost] = []
        self._reset()

    def _reset(self) -> None:
        self._id: int | None = None
        self._date: dt.datetime | None = None
        self._text: list[str] = []
        self._depth = 0  # div nesting inside the message text, 0 = outside
        self._href: str | None = None
        self._label_at = 0  # where the open link's text starts in `_text`
        self._links: list[tuple[str, str]] = []
        self._service = False
        self._edited = False
        self._in_meta = False
        self._card: dict[str, str] | None = None
        self._card_field: str | None = None
        self._card_depth = 0
        self._card_text: list[str] = []

    def _flush(self) -> None:
        if self._id is not None and self._date is not None:
            text = re.sub(r"[ \t]+\n", "\n", "".join(self._text)).strip()
            self.posts.append(
                FeedPost(
                    self._id,
                    self._date,
                    text,
                    service=self._service,
                    edited=self._edited,
                    link_preview=self._card,
                    links=self._links,
                )
            )
        self._reset()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "div" and a.get("data-post"):
            self._flush()
            tail = a["data-post"].rsplit("/", 1)[-1]
            self._id = int(tail) if tail.isdigit() else None
            self._service = "service_message" in classes
            return
        if self._depth:
            if tag == "div":
                self._depth += 1
                self._text.append("\n")
            elif tag == "br":
                self._text.append("\n")
            elif tag == "a" and a.get("href"):
                # Written after the link text, on close. t.me escapes an
                # href's `&` twice (`&amp;amp;`), though the link itself - what
                # a reader opens, and what the Bot API returns - carries a
                # plain `&`. Only that is undone: a second full unescape would
                # read `&section=` as `§ion=` the day t.me stops doing it.
                self._href = a["href"].replace("&amp;", "&")
                self._label_at = len(self._text)
            return
        if self._card_field is not None:
            if tag == "div":
                self._card_depth += 1
            return
        if tag == "div" and "tgme_widget_message_text" in classes:
            self._depth = 1
        elif tag == "a" and "tgme_widget_message_link_preview" in classes and self._id is not None:
            self._card = {"url": a.get("href") or ""}
        elif tag == "div" and self._card is not None:
            name = next((_CARD_FIELDS[c] for c in classes if c in _CARD_FIELDS), None)
            if name is not None:
                self._card_field, self._card_depth, self._card_text = name, 1, []
        elif tag == "span" and "tgme_widget_message_meta" in classes:
            self._in_meta = True
        elif tag == "time" and a.get("datetime") and self._id is not None and self._date is None:
            try:
                self._date = dt.datetime.fromisoformat(a["datetime"])
            except ValueError:
                pass

    def handle_endtag(self, tag: str) -> None:
        if self._depth:
            if tag == "div":
                self._depth -= 1
            elif tag == "a" and self._href:
                label = " ".join("".join(self._text[self._label_at:]).split())
                self._links.append((label, self._href))
                self._text.append(f" ({self._href})")
                self._href = None
            return
        if self._card_field is not None:
            if tag == "div":
                self._card_depth -= 1
                if not self._card_depth and self._card is not None:
                    self._card[self._card_field] = " ".join("".join(self._card_text).split())
                    self._card_field = None
            return
        if tag == "span" and self._in_meta:
            self._in_meta = False

    def handle_data(self, data: str) -> None:
        if self._depth:
            self._text.append(data)
        elif self._card_field is not None:
            self._card_text.append(data)
        elif self._in_meta and "edited" in data:
            self._edited = True

    def close(self) -> None:
        super().close()
        self._flush()


def parse_preview(raw: str) -> list[FeedPost]:
    parser = _Preview()
    parser.feed(raw)
    parser.close()
    return parser.posts


def read_preview(
    channel: str, since: dt.datetime, *, timeout: float = DEFAULT_TIMEOUT
) -> list[FeedPost]:
    """Every post on the pages it took to reach back past `since`, oldest first.

    Whole pages, not only the posts since `since`: the channel is compared with
    the database over everything read. Raises on a page that will not load.
    """
    found: dict[int, FeedPost] = {}
    url = PREVIEW_URL.format(channel=channel)
    for _ in range(MAX_PAGES):
        page = parse_preview(_read(url, timeout=timeout))
        if not page:
            break
        for post in page:
            found[post.message_id] = post
        oldest = min(page, key=lambda p: p.message_id)
        if oldest.date < since or oldest.message_id <= 1:
            break
        url = PREVIEW_URL.format(channel=channel) + f"?before={oldest.message_id}"
    return sorted(found.values(), key=lambda p: p.message_id)


# --- the database --------------------------------------------------------------
_TAG = re.compile(r"<[^>]+>")
_HREF = re.compile(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', re.S)


def body_text(body: str) -> str:
    """A stored HTML body as the preview's plain text, links kept inline."""
    linked = _HREF.sub(lambda m: f"{m.group(2)} ({html.unescape(m.group(1))})", body)
    return html.unescape(_TAG.sub("", linked)).strip()


def _from_database(session: Session, chat_id: str, since: dt.datetime) -> list[FeedPost]:
    rows = session.scalars(
        select(TelegramPost)
        .where(
            TelegramPost.chat_id == chat_id,
            TelegramPost.status == "sent",
            TelegramPost.sent_at >= since,
            TelegramPost.message_id.is_not(None),
        )
        .order_by(TelegramPost.message_id)
    )
    return [FeedPost(r.message_id, r.sent_at, body_text(r.body)) for r in rows]


# --- the channel against the database -------------------------------------------
#: Rows that describe a message the pipeline took down, or never put up.
_RETIRED = ("superseded", "failed")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _comparable(text: str) -> str:
    """Text as the drift check compares it: whitespace flattened, and `&amp;`
    read as `&` - however the preview spells an ampersand, nobody changed the
    post."""
    return _flat(text).replace("&amp;", "&")


def _snippet(text: str) -> str:
    flat = _flat(text)
    return flat if len(flat) <= SNIPPET else flat[: SNIPPET - 1] + "…"


def _where_they_differ(channel: str, stored: str) -> str:
    at = next(
        (i for i, (x, y) in enumerate(zip(channel, stored)) if x != y),
        min(len(channel), len(stored)),
    )
    start = max(0, at - 30)
    return f"channel «…{channel[start:at + 60]}» vs stored «…{stored[start:at + 60]}»"


def _check(
    check: str, cause: str, message_ids: list[int], event_ids: list[str], note: str
) -> dict[str, Any]:
    return {
        "check": check,
        "cause": cause,
        "message_ids": message_ids,
        "event_ids": event_ids,
        "note": note,
    }


def _ids(*rows: TelegramPost | None) -> list[str]:
    return list(dict.fromkeys(str(r.event_id) for r in rows if r is not None and r.event_id))


def checks(
    preview: list[FeedPost],
    rows: list[TelegramPost],
    *,
    now: dt.datetime,
    since: dt.datetime,
) -> list[dict[str, Any]]:
    """Every way the channel and `telegram_posts` disagree, over the message ids
    the preview reached, plus what is plainly wrong in a post since `since`.
    `rows` are this chat's rows from the oldest message id read up.

    A row sent after `now` - the moment before the preview was read - may
    simply not have been there yet, so it is never called missing.
    """
    found: list[dict[str, Any]] = []
    visible = {p.message_id: p for p in preview}
    by_id: dict[int, TelegramPost] = {}
    for row in sorted(rows, key=lambda r: r.status in _RETIRED):
        by_id.setdefault(row.message_id, row)  # a live row over a retired one

    for row in sorted(rows, key=lambda r: r.message_id):
        if (
            row.status == "sent"
            and row.message_id not in visible
            and row.sent_at is not None
            and row.sent_at <= now
        ):
            found.append(_check(
                "missing_from_channel", "drift", [row.message_id], _ids(row),
                f"the {row.kind} post sent {row.sent_at:%Y-%m-%d %H:%M} UTC is not in the "
                f"channel: «{_snippet(body_text(row.body))}»",
            ))

    for post in preview:
        if post.service:
            continue
        row = by_id.get(post.message_id)
        if row is None:
            found.append(_check(
                "not_in_database", "drift", [post.message_id], [],
                f"in the channel since {post.date:%Y-%m-%d %H:%M} with no telegram_posts row: "
                f"«{_snippet(post.text)}»",
            ))
        elif row.kept_at is not None:
            # Replaced, and left up on purpose: readers commented under it.
            continue
        elif row.status in _RETIRED:
            found.append(_check(
                "still_visible", "drift", [post.message_id], _ids(row),
                f"its {row.kind} row is {row.status}, but the message is still in the "
                f"channel: «{_snippet(post.text)}»",
            ))
        elif row.status == "sent":
            channel, stored = _comparable(post.text), _comparable(body_text(row.body))
            if channel != stored:
                found.append(_check(
                    "text_differs", "drift", [post.message_id], _ids(row),
                    f"the {row.kind} post reads differently from its row: "
                    + _where_they_differ(channel, stored),
                ))

    same: dict[tuple, list[TelegramPost]] = defaultdict(list)
    for post in preview:
        row = by_id.get(post.message_id)
        if row is not None and row.status == "sent" and row.event_id is not None:
            same[(row.event_id, row.kind, row.post_day, row.part)].append(row)
    for (_, kind, day, _), group in same.items():
        if len(group) > 1:
            found.append(_check(
                "same_event_twice", "duplicate", sorted(r.message_id for r in group),
                _ids(*group),
                f"{len(group)} {kind} posts for one event"
                + (f" on {day.isoformat()}" if day else "")
                + " are all in the channel",
            ))
    return found


# --- the links -------------------------------------------------------------------
_YOUTUBE_VIDEO = re.compile(
    r"^https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?|live/|shorts/)|youtu\.be/)"
)
_OEMBED = "https://www.youtube.com/oembed?format=json&url={url}"
#: Our own posts: whether they are there is the drift checks' question.
_SKIPPED_HOSTS = ("t.me", "telegram.me")

Status = Callable[[str], "int | None"]


def link_status(url: str, *, timeout: float = LINK_TIMEOUT) -> int | None:
    """The status a GET of `url` ends on, redirects followed; None when no
    answer came back. Only the headers are read.

    A YouTube video is asked of oEmbed instead: its watch page answers 200 for
    a deleted video too, while oEmbed answers 404.
    """
    target = url
    if _YOUTUBE_VIDEO.match(url):
        target = _OEMBED.format(url=urllib.parse.quote(url, safe=""))
    request = urllib.request.Request(target, headers={"User-Agent": iwwf.BROWSER_UA})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def _checkable(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme in ("http", "https") and parts.hostname not in (None, *_SKIPPED_HOSTS)


def _asked(url: str, status: Status) -> int | None:
    """One retry, for an answer that may be the server's bad minute."""
    code = status(url)
    if code is None or code == 429 or code >= 500:
        code = status(url)
    return code


def dead_links(
    posts: Sequence[FeedPost],
    rows: dict[int, TelegramPost],
    *,
    since: dt.datetime,
    status: Status,
) -> list[dict[str, Any]]:
    """A `dead_link` check for each post since `since` with a link whose target
    is gone (`GONE`). Each distinct URL is requested once, whichever posts carry
    it. `rows` are the posts' `telegram_posts` rows by message id.
    """
    window = [p for p in posts if not p.service and p.date >= since]
    urls = list(dict.fromkeys(url for p in window for _, url in p.links if _checkable(url)))
    if not urls:
        return []
    with ThreadPoolExecutor(max_workers=LINK_WORKERS) as pool:
        codes = dict(zip(urls, pool.map(lambda url: _asked(url, status), urls)))

    found = []
    for post in window:
        gone = [(label, url, codes[url]) for label, url in post.links if codes.get(url) in GONE]
        if gone:
            found.append(_check(
                "dead_link", "other", [post.message_id], _ids(rows.get(post.message_id)),
                "; ".join(f"«{label or 'link'}» ({url}) answers {code}" for label, url, code in gone),
            ))
    return found


_MEDAL_LINE = re.compile(r"^\s*[\U0001f947\U0001f948\U0001f949]\s*(.*)$", re.M)
_LETTER = re.compile(r"[^\W\d_]")


def nameless_podiums(
    posts: Sequence[FeedPost],
    rows: dict[int, TelegramPost],
    *,
    since: dt.datetime,
) -> list[dict[str, Any]]:
    """A `nameless_podium` check for each post since `since` with a medal line
    that names nobody - `🥇 (163) 🇺🇸`, a bib and a flag. No network."""
    found = []
    for post in posts:
        if post.service or post.date < since:
            continue
        bad = [m.group(0).strip() for m in _MEDAL_LINE.finditer(post.text)
               if not _LETTER.search(m.group(1))]
        if bad:
            found.append(_check(
                "nameless_podium", "other", [post.message_id], _ids(rows.get(post.message_id)),
                f"{len(bad)} podium line(s) with no rider name: "
                + ", ".join(f"«{line}»" for line in bad[:3]),
            ))
    return found


def enforce(
    verdict: dict[str, Any], found: list[dict[str, Any]] | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The verdict with every check in it, and the checks the reviewer left out.

    A check is covered by an issue of its cause naming all its message ids.
    One that is not becomes an issue as Python wrote it, and the review fails:
    a fact about the channel never depends on the model reporting it.
    """
    issues = list(verdict.get("issues") or [])
    added: list[dict[str, Any]] = []
    for check in found or []:
        ids = set(check["message_ids"])
        if any(i["cause"] == check["cause"] and ids <= set(i["message_ids"]) for i in issues):
            continue
        issue = {
            "cause": check["cause"],
            "message_ids": check["message_ids"],
            "note": f"{check['check']}: {check['note']}",
        }
        if check["event_ids"]:
            issue["event_ids"] = check["event_ids"]
        issues.append(issue)
        added.append(check)
    if not added:
        return verdict, []
    causes = {i["cause"] for i in issues}
    comment = verdict.get("comment") or ""
    note = f"{len(added)} check(s) the reviewer left out were added."
    return (
        {
            **verdict,
            "review_passed": False,
            "cause": next(c for c in CAUSE_ORDER if c in causes),
            "issues": issues,
            "comment": f"{comment} {note}".strip(),
        },
        added,
    )


# --- the feed file -------------------------------------------------------------
def _describe(
    post: FeedPost, row: TelegramPost | None, event: Event | None, *, read: bool
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "message_id": post.message_id,
        "date": post.date.isoformat(),
        "text": post.text,
    }
    if read:  # what only the preview shows
        entry |= {"service": post.service, "edited": post.edited}
        if post.link_preview:
            entry["link_preview"] = post.link_preview
    if row is not None:
        entry |= {
            "kind": row.kind,
            "status": row.status,
            "post_day": row.post_day.isoformat() if row.post_day else None,
            "part": row.part,
        }
        if row.kept_at is not None:
            entry["kept"] = True
    if event is not None:
        entry["event"] = {
            "id": str(event.id),
            "name": event.name,
            "name_en": event.name_en,
            "start_date": event.start_date.isoformat(),
            "end_date": event.end_date.isoformat() if event.end_date else None,
            "country": event.country,
            "city": event.city,
            "venue": event.venue,
            "source_url": event.source_url,
            "cancelled": event.cancelled,
        }
    return entry


def build(
    session: Session,
    chat_id: str,
    *,
    now: dt.datetime,
    days: int = DEFAULT_DAYS,
    limit: int = MAX_POSTS,
    alerts_here: bool = False,
    link_status: Status | None = None,
) -> Feed:
    """The last `days` of the channel, at most `limit` posts of it (the newest),
    each joined to what it is about, and - when the preview could be read -
    where it disagrees with the database.

    With `link_status` (`feed.link_status` in production), every link posted in
    the window is also requested, and one whose target is gone is a `dead_link`
    check. Off by default so nothing reaches the network by accident.

    `alerts_here` is a channel that also takes the alerts (ALERT_CHAT_ID, as on
    a dev channel). Alerts have no row, so there a message with none is set
    aside rather than called `not_in_database` - else each review's own alert
    would fail the next.
    """
    since = now - dt.timedelta(days=days)
    channel = channel_username(chat_id)
    feed = Feed(channel=chat_id, source="t.me", since=since)
    preview: list[FeedPost] | None = None
    if channel is None:
        feed.fallback_reason = "private channel: no public preview"
    else:
        try:
            preview = read_preview(channel, since)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            feed.fallback_reason = f"preview unreadable: {exc}"
        else:
            if not preview:
                # A public channel with posts in the database shows some; none
                # at all is a page the parser no longer understands, and
                # comparing against it would call every post deleted.
                feed.fallback_reason = "preview showed no posts"
                preview = None

    if preview is None:
        feed.source = "database"
        posts = _from_database(session, chat_id, since)
        rows_by_id = {
            r.message_id: r
            for r in session.scalars(
                select(TelegramPost).where(
                    TelegramPost.chat_id == chat_id,
                    TelegramPost.message_id.in_([p.message_id for p in posts]),
                )
            )
        }
    else:
        feed.preview_reached = preview[0].message_id
        posts = [p for p in preview if p.date >= since]
        rows = list(
            session.scalars(
                select(TelegramPost).where(
                    TelegramPost.chat_id == chat_id,
                    TelegramPost.message_id >= feed.preview_reached,
                )
            )
        )
        if alerts_here:
            known = {r.message_id for r in rows}
            preview = [p for p in preview if p.service or p.message_id in known]
            posts = [p for p in posts if p.service or p.message_id in known]
        feed.checks = checks(preview, rows, now=now, since=since)
        rows_by_id = {}
        for row in sorted(rows, key=lambda r: r.status in _RETIRED):
            rows_by_id.setdefault(row.message_id, row)
        feed.checks += nameless_podiums(preview, rows_by_id, since=since)
        if link_status is not None:
            feed.checks += dead_links(preview, rows_by_id, since=since, status=link_status)

    if len(posts) > limit:
        feed.left_out = len(posts) - limit
        posts = posts[-limit:]
    for post in posts:
        row = rows_by_id.get(post.message_id)
        event = session.get(Event, row.event_id) if row and row.event_id else None
        feed.posts.append(_describe(post, row, event, read=feed.source == "t.me"))
    return feed


def changed_since(session: Session, chat_id: str, since: dt.datetime) -> int:
    """How many posts were sent to the channel or edited there since `since`:
    zero means nothing to review."""
    return len(
        session.scalars(
            select(TelegramPost.id).where(
                TelegramPost.chat_id == chat_id,
                or_(TelegramPost.sent_at >= since, TelegramPost.edited_at >= since),
                TelegramPost.status.in_(("sent", "superseded")),
            )
        ).all()
    )


def payload(feed: Feed, *, today: dt.date) -> dict[str, Any]:
    """What the reviewer is handed: the feed file's content, and a worker job's input."""
    return {
        "channel": feed.channel,
        "source": feed.source,
        "fallback_reason": feed.fallback_reason,
        "today": today.isoformat(),
        "since": feed.since.isoformat(),
        "preview_reached": feed.preview_reached,
        "checks": feed.checks,
        "posts_left_out": feed.left_out,
        "posts": feed.posts,
    }


def write(feed: Feed, path: Path, *, today: dt.date) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload(feed, today=today), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, path)
