"""
haniel built-in web dashboard.

Provides REST API and WebSocket event stream for service management.
Integrated into the Starlette server used by the MCP Streamable HTTP transport.
"""

import hmac
import ipaddress
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from ..core.machine_changes import record
from .api import create_api_routes
from .config_api import create_config_api_routes
from .static import setup_static
from .ws import DashboardWebSocket

if TYPE_CHECKING:
    from ..core.runner import ServiceRunner
    from ..integrations.slack_bot import SlackBot

logger = logging.getLogger(__name__)


class AuthMiddleware:
    """Pure ASGI middleware for Bearer authentication on /api/* and /mcp routes.

    Pure-ASGI (not BaseHTTPMiddleware) so that the `scope["type"]` check below
    can short-circuit WebSocket upgrades — BaseHTTPMiddleware only sees HTTP
    requests, so a previous /ws guard via path-prefix was *bypassed* by every
    real WebSocket. WS authentication is now enforced inside ``handle_ws()``
    via query-param token (matches the orchestrator-server pattern).

    """

    def __init__(
        self, app: ASGIApp, token: str = "", strict: bool = False, runner=None
    ) -> None:
        self.runner = runner
        self._app = app
        self._token = token
        self._strict = strict
        self._warned = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Skip WS (handled by handle_ws) and noauth mode
        if scope["type"] != "http" or (not self._token and not self._strict):
            await self._app(scope, receive, send)
            return

        path: str = scope.get("path", "")

        is_mcp = path == "/mcp" or path.startswith("/mcp/")
        # /ws/*, /auth/*, /dashboard SPA assets and root pass through.
        if not (path.startswith("/api/") or is_mcp):
            await self._app(scope, receive, send)
            return

        auth = dict(scope["headers"]).get(b"authorization", b"")
        bearer = auth.startswith(b"Bearer ")
        if (
            self._token
            and bearer
            and hmac.compare_digest(auth[7:], self._token.encode())
        ):
            await self._app(scope, receive, send)
            return

        if is_mcp and not self._strict and scope.get("client"):
            try:
                address = ipaddress.ip_address(scope["client"][0])
                if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                    address = address.ipv4_mapped
            except ValueError:
                address = None
            if address and address.is_loopback:
                if not self._warned:
                    logger.warning(
                        "Allowed local MCP without a valid key. Set dashboard.require_key: true to require it."
                    )
                    self._warned = True
                await self._app(scope, receive, send)
                return

        record(
            self.runner,
            "/mcp" if is_mcp else "/api",
            "access",
            "mcp" if is_mcp else "page",
            "refused",
        )
        if bearer and self._token:
            response = JSONResponse({"error": "forbidden"}, status_code=403)
            await response(scope, receive, send)
            return

        # No (or malformed) Authorization header — 401
        response = JSONResponse({"error": "unauthorized"}, status_code=401)
        await response(scope, receive, send)


def _login_handler(request: Request) -> FileResponse:
    """Serve the static token-entry page.

    Path is resolved relative to this file so the response works regardless
    of the process cwd (cf. spec-reviewer 5-1 — no cwd-relative paths).
    """
    return FileResponse(Path(__file__).parent / "static" / "auth" / "login.html")


def setup_dashboard(
    runner: "ServiceRunner",
    token: str | None = None,
    slack_bot: "SlackBot | None" = None,
    strict: bool = False,
) -> tuple[list[Route | WebSocketRoute], list[Middleware], DashboardWebSocket]:
    """Create dashboard routes, middleware, and WebSocket handler.

    Args:
        runner: ServiceRunner instance to expose via API
        token: Bearer token shared by the API, MCP and WebSocket.
        strict: Require a key even locally and deny access if it is missing.
        slack_bot: Optional SlackBot that receives service crash notifications

    Returns:
        Tuple of (routes, middleware_list, ws_handler)
    """
    middleware: list[Middleware] = []
    if token or strict:
        middleware.append(
            Middleware(AuthMiddleware, runner=runner, token=token or "", strict=strict)
        )

    ws_handler = DashboardWebSocket(
        runner, token=token, slack_bot=slack_bot, strict=strict
    )

    api_routes = create_api_routes(runner, ws_handler)
    config_routes = create_config_api_routes(runner, ws_handler)

    routes: list[Route | WebSocketRoute] = []
    routes.extend(api_routes)
    routes.extend(config_routes)
    routes.append(WebSocketRoute("/ws", ws_handler.handle_ws))
    # /auth/login serves the token-entry page (login.html bundled via
    # pyproject.toml force-include). MUST be registered before
    # setup_static()'s SPA fallback `Route("/{path:path}")`, otherwise the
    # catch-all swallows the path.
    routes.append(Route("/auth/login", _login_handler, methods=["GET"]))

    logger.info(
        "Dashboard routes registered: %d API + %d config API + WebSocket",
        len(api_routes),
        len(config_routes),
    )

    # Static file routes (SPA fallback must come last — catch-all)
    static_routes = setup_static()
    routes.extend(static_routes)

    return routes, middleware, ws_handler


__all__ = ["setup_dashboard", "DashboardWebSocket", "AuthMiddleware"]
