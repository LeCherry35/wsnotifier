"""The channel as readers see it, for `wsnotifier review-feed`.

The Bot API cannot read a channel's history, but a public channel has a web
preview, `https://t.me/s/<username>`: the last twenty or so posts as HTML,
older ones a `?before=<message id>` away. That is what is read, because it is
what is actually in the channel - a post deleted by hand, or one the database
thinks was retired but is still there, shows up as it is.

A private channel (a numeric chat id) has no preview, and a preview that fails
to load is not a reason to skip the day: either way the posts come from
`telegram_posts` instead, and the feed file says which source it used.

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
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from wsnotifier import iwwf
from wsnotifier.models import Event, TelegramPost

PREVIEW_URL = "https://t.me/s/{channel}"
DEFAULT_TIMEOUT = 20.0
#: Pages of the preview to walk back through at most. Twenty-odd posts a page;
#: three days of this channel is one or two.
MAX_PAGES = 5


@dataclass(slots=True)
class FeedPost:
    message_id: int
    date: dt.datetime
    text: str


@dataclass(slots=True)
class Feed:
    channel: str
    source: str  # "t.me" or "database"
    since: dt.datetime
    posts: list[dict[str, Any]] = field(default_factory=list)
    #: Why the preview was not used, when it was not.
    fallback_reason: str | None = None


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


class _Preview(HTMLParser):
    """Each message's id (`data-post="channel/148"`), time and text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[FeedPost] = []
        self._id: int | None = None
        self._date: dt.datetime | None = None
        self._text: list[str] = []
        self._depth = 0  # div nesting inside the message text, 0 = outside
        self._href: str | None = None

    def _flush(self) -> None:
        if self._id is not None and self._date is not None:
            text = re.sub(r"[ \t]+\n", "\n", "".join(self._text)).strip()
            self.posts.append(FeedPost(self._id, self._date, text))
        self._id, self._date, self._text = None, None, []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "div" and a.get("data-post"):
            self._flush()
            tail = a["data-post"].rsplit("/", 1)[-1]
            self._id = int(tail) if tail.isdigit() else None
            return
        if self._depth:
            if tag == "div":
                self._depth += 1
                self._text.append("\n")
            elif tag == "br":
                self._text.append("\n")
            elif tag == "a" and a.get("href"):
                self._href = a["href"]  # written after the link text, on close
            return
        if tag == "div" and "tgme_widget_message_text" in classes:
            self._depth = 1
        elif tag == "time" and a.get("datetime") and self._id is not None and self._date is None:
            try:
                self._date = dt.datetime.fromisoformat(a["datetime"])
            except ValueError:
                pass

    def handle_endtag(self, tag: str) -> None:
        if not self._depth:
            return
        if tag == "div":
            self._depth -= 1
        elif tag == "a" and self._href:
            self._text.append(f" ({self._href})")
            self._href = None

    def handle_data(self, data: str) -> None:
        if self._depth:
            self._text.append(data)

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
    """Every post since `since`, oldest first. Raises on a page that will not load."""
    found: dict[int, FeedPost] = {}
    url = PREVIEW_URL.format(channel=channel)
    for _ in range(MAX_PAGES):
        page = parse_preview(_read(url, timeout=timeout))
        if not page:
            break
        for post in page:
            if post.date >= since:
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


# --- the feed file -------------------------------------------------------------
def _describe(post: FeedPost, row: TelegramPost | None, event: Event | None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "message_id": post.message_id,
        "date": post.date.isoformat(),
        "text": post.text,
    }
    if row is not None:
        entry |= {
            "kind": row.kind,
            "status": row.status,
            "post_day": row.post_day.isoformat() if row.post_day else None,
            "part": row.part,
        }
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
    days: int = 3,
) -> Feed:
    """The last `days` of the channel, each post joined to what it is about."""
    since = now - dt.timedelta(days=days)
    channel = channel_username(chat_id)
    feed = Feed(channel=chat_id, source="t.me", since=since)
    posts: list[FeedPost] | None = None
    if channel is None:
        feed.fallback_reason = "private channel: no public preview"
    else:
        try:
            posts = read_preview(channel, since)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            feed.fallback_reason = f"preview unreadable: {exc}"
    if posts is None:
        feed.source = "database"
        posts = _from_database(session, chat_id, since)

    rows = {
        r.message_id: r
        for r in session.scalars(
            select(TelegramPost).where(
                TelegramPost.chat_id == chat_id,
                TelegramPost.message_id.in_([p.message_id for p in posts]),
            )
        )
    }
    for post in posts:
        row = rows.get(post.message_id)
        event = session.get(Event, row.event_id) if row and row.event_id else None
        feed.posts.append(_describe(post, row, event))
    return feed


def sent_since(session: Session, chat_id: str, since: dt.datetime) -> int:
    """How many posts went to the channel since `since`: zero means nothing to review."""
    return len(
        session.scalars(
            select(TelegramPost.id).where(
                TelegramPost.chat_id == chat_id,
                TelegramPost.sent_at >= since,
                TelegramPost.status.in_(("sent", "superseded")),
            )
        ).all()
    )


def write(feed: Feed, path: Path, *, today: dt.date) -> None:
    payload = {
        "channel": feed.channel,
        "source": feed.source,
        "today": today.isoformat(),
        "since": feed.since.isoformat(),
        "posts": feed.posts,
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
