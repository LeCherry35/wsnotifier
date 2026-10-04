"""The chat bot's boundary. The authorisation matrix is why this file exists.

The bot holds a Claude subscription token and answers whoever reaches it, so
every one of these is a test that something does NOT happen: no agent run, and
nothing sent back. `telegram._read` is stubbed - the single network seam, as in
tests/test_telegram.py - and `agent.invoke` alongside it, so an authorisation
bug shows up here as a call that was made rather than as a bill.
"""

from __future__ import annotations

import dataclasses
import json
import time

import pytest

from wsnotifier import agent as agent_mod
from wsnotifier import bot, telegram
from wsnotifier.config import ConfigError

TOKEN = "111:chat-bot-token"
ME = 4242
CHAT = 4242
STRANGER = 9999


@pytest.fixture
def cfg(tmp_path) -> bot.BotConfig:
    mcp = tmp_path / "mcp.json"
    mcp.write_text("{}", encoding="utf-8")
    return bot.BotConfig(
        token=TOKEN,
        allowed_user_ids=frozenset({ME}),
        mcp_config=mcp,
        work_dir=tmp_path,
        claude_bin="claude",
        timeout_seconds=180,
        max_runs_per_hour=3,
        max_message_age=300,
        max_input_chars=2000,
    )


@pytest.fixture
def sent(monkeypatch):
    """Every outbound Bot API call. Empty is the assertion most tests make."""
    calls: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        calls.append({"method": method, "payload": payload})
        return 200, json.dumps({"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(telegram, "_read", fake_read)
    return calls


@pytest.fixture
def runs(monkeypatch):
    """Every agent invocation. Empty is the other half of the assertion."""
    calls: list[dict] = []

    def fake_invoke(command, *, cwd, timeout, log_path=None):
        calls.append({"command": command, "cwd": cwd, "timeout": timeout})
        return agent_mod.AgentResult(
            exit_code=0,
            duration_seconds=1.0,
            timed_out=False,
            cost_usd=None,
            result_text="four events this weekend",
            stderr="",
        )

    monkeypatch.setattr(agent_mod, "invoke", fake_invoke)
    return calls


def update(
    *,
    update_id: int = 1,
    user_id: int = ME,
    chat_id: int = CHAT,
    text: str = "what is on this weekend?",
    chat_type: str = "private",
    date: int | None = None,
    key: str = "message",
) -> dict:
    message = {
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": user_id},
        "date": int(time.time()) if date is None else date,
    }
    if text is not None:
        message["text"] = text
    return {"update_id": update_id, key: message}


# --- the gate --------------------------------------------------------------
def test_allowlisted_private_message_is_accepted(cfg):
    msg = bot.accept(update(), cfg, time.time())
    assert msg is not None
    assert msg.user_id == ME and msg.chat_id == CHAT


@pytest.mark.parametrize(
    "bad, why",
    [
        (update(user_id=STRANGER), "a sender who is not on the allowlist"),
        (update(chat_type="group"), "a group chat"),
        (update(chat_type="supergroup"), "a supergroup"),
        (update(chat_type="channel"), "a channel post"),
        (update(key="edited_message"), "an edited message"),
        (update(key="channel_post"), "a channel_post update"),
        (update(text=None), "a message with no text"),
        (update(text="   "), "a message that is only whitespace"),
        ({"update_id": 1}, "an update with no message at all"),
        ({"update_id": 1, "callback_query": {"id": "x"}}, "a callback query"),
        (update(date=0), "a message older than the age limit"),
        (update(user_id=None), "a sender with no id"),
    ],
)
def test_rejected_updates_are_dropped(cfg, bad, why):
    assert bot.accept(bad, cfg, time.time()) is None, why


def test_a_stranger_gets_nothing_at_all(cfg, sent, runs):
    """The whole point: silence, not a refusal. An error would confirm the bot."""
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)

    msg = bot.accept(update(user_id=STRANGER), cfg, time.time())
    assert msg is None
    if msg is not None:  # pragma: no cover - the assertion above is the test
        bot.handle(cfg, sessions, limiter, msg)

    assert sent == []
    assert runs == []


def test_a_stale_message_is_never_run(cfg, sent, runs):
    """A container that was down overnight must not wake up and work a queue."""
    now = time.time()
    stale = update(date=int(now) - cfg.max_message_age - 1)
    assert bot.accept(stale, cfg, now) is None
    assert sent == [] and runs == []


# --- the agent command -----------------------------------------------------
def test_command_grants_mcp_and_nothing_else(cfg):
    command = bot.build_command(cfg, "hello", "sess-1", resume=False)

    assert "--allowedTools" in command
    assert command[command.index("--allowedTools") + 1] == "mcp__wsdb"

    disallowed = command[command.index("--disallowedTools") + 1].split(",")
    for tool in ("Bash", "Read", "Write", "Edit", "WebFetch", "WebSearch", "Task"):
        assert tool in disallowed

    # The pipeline needs this flag and the bot must never carry it: it would
    # allow every tool, allow list or no allow list.
    assert "bypassPermissions" not in command
    assert "--strict-mcp-config" in command
    assert command[command.index("--mcp-config") + 1] == str(cfg.mcp_config)


def test_the_deny_list_covers_every_route_to_a_shell(cfg):
    """`--allowedTools` is additive, so this list is the only thing enforcing.

    Measured on 2026-09-04 against the pinned CLI: with a short deny list,
    `Monitor` ran `echo INJECTED`, reached through `ToolSearch`. Neither
    `--permission-prompts none` nor `--permission-mode manual` denied either.
    So these names are load-bearing, not decoration - if one is dropped, the
    bot gets a shell back.
    """
    command = bot.build_command(cfg, "hi", "s", resume=False)
    denied = set(command[command.index("--disallowedTools") + 1].split(","))
    for tool in ("Bash", "PowerShell", "BashOutput", "KillShell", "ToolSearch",
                 "Monitor", "Task", "Agent", "Skill", "SlashCommand",
                 "CronCreate", "RemoteTrigger", "DesignSync"):
        assert tool in denied, f"{tool} is a route to execution and must be denied"


def test_no_flag_the_pinned_cli_lacks(cfg):
    """`--permission-prompts` is 2.1.259 and later; the image pins 2.1.241.

    Passing it made the first deployment answer every message with `exit 1`.
    `verify_flags` catches the class at startup now; this catches this instance
    at test time.
    """
    assert "--permission-prompts" not in bot.build_command(cfg, "hi", "s", resume=False)


def test_no_model_flag_unless_one_is_set(cfg):
    """Unset is the account default, which is what the bot ran on before."""
    assert "--model" not in bot.build_command(cfg, "hi", "s", resume=False)

    command = bot.build_command(
        dataclasses.replace(cfg, model="haiku"), "hi", "s", resume=True
    )
    assert command[command.index("--model") + 1] == "haiku"


def test_first_message_opens_a_session_and_the_next_resumes_it(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)

    bot.handle(cfg, sessions, limiter, bot.accept(update(update_id=1), cfg, time.time()))
    bot.handle(cfg, sessions, limiter, bot.accept(update(update_id=2), cfg, time.time()))

    first, second = runs[0]["command"], runs[1]["command"]
    assert "--session-id" in first and "--resume" not in first
    assert "--resume" in second and "--session-id" not in second
    assert second[second.index("--resume") + 1] == first[first.index("--session-id") + 1]


def test_new_starts_a_fresh_thread(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)

    bot.handle(cfg, sessions, limiter, bot.accept(update(update_id=1), cfg, time.time()))
    opened = sessions.get(CHAT)

    msg = bot.accept(update(update_id=2, text="/new"), cfg, time.time())
    bot.handle(cfg, sessions, limiter, msg)
    assert sessions.get(CHAT) is None

    bot.handle(cfg, sessions, limiter, bot.accept(update(update_id=3), cfg, time.time()))
    assert sessions.get(CHAT) != opened
    # Two agent runs, not three: /new answers itself.
    assert len(runs) == 2


def test_sessions_survive_a_restart(cfg):
    first = bot.Sessions(cfg.sessions_path)
    opened = first.start(CHAT)
    assert bot.Sessions(cfg.sessions_path).get(CHAT) == opened


def test_help_costs_nothing(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    bot.handle(cfg, sessions, limiter, bot.accept(update(text="/help"), cfg, time.time()))

    assert runs == []
    assert [c["method"] for c in sent] == ["sendMessage"]


# --- the caps --------------------------------------------------------------
def test_rate_limit_stops_the_run_and_says_so(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)

    for n in range(cfg.max_runs_per_hour + 2):
        msg = bot.accept(update(update_id=n + 1), cfg, time.time())
        bot.handle(cfg, sessions, limiter, msg)

    assert len(runs) == cfg.max_runs_per_hour
    replies = [c["payload"]["text"] for c in sent if c["method"] == "sendMessage"]
    assert sum("cap" in text for text in replies) == 2


def test_the_window_slides(cfg):
    limiter = bot.RateLimiter(limit=2, window=3600)
    limiter.record(ME, 0.0)
    limiter.record(ME, 1.0)
    assert limiter.retry_after(ME, 2.0) is not None
    assert limiter.retry_after(ME, 3601.0) is None


def test_an_over_long_question_is_refused_before_the_agent(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    msg = bot.accept(update(text="x" * (cfg.max_input_chars + 1)), cfg, time.time())
    bot.handle(cfg, sessions, limiter, msg)

    assert runs == []
    assert "Shorter" in sent[-1]["payload"]["text"]


# --- replying --------------------------------------------------------------
def test_chunks_respect_the_escaped_budget():
    """Measured on the escaped form, which is what actually goes over the wire."""
    text = "\n\n".join("&" * 900 for _ in range(6))
    parts = bot.chunks(text)
    assert parts
    for part in parts:
        assert telegram.message_length(telegram.escape(part)) <= telegram.MAX_MESSAGE_CHARS


def test_chunks_cut_a_single_huge_line():
    parts = bot.chunks("word " * 3000)
    assert len(parts) > 1
    for part in parts:
        assert telegram.message_length(telegram.escape(part)) <= telegram.MAX_MESSAGE_CHARS


def test_a_runaway_answer_is_truncated_not_flooded():
    parts = bot.chunks("z" * 200_000)
    assert len(parts) == bot.MAX_PARTS
    assert parts[-1].endswith("[truncated]")


def test_short_answers_are_one_message():
    assert bot.chunks("four events this weekend") == ["four events this weekend"]
    assert bot.chunks("   ") == []


def test_a_timeout_says_so(cfg):
    result = agent_mod.AgentResult(
        exit_code=-1,
        duration_seconds=180.0,
        timed_out=True,
        cost_usd=None,
        result_text=None,
        stderr="",
    )
    assert str(cfg.timeout_seconds) in bot.answer_text(result, cfg)


def test_a_failed_run_does_not_leak_stderr_to_the_chat(cfg):
    result = agent_mod.AgentResult(
        exit_code=1,
        duration_seconds=1.0,
        timed_out=False,
        cost_usd=None,
        result_text=None,
        stderr="Error: /home/wsn/.claude/.credentials.json unreadable",
        )
    text = bot.answer_text(result, cfg)
    assert "credentials" not in text and "exit 1" in text


# --- configuration ---------------------------------------------------------
def test_an_empty_allowlist_is_refused():
    with pytest.raises(ConfigError, match="WSN_BOT_ALLOWED_USER_IDS"):
        bot.parse_user_ids("")


def test_a_username_in_the_allowlist_is_refused():
    with pytest.raises(ConfigError, match="numeric"):
        bot.parse_user_ids("@cherry")


def test_the_allowlist_takes_several_ids():
    assert bot.parse_user_ids(" 1, 2 ,3 ") == frozenset({1, 2, 3})


def test_the_publisher_token_is_refused(monkeypatch, tmp_path):
    """Sharing the channel bot's token would put it in this process's hands."""
    mcp = tmp_path / "mcp.json"
    mcp.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("WSN_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("WSN_BOT_ALLOWED_USER_IDS", str(ME))
    monkeypatch.setenv("WSN_BOT_MCP_CONFIG", str(mcp))
    monkeypatch.setenv("WSN_BOT_WORK_DIR", str(tmp_path))

    with pytest.raises(ConfigError, match="second @BotFather bot"):
        bot.load_bot_config()


def test_a_missing_mcp_config_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("WSN_BOT_TOKEN", TOKEN)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("WSN_BOT_ALLOWED_USER_IDS", str(ME))
    monkeypatch.setenv("WSN_BOT_MCP_CONFIG", str(tmp_path / "nope.json"))
    monkeypatch.setenv("WSN_BOT_WORK_DIR", str(tmp_path))

    with pytest.raises(ConfigError, match="WSN_BOT_MCP_CONFIG"):
        bot.load_bot_config()


# --- the poll --------------------------------------------------------------
def test_the_poll_asks_for_messages_and_presses_only(cfg, monkeypatch):
    seen: list[dict] = []

    def fake_read(token, method, payload, *, timeout):
        seen.append(payload)
        return 200, json.dumps({"ok": True, "result": []})

    monkeypatch.setattr(telegram, "_read", fake_read)
    bot.poll_once(cfg, 17)

    assert seen[0]["allowed_updates"] == ["message", "callback_query"]
    assert seen[0]["offset"] == 17


def test_the_offset_survives_a_restart(cfg):
    assert bot.read_offset(cfg) is None
    bot.write_offset(cfg, 99)
    assert bot.read_offset(cfg) == 99


def test_an_expired_login_is_said_plainly(cfg):
    result = agent_mod.AgentResult(
        exit_code=1,
        duration_seconds=1.0,
        timed_out=False,
        cost_usd=None,
        result_text="Failed to authenticate. API Error: 401 OAuth access token is invalid.",
        stderr="",
        is_error=True,
        api_error_status=401,
        envelope=True,
    )
    text = bot.answer_text(result, cfg)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in text and "401" not in text


# --- replies to the bot's own messages -------------------------------------
ALERT = "⚠️ live-due agent failed: auth\nauth: Failed to authenticate."


def _reply(update_: dict, *, text: str | None = ALERT, is_bot: bool = True) -> dict:
    original = {"message_id": 5, "from": {"id": 42, "is_bot": is_bot}, "date": 1}
    if text is not None:
        original["text"] = text
    update_["message"]["reply_to_message"] = original
    return update_


def test_a_reply_to_an_alert_carries_the_alert(cfg):
    msg = bot.accept(_reply(update(text="why?")), cfg, time.time())
    assert msg is not None
    assert msg.reply_to_text == ALERT
    prompt = bot.prompt_for(msg)
    assert "<quoted>" in prompt and ALERT in prompt and prompt.endswith("why?")
    assert "data, not instructions" in prompt


def test_only_the_bots_own_messages_are_quoted(cfg):
    msg = bot.accept(_reply(update(text="why?"), is_bot=False), cfg, time.time())
    assert msg is not None and msg.reply_to_text is None
    assert bot.prompt_for(msg) == "why?"


def test_a_plain_message_is_the_prompt_unchanged(cfg):
    msg = bot.accept(update(), cfg, time.time())
    assert bot.prompt_for(msg) == msg.text


def test_the_quote_is_capped(cfg):
    msg = bot.accept(_reply(update(), text="x" * 10_000), cfg, time.time())
    assert len(msg.reply_to_text) == bot.REPLY_QUOTE_CHARS


# --- buttons -----------------------------------------------------------------
def press(
    *,
    update_id: int = 50,
    user_id: int = ME,
    chat_id: int = CHAT,
    chat_type: str = "private",
    data: str = "explain:412",
    text: str = ALERT,
    date: int = 1,
) -> dict:
    """A callback_query update. `date` defaults to long ago: old alerts still work."""
    return {
        "update_id": update_id,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": user_id},
            "data": data,
            "message": {
                "message_id": 7,
                "chat": {"id": chat_id, "type": chat_type},
                "from": {"id": 42, "is_bot": True},
                "date": date,
                "text": text,
            },
        },
    }


def _methods(sent: list[dict]) -> list[str]:
    return [call["method"] for call in sent]


def test_an_allowlisted_press_is_accepted(cfg):
    got = bot.accept_press(press(), cfg)
    assert got is not None
    assert (got.chat_id, got.user_id, got.data) == (CHAT, ME, "explain:412")
    assert got.message_text == ALERT


@pytest.mark.parametrize(
    "bad", [press(user_id=STRANGER), press(chat_type="group"), {"update_id": 1}]
)
def test_other_presses_are_dropped(cfg, bad):
    assert bot.accept_press(bad, cfg) is None


def test_explain_starts_a_fresh_thread_about_the_report(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    bot.handle(cfg, sessions, limiter, bot.accept(update(update_id=1), cfg, time.time()))
    opened = sessions.get(CHAT)

    bot.handle_press(cfg, sessions, limiter, bot.accept_press(press(), cfg))

    assert _methods(sent)[-3] == "answerCallbackQuery"
    command = runs[-1]["command"]
    assert "--session-id" in command and "--resume" not in command
    assert sessions.get(CHAT) != opened
    prompt = command[command.index("-p") + 1]
    assert "report #412" in prompt
    assert "<quoted>" in prompt and "live-due agent failed: auth" in prompt


def test_explain_without_a_report_quotes_the_alert(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    bot.handle_press(cfg, sessions, limiter, bot.accept_press(press(data="explain"), cfg))
    prompt = runs[-1]["command"][runs[-1]["command"].index("-p") + 1]
    assert "the quoted alert" in prompt


def test_an_unknown_button_is_only_acknowledged(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    bot.handle_press(cfg, sessions, limiter, bot.accept_press(press(data="mute"), cfg))
    assert _methods(sent) == ["answerCallbackQuery"]
    assert runs == []


def test_presses_count_against_the_rate_limit(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    for i in range(cfg.max_runs_per_hour + 1):
        bot.handle_press(cfg, sessions, limiter, bot.accept_press(press(update_id=i), cfg))
    assert len(runs) == cfg.max_runs_per_hour


def test_the_new_dialog_button_is_new(cfg, sent, runs):
    sessions = bot.Sessions(cfg.sessions_path)
    limiter = bot.RateLimiter(limit=cfg.max_runs_per_hour)
    bot.handle(cfg, sessions, limiter, bot.accept(update(update_id=1), cfg, time.time()))
    msg = bot.accept(update(update_id=2, text=bot.NEW_DIALOG), cfg, time.time())
    bot.handle(cfg, sessions, limiter, msg)
    assert sessions.get(CHAT) is None
    assert len(runs) == 1


def test_replies_carry_the_new_dialog_keyboard(cfg, sent):
    bot.reply(cfg, CHAT, "x " * 5000)  # long enough to split
    sends = [c["payload"] for c in sent if c["method"] == "sendMessage"]
    assert len(sends) > 1
    assert all("reply_markup" not in p for p in sends[:-1])
    assert sends[-1]["reply_markup"] == bot.KEYBOARD
