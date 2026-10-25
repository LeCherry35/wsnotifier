"""The read-only MCP server: the queries, the tool surface, and the door.

Three groups, and they need different things:

* the query half runs against a real Postgres (the `session` fixture), because
  the arrays, the UUID defaults and the CHECK constraints are the point;
* the tool surface needs no database at all - it asks what got registered;
* the auth middleware is driven with a synthetic ASGI scope rather than
  `starlette.testclient`, which needs `httpx` while `mcp` depends on `httpx2`.

What the first two groups are really guarding is the claim in the module
docstring of `wsnotifier/mcp_server.py`: that this thing cannot write. Layer one
is "no write tool is registered" and layer two is "the connection refuses one
anyway", so there is a test for each.
"""

from __future__ import annotations

import asyncio
import functools
import types
import datetime as dt
import decimal
import uuid

import pytest
import psycopg
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from wsnotifier import mcp_server, mcp_tools
from wsnotifier.config import ConfigError
from wsnotifier.mcp_tools import MAX_LIMIT, SPECS, QueryError
from wsnotifier.models import (
    Event,
    EventStream,
    Report,
    Resource,
    Sportsman,
    StreamWatch,
    TelegramPost,
)

NOW = dt.datetime(2026, 8, 25, 12, 30, tzinfo=dt.timezone.utc)
DAY = dt.date(2026, 9, 12)

TOKEN = "t" * 40


# --- fixtures --------------------------------------------------------------
@pytest.fixture
def report(session) -> Report:
    row = Report(kind="research", status="ok", started_at=NOW)
    session.add(row)
    session.commit()
    return row


@pytest.fixture
def event(session, report) -> Event:
    row = Event(
        name="Copa Wakesurf Valencia",
        name_en="Valencia Wakesurf Cup",
        level="national",
        start_date=DAY,
        end_date=DAY + dt.timedelta(days=2),
        date_confidence="confirmed",
        country="ES",
        city="Valencia",
        venue="Lago Azul",
        organizer="Federacion Espanola",
        source_url="https://example.test/valencia",
        wakesurf_only=True,
        first_seen_report_id=report.id,
    )
    session.add(row)
    session.commit()
    return row


def _event(session, report, **overrides) -> Event:
    fields = {
        "name": "Untitled",
        "level": "local",
        "start_date": DAY,
        "date_confidence": "announced",
        "country": "PL",
        "source_url": f"https://example.test/{uuid.uuid4()}",
        "wakesurf_only": False,
        "first_seen_report_id": report.id,
    }
    fields.update(overrides)
    row = Event(**fields)
    session.add(row)
    session.commit()
    return row


# --- the queries -----------------------------------------------------------
def test_every_table_round_trips(session, event, report):
    """One list and one get per table, so no spec is only exercised in theory."""
    resource = Resource(
        name="World Wake Association",
        source_url="https://example.test/wwa/calendar",
        organization_type="federation",
        resource_type="calendar",
        scope="global",
        country="US",
        wakesurf_coverage="mixed",
        fetch_method="web",
        access="open",
        trust="high",
        stream_role="broadcaster",
        stream_link_location="Events tab, per-event page",
        stream_access="free",
        first_seen_report_id=report.id,
    )
    post = TelegramPost(
        chat_id="@wakesurf",
        kind="daily",
        status="sent",
        event_id=event.id,
        body="Valencia is on the water today.",
        content_hash="abc123",
        post_day=DAY,
    )
    watch = StreamWatch(
        event_id=event.id,
        watch_day=DAY,
        state="pending",
        next_attempt_at=NOW,
        deadline_at=NOW + dt.timedelta(hours=8),
    )
    stream = EventStream(
        event_id=event.id,
        day_number=1,
        stream_day=DAY,
        url="https://youtube.test/watch?v=abc",
    )
    session.add_all([resource, post, watch, stream])
    session.commit()

    rows = {
        "events": event.id,
        "resources": resource.id,
        "reports": report.id,
        "telegram_posts": post.id,
        "stream_watches": watch.id,
        "event_streams": stream.id,
    }
    for name, pk in rows.items():
        spec = SPECS[name]
        listed = mcp_tools.list_rows(session, spec)
        assert listed["table"] == name
        assert listed["total"] >= 1

        got = mcp_tools.get_row(session, spec, pk)
        assert got[spec.pk] == mcp_tools._plain(pk)
        # Every column, not a projection: this is the surface's whole promise.
        assert set(got) == set(mcp_tools.columns_of(spec))


def test_a_chapter_comment_row_lists_and_filters(session, event):
    """A `timecodes` row, which an image built before the kind existed could not
    read at all: every list that happened to include one failed outright."""
    stream = EventStream(
        event_id=event.id,
        day_number=1,
        stream_day=DAY,
        url="https://youtube.test/watch?v=chapters",
    )
    session.add(stream)
    session.commit()
    session.add(
        TelegramPost(
            chat_id="-1001999",
            kind="timecodes",
            status="sent",
            event_id=event.id,
            stream_id=stream.id,
            message_id=250,
            body="Chapters",
            content_hash="def456",
        )
    )
    session.commit()

    spec = SPECS["telegram_posts"]
    everything = mcp_tools.list_rows(session, spec, filters={"event_id": event.id})
    assert [row["kind"] for row in everything["rows"]] == ["timecodes"]

    chapters = mcp_tools.list_rows(session, spec, filters={"kind": "timecodes"})
    assert chapters["rows"][0]["stream_id"] == stream.id


def test_filters_combine_with_and(session, report):
    _event(session, report, level="world", country="ES")
    _event(session, report, level="world", country="JP")
    _event(session, report, level="local", country="ES")

    spec = SPECS["events"]
    both = mcp_tools.list_rows(session, spec, filters={"level": "world", "country": "ES"})
    assert both["total"] == 1

    # A None filter is absent, not a match against NULL - that is what lets the
    # tool signature default every filter to None.
    ignored = mcp_tools.list_rows(session, spec, filters={"level": None, "country": "ES"})
    assert ignored["total"] == 2


def test_search_is_case_insensitive_across_its_columns(session, event):
    spec = SPECS["events"]
    assert mcp_tools.list_rows(session, spec, q="VALENCIA")["total"] == 1  # city
    assert mcp_tools.list_rows(session, spec, q="espanola")["total"] == 1  # organizer
    assert mcp_tools.list_rows(session, spec, q="lago")["total"] == 1      # venue
    assert mcp_tools.list_rows(session, spec, q="nothing here")["total"] == 0


def test_search_matches_an_array_element(session):
    session.add(Sportsman(name="Hrytsutenko Oleksandr", country="UKR", aliases=["Alexander Hryttsutenko"]))
    session.flush()
    spec = SPECS["sportsmen"]
    assert mcp_tools.list_rows(session, spec, q="alexander")["total"] == 1
    assert mcp_tools.list_rows(session, spec, q="oleksandr")["total"] == 1


def test_search_does_not_let_a_caller_smuggle_wildcards(session, event):
    """`%` is a literal, not "every row"."""
    assert mcp_tools.list_rows(session, SPECS["events"], q="%")["total"] == 0


def test_range_bounds(session, report):
    _event(session, report, start_date=dt.date(2026, 9, 1))
    _event(session, report, start_date=dt.date(2026, 9, 15))
    _event(session, report, start_date=dt.date(2026, 10, 1))

    spec = SPECS["events"]
    assert mcp_tools.list_rows(
        session, spec, ranges={"start_from": dt.date(2026, 9, 10)}
    )["total"] == 2
    assert mcp_tools.list_rows(
        session,
        spec,
        ranges={"start_from": dt.date(2026, 9, 10), "start_to": dt.date(2026, 9, 20)},
    )["total"] == 1


def test_pagination_is_deterministic_and_total_exceeds_limit(session, report):
    for day in range(1, 8):
        _event(session, report, start_date=dt.date(2026, 9, day))

    spec = SPECS["events"]
    first = mcp_tools.list_rows(session, spec, limit=3, offset=0)
    second = mcp_tools.list_rows(session, spec, limit=3, offset=3)

    assert first["total"] == 7 and len(first["rows"]) == 3
    assert second["total"] == 7
    # The pk tiebreaker is what makes this true; without it two rows sharing a
    # start_date can swap between pages and one is never returned.
    assert not {r["id"] for r in first["rows"]} & {r["id"] for r in second["rows"]}


def test_limit_is_capped_rather_than_clamped(session):
    with pytest.raises(QueryError, match=f"between 1 and {MAX_LIMIT}"):
        mcp_tools.list_rows(session, SPECS["events"], limit=MAX_LIMIT + 1)
    with pytest.raises(QueryError, match="between 1"):
        mcp_tools.list_rows(session, SPECS["events"], limit=0)
    with pytest.raises(QueryError, match="negative"):
        mcp_tools.list_rows(session, SPECS["events"], offset=-1)


def test_an_unknown_filter_names_itself_and_the_alternatives(session):
    with pytest.raises(QueryError) as exc:
        mcp_tools.list_rows(session, SPECS["events"], filters={"levl": "world"})
    assert "levl" in str(exc.value) and "level" in str(exc.value)


def test_a_missing_row_is_an_error_not_an_empty_result(session):
    with pytest.raises(QueryError, match="no events row"):
        mcp_tools.get_row(session, SPECS["events"], uuid.uuid4())


def test_row_to_dict_is_json_ready(session, report):
    """UUID, date and Decimal all have to survive the wire."""
    report.agent_cost_usd = decimal.Decimal("0.421000")
    report.finished_at = NOW
    session.commit()

    row = mcp_tools.get_row(session, SPECS["reports"], report.id)
    assert isinstance(row["agent_cost_usd"], float)
    assert row["finished_at"] == NOW.isoformat()

    event = _event(session, report)
    got = mcp_tools.get_row(session, SPECS["events"], event.id)
    assert isinstance(got["id"], str) and uuid.UUID(got["id"])
    assert got["start_date"] == DAY.isoformat()
    assert got["categories"] == []


# --- layer one: what got registered ----------------------------------------
EXPECTED_TOOLS = {
    f"{table}_{op}" for table in SPECS for op in ("list", "get")
}


def _tool_names() -> set[str]:
    server = mcp_server.build_server(sessionmaker())
    return {tool.name for tool in asyncio.run(server.list_tools())}


def test_exactly_the_twenty_read_tools_are_registered():
    assert _tool_names() == EXPECTED_TOOLS
    assert len(EXPECTED_TOOLS) == 20


def test_no_tool_can_write():
    """Absent from the list, not refused when called."""
    forbidden = ("create", "update", "delete", "insert", "patch", "query", "sql")
    assert not [n for n in _tool_names() if any(w in n for w in forbidden)]


def test_the_schema_carries_the_enums_and_the_bounds():
    server = mcp_server.build_server(sessionmaker())
    tools = {t.name: t for t in asyncio.run(server.list_tools())}

    level = tools["events_list"].input_schema["properties"]["level"]
    assert level["anyOf"][0]["enum"] == list(mcp_tools.ENUMS[("events", "level")])

    limit = tools["events_list"].input_schema["properties"]["limit"]
    assert limit["default"] == mcp_tools.DEFAULT_LIMIT
    assert str(MAX_LIMIT) in limit["description"]

    # The kinds reach the tool schema off `RUN_KINDS` itself, with no second
    # list to keep in step - which is what makes adding one a model change.
    kind = tools["reports_list"].input_schema["properties"]["kind"]
    assert kind["anyOf"][0]["enum"] == [
        "research", "resource", "live", "live_due", "iwwf", "review", "dedupe", "cwsa",
        "audit",
    ]

    # Same for the post kinds. `timecodes` is the one a stale image lacked.
    kind = tools["telegram_posts_list"].input_schema["properties"]["kind"]
    assert "timecodes" in kind["anyOf"][0]["enum"]

    # Without a return annotation the SDK emits no output schema and the result
    # arrives as text with no structured content beside it.
    assert tools["events_get"].output_schema


def _call(server, name, arguments):
    """One `tools/call` through the middleware chain, as the runner drives it.

    The context is a stub: `CallLog` reads `method` and `params` and passes the
    object on untouched, and building a real `ServerRequestContext` would tie
    this test to a transport it never speaks. The handler returns the *wire*
    dict rather than a `CallToolResult`, because that is what the runner
    serializes to before the middleware chain unwinds - the distinction the
    logging got wrong.
    """

    async def handler(ctx):
        try:
            result = await server.call_tool(name, arguments, None)
            return result.model_dump(by_alias=True, exclude_none=True)
        except Exception as exc:  # what _handle_call_tool turns into a result
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}

    ctx = types.SimpleNamespace(
        method="tools/call", params={"name": name, "arguments": arguments}
    )
    # Only this server's own middleware. The SDK ships its own either side of
    # it (an OpenTelemetry span, the request-state boundary) and those want a
    # real transport context; what is under test is the line this server logs.
    ours = [m for m in server.middleware if isinstance(m, mcp_server.CallLog)]
    assert ours, "CallLog is not installed on the server"

    chain = handler
    for middleware in reversed(ours):
        chain = functools.partial(_bind, middleware, chain)
    return asyncio.run(chain(ctx))


def _bind(middleware, call_next, ctx):
    return middleware(ctx, call_next)


def test_every_call_is_logged_including_the_ones_no_tool_ever_sees(caplog):
    """The probing traffic, which the old per-tool wrapper left silent.

    Arguments are validated by the SDK before a tool is invoked, so a bad enum
    and an unknown tool name both used to produce no line at all - while the
    docs claimed every call logs one.
    """
    server = mcp_server.build_server(sessionmaker())
    with caplog.at_level("INFO", logger="wsnotifier.mcp"):
        _call(server, "events_list", {"level": "galactic"})
        _call(server, "events_create", {})
    lines = [r.getMessage() for r in caplog.records]
    assert len(lines) == 2

    rejected, unknown = lines
    assert "tool=events_list" in rejected and "outcome=error" in rejected
    # The rejected value reaches the log: which rows were asked for is the
    # whole risk of a read surface.
    assert "galactic" in rejected
    assert "tool=events_create" in unknown and "Unknown tool" in unknown


def test_a_logged_failure_stays_on_one_line(caplog):
    """A pydantic message runs to four lines and quotes the caller's input.

    One call is one line, or grepping the log by tool name stops working the
    first time somebody sends a bad enum.
    """
    server = mcp_server.build_server(sessionmaker())
    with caplog.at_level("INFO", logger="wsnotifier.mcp"):
        _call(server, "events_list", {"level": "x" * 500})
    line = caplog.records[0].getMessage()
    assert len(line.splitlines()) == 1
    # Bounded by MAX_FIELD on both halves - the detail *and* the arguments,
    # which quote the caller just as freely.
    assert len(line) < 2 * mcp_server.MAX_FIELD + 200
    assert "..." in line  # and the truncation says so


def test_event_streams_is_in_the_surface():
    """The sixth table, and the one a five-table server would silently omit."""
    assert "event_streams_list" in _tool_names()
    assert "event_streams" in SPECS


def test_the_chat_can_ask_which_links_wait_for_review(session):
    """`review_state` is a filter, so "what is pending" is one tool call."""
    from tests.test_live_due import _event
    from tests.test_stream_review import OTHER, _stream

    event = _event(session)
    waiting = _stream(session, event)
    _stream(session, event, url=OTHER, state="declined")
    spec = SPECS["event_streams"]
    rows = mcp_tools.list_rows(session, spec, filters={"event_id": event.id, "review_state": "pending"})
    assert [row["id"] for row in rows["rows"]] == [waiting.id]


# --- layer two: the connection itself --------------------------------------
def test_the_connection_refuses_a_write(engine):
    """Even if a write tool were registered by mistake, Postgres says no."""
    read_only = mcp_server.build_engine(str(engine.url.render_as_string(hide_password=False)))
    factory = mcp_server.build_session_factory(read_only)
    try:
        with factory() as session:
            with pytest.raises(DBAPIError) as exc:
                session.execute(
                    text("INSERT INTO reports (kind, status) VALUES ('research','ok')")
                )
                session.commit()
            # The class, not the message: Postgres translates its error text, so
            # asserting on the words passes here and fails on a server with a
            # different lc_messages.
            assert isinstance(exc.value.orig, psycopg.errors.ReadOnlySqlTransaction)
    finally:
        read_only.dispose()


def test_statement_timeout_is_set_on_the_connection(engine):
    read_only = mcp_server.build_engine(str(engine.url.render_as_string(hide_password=False)))
    try:
        with read_only.connect() as conn:
            assert conn.execute(text("SHOW statement_timeout")).scalar() == "15s"
            assert conn.execute(
                text("SHOW default_transaction_read_only")
            ).scalar() == "on"
    finally:
        read_only.dispose()


# --- the door --------------------------------------------------------------
class _Recorder:
    """A stand-in downstream app that records whether it was reached."""

    def __init__(self) -> None:
        self.called = False

    async def __call__(self, scope, receive, send) -> None:
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"reached"})


def _request(middleware, *, headers=None, path="/mcp", scheme="http"):
    """Drive an ASGI app once and collect what it sent."""
    scope = {
        "type": scheme,
        "path": path,
        "client": ("203.0.113.9", 51234),
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():  # pragma: no cover - never awaited on these paths
        return {"type": "http.request", "body": b""}

    asyncio.run(middleware(scope, receive, send))
    return sent


def _status_of(sent) -> int:
    return next(m["status"] for m in sent if m["type"] == "http.response.start")


def test_no_header_is_rejected():
    downstream = _Recorder()
    sent = _request(mcp_server.BearerAuth(downstream, token=TOKEN))
    assert _status_of(sent) == 401
    assert not downstream.called


def test_a_wrong_token_is_rejected():
    downstream = _Recorder()
    sent = _request(
        mcp_server.BearerAuth(downstream, token=TOKEN),
        headers={"authorization": "Bearer " + "x" * 40},
    )
    assert _status_of(sent) == 401
    assert not downstream.called


def test_a_prefix_of_the_token_is_rejected():
    """The comparison is over the whole string, not a startswith."""
    downstream = _Recorder()
    sent = _request(
        mcp_server.BearerAuth(downstream, token=TOKEN),
        headers={"authorization": "Bearer " + TOKEN[:20]},
    )
    assert _status_of(sent) == 401
    assert not downstream.called


def test_the_challenge_is_advertised():
    sent = _request(mcp_server.BearerAuth(_Recorder(), token=TOKEN))
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert (b"www-authenticate", b'Bearer realm="wsnotifier"') in start["headers"]


def test_the_right_token_passes_through_and_records_the_caller():
    seen = {}

    async def downstream(scope, receive, send):
        seen["client"] = mcp_server._client.get()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    sent = _request(
        mcp_server.BearerAuth(downstream, token=TOKEN),
        headers={"authorization": f"Bearer {TOKEN}"},
    )
    assert _status_of(sent) == 200
    assert seen["client"] == "203.0.113.9"
    # And the contextvar does not leak out of the request.
    assert mcp_server._client.get() == "-"


def test_the_health_path_is_exempt_and_touches_nothing():
    downstream = _Recorder()
    sent = _request(
        mcp_server.BearerAuth(downstream, token=TOKEN), path=mcp_server.HEALTH_PATH
    )
    assert _status_of(sent) == 200
    # Answered by the middleware, so an unauthenticated caller cannot reach the
    # transport - or open a database connection - through the health check.
    assert not downstream.called


def test_a_non_http_scope_is_passed_straight_through():
    downstream = _Recorder()
    _request(mcp_server.BearerAuth(downstream, token=TOKEN), scheme="lifespan")
    assert downstream.called


# --- startup refusals ------------------------------------------------------
def test_a_missing_token_refuses_to_start(monkeypatch):
    monkeypatch.delenv("WSN_MCP_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="WSN_MCP_TOKEN is required"):
        mcp_server.resolve_token()


def test_a_short_token_refuses_to_start(monkeypatch):
    monkeypatch.setenv("WSN_MCP_TOKEN", "short")
    with pytest.raises(ConfigError, match="at least"):
        mcp_server.resolve_token()


def test_main_exits_two_on_a_config_error(monkeypatch, capsys):
    monkeypatch.delenv("WSN_MCP_TOKEN", raising=False)
    assert mcp_server.main([]) == 2
    # stderr, never stdout - and never echoing the token.
    assert "config error" in capsys.readouterr().err


def test_allowed_hosts_default_to_loopback_and_split_on_commas(monkeypatch):
    monkeypatch.delenv("WSN_MCP_ALLOWED_HOSTS", raising=False)
    assert "127.0.0.1" in mcp_server.resolve_allowed_hosts()

    monkeypatch.setenv("WSN_MCP_ALLOWED_HOSTS", "a.example, b.example ")
    assert mcp_server.resolve_allowed_hosts() == ["a.example", "b.example"]


def test_the_default_hosts_follow_the_port_actually_served(monkeypatch):
    """A run on --port 8099 sends `Host: 127.0.0.1:8099` and must be answered.

    A fixed 8000 in the default list turned every development run on another
    port into a 421 "Invalid Host header", which reads like a broken client.
    """
    monkeypatch.delenv("WSN_MCP_ALLOWED_HOSTS", raising=False)
    hosts = mcp_server.resolve_allowed_hosts(port=8099)
    assert "127.0.0.1:8099" in hosts
    assert "localhost:8099" in hosts
    assert not [h for h in hosts if h.endswith(":8000")]


def test_the_mcp_url_prefers_its_own_variable(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    monkeypatch.setenv(
        "WSN_MCP_DATABASE_URL", "postgresql+psycopg://wsn_ro:x@db/wsnotifier"
    )
    assert "wsn_ro" in mcp_server.resolve_database_url()

    monkeypatch.delenv("WSN_MCP_DATABASE_URL")
    assert "wsn_ro" not in mcp_server.resolve_database_url()


def test_binding_a_public_interface_demands_an_explicit_host_list(monkeypatch):
    """The check compose cannot do for us.

    Compose interpolates the whole file before it filters by profile, so a
    `${MCP_DOMAIN:?}` on the mcp service broke `docker compose up -d` for
    people who never asked for that service. The requirement moved here, which
    is the one place that can see both the bind address and the list.
    """
    monkeypatch.delenv("WSN_MCP_ALLOWED_HOSTS", raising=False)
    with pytest.raises(ConfigError, match="required when binding 0.0.0.0"):
        mcp_server.resolve_allowed_hosts(port=8000, host="0.0.0.0")

    # Loopback is fine without one: nothing off this machine can reach it.
    assert mcp_server.resolve_allowed_hosts(port=8000, host="127.0.0.1")


def test_the_allowed_origins_carry_a_scheme(monkeypatch):
    """An Origin is scheme-qualified and a Host is not.

    Handing the host list straight to `allowed_origins` looked right and
    rejected every request that carried an Origin at all - a 403 for the very
    name being served. A CLI client sends none and never noticed; a browser
    client sends one on every request.
    """
    origins = mcp_server.resolve_allowed_origins(["wsdb.example.com"])
    assert "https://wsdb.example.com" in origins
    assert "http://wsdb.example.com" in origins
    # The bare host is what the mismatch used to pass, and it matches nothing.
    assert "wsdb.example.com" not in origins
    # A name this server was never told about stays out, which is the whole
    # point of the check.
    assert not [o for o in origins if "evil" in o]


def test_the_app_gives_the_transport_origins_not_hosts(monkeypatch):
    """The wiring, not just the helper: build_app is where the two got swapped."""
    captured: dict = {}
    real = mcp_server.TransportSecuritySettings

    def spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(mcp_server, "TransportSecuritySettings", spy)
    mcp_server.build_app(
        mcp_server.build_server(sessionmaker()),
        token=TOKEN,
        allowed_hosts=["wsdb.example.com"],
    )
    assert captured["allowed_hosts"] == ["wsdb.example.com"]
    assert "https://wsdb.example.com" in captured["allowed_origins"]


def test_a_missing_url_names_the_variable_the_container_actually_sets(monkeypatch):
    monkeypatch.delenv("WSN_MCP_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    # load_dotenv() inside database_url() would otherwise repopulate it from the
    # developer's own .env and the branch would never be reached.
    monkeypatch.setattr("wsnotifier.config.load_dotenv", lambda *a, **k: None)
    with pytest.raises(ConfigError, match="WSN_MCP_DATABASE_URL is unset"):
        mcp_server.resolve_database_url()
