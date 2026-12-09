"""FastAPI integration for the autocontext MCP server.

Provides a lifespan-aware mount so that the MCP server's StreamableHTTP
session manager lifecycle is properly managed inside a FastAPI application.
"""

from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import anyio
from fastapi import FastAPI, Request
from starlette.responses import Response
from starlette.routing import Route

from autocontext.mcp.server import mcp

if TYPE_CHECKING:
    from anyio.abc import TaskGroup
    from starlette.datastructures import State

# ---------------------------------------------------------------------------
# Global state for the session-manager lifecycle
# ---------------------------------------------------------------------------

_manager: Any = None
_task_group: "TaskGroup | None" = None
_lifespan_state: "State | None" = None
_server_task: object | None = None


@asynccontextmanager
async def _mcp_lifespan(app: Any) -> Any:
    """Enter the MCP session-manager lifespan alongside the FastAPI lifespan."""
    global _manager, _task_group, _lifespan_state, _server_task

    # Create the session manager (idempotent within a single lifespan)
    mcp.streamable_http_app(streamable_http_path="/")
    _manager = mcp._lowlevel_server._session_manager

    if _manager is None:
        raise RuntimeError("MCP session manager not available")

    # Enter the session manager's run() context
    async with _manager.run() as lifespan_state:
        _lifespan_state = lifespan_state
        _task_group = _manager._task_group  # type: ignore[attr-defined]
        yield


def _create_mcp_route() -> Route:
    """Create an ASGI route that delegates to the MCP session manager."""
    async def mcp_handler(request: Request) -> Response:
        # Build ASGI scope
        scope = {
            "type": "http",
            "method": request.method,
            "path": request.url.path,
            "query_string": request.url.query.encode("utf-8"),
            "root_path": request.scope.get("root_path", ""),
            "headers": [
                (k if isinstance(k, bytes) else k.encode(),
                 v if isinstance(v, bytes) else v.encode())
                for k, v in request.scope["headers"]
            ],
            "server": request.scope.get("server"),
            "scheme": request.scope.get("scheme"),
            "client": request.scope.get("client"),
        }

        body = b""
        if request.method in ("POST", "PUT", "PATCH"):
            body = await request.body()

        receive_called = [False]

        async def receive() -> dict[str, Any]:
            if not receive_called[0]:
                receive_called[0] = True
                return {"type": "http.request", "body": body}
            return {"type": "http.request", "body": b""}

        messages: list[dict] = []

        async def send(message: dict[str, Any]) -> None:
            messages.append(message)

        # Delegate to session manager
        if _manager is None:
            return Response(status_code=503, content="MCP not initialized")

        await _manager.asgi_app(scope, receive, send)  # type: ignore[union-attr]

        # MCP sends HTTP responses directly via ASGI
        return Response(status_code=200)

    return Route(
        "/mcp{path:path}",
        endpoint=mcp_handler,
        methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    )


def mount_mcp_on_fastapi(app: FastAPI) -> None:  # noqa: D401
    # Apply the lifespan wrapper
    app.router.lifespan_context = _mcp_lifespan  # type: ignore[assignment]

    # Add the MCP route
    app.routes.append(_create_mcp_route())
