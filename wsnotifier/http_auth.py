"""Bearer-token auth for the project's internal HTTP services.

The agent workers (`worker.py`) and the ops service (`ops.py`) answer only a
caller holding a token, and hold only its SHA-256: a container that leaks its
environment leaks a hash nobody can present. `/healthz` stays open so docker's
healthcheck needs no secret, and it touches nothing.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from typing import Any

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from wsnotifier.config import ConfigError

HEALTH_PATH = "/healthz"


class TokenHashAuth:
    """ASGI middleware: 401 unless `Authorization: Bearer <t>` hashes to the hash."""

    def __init__(self, app: Any, token_sha256: str, realm: str = "wsnotifier-worker") -> None:
        self.app = app
        self.token_sha256 = token_sha256
        self.realm = realm

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") == HEALTH_PATH:
            await self.app(scope, receive, send)
            return
        authorization = Headers(scope=scope).get("authorization", "")
        prefix = "Bearer "
        supplied = authorization[len(prefix) :] if authorization.startswith(prefix) else ""
        digest = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
        if not supplied or not secrets.compare_digest(digest, self.token_sha256):
            response = PlainTextResponse(
                "unauthorized",
                401,
                headers={"WWW-Authenticate": f'Bearer realm="{self.realm}"'},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def resolve_token_hash(
    override: str | None = None, *, variable: str = "WSN_WORKER_TOKEN_SHA256"
) -> str:
    """The configured hash, or a ConfigError naming the variable."""
    value = (override or os.environ.get(variable, "")).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ConfigError(f"{variable} must be a 64-character SHA-256 hex digest")
    return value
