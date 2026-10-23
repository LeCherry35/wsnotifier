"""The MCP server: twenty read tools over the ten tables, served over HTTP.

Read-only, and enforced three times over. Each layer catches what the one above
it would miss:

1. **Only read tools exist.** `wsnotifier/mcp_tools.py` has no write function to
   register, so `events_create` is not refused - it is absent from the tool list
   and a caller gets `Unknown tool`.
2. **The connection is held read-only.** `default_transaction_read_only=on` as a
   libpq option, plus `autoflush=False`, so a stray SQLAlchemy flush errors
   rather than writing. This catches a read path that writes by accident.
3. **The role cannot write.** In deployment this connects as `wsn_ro`, which
   holds SELECT and nothing else (`docker/readonly-role.sql`). That is the layer
   that still holds if this process is compromised outright, and it is the
   reason the endpoint can face the internet at all.

**Not for the pipeline.** The three skills never touch the database: they read
and write JSON handoff files, and the Python side is the only thing that runs a
statement (docs/commands.md). Every row the pipeline writes has been through
`wsnotifier/validate.py` first, which is what makes a headless run
deterministic. This server must not be added to the `--allowedTools` lists in
`wsnotifier/agent.py` - not because a read could corrupt that path, but because
an agent that queries the catalogue directly is a different pipeline than the
one the tests cover.
"""

from __future__ import annotations

import argparse
import contextvars
import inspect as pyinspect
import json
import logging
import os
import secrets
import sys
import time
from collections.abc import Callable
from typing import Annotated, Any

import uvicorn
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.datastructures import Headers

from wsnotifier import mcp_tools
from wsnotifier.config import ConfigError, database_url
from wsnotifier.mcp_tools import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    SPECS,
    QueryError,
    TableSpec,
    annotation_for,
    columns_of,
)

logger = logging.getLogger("wsnotifier.mcp")

#: The shortest token this will start with. Not a guess: a public endpoint is
#: scanned, and the token is the only thing in front of every row in the
#: database. `secrets.token_urlsafe(32)` produces 43 characters.
MIN_TOKEN_LENGTH = 32

#: Everything this server does happens inside a read-only transaction with a
#: bounded runtime. libpq `options`, so both are set at connection startup and
#: apply to the pooled connection for its whole life.
CONNECT_ARGS = {
    "options": "-c default_transaction_read_only=on -c statement_timeout=15000"
}

#: The path the health check answers on, exempt from authentication. It touches
#: nothing - a database check here would make an unauthenticated request able to
#: open a connection, which is a free denial of service.
HEALTH_PATH = "/healthz"

#: The caller's address, set by the ASGI middleware and read by the tool log.
#: A contextvar rather than a parameter because the tools are synthesized from
#: the specs and must not each carry a plumbing argument.
_client: contextvars.ContextVar[str] = contextvars.ContextVar("client", default="-")


# --- configuration ---------------------------------------------------------
def resolve_token(override: str | None = None) -> str:
    """The bearer token, or a ConfigError naming what is wrong with it.

    There is no unauthenticated mode. A missing variable is the likeliest way
    this would ever be deployed open to the world, so it is refused at startup
    rather than defaulted.
    """
    token = (override or os.environ.get("WSN_MCP_TOKEN", "")).strip()
    if not token:
        raise ConfigError(
            "WSN_MCP_TOKEN is required and unset. Generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(32))"'
        )
    if len(token) < MIN_TOKEN_LENGTH:
        raise ConfigError(
            f"WSN_MCP_TOKEN must be at least {MIN_TOKEN_LENGTH} characters, "
            f"got {len(token)}"
        )
    return token


#: Interfaces that reach no further than this machine. Binding anything else is
#: what makes the Host list load-bearing rather than a formality.
LOOPBACK = ("127.0.0.1", "localhost", "::1", "[::1]")


def resolve_allowed_hosts(
    override: str | None = None, port: int = 8000, host: str = "127.0.0.1"
) -> list[str]:
    """Host header values this server answers to, for DNS-rebinding protection.

    Defaults to loopback, which is what a development run wants. In the
    container it is the public domain, and a request arriving with any other
    Host is refused - a 421 - before it reaches a tool.

    The default is built around the port actually being served, not a fixed
    8000. A curl at `--port 8099` sends `Host: 127.0.0.1:8099`, and a list that
    only ever named 8000 rejected every development run on any other port with
    an error that reads like a bug in the client.

    Binding a public interface with no list is refused outright. Compose cannot
    require the variable itself - it interpolates the whole file before it
    filters by profile, so a `:?` here broke `docker compose up -d` for people
    who never asked for this service - so the requirement is enforced at the
    one place that can see both halves: the bind address and the list.
    """
    raw = (override or os.environ.get("WSN_MCP_ALLOWED_HOSTS", "")).strip()
    if raw:
        return [entry.strip() for entry in raw.split(",") if entry.strip()]
    if host not in LOOPBACK and host not in ("", None):
        raise ConfigError(
            f"WSN_MCP_ALLOWED_HOSTS is required when binding {host}. Set it to "
            "the public hostname (compose passes MCP_DOMAIN); without it this "
            "would answer a request sent to any name that resolves here."
        )
    hosts = ["127.0.0.1", "localhost", "[::1]"]
    return [*hosts, *(f"{entry}:{port}" for entry in hosts)]


def resolve_allowed_origins(hosts: list[str]) -> list[str]:
    """The `Origin` values that go with those hosts, scheme and all.

    Not the same list. An `Origin` is scheme-qualified and a `Host` is not, so
    handing the host list straight to `allowed_origins` rejects every request
    that carries an Origin at all - a 403 for the very name being served,
    because `mcp.example.com` never equals `https://mcp.example.com`. A CLI
    client sends no Origin and never notices; a browser-based one sends it on
    every request and sees a server that looks broken.

    Both schemes for each host. The check exists to stop a page on some other
    origin talking to this endpoint, and that is carried entirely by the name -
    an attacker who does not control the name gains nothing from `http` being
    listed beside `https`, and guessing which one a given deployment is fronted
    by is how the mismatch above got here in the first place.
    """
    return [f"{scheme}://{host}" for host in hosts for scheme in ("https", "http")]


def resolve_database_url() -> str:
    """`WSN_MCP_DATABASE_URL` if set, else the project's own.

    The container always sets it, to the `wsn_ro` role. Falling back keeps a
    local run against the compose database working without provisioning a role
    first - `database_url()` rather than `load_config()`, because answering a
    SELECT has no business demanding LOOKAHEAD_DAYS or a writable WORK_DIR.
    """
    explicit = os.environ.get("WSN_MCP_DATABASE_URL", "").strip()
    if explicit:
        return explicit
    try:
        return database_url()
    except ConfigError as exc:
        # The container sets WSN_MCP_DATABASE_URL and deliberately has no
        # DATABASE_URL at all, so naming only the fallback here would send
        # somebody to fix the wrong variable.
        raise ConfigError(
            "WSN_MCP_DATABASE_URL is unset and so is DATABASE_URL. Set the "
            "first to the wsn_ro role (see docker/readonly-role.sql)."
        ) from exc


def build_engine(url: str | None = None) -> Engine:
    return create_engine(
        url or resolve_database_url(),
        pool_pre_ping=True,
        future=True,
        connect_args=CONNECT_ARGS,
    )


def build_session_factory(engine: Engine) -> sessionmaker[Session]:
    # autoflush off is belt to the braces: with the connection already
    # read-only, a stray flush errors rather than writing - this stops it being
    # attempted at all.
    return sessionmaker(
        bind=engine, expire_on_commit=False, future=True, autoflush=False
    )


# --- signature synthesis ---------------------------------------------------
def _synthesize(
    fn: Callable[..., Any],
    name: str,
    doc: str,
    params: list[pyinspect.Parameter],
) -> Callable[..., Any]:
    """Give a **kwargs implementation a real signature.

    The SDK builds each tool's JSON schema from the signature and annotations,
    so the enum Literals and the column descriptions only reach the caller if
    they are declared here. Twelve hand-written functions would say the same
    thing at ten times the length, and would drift from models.py the first time
    a column is added.
    """
    fn.__signature__ = pyinspect.Signature(  # type: ignore[attr-defined]
        params, return_annotation=dict[str, Any]
    )
    # The return annotation matters as much as the parameters: without it the
    # SDK emits no output schema and the result arrives as text alone, with no
    # structured content beside it.
    fn.__annotations__ = {p.name: p.annotation for p in params}
    fn.__annotations__["return"] = dict[str, Any]
    fn.__name__ = name
    fn.__doc__ = doc
    return fn


def _param(
    name: str, annotation: Any, default: Any = pyinspect.Parameter.empty
) -> pyinspect.Parameter:
    return pyinspect.Parameter(
        name, pyinspect.Parameter.KEYWORD_ONLY, default=default, annotation=annotation
    )


def _described(annotation: Any, note: str) -> Any:
    return Annotated[annotation, Field(description=note)]


# --- tool builders ---------------------------------------------------------
def _list_tool(spec: TableSpec, factory: sessionmaker[Session]) -> Callable[..., Any]:
    columns = columns_of(spec)
    filter_names = set(spec.filters)
    range_names = {rule.param for rule in spec.ranges}

    def impl(**kwargs: Any) -> dict[str, Any]:
        with factory() as session:
            return mcp_tools.list_rows(
                session,
                spec,
                filters={k: v for k, v in kwargs.items() if k in filter_names},
                ranges={k: v for k, v in kwargs.items() if k in range_names},
                q=kwargs.get("q"),
                limit=kwargs.get("limit", DEFAULT_LIMIT),
                offset=kwargs.get("offset", 0),
            )

    params = [
        _param(name, annotation_for(spec.name, columns[name], optional=True), None)
        for name in spec.filters
    ]
    for rule in spec.ranges:
        side = "On or after" if rule.op == ">=" else "On or before"
        params.append(
            _param(
                rule.param,
                _described(
                    annotation_for(spec.name, columns[rule.column], optional=True),
                    f"{side} this {rule.column}.",
                ),
                None,
            )
        )
    if spec.search:
        params.append(
            _param(
                "q",
                _described(
                    str | None,
                    "Case-insensitive substring match across "
                    f"{', '.join(spec.search)}.",
                ),
                None,
            )
        )
    params.append(_param("limit", _described(int, f"1 to {MAX_LIMIT}."), DEFAULT_LIMIT))
    params.append(_param("offset", int, 0))

    return _synthesize(
        impl,
        f"{spec.name}_list",
        f"List rows from `{spec.name}`, ordered by {', '.join(spec.order_by)}. "
        "Filters combine with AND; every one is optional. Returns the matching "
        "rows plus the total, which may exceed `limit`.",
        params,
    )


def _get_tool(spec: TableSpec, factory: sessionmaker[Session]) -> Callable[..., Any]:
    pk_column = columns_of(spec)[spec.pk]

    def impl(**kwargs: Any) -> dict[str, Any]:
        with factory() as session:
            return mcp_tools.get_row(session, spec, kwargs[spec.pk])

    return _synthesize(
        impl,
        f"{spec.name}_get",
        f"Fetch one `{spec.name}` row by {spec.pk}, with every column.",
        [_param(spec.pk, annotation_for(spec.name, pk_column, optional=False))],
    )


def _guard(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turn a QueryError into a clean tool error.

    Without this a bad request reaches the SDK as an unexpected exception and
    is logged with a traceback through the ORM. `ToolError` is the SDK's own
    "the caller asked for something wrong" signal, and arrives as result text
    the caller can act on. The log line is `CallLog`'s, below.
    """

    def wrapper(**kwargs: Any) -> Any:
        try:
            return fn(**kwargs)
        except QueryError as exc:
            raise ToolError(str(exc)) from exc

    wrapper.__signature__ = fn.__signature__  # type: ignore[attr-defined]
    wrapper.__annotations__ = fn.__annotations__
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


#: Longest peer-supplied text carried into one log field. Both fields that
#: quote the caller need it: a pydantic message echoes the rejected value, and
#: an argument like `q` is whatever length the caller made it. Without a bound,
#: one call can write an arbitrary amount to the log.
MAX_FIELD = 300


def _one_line(text: str, limit: int = MAX_FIELD) -> str:
    """Peer text as a single bounded log field.

    A pydantic validation message runs to four lines and quotes the caller's
    input. One call is one line, or grepping the log for a tool name stops
    working the first time somebody sends a bad enum. Truncation is marked
    rather than silent, so a cut value is not read as the whole one.
    """
    flattened = " | ".join(part.strip() for part in text.splitlines() if part.strip())
    if len(flattened) > limit:
        return flattened[:limit] + "..."
    return flattened or "-"


def _outcome(result: Any) -> str:
    """The tail of the log line, read off whatever the handler returned.

    A wire dict, not a `CallToolResult`: the runner serializes the handler
    result inside the middleware chain, so what unwinds past here is already
    JSON-shaped and the keys are the camelCase ones - `isError`, not
    `is_error`. Reading the model attribute names silently found nothing and
    logged every call, failures included, as `outcome=ok total=1`.
    """
    payload = result if isinstance(result, dict) else {}
    if payload.get("isError"):
        content = payload.get("content") or []
        first = content[0] if content and isinstance(content[0], dict) else {}
        return f"outcome=error detail={_one_line(str(first.get('text', '')))}"
    structured = payload.get("structuredContent")
    total = structured.get("total") if isinstance(structured, dict) else None
    # `total` on a list, and nothing to count on a get - which returned one row
    # or it would not have got here.
    return f"outcome=ok total={total if total is not None else 1}"


class CallLog:
    """One log line per `tools/call`, wherever the call ends up.

    Context-tier middleware rather than a wrapper around each tool, because the
    calls worth noticing most are the ones that never reach a tool: an unknown
    tool name, or arguments the generated schema rejects. The SDK validates
    arguments before it invokes anything, so wrapping the tools alone left
    exactly the probing traffic unlogged while claiming to log every call.

    This is the only way a leaked token would ever be noticed being used, so
    the line carries who asked and what for. Arguments are included because a
    read surface's whole risk is *which* rows were read; the token is not among
    them and is never logged anywhere.
    """

    async def __call__(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        if ctx.method != "tools/call":
            return await call_next(ctx)

        params = ctx.params or {}
        name = params.get("name", "-")
        # The raw arguments, before validation. Logging what a *rejected* call
        # asked for is the reason this sits above the tool rather than inside.
        arguments = params.get("arguments")
        supplied = {
            key: value
            for key, value in (arguments or {}).items()
            if value is not None
        }
        started = time.monotonic()
        try:
            result = await call_next(ctx)
        except Exception as exc:
            # A malformed request never became a tool result. It is still a
            # call somebody made, and it still belongs in the log.
            detail = _one_line(str(exc))
            self._line(name, supplied, started, f"outcome=rejected detail={detail}")
            raise
        self._line(name, supplied, started, _outcome(result))
        return result

    def _line(
        self, name: Any, supplied: dict[str, Any], started: float, tail: str
    ) -> None:
        logger.info(
            "tool=%s client=%s args=%s %s ms=%.0f",
            name,
            _client.get(),
            _one_line(json.dumps(supplied, default=str, sort_keys=True)),
            tail,
            (time.monotonic() - started) * 1000,
        )


INSTRUCTIONS = (
    "Read-only access to the wsnotifier database: events (the competition "
    "catalogue), resources (the platform registry), event_streams (one row per "
    "broadcast of one competition), stream_watches (outstanding day-of "
    "livestream questions), reports (one row per pipeline run), "
    "telegram_posts (what was sent to the channel), locations (the places events "
    "are held and riders' clubs, one per venue/city/country), sportsmen (riders "
    "of finished competitions: IWWF start lists, CWSA results pages, the "
    "results agent), medals (their podium placings, one row per rider per "
    "division) and not_duplicates (row pairs judged "
    "different by `wsnotifier dedupe`). Riders and places carry `aliases`, other "
    "spellings the `q` search also matches. A rider's or medal's country is "
    "null when no source printed one. A medal's country IWF or AIN means the "
    "rider competed as a neutral athlete; a rider's country is their "
    "nationality, null when only a neutral code was printed. "
    "Every tool is a read. Nothing here can change the database, and the role "
    "this connects as has no privilege to write."
)


def build_server(factory: sessionmaker[Session]) -> MCPServer:
    """A server with `<table>_list` and `<table>_get` for each of the six."""
    server = MCPServer(
        name="wsnotifier-db", instructions=INSTRUCTIONS, middleware=[CallLog()]
    )
    for spec in SPECS.values():
        for build in (_list_tool, _get_tool):
            server.add_tool(_guard(build(spec, factory)))
    return server


# --- HTTP ------------------------------------------------------------------
class BearerAuth:
    """Require `Authorization: Bearer <token>` on everything but the health path.

    A raw ASGI middleware rather than `BaseHTTPMiddleware`, which wraps the
    response body and interferes with streaming. This one looks at the scope,
    answers or delegates, and touches nothing else.
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self._expected = f"Bearer {token}"

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("path") == HEALTH_PATH:
            await _respond(send, 200, b"ok")
            return

        supplied = Headers(scope=scope).get("authorization", "")
        # compare_digest, not ==: a short-circuiting comparison leaks the length
        # of the matching prefix through timing, which is how a token is
        # recovered a character at a time.
        if not secrets.compare_digest(supplied, self._expected):
            client = scope.get("client")
            logger.warning(
                "unauthorized client=%s path=%s",
                client[0] if client else "-",
                scope.get("path"),
            )
            await _respond(
                send,
                401,
                b"unauthorized",
                extra=[(b"www-authenticate", b'Bearer realm="wsnotifier"')],
            )
            return

        client = scope.get("client")
        token = _client.set(client[0] if client else "-")
        try:
            await self.app(scope, receive, send)
        finally:
            _client.reset(token)


async def _respond(
    send: Any, status: int, body: bytes, extra: list[tuple[bytes, bytes]] | None = None
) -> None:
    headers = [
        (b"content-type", b"text/plain; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
        *(extra or []),
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def build_app(server: MCPServer, *, token: str, allowed_hosts: list[str]) -> Starlette:
    """The ASGI app: the MCP transport with authentication in front.

    Built here rather than by `MCPServer.run()` because `run()` leaves nowhere
    to insert middleware, and this endpoint must not answer an unauthenticated
    request.

    `stateless_http` because a read tool has no session to keep, and a server
    that holds none survives a restart and needs no sticky routing behind the
    proxy. `json_response` because it avoids SSE entirely, which is what makes
    a plain ASGI middleware safe in front of it.
    """
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=resolve_allowed_origins(allowed_hosts),
        ),
    )
    app.add_middleware(BearerAuth, token=token)
    return app


# --- entry point -----------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="wsnotifier-mcp",
        description="Read-only MCP server over the wsnotifier database",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("WSN_MCP_HOST", "").strip() or "127.0.0.1",
        help="interface to bind; defaults to WSN_MCP_HOST or loopback",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("WSN_MCP_PORT", "").strip() or 8000),
        help="port to bind; defaults to WSN_MCP_PORT or 8000",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    try:
        token = resolve_token()
        allowed_hosts = resolve_allowed_hosts(port=args.port, host=args.host)
        factory = build_session_factory(build_engine())
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    app = build_app(build_server(factory), token=token, allowed_hosts=allowed_hosts)
    logger.info(
        "serving %d tools on %s:%s/mcp (hosts: %s)",
        len(SPECS) * 2,
        args.host,
        args.port,
        ", ".join(allowed_hosts),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
