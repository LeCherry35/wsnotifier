"""The ops service: operator actions on the database, over HTTP (docs/ops.md).

The project had two ways to the database and neither could take a request:
`mcp` answers agents and can only read, and `app` is cron - it runs a job and
exits. A button pressed in the chat needs something that listens and can
change one thing, and that is this. Its first and only operation is the stream
review: the chat bot's Verify, Decline, Skip and Undo (`stream_review.py`).

The boundary is the point, as on `mcp_server.py`:

1. **Its own Postgres role**, `wsn_ops` (docker/ops-role.sql): SELECT on
   events and event_streams, UPDATE on the two review columns, nothing else
   and no default privileges. A future operation adds its own GRANT there, on
   purpose. This is the layer that holds if the process is compromised.
2. **No other credential.** It never calls `load_config()`: no DATABASE_URL,
   no publisher token, no Claude token. Compose names its two variables.
3. **Reachable only by the bot**, on the internal `ops` network, with a bearer
   token whose SHA-256 is all this process holds (`http_auth.py`).

The chat bot's model never reaches this: the buttons are routed by plain code
in `bot.py`, and Claude there still has only the read-only MCP tools.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import sys
from typing import Any

import uvicorn
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from wsnotifier import stream_review
from wsnotifier.config import ConfigError
from wsnotifier.http_auth import HEALTH_PATH, TokenHashAuth, resolve_token_hash

logger = logging.getLogger("wsnotifier.ops")

TOKEN_VARIABLE = "WSN_OPS_TOKEN_SHA256"
DATABASE_VARIABLE = "WSN_OPS_DATABASE_URL"
DEFAULT_PORT = 8090
#: The review body is one small JSON object; anything bigger is not a press.
MAX_BODY_BYTES = 4_096


def resolve_database_url() -> str:
    url = os.environ.get(DATABASE_VARIABLE, "").strip()
    if not url:
        raise ConfigError(
            f"{DATABASE_VARIABLE} is unset. Set it to the wsn_ops role "
            "(docker/ops-role.sql); this service never falls back to the owner's URL."
        )
    return url


def build_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True, future=True)


def _factory(request: Request) -> sessionmaker[Session]:
    return request.app.state.sessions


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _since(raw: Any) -> tuple[dt.datetime | None, bool]:
    """A card's start, as Unix seconds. (value, ok); absent is (None, True)."""
    if raw is None or raw == "":
        return None, True
    seconds = _int(raw)
    if seconds is None or seconds < 0:
        return None, False
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc), True


def health(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def streams_pending(request: Request) -> JSONResponse:
    """`GET /streams/pending?before=<id>&since=<unix>`: how many wait, the next
    to show, and what was reviewed since the card started."""
    raw = request.query_params.get("before")
    before = _int(raw) if raw is not None else None
    if raw is not None and before is None:
        return JSONResponse({"error": "before must be a stream id"}, 400)
    since, ok = _since(request.query_params.get("since"))
    if not ok:
        return JSONResponse({"error": "since must be Unix seconds"}, 400)
    with _factory(request)() as session:
        return JSONResponse(stream_review.pending_page(session, before, since=since))


async def stream_review_post(request: Request) -> JSONResponse:
    """`POST /streams/{id}/review` with `{"state": ...}`: Verify, Decline or Undo."""
    stream_id = _int(request.path_params.get("stream_id"))
    if stream_id is None:
        return JSONResponse({"error": "not a stream id"}, 400)
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        return JSONResponse({"error": "body too large"}, 413)
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, 400)
    state = payload.get("state") if isinstance(payload, dict) else None
    if state not in stream_review.FROM_STATES:
        return JSONResponse(
            {"error": f"state must be one of {sorted(stream_review.FROM_STATES)}"}, 400
        )

    since, ok = _since(payload.get("since"))
    if not ok:
        return JSONResponse({"error": "since must be Unix seconds"}, 400)

    def act() -> dict[str, Any]:
        with _factory(request)() as session:
            return stream_review.review(session, stream_id, state, since=since)

    outcome = await run_in_threadpool(act)
    if outcome["stream"] is None:
        return JSONResponse({"error": f"no stream #{stream_id}"}, 404)
    logger.info(
        "stream #%s -> %s (%s)", stream_id, state, "changed" if outcome["changed"] else "unchanged"
    )
    return JSONResponse(outcome)


def build_app(sessions: sessionmaker[Session], token_sha256: str) -> Starlette:
    app = Starlette(
        routes=[
            Route(HEALTH_PATH, health),
            Route("/streams/pending", streams_pending, methods=["GET"]),
            Route("/streams/{stream_id}/review", stream_review_post, methods=["POST"]),
        ]
    )
    app.state.sessions = sessions
    app.add_middleware(TokenHashAuth, token_sha256=token_sha256, realm="wsnotifier-ops")
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wsnotifier-ops")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    try:
        token_hash = resolve_token_hash(variable=TOKEN_VARIABLE)
        engine = build_engine(resolve_database_url())
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    sessions = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    uvicorn.run(build_app(sessions, token_hash), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
