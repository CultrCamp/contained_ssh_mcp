"""Streamable HTTP transport with static bearer-token authentication."""

from __future__ import annotations

import hmac

from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import AppConfig
from .server import SSHCommandServer


class BearerAuthMiddleware:
    """Require `Authorization: Bearer <api_key>` on every HTTP request."""

    def __init__(self, app: ASGIApp, *, api_key: str) -> None:
        self.app = app
        self._api_key = api_key.encode("utf-8")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        if not self._is_authorized(headers.get("authorization")):
            response = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

    def _is_authorized(self, header: str | None) -> bool:
        if not header:
            return False
        scheme, separator, token = header.partition(" ")
        if not separator or scheme.lower() != "bearer":
            return False
        token = token.strip()
        if not token:
            return False
        return hmac.compare_digest(token.encode("utf-8"), self._api_key)


def create_http_app(server: SSHCommandServer, config: AppConfig) -> Starlette:
    if not config.api_key:
        raise ValueError("api_key is required for the HTTP transport")
    app = server.streamable_http_app(
        streamable_http_path=config.http.path,
        host=config.http.host,
    )
    app.add_middleware(BearerAuthMiddleware, api_key=config.api_key)
    return app
