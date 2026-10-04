"""`agent.classify`: what kind of failure a `claude -p` run was, from what it printed.

The two auth fixtures are real: captured 2026-10-02 by running the CLI with a
bogus CLAUDE_CODE_OAUTH_TOKEN and with none, in an empty CLAUDE_CONFIG_DIR. They
are why `subtype` is not trusted - both say "success" on a run that failed.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from wsnotifier import agent

FIXTURES = Path(__file__).parent / "fixtures" / "agent"


def _from_stdout(stdout: str, *, exit_code: int = 1, stderr: str = "") -> agent.AgentResult:
    """An AgentResult built the way `invoke` builds one, from raw CLI output."""
    env = agent._parse_envelope(stdout)
    return agent.AgentResult(
        exit_code=exit_code,
        duration_seconds=2.0,
        timed_out=False,
        cost_usd=env.cost,
        result_text=env.result,
        stderr=stderr,
        is_error=env.is_error,
        subtype=env.subtype,
        api_error_status=env.api_error_status,
        terminal_reason=env.terminal_reason,
        envelope=env.parsed,
    )


def _envelope(**fields) -> str:
    import json

    base = {"type": "result", "subtype": "success", "is_error": True, "result": ""}
    base.update(fields)
    return json.dumps(base)


def test_a_refused_token_is_auth():
    result = _from_stdout((FIXTURES / "auth-invalid-token.json").read_text(encoding="utf-8"))
    failure = result.failure
    assert failure is not None
    assert failure.kind == "auth"
    assert "OAuth access token is invalid" in failure.summary
    assert "(HTTP 401)" in failure.summary
    assert "claude setup-token" in failure.summary
    assert "terminal_reason=api_error" in failure.detail


def test_no_login_at_all_is_auth_though_no_status_says_so():
    """`api_error_status` is null here; only the text knows."""
    result = _from_stdout((FIXTURES / "auth-not-logged-in.json").read_text(encoding="utf-8"))
    assert result.api_error_status is None
    assert result.failure is not None
    assert result.failure.kind == "auth"
    assert "Not logged in" in result.failure.summary


def test_is_error_with_exit_zero_is_not_ok():
    """Before, `ok` read the exit code alone and this sailed on to validation."""
    result = _from_stdout(_envelope(result="something broke"), exit_code=0)
    assert not result.ok
    assert result.failure is not None
    assert result.failure.kind == "exec_error"


@pytest.mark.parametrize(
    ("fields", "kind"),
    [
        ({"api_error_status": 429, "result": "API Error: 429"}, "limit"),
        ({"result": "Claude AI usage limit reached|1759420800"}, "limit"),
        ({"result": "5-hour limit reached ∙ resets 3pm"}, "limit"),
        ({"api_error_status": 529, "result": "API Error: 529 Overloaded"}, "api_error"),
        ({"api_error_status": 500, "result": "API Error: 500"}, "api_error"),
        ({"terminal_reason": "api_error", "result": "?"}, "api_error"),
        ({"subtype": "error_max_turns", "result": ""}, "max_turns"),
        ({"subtype": "error_during_execution", "result": ""}, "exec_error"),
        ({"api_error_status": 403, "result": "Forbidden"}, "auth"),
    ],
)
def test_envelope_kinds(fields, kind):
    failure = _from_stdout(_envelope(**fields)).failure
    assert failure is not None
    assert failure.kind == kind


def test_no_envelope_is_bad_envelope_and_says_what_stderr_said():
    result = _from_stdout("", stderr="node:internal/modules/cjs/loader:1228\n  throw err;")
    failure = result.failure
    assert failure is not None
    assert failure.kind == "bad_envelope"
    assert "node:internal" in failure.summary


def test_a_crash_with_network_text_is_api_error():
    result = _from_stdout("", stderr="Error: getaddrinfo ENOTFOUND api.anthropic.com")
    assert result.failure is not None
    assert result.failure.kind == "api_error"


def test_a_timeout_is_timeout_whatever_was_printed():
    result = agent.AgentResult(
        exit_code=-1,
        duration_seconds=1800.0,
        timed_out=True,
        cost_usd=None,
        result_text=None,
        stderr="Not logged in",
    )
    assert result.failure is not None
    assert result.failure.kind == "timeout"
    assert "1800s" in result.failure.summary


def test_a_success_has_no_failure_even_if_its_text_mentions_login():
    result = _from_stdout(
        _envelope(is_error=False, result="The page said: please run /login"), exit_code=0
    )
    assert result.ok
    assert result.failure is None


def test_the_background_kill_note_rides_along_without_deciding_the_kind():
    stderr = (
        "Background tasks still running after 600s; terminating. "
        "Set CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0 to wait indefinitely."
    )
    result = _from_stdout(_envelope(result=""), stderr=stderr)
    failure = result.failure
    assert failure is not None
    assert failure.kind == "exec_error"
    assert "killed background tasks" in failure.detail


def test_cost_still_parses():
    result = _from_stdout(_envelope(total_cost_usd=0.25, is_error=False), exit_code=0)
    assert result.cost_usd == Decimal("0.25")


def test_output_failure_tells_missing_from_invalid(tmp_path):
    missing = tmp_path / "out.json"
    exc = ValueError("output file not found")
    assert agent.output_failure(exc, missing).kind == "no_output"
    missing.write_text("{}", encoding="utf-8")
    assert agent.output_failure(exc, missing).kind == "invalid_output"


def test_every_kind_has_a_hint():
    assert set(agent.FAILURE_HINTS) == set(agent.FAILURE_KINDS)
