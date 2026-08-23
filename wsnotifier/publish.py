"""Sending a post and recording it, as one operation.

This is the seam the pipelines will call. `telegram.py` knows how to talk to the
API and nothing about the database; `render.py` knows how an event should look
and nothing about either; this module is the only place the three meet.

The ordering below is the whole point of the module - see send_text.
"""

from __future__ import annotations

import datetime as dt
import uuid as uuid_mod
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from wsnotifier import telegram
from wsnotifier.config import Config, require_telegram
from wsnotifier.models import Event, TelegramPost
from wsnotifier.render import content_hash, render_event, render_livestream


class PublishError(RuntimeError):
    """Nothing to publish, or nothing to publish it to."""


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _chat(cfg: Config, chat_id: str | None) -> tuple[str, str]:
    """(token, chat). An explicit chat_id overrides the configured channel."""
    token, configured = require_telegram(cfg)
    return token, chat_id or configured


def _as_uuid(value: Any) -> uuid_mod.UUID:
    if isinstance(value, uuid_mod.UUID):
        return value
    try:
        return uuid_mod.UUID(str(value))
    except ValueError as exc:
        raise PublishError(f"not a valid event id: {value!r}") from exc


def load_event(session: Session, event_id: Any) -> Event:
    """The stored event, or PublishError. Shared by publishing and --dry-run."""
    identifier = _as_uuid(event_id)
    event = session.get(Event, identifier)
    if event is None:
        raise PublishError(f"no event with id {identifier}")
    return event


def already_posted(
    session: Session, chat_id: str, event_id: uuid_mod.UUID, kind: str = "event"
) -> TelegramPost | None:
    """A live post of this kind for this event in this channel, if there is one.

    Mirrors the partial unique index, `kind` included: an event's announcement
    and its livestream notice are different posts and must not mask each other.
    A `failed` row is not a publication and must not block a retry.
    """
    stmt = select(TelegramPost).where(
        TelegramPost.chat_id == chat_id,
        TelegramPost.event_id == event_id,
        TelegramPost.kind == kind,
        TelegramPost.status != "failed",
    )
    return session.scalars(stmt).first()


def send_text(
    session: Session,
    cfg: Config,
    body: str,
    *,
    chat_id: str | None = None,
    kind: str = "text",
    event_id: uuid_mod.UUID | None = None,
) -> TelegramPost:
    """Record the intent, send it, then record the outcome.

    The row is inserted and committed BEFORE the API call. Sending first and
    writing after leaves a window in which a message is live in the channel and
    unknown to the database - a crash there republishes it on the next run. This
    way the worst case is a row stuck at `sending`, which is a question to answer
    rather than a duplicate in the channel, and the partial unique index has
    already claimed the slot so a concurrent caller cannot race in.

    A failed send keeps its row: it is evidence, and the index ignores `failed`
    so a retry is free.
    """
    token, chat = _chat(cfg, chat_id)

    post = TelegramPost(
        chat_id=chat,
        kind=kind,
        status="sending",
        event_id=event_id,
        body=body,
        content_hash=content_hash(body),
    )
    session.add(post)
    try:
        session.commit()
    except IntegrityError as exc:
        # The partial unique index refused it: something else published this
        # event to this channel between already_posted() and here. Losing that
        # race is the index doing its job, not an error worth a traceback.
        session.rollback()
        raise PublishError(
            f"another post for this event in {chat} was created concurrently"
        ) from exc

    try:
        sent = telegram.send_message(token, chat, body)
    except telegram.TelegramError as exc:
        post.status = "failed"
        post.error = str(exc)[:8000]
        session.commit()
        raise

    post.message_id = sent.message_id
    post.status = "sent"
    post.sent_at = _now()
    session.commit()
    return post


def publish_event(
    session: Session,
    cfg: Config,
    event_id: Any,
    *,
    chat_id: str | None = None,
) -> tuple[TelegramPost, bool]:
    """Publish one stored event, at most once per channel.

    Returns (row, was_new). A second call is a reported no-op rather than an
    error, so a pipeline can call this unconditionally for every event it has.
    """
    _, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id

    existing = already_posted(session, chat, identifier, "event")
    if existing is not None:
        return existing, False

    post = send_text(
        session,
        cfg,
        render_event(event),
        chat_id=chat,
        kind="event",
        event_id=identifier,
    )
    return post, True


def publish_livestream(
    session: Session,
    cfg: Config,
    event_id: Any,
    check: dict[str, Any],
    *,
    chat_id: str | None = None,
) -> tuple[TelegramPost, bool]:
    """Publish one event's livestream notice, at most once per channel.

    `check` is that event's entry from the livestream check's output. The
    competition's identity comes from the stored event; only the stream answer
    comes from the agent.

    Returns (row, was_new), like publish_event - a second call is a reported
    no-op, so a day-of pass can call this for every event it checked without
    first working out which ones it has already announced. Multi-day events are
    the reason that matters: they come back running for two or three
    consecutive days.
    """
    _, chat = _chat(cfg, chat_id)
    event = load_event(session, event_id)
    identifier = event.id

    existing = already_posted(session, chat, identifier, "livestream")
    if existing is not None:
        return existing, False

    post = send_text(
        session,
        cfg,
        render_livestream(event, check),
        chat_id=chat,
        kind="livestream",
        event_id=identifier,
    )
    return post, True
