"""Telegram Bot API transport. No database, no rendering - just the HTTP call.

Stdlib urllib, like wsnotifier/iwwf.py, and for the same reason: the Bot API is
JSON over POST, this package has five dependencies, and an outbound-only sender
has no use for the async runtime a Telegram library would drag in.

`_read` is the only function here that touches the network. Tests stub that one
name, exactly as tests/test_iwwf.py stubs iwwf._read.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

API_BASE = "https://api.telegram.org"

DEFAULT_TIMEOUT = 30.0

#: Telegram's own limit for sendMessage. It counts UTF-16 code units, not
#: Python characters - see message_length below.
MAX_MESSAGE_CHARS = 4096

#: Total tries, not retries. Only 429 and 5xx are retried at all.
MAX_ATTEMPTS = 3

#: A 429 asking for longer than this is not worth blocking a cron job on; the
#: run fails and the next tick tries again.
MAX_RETRY_AFTER = 60


class TelegramError(RuntimeError):
    """The API refused, or could not be reached."""


@dataclass(frozen=True, slots=True)
class SentMessage:
    message_id: int
    chat_id: str


def escape(text: str) -> str:
    """Escape for parse_mode=HTML.

    HTML mode rather than MarkdownV2 throughout: event names carry emoji,
    Cyrillic and arbitrary punctuation ("Centurion I<3Surf Classic"), MarkdownV2
    needs ~18 characters escaped, and one miss is a 400. This needs three.

    quote=False on purpose - Telegram's HTML subset does not care about quotes
    in text, and &quot; in a channel post is just noise.
    """
    return html.escape(text, quote=False)


def message_length(text: str) -> int:
    """Length as Telegram counts it: UTF-16 code units.

    An emoji outside the BMP is two units, not one, so a name like
    "Centurion I(heart)Surf Classic" costs more than len() suggests. Getting this
    wrong means a body that passes our check and 400s at the API.
    """
    return len(text.encode("utf-16-le")) // 2


def _endpoint(token: str, method: str) -> str:
    return f"{API_BASE}/bot{token}/{method}"


def _request(token: str, method: str, payload: dict[str, Any]) -> urllib.request.Request:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return urllib.request.Request(
        _endpoint(token, method),
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
    )


def _sleep(seconds: float) -> None:
    """Indirection so tests do not actually wait out a retry."""
    time.sleep(seconds)


def _read(token: str, method: str, payload: dict[str, Any], *, timeout: float) -> tuple[int, str]:
    """POST and return (status, body). The single network seam.

    An HTTPError is returned rather than raised because Telegram puts the real
    diagnosis in the body of a 4xx: `description` for a bad request,
    `parameters.retry_after` for a 429. Letting urllib raise would throw that
    away and leave us with a bare status code.
    """
    try:
        with urllib.request.urlopen(_request(token, method, payload), timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise TelegramError(f"{method}: {exc.reason}") from exc


def _envelope(body: str) -> dict[str, Any]:
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _retry_delay(status: int, envelope: dict[str, Any], attempt: int) -> float | None:
    """Seconds to wait before retrying, or None if this is not worth retrying.

    429 is rate limiting and Telegram says how long to wait. 5xx is Telegram
    being briefly unwell. Every other 4xx - a bad token, a chat the bot was
    removed from, a malformed body - will fail again identically.
    """
    if status == 429:
        parameters = envelope.get("parameters")
        retry_after = 1.0
        if isinstance(parameters, dict):
            raw = parameters.get("retry_after")
            if isinstance(raw, (int, float)):
                retry_after = float(raw)
        return retry_after if retry_after <= MAX_RETRY_AFTER else None
    if status >= 500:
        return float(attempt)
    return None


def call(
    token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    attempts: int = MAX_ATTEMPTS,
) -> Any:
    """Call one Bot API method and return its `result`, or raise TelegramError."""
    payload = payload or {}
    for attempt in range(1, attempts + 1):
        status, body = _read(token, method, payload, timeout=timeout)
        envelope = _envelope(body)

        if status == 200 and envelope.get("ok"):
            return envelope.get("result")

        description = envelope.get("description") or f"HTTP {status}"
        delay = _retry_delay(status, envelope, attempt)
        if delay is not None and attempt < attempts:
            _sleep(delay)
            continue
        raise TelegramError(f"{method} failed: {description}")

    raise TelegramError(f"{method} failed after {attempts} attempt(s)")


def _link_preview_options(disable_preview: bool, preview_url: str | None) -> dict[str, Any]:
    """Telegram's link_preview_options for one message.

    A `preview_url` names the link to preview explicitly, which is why it wins
    over `disable_preview`: the source link sits at the bottom of an event post,
    so leaving Telegram to pick the first link would preview registration or the
    stream instead.
    """
    if preview_url:
        return {"url": preview_url, "show_above_text": False}
    return {"is_disabled": disable_preview}


def send_message(
    token: str,
    chat_id: str,
    text: str,
    *,
    disable_preview: bool = True,
    preview_url: str | None = None,
    reply_to: int | None = None,
    reply_markup: dict[str, Any] | None = None,
    disable_notification: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
) -> SentMessage:
    """Post one HTML message to a chat or channel.

    `reply_to` names an earlier message in the same chat. Against a post's
    forwarded copy in the linked discussion group, that is a comment.

    `reply_markup` is passed through as given: an inline keyboard under the
    message, or a reply keyboard under the recipient's text box.

    `disable_notification` delivers it without a sound: it still arrives and
    still counts as unread, it just does not buzz anyone's phone.
    """
    length = message_length(text)
    if length > MAX_MESSAGE_CHARS:
        # Checked here so the caller gets a useful number instead of a 400.
        raise TelegramError(
            f"message is {length} UTF-16 units, over Telegram's {MAX_MESSAGE_CHARS} limit"
        )
    if not text.strip():
        raise TelegramError("refusing to send an empty message")

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": _link_preview_options(disable_preview, preview_url),
    }
    if reply_to is not None:
        # Refuse rather than send unattached: a target that has been deleted
        # would otherwise leave the message floating loose in the channel.
        payload["reply_parameters"] = {
            "message_id": reply_to,
            "allow_sending_without_reply": False,
        }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if disable_notification:
        payload["disable_notification"] = True

    result = call(token, "sendMessage", payload, timeout=timeout)
    if not isinstance(result, dict) or "message_id" not in result:
        raise TelegramError(f"sendMessage returned no message_id: {result!r}")
    return SentMessage(message_id=int(result["message_id"]), chat_id=chat_id)


def answer_callback_query(
    token: str,
    callback_id: str,
    text: str | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    """Acknowledge one inline-button press, so the button stops spinning.

    `text` shows as a brief toast. Telegram expects this within seconds of the
    press, which is why a caller sends it before doing the slow part.
    """
    payload: dict[str, Any] = {"callback_query_id": callback_id}
    if text:
        payload["text"] = text
    call(token, "answerCallbackQuery", payload, timeout=timeout)


def edit_message_text(
    token: str,
    chat_id: str,
    message_id: int,
    text: str,
    *,
    disable_preview: bool = True,
    preview_url: str | None = None,
    reply_markup: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    """Rewrite one message in place.

    The quiet counterpart to delete-and-re-send. The message keeps its id, its
    position in the channel and every link anyone has shared to it, and Telegram
    notifies nobody - which is what makes it right for a day-of post that picks
    up a stream link in the afternoon, and wrong when the post should be at the
    foot of the channel again. `publish.update_day` draws that line: edits
    throughout, a re-send when the run reaches a new day or a roundup has
    landed below the post.

    Same validation as `send_message`, because an edit is subject to the same
    limits as the send was, and the same `link_preview_options` - omitting them
    would silently drop the explicit preview the post was sent with.
    """
    length = message_length(text)
    if length > MAX_MESSAGE_CHARS:
        raise TelegramError(
            f"message is {length} UTF-16 units, over Telegram's {MAX_MESSAGE_CHARS} limit"
        )
    if not text.strip():
        raise TelegramError("refusing to edit a message to empty")

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": _link_preview_options(disable_preview, preview_url),
    }
    # An inline keyboard is kept only if it is sent again: an edit without one
    # takes the buttons away, which is how a closed review card loses them.
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    call(
        token,
        "editMessageText",
        payload,
        timeout=timeout,
    )


#: How long after sending a message can be deleted (docs/limitations.md).
DELETE_WINDOW = dt.timedelta(hours=48)


def delete_message(
    token: str,
    chat_id: str,
    message_id: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    """Remove one message from a chat or channel.

    Telegram only allows this for the first `DELETE_WINDOW`, in a channel too.
    An older message can still be edited.
    """
    call(
        token,
        "deleteMessage",
        {"chat_id": chat_id, "message_id": message_id},
        timeout=timeout,
    )


def pin_message(
    token: str,
    chat_id: str,
    message_id: int,
    *,
    disable_notification: bool = True,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    """Pin one message to the top of a chat or channel.

    In a channel this needs the `can_edit_messages` administrator right - not
    `can_pin_messages`, which is the supergroup one. A bot that can post but not
    edit gets a bare 400 here, which is why `telegram-check` asks about both.

    Silent by default: a channel roundup is not worth waking every subscriber's
    phone a second time, having just sent them the post itself.
    """
    call(
        token,
        "pinChatMessage",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "disable_notification": disable_notification,
        },
        timeout=timeout,
    )


#: Telegram's way of saying "that message is gone" - the outcome a delete
#: wanted. Matched in full rather than on "not found", for the same reason
#: NOT_PINNED is: "chat not found" must not read as success.
NOT_DELETED = "message to delete not found"

#: Telegram's way of saying "that message is not pinned" - the outcome an unpin
#: wanted. Matched in full rather than on "not found", which also appears in
#: "chat not found", a refusal that must not be swallowed.
NOT_PINNED = "message to unpin not found"

#: Telegram's refusal when an edit would change nothing. The outcome an edit
#: wanted: the message already reads the way we were trying to make it read.
#: `publish.edit_period` relies on it to learn that a post is still there.
NOT_MODIFIED = "message is not modified"

#: Telegram's answer to an edit of a message deleted from the channel. Matched
#: in full, like NOT_DELETED.
NOT_FOUND_TO_EDIT = "message to edit not found"


def unpin_message(
    token: str,
    chat_id: str,
    message_id: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> bool:
    """Unpin one message. True if it was pinned, False if it already was not.

    Needs the same right as pin_message. A message Telegram no longer counts as
    pinned - unpinned by hand, or deleted - is the state the caller wanted, so
    that one refusal is reported rather than raised.
    """
    try:
        call(
            token,
            "unpinChatMessage",
            {"chat_id": chat_id, "message_id": message_id},
            timeout=timeout,
        )
    except TelegramError as exc:
        if NOT_PINNED in str(exc).lower():
            return False
        raise
    return True


def get_me(token: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    result = call(token, "getMe", timeout=timeout)
    return result if isinstance(result, dict) else {}


def get_chat(token: str, chat_id: str, *, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    result = call(token, "getChat", {"chat_id": chat_id}, timeout=timeout)
    return result if isinstance(result, dict) else {}


#: How long one getUpdates round holds the connection open, and how many rounds
#: `find_forwarded` will wait through. Telegram forwards a channel post into the
#: linked group within a second or so, but the update can trail the sendMessage
#: response, so a single instant poll would miss it.
FORWARD_WAIT = 2
FORWARD_ROUNDS = 3


@dataclass(frozen=True, slots=True)
class ForwardedPost:
    """One channel post as it appears in the linked discussion group.

    `message_id` is the id a comment replies to - the copy's, in the group -
    and `origin_message_id` is the channel post it was made from, which is what
    a `telegram_posts` row holds.
    """

    chat_id: int
    message_id: int
    origin_chat_id: int | None
    origin_username: str | None
    origin_message_id: int

    def is_copy_of(self, chat_id: str, message_id: int) -> bool:
        """Is this the group's copy of that channel message?

        The chat has to be compared two ways because a configured chat id is
        either '@name' or a numeric '-100...' and Telegram reports both on the
        origin. The message id alone would be a poor key: ids are per-chat, so a
        bot sitting in two channels' groups would match the wrong one.
        """
        if message_id != self.origin_message_id:
            return False
        wanted = chat_id.strip()
        if wanted.startswith("@"):
            return (self.origin_username or "").lower() == wanted[1:].lower()
        try:
            return self.origin_chat_id == int(wanted)
        except ValueError:
            return False


def _forwarded(update: dict[str, Any]) -> ForwardedPost | None:
    """The auto-forward in one update, or None if it is anything else.

    `is_automatic_forward` is the flag that distinguishes Telegram copying a
    channel post into the linked group from a person forwarding it by hand -
    only the first one is a comment thread's root.

    `forward_origin` is the Bot API 7.0 shape; `forward_from_chat` is what older
    versions send, and both are read so the capture does not depend on which
    server the bot is talking to.
    """
    message = update.get("message")
    if not isinstance(message, dict) or not message.get("is_automatic_forward"):
        return None

    origin = message.get("forward_origin")
    if isinstance(origin, dict):
        chat = origin.get("chat")
        origin_message = origin.get("message_id")
    else:
        chat = message.get("forward_from_chat")
        origin_message = message.get("forward_from_message_id")
    if not isinstance(chat, dict) or not isinstance(origin_message, int):
        return None

    here = message.get("chat")
    if not isinstance(here, dict) or not isinstance(here.get("id"), int):
        return None

    origin_id = chat.get("id")
    username = chat.get("username")
    return ForwardedPost(
        chat_id=int(here["id"]),
        message_id=int(message["message_id"]),
        origin_chat_id=int(origin_id) if isinstance(origin_id, int) else None,
        origin_username=str(username) if username else None,
        origin_message_id=origin_message,
    )


@dataclass(frozen=True, slots=True)
class Comment:
    """One reader's message under a channel post, as the discussion group saw it.

    `thread_id` is the group's copy of the post (`ForwardedPost.message_id`),
    which is what `telegram_posts.discussion_message_id` holds.
    """

    chat_id: int
    thread_id: int


def _comment(update: dict[str, Any]) -> Comment | None:
    """The comment in one update, or None if it is anything else.

    A comment carries `message_thread_id`, the thread's root, however deep in
    the thread it replies; `reply_to_message` is read for a server that leaves
    it out. The bot's own chapter lists never come back as updates, so whatever
    is found here was written by somebody else.
    """
    message = update.get("message")
    if not isinstance(message, dict) or message.get("is_automatic_forward"):
        return None
    here = message.get("chat")
    if not isinstance(here, dict) or not isinstance(here.get("id"), int):
        return None

    thread = message.get("message_thread_id")
    if not isinstance(thread, int):
        reply = message.get("reply_to_message")
        thread = reply.get("message_id") if isinstance(reply, dict) else None
    if not isinstance(thread, int):
        return None
    return Comment(chat_id=int(here["id"]), thread_id=thread)


#: Most getUpdates calls one `drain_updates` makes. A call returns up to a
#: hundred updates, and a quarter of an hour of this channel is a handful.
DRAIN_ROUNDS = 10


def drain_updates(
    token: str, *, rounds: int = DRAIN_ROUNDS
) -> tuple[list[ForwardedPost], list[Comment]]:
    """Everything waiting in the update queue: (auto-forwards, comments).

    No waiting, unlike `find_forwarded`: this asks what has already arrived.
    It consumes updates the same way, so the same rule holds - nothing else
    may poll this token.
    """
    forwards: list[ForwardedPost] = []
    comments: list[Comment] = []
    offset: int | None = None

    for _ in range(max(rounds, 1)):
        payload: dict[str, Any] = {"timeout": 0, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        updates = call(token, "getUpdates", payload, attempts=1)
        if not isinstance(updates, list) or not updates:
            break
        offset = max(int(u.get("update_id", 0)) for u in updates) + 1
        for update in updates:
            forward = _forwarded(update)
            if forward is not None:
                forwards.append(forward)
                continue
            comment = _comment(update)
            if comment is not None:
                comments.append(comment)

    return forwards, comments


def find_forwarded(
    token: str,
    chat_id: str,
    message_id: int,
    *,
    rounds: int = FORWARD_ROUNDS,
    wait: int = FORWARD_WAIT,
) -> tuple[ForwardedPost | None, list[ForwardedPost], list[Comment]]:
    """Watch the update queue for the group's copy of one channel post.

    Returns (the copy asked about or None, every other auto-forward seen, every
    comment seen), so a caller draining the queue for one post can also record
    what belongs to posts it was not asking about - the alternative is throwing
    it away, and an update is only offered once.

    **This consumes updates.** Each round acknowledges the last, which is what
    getUpdates means by an offset, so nothing else may be polling this token -
    the chat bot in `bot.py` runs on a second one for exactly that reason. A
    webhook on this token makes every call a 409.

    Stops as soon as the wanted copy appears; an empty queue ends it early too.
    """
    wanted: ForwardedPost | None = None
    others: list[ForwardedPost] = []
    comments: list[Comment] = []
    offset: int | None = None

    for _ in range(max(rounds, 1)):
        payload: dict[str, Any] = {"timeout": wait, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        # attempts=1: a caller sitting between a send and its post-condition
        # should not block on a retry ladder, and the next round is the retry.
        updates = call(
            token, "getUpdates", payload, timeout=wait + DEFAULT_TIMEOUT, attempts=1
        )
        if not isinstance(updates, list) or not updates:
            if wanted is not None:
                break
            continue

        offset = max(int(u.get("update_id", 0)) for u in updates) + 1
        for update in updates:
            found = _forwarded(update)
            if found is None:
                comment = _comment(update)
                if comment is not None:
                    comments.append(comment)
                continue
            if wanted is None and found.is_copy_of(chat_id, message_id):
                wanted = found
            else:
                others.append(found)
        if wanted is not None:
            break

    return wanted, others, comments


def get_chat_member(
    token: str, chat_id: str, user_id: int, *, timeout: float = DEFAULT_TIMEOUT
) -> dict[str, Any]:
    """The bot's own membership, which is how "can it post?" is answered."""
    result = call(
        token, "getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=timeout
    )
    return result if isinstance(result, dict) else {}
