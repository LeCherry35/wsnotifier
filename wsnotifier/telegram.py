"""Telegram Bot API transport. No database, no rendering - just the HTTP call.

Stdlib urllib, like wsnotifier/iwwf.py, and for the same reason: the Bot API is
JSON over POST, this package has five dependencies, and an outbound-only sender
has no use for the async runtime a Telegram library would drag in.

`_read` is the only function here that touches the network. Tests stub that one
name, exactly as tests/test_iwwf.py stubs iwwf._read.
"""

from __future__ import annotations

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
    timeout: float = DEFAULT_TIMEOUT,
) -> SentMessage:
    """Post one HTML message to a chat or channel."""
    length = message_length(text)
    if length > MAX_MESSAGE_CHARS:
        # Checked here so the caller gets a useful number instead of a 400.
        raise TelegramError(
            f"message is {length} UTF-16 units, over Telegram's {MAX_MESSAGE_CHARS} limit"
        )
    if not text.strip():
        raise TelegramError("refusing to send an empty message")

    result = call(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": _link_preview_options(disable_preview, preview_url),
        },
        timeout=timeout,
    )
    if not isinstance(result, dict) or "message_id" not in result:
        raise TelegramError(f"sendMessage returned no message_id: {result!r}")
    return SentMessage(message_id=int(result["message_id"]), chat_id=chat_id)


def edit_message_text(
    token: str,
    chat_id: str,
    message_id: int,
    text: str,
    *,
    disable_preview: bool = True,
    preview_url: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    """Rewrite one message in place.

    The quiet counterpart to delete-and-re-send. The message keeps its id, its
    position in the channel and every link anyone has shared to it, and Telegram
    notifies nobody - which is what makes it right for a day-of post that moves
    through four broadcast phases in an afternoon, and wrong for the one phase
    change a reader actually wants to hear about. `publish.update_day` draws that
    line: silent edits throughout, a real re-send on the transition into live.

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

    call(
        token,
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": _link_preview_options(disable_preview, preview_url),
        },
        timeout=timeout,
    )


def delete_message(
    token: str,
    chat_id: str,
    message_id: int,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> None:
    """Remove one message from a chat or channel.

    Telegram only allows this for the first 48 hours in a group, but a bot that
    is an administrator of a channel may delete its own messages there without a
    time limit - which is the case a forced repost cares about.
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
#: wanted, so `publish.update_day` swallows it - the message already reads the
#: way we were trying to make it read. It should be unreachable, because
#: `content_hash` is compared before any edit is attempted, but the two can
#: disagree after a `body` written by an older revision of `render.py`.
NOT_MODIFIED = "message is not modified"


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


def get_chat_member(
    token: str, chat_id: str, user_id: int, *, timeout: float = DEFAULT_TIMEOUT
) -> dict[str, Any]:
    """The bot's own membership, which is how "can it post?" is answered."""
    result = call(
        token, "getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=timeout
    )
    return result if isinstance(result, dict) else {}
