"""Transport tests. No network: `telegram._read` is the only seam that touches it."""

from __future__ import annotations

import json
import urllib.error

import pytest

from wsnotifier import telegram


def _ok(result) -> tuple[int, str]:
    return 200, json.dumps({"ok": True, "result": result})


def _fail(status: int, description: str, **extra) -> tuple[int, str]:
    body = {"ok": False, "error_code": status, "description": description}
    body.update(extra)
    return status, json.dumps(body)


def _stub(monkeypatch, *responses):
    """Queue up (status, body) pairs and record every call made."""
    calls: list[dict] = []
    queue = list(responses)

    def fake_read(token, method, payload, *, timeout):
        calls.append({"token": token, "method": method, "payload": payload})
        return queue.pop(0)

    monkeypatch.setattr(telegram, "_read", fake_read)
    return calls


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    """Retries are tested for behaviour, not for how long they take."""
    slept: list[float] = []
    monkeypatch.setattr(telegram, "_sleep", slept.append)
    return slept


def test_send_message_sends_html_and_returns_the_message_id(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 4242}))

    sent = telegram.send_message("TOKEN", "@chan", "<b>hi</b>")

    assert sent.message_id == 4242
    assert sent.chat_id == "@chan"
    assert calls[0]["method"] == "sendMessage"
    assert calls[0]["token"] == "TOKEN"
    payload = calls[0]["payload"]
    assert payload["chat_id"] == "@chan"
    assert payload["text"] == "<b>hi</b>"
    assert payload["parse_mode"] == "HTML"
    assert payload["link_preview_options"] == {"is_disabled": True}
    assert "disable_notification" not in payload


def test_a_silent_message_asks_telegram_not_to_notify(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 1}))

    telegram.send_message("TOKEN", "@chan", "hi", disable_notification=True)

    assert calls[0]["payload"]["disable_notification"] is True


def test_a_named_preview_url_overrides_the_disabled_default(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 1}))

    telegram.send_message("TOKEN", "@chan", "hi", preview_url="https://example.org/x")

    assert calls[0]["payload"]["link_preview_options"] == {
        "url": "https://example.org/x",
        "show_above_text": False,
    }


def test_a_refusal_carries_telegrams_own_description(monkeypatch):
    _stub(monkeypatch, _fail(400, "Bad Request: chat not found"))

    with pytest.raises(telegram.TelegramError, match="chat not found"):
        telegram.send_message("TOKEN", "@nope", "hi")


def test_deleting_a_message_names_it(monkeypatch):
    calls = _stub(monkeypatch, (200, json.dumps({"ok": True, "result": True})))

    telegram.delete_message("TOKEN", "@chan", 17)

    assert calls[0]["method"] == "deleteMessage"
    assert calls[0]["payload"] == {"chat_id": "@chan", "message_id": 17}


def test_a_4xx_is_not_retried(monkeypatch):
    """A bad token or a chat the bot was removed from will fail identically."""
    calls = _stub(monkeypatch, _fail(400, "Bad Request: not enough rights"))

    with pytest.raises(telegram.TelegramError):
        telegram.send_message("TOKEN", "@chan", "hi")
    assert len(calls) == 1


def test_a_429_waits_the_time_telegram_asks_for_and_retries(monkeypatch, no_waiting):
    calls = _stub(
        monkeypatch,
        _fail(429, "Too Many Requests", parameters={"retry_after": 7}),
        _ok({"message_id": 9}),
    )

    sent = telegram.send_message("TOKEN", "@chan", "hi")

    assert sent.message_id == 9
    assert len(calls) == 2
    assert no_waiting == [7.0]


def test_a_429_asking_for_longer_than_we_will_wait_is_not_retried(monkeypatch):
    calls = _stub(
        monkeypatch,
        _fail(429, "Too Many Requests", parameters={"retry_after": 3600}),
    )

    with pytest.raises(telegram.TelegramError):
        telegram.send_message("TOKEN", "@chan", "hi")
    assert len(calls) == 1


def test_a_5xx_is_retried(monkeypatch):
    calls = _stub(monkeypatch, _fail(502, "Bad Gateway"), _ok({"message_id": 1}))

    assert telegram.send_message("TOKEN", "@chan", "hi").message_id == 1
    assert len(calls) == 2


def test_retries_are_bounded(monkeypatch):
    calls = _stub(monkeypatch, *([_fail(500, "oops")] * telegram.MAX_ATTEMPTS))

    with pytest.raises(telegram.TelegramError):
        telegram.send_message("TOKEN", "@chan", "hi")
    assert len(calls) == telegram.MAX_ATTEMPTS


def test_an_over_long_message_is_rejected_before_any_request(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 1}))

    with pytest.raises(telegram.TelegramError, match="over Telegram's 4096 limit"):
        telegram.send_message("TOKEN", "@chan", "x" * 4097)
    assert calls == []


def test_an_empty_message_is_refused(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 1}))

    with pytest.raises(telegram.TelegramError):
        telegram.send_message("TOKEN", "@chan", "   \n ")
    assert calls == []


def test_a_reply_without_a_message_id_is_an_error(monkeypatch):
    _stub(monkeypatch, _ok({"unexpected": True}))

    with pytest.raises(telegram.TelegramError, match="no message_id"):
        telegram.send_message("TOKEN", "@chan", "hi")


def test_a_non_json_body_does_not_crash_the_parser(monkeypatch):
    _stub(monkeypatch, (200, "<html>gateway error</html>"))

    with pytest.raises(telegram.TelegramError, match="HTTP 200"):
        telegram.send_message("TOKEN", "@chan", "hi")


def test_a_dead_network_becomes_a_telegram_error(monkeypatch):
    def boom(request, timeout=None):
        raise urllib.error.URLError("no route to host")

    monkeypatch.setattr(telegram.urllib.request, "urlopen", boom)

    with pytest.raises(telegram.TelegramError, match="no route to host"):
        telegram.send_message("TOKEN", "@chan", "hi")


def test_an_http_error_body_is_read_rather_than_raised(monkeypatch):
    """The description and retry_after live in the body of a 4xx."""

    class FakeError(urllib.error.HTTPError):
        def __init__(self):
            super().__init__("url", 400, "Bad Request", {}, None)

        def read(self):
            return b'{"ok": false, "description": "Bad Request: chat not found"}'

    def boom(request, timeout=None):
        raise FakeError()

    monkeypatch.setattr(telegram.urllib.request, "urlopen", boom)

    status, body = telegram._read("T", "sendMessage", {}, timeout=1)
    assert status == 400
    assert "chat not found" in body


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a & b", "a &amp; b"),
        ("<b>x</b>", "&lt;b&gt;x&lt;/b&gt;"),
        ("Кубок России", "Кубок России"),
        ("Centurion I❤️Surf Classic", "Centurion I❤️Surf Classic"),
    ],
)
def test_escape_neutralises_markup_and_leaves_text_alone(raw, expected):
    assert telegram.escape(raw) == expected


def test_message_length_counts_the_way_telegram_counts():
    """Astral-plane characters are two UTF-16 units, so len() understates them."""
    surfer = "\U0001f3c4"
    assert len(surfer) == 1
    assert telegram.message_length(surfer) == 2
    assert telegram.message_length("abc") == 3


def test_an_emoji_heavy_message_at_the_python_limit_is_still_rejected(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 1}))
    body = "\U0001f3c4" * 2049  # 2049 chars, 4098 UTF-16 units

    with pytest.raises(telegram.TelegramError):
        telegram.send_message("TOKEN", "@chan", body)
    assert calls == []


def test_a_reply_names_its_target_and_refuses_to_detach(monkeypatch):
    """`allow_sending_without_reply` false: a deleted target must refuse.

    A chapter list that quietly detached itself would land in the channel with
    nothing saying which broadcast it is about.
    """
    calls = _stub(monkeypatch, _ok({"message_id": 9}))

    telegram.send_message("TOKEN", "@chan", "chapters", reply_to=77)

    assert calls[0]["payload"]["reply_parameters"] == {
        "message_id": 77,
        "allow_sending_without_reply": False,
    }


def test_an_ordinary_send_carries_no_reply_parameters(monkeypatch):
    calls = _stub(monkeypatch, _ok({"message_id": 9}))

    telegram.send_message("TOKEN", "@chan", "hi")

    assert "reply_parameters" not in calls[0]["payload"]


def test_reply_markup_and_callback_answers_reach_the_api(monkeypatch):
    seen = []

    def fake_read(token, method, payload, *, timeout):
        seen.append((method, payload))
        return 200, json.dumps({"ok": True, "result": {"message_id": 3}})

    monkeypatch.setattr(telegram, "_read", fake_read)
    markup = {"inline_keyboard": [[{"text": "Explain", "callback_data": "explain:1"}]]}
    telegram.send_message("t", "1", "hi", reply_markup=markup)
    telegram.send_message("t", "1", "hi")
    telegram.answer_callback_query("t", "cb-9", "ok")
    assert seen[0][1]["reply_markup"] == markup
    assert "reply_markup" not in seen[1][1]
    assert seen[2] == ("answerCallbackQuery", {"callback_query_id": "cb-9", "text": "ok"})


# --- reader comments in the update queue ---------------------------------------


def _group_message(update_id: int, **fields) -> dict:
    message = {"message_id": 900 + update_id, "chat": {"id": -1001999, "type": "supergroup"}}
    message.update(fields)
    return {"update_id": update_id, "message": message}


def test_a_message_in_a_posts_thread_is_a_comment():
    found = telegram._comment(_group_message(1, message_thread_id=77, text="nice"))
    assert found == telegram.Comment(chat_id=-1001999, thread_id=77)


def test_a_reply_names_the_thread_when_the_server_leaves_it_out():
    found = telegram._comment(_group_message(1, reply_to_message={"message_id": 77}))
    assert found == telegram.Comment(chat_id=-1001999, thread_id=77)


def test_the_forwarded_post_itself_and_loose_chatter_are_not_comments():
    forward = _group_message(1, is_automatic_forward=True, message_thread_id=77)
    assert telegram._comment(forward) is None
    assert telegram._comment(_group_message(2, text="hello")) is None
    assert telegram._comment({"update_id": 3}) is None


def test_draining_reads_until_the_queue_is_empty_and_sorts_what_it_finds(monkeypatch):
    forward = _group_message(
        1,
        is_automatic_forward=True,
        forward_origin={
            "type": "channel",
            "chat": {"id": -1001000, "username": "chan", "type": "channel"},
            "message_id": 500,
        },
    )
    calls = _stub(
        monkeypatch,
        _ok([forward, _group_message(2, message_thread_id=901)]),
        _ok([_group_message(3, message_thread_id=901)]),
        _ok([]),
    )

    forwards, comments = telegram.drain_updates("TOKEN")

    assert [f.origin_message_id for f in forwards] == [500]
    assert [c.thread_id for c in comments] == [901, 901]
    # No waiting, and each call acknowledges the one before it.
    assert [call["payload"].get("offset") for call in calls] == [None, 3, 4]
    assert all(call["payload"]["timeout"] == 0 for call in calls)
