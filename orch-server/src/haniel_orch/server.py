"""Orchestrator server assembly — config + Starlette application."""

from __future__ import annotations

import hmac
import logging
import os
import pathlib
import re
import subprocess
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import unquote

from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from .api import create_api_routes
from .audit_copy_sender import AuditCopySender, AuditCopyStore
from .change_history import APPROVE, READ, UNKNOWN, ChangeHistory, actor_for
from .auth import AuthConfig, create_auth_routes
from .event_store import EventStore
from .hub import WebSocketHub
from .machine_key_routes import machine_routes
from .inspection_notice_sender import InspectionNoticeSender
from .log_redaction import install_query_token_redaction
from .node_registry import NodeRegistry
from .push import NullPushService, PushService, RelayPushService

logger = logging.getLogger(__name__)

_MAX_DASHBOARD_PATH_DECODE_PASSES = 8
_STANDARD_HTTP_METHODS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)


def _read_source_commit(root: pathlib.Path) -> str | None:
    release_sha = root / ".release-sha"
    try:
        revision = release_sha.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    except UnicodeDecodeError:
        logger.warning("Invalid release SHA file: %s", release_sha)
    else:
        if re.fullmatch(r"[0-9a-f]{40}", revision):
            return revision
        logger.warning("Invalid release SHA file: %s", release_sha)

    try:
        revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, timeout=5,
        ).stdout.strip()
        return revision if re.fullmatch(r"[0-9a-f]{40}", revision) else None
    except (OSError, subprocess.SubprocessError):
        return None


def _resolve_dashboard_path(
    root: pathlib.Path, request_path: str
) -> pathlib.Path | None:
    """Resolve a dashboard path without allowing it to escape ``root``."""
    decoded_path = request_path
    for _ in range(_MAX_DASHBOARD_PATH_DECODE_PASSES):
        next_path = unquote(decoded_path)
        if next_path == decoded_path:
            break
        decoded_path = next_path
    else:
        return None

    # pathlib only treats backslashes as separators on Windows. Reject them on
    # every platform so the dashboard boundary has one cross-platform contract.
    if "\\" in decoded_path:
        return None

    candidate = (root / decoded_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


class AuthMiddleware:
    """Pure ASGI middleware for Bearer token authentication on /api/* routes.

    Skips auth for:
      - /auth/* routes (OAuth flow)
      - /ws/* routes (handled by hub with query param token)
      - /dashboard/* routes (static SPA files)
      - Non-API paths (root, favicon, etc.)

    When auth_bearer_token is empty, all requests pass through (auth disabled).
    """

    def __init__(self, app: ASGIApp, auth_bearer_token: str = "", auth_read_token: str = "",
                 history=None, auth_config=None) -> None:
        self._history = history
        self._auth_config = auth_config
        self._app = app
        self._auth_bearer_token = auth_bearer_token.encode()
        self._auth_read_token = auth_read_token.encode()
        self._api_routes = tuple(
            route
            for route in getattr(app, "routes", ())
            if isinstance(route, Route) and route.path.startswith("/api/")
        )

    def _refusal_target(self, path: str) -> str:
        for route in self._api_routes:
            if route.path_regex.match(path):
                return route.path
        return "/api/*"

    @staticmethod
    def _refusal_method(method: str) -> str:
        return method if method in _STANDARD_HTTP_METHODS else "OTHER"

    def _actor(self, scope, key):
        if self._auth_config:
            return self._auth_config.session_actor(Request(scope)) or key
        return key

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._auth_bearer_token:
            await self._app(scope, receive, send)
            return

        path: str = scope.get("path", "")

        # Only guard /api/* routes
        if not path.startswith("/api/"):
            await self._app(scope, receive, send)
            return

        # Check Authorization: Bearer header
        headers = dict(scope.get("headers", []))
        auth_value = headers.get(b"authorization", b"")

        if auth_value.startswith(b"Bearer "):
            token = auth_value[7:]
            if hmac.compare_digest(token, self._auth_bearer_token):
                scope.setdefault("state", {}).update(key_scope="approve", actor=self._actor(scope, APPROVE))
                await self._app(scope, receive, send)
                return
            if self._auth_read_token and hmac.compare_digest(token, self._auth_read_token):
                if scope["method"] != "GET" or path not in {
                    "/api/orch/pending", "/api/orch/nodes", "/api/orch/history",
                }:
                    if self._history:
                        await self._history.append(self._actor(scope, READ), "api", path, "refused", detail=scope["method"])
                    response = JSONResponse(
                        {"error": "Read key only allows GET on pending, nodes and history"},
                        status_code=403,
                    )
                    await response(scope, receive, send)
                    return
                scope.setdefault("state", {})["key_scope"] = "read"
                await self._app(scope, receive, send)
                return

        # Reject
        if self._history:
            await self._history.append(
                UNKNOWN,
                "api",
                self._refusal_target(path),
                "refused",
                detail=self._refusal_method(scope.get("method", "")),
            )
        response = JSONResponse({"error": "unauthorized"}, status_code=401)
        await response(scope, receive, send)


class PushConfig(BaseModel):
    """Push notification configuration. Relay mode sends via CF Workers."""

    mode: Literal["relay"]  # future: add "direct"
    relay_url: str | None = None
    instance_key: str | None = None


class OrchestratorConfig(BaseModel):
    """Server configuration. All fields are required — no hidden defaults."""

    token: str  # shared secret for node authentication
    source_commit: str | None = None
    auth_bearer_token: str = ""  # dashboard auth token; empty = auth disabled
    auth_read_token: str = ""
    history_retention_days: int = Field(default=365, gt=0)
    db_path: str = "orchestrator.db"
    host: str = "0.0.0.0"
    port: int = 9300
    heartbeat_timeout: float = 90.0
    dashboard_dir: str | None = None  # override dashboard static path
    push: PushConfig | None = None  # None = push disabled
    command_timeout_sec: float = 30.0  # service-command 응답 대기 타임아웃
    deploy_timeout_sec: float = 300.0  # deploy 결과 대기 타임아웃 (5분)
    self_update_postpone_sec: float = 21600.0  # 자기 갱신 거절 후 되돌아옴까지 (6시간)
    pending_node_absent_sec: float = 1209600.0  # 이 기간 넘게 연결되지 않은 노드의 대기 요청을 내린다 (14일)
    # 점검 필요 알림을 보낼 소울스트림 세션. 셋 가운데 하나라도 없으면 보내지 않는다
    soulstream_url: str | None = None
    soulstream_token: str | None = None
    inspection_session_id: str | None = None
    inspection_webhook_url: str | None = None
    inspection_webhook_key: str | None = None
    audit_copy_url: str = ""
    audit_copy_client_id: str = ""
    audit_copy_client_secret: str = ""


class OrchestratorServer:
    """Assembles and runs the orchestrator Starlette application."""

    def __init__(self, config: OrchestratorConfig) -> None:
        if config.auth_read_token and (
            not config.auth_bearer_token or config.auth_read_token == config.auth_bearer_token
        ):
            raise ValueError("AUTH_READ_TOKEN requires a distinct AUTH_BEARER_TOKEN")
        self._config = config
        self._store = EventStore(config.db_path)
        self._registry = NodeRegistry(
            self._store, heartbeat_timeout=config.heartbeat_timeout
        )
        self._push = self._create_push_service(config)
        self._inspection_notice_sender = InspectionNoticeSender(
            self._store,
            url=config.soulstream_url,
            token=config.soulstream_token,
            session_id=config.inspection_session_id,
            webhook_url=config.inspection_webhook_url,
            webhook_key=config.inspection_webhook_key,
        )
        history = ChangeHistory(
            self._store, config.history_retention_days,
            (config.token, config.auth_bearer_token, config.auth_read_token,
             config.audit_copy_client_secret.strip()),
        )
        self._audit_copy_store = AuditCopyStore(self._store)
        self._audit_copy = AuditCopySender(
            self._audit_copy_store, config.audit_copy_url, config.audit_copy_client_id,
            config.audit_copy_client_secret,
        )
        self._hub = WebSocketHub(
            self._registry,
            self._store,
            config.token,
            auth_read_token=config.auth_read_token,
            history=history,
            push_service=self._push,
            auth_bearer_token=config.auth_bearer_token,
            command_timeout_sec=config.command_timeout_sec,
            deploy_timeout_sec=config.deploy_timeout_sec,
            self_update_postpone_sec=config.self_update_postpone_sec,
            pending_node_absent_sec=config.pending_node_absent_sec,
            inspection_notice_sender=self._inspection_notice_sender,
        )
        self._app: Starlette | None = None

    @staticmethod
    def _create_push_service(config: OrchestratorConfig) -> PushService:
        """Create push service based on configuration."""
        if config.push and config.push.mode == "relay":
            if not config.push.relay_url or not config.push.instance_key:
                raise ValueError(
                    "push.relay_url and push.instance_key required for relay mode"
                )
            return RelayPushService(config.push.relay_url, config.push.instance_key)
        return NullPushService()

    @property
    def store(self) -> EventStore:
        return self._store

    @property
    def registry(self) -> NodeRegistry:
        return self._registry

    @property
    def hub(self) -> WebSocketHub:
        return self._hub

    def build_app(self) -> Starlette:
        """Build the Starlette application with all routes."""
        api_routes = create_api_routes(self._hub, self._store)
        def audited_machine_route(route):
            async def manage(request):
                response = await route.endpoint(request)
                if request.method == "POST" and response.status_code == 200:
                    body = await request.json()
                    if route.path.endswith("/shared"):
                        await self._hub.history.append(
                            actor_for(request), "shared_secret", "hub",
                            "enabled" if body["enabled"] else "disabled",
                        )
                    else:
                        await self._hub.history.append(
                            actor_for(request), "machine_key", body["machine"],
                            "removed" if route.path.endswith("/remove") else "issued",
                            node_id=body["machine"],
                        )
                return response
            return Route(route.path, manage, methods=route.methods)

        api_routes.extend(audited_machine_route(route) for route in
                          machine_routes(self._hub, self._store, self._registry))
        auth_config = None
        auth_routes: list[Route] = []
        if self._config.auth_bearer_token:
            try:
                auth_config = AuthConfig()
                auth_routes = create_auth_routes(auth_config, self._hub.history)
            except (KeyError, ValueError) as e:
                logger.warning(f"Auth routes disabled (missing env): {e}")

        ws_routes: list[Route | WebSocketRoute | Mount] = [
            WebSocketRoute("/ws/node", self._hub.handle_node_ws),
            WebSocketRoute("/ws/dashboard", self._hub.handle_dashboard_ws),
        ]

        # Dashboard SPA (mount only when build artifacts exist)
        # Config override (e.g. production deployment) or auto-detect via __file__
        if self._config.dashboard_dir:
            dashboard_dir = pathlib.Path(self._config.dashboard_dir)
        else:
            # Path: __file__ = src/haniel_orch/server.py
            #   .parent = src/haniel_orch/  .parent = src/  .parent = orch-server/
            #   / "dashboard" / "dist" = orch-server/dashboard/dist/
            dashboard_dir = (
                pathlib.Path(__file__).parent.parent.parent / "dashboard" / "dist"
            )
        dashboard_routes: list[Route | Mount] = []
        if dashboard_dir.exists():
            dashboard_root = dashboard_dir.resolve()

            async def serve_dashboard(request: Request) -> Response:
                """SPA fallback: serve static file if exists, else index.html."""
                path = request.path_params.get("path", "")
                file_path = _resolve_dashboard_path(dashboard_root, path)
                if file_path is None:
                    return Response(status_code=404)
                if path and file_path.is_file():
                    return FileResponse(str(file_path))
                index_path = _resolve_dashboard_path(dashboard_root, "index.html")
                if index_path is None or not index_path.is_file():
                    return Response(status_code=404)
                return FileResponse(str(index_path))

            dashboard_routes = [
                Route("/dashboard", serve_dashboard),
                Route("/dashboard/{path:path}", serve_dashboard),
            ]
            logger.info(f"Dashboard mounted from {dashboard_root}")

        @asynccontextmanager
        async def lifespan(app: Starlette) -> AsyncGenerator[None, None]:
            # startup
            if not self._config.auth_bearer_token:
                logger.warning(
                    "AUTH_BEARER_TOKEN is unset. Anyone with hub access can approve "
                    "updates and run service commands."
                )
            await self._store.initialize()
            await self._hub.start_heartbeat_checker()
            logger.info(
                f"Orchestrator started on {self._config.host}:{self._config.port}"
            )
            self._audit_copy.start()
            try:
                yield
            finally:
                await self._audit_copy.stop()
                await self._hub.shutdown()
                await self._push.close()
                await self._store.close()
            logger.info("Orchestrator shut down")

        async def health(request: Request) -> JSONResponse:
            return JSONResponse({
                "status": "ok",
                "service": "haniel-orchestrator",
                "source_commit": self._config.source_commit,
            })

        async def audit_copy_status(request: Request) -> JSONResponse:
            return JSONResponse(await self._audit_copy_store.audit_copy_status())

        if self._audit_copy.configured and self._config.auth_bearer_token:
            api_routes.append(Route("/api/orch/audit-copy/status", audit_copy_status))

        self._app = Starlette(
            routes=[Route("/health", health)] + auth_routes + api_routes + ws_routes + dashboard_routes,
            lifespan=lifespan,
        )

        # Wrap with AuthMiddleware (pure ASGI — supports both HTTP and WebSocket passthrough)
        if self._config.auth_bearer_token:
            self._app = AuthMiddleware(  # type: ignore[assignment]
                self._app, self._config.auth_bearer_token, self._config.auth_read_token,
                self._hub.history, auth_config
            )

        return self._app


def _push_config_from_env() -> PushConfig | None:
    """Relay push is on only when both ORCH_PUSH_* values are set; the key is never logged."""
    names = ("ORCH_PUSH_RELAY_URL", "ORCH_PUSH_INSTANCE_KEY")
    relay_url, instance_key = (os.environ.get(name, "").strip() for name in names)
    missing = [name for name, value in zip(names, (relay_url, instance_key)) if not value]

    if not missing:
        relay_url = relay_url.rstrip("/")
        logger.info("Push relay enabled: %s", relay_url)
        return PushConfig(mode="relay", relay_url=relay_url, instance_key=instance_key)
    if len(missing) == 1:
        logger.warning("Push disabled: %s is not set", missing[0])
    else:
        logger.info("Push relay disabled")
    return None


def create_app() -> Starlette:
    """Uvicorn factory entry point.

    Reads configuration from environment variables:
        TOKEN              — shared secret for node authentication (required)
        AUTH_BEARER_TOKEN  — dashboard auth token; empty/unset = auth disabled
        AUTH_READ_TOKEN    — optional read-only script key
        DB_PATH            — SQLite database path
        HOST               — bind address
        PORT               — bind port
        HEARTBEAT_TIMEOUT  — seconds before a node is considered disconnected
        DASHBOARD_DIR      — override dashboard static file path
        ORCH_COMMAND_TIMEOUT_SEC — optional override, default 30.0s (service-command 응답 대기)
        ORCH_DEPLOY_TIMEOUT_SEC  — optional override, default 300.0s (deploy 결과 대기)
        ORCH_SELF_UPDATE_POSTPONE_SEC — optional override, default 21600.0s (자기 갱신 거절 후 되돌아옴까지)
        ORCH_PENDING_NODE_ABSENT_SEC — optional override, default 1209600.0s (연결되지 않은 노드의 대기 요청을 내리는 기한)
        ORCH_SOULSTREAM_URL       — 점검 필요 알림을 보낼 소울스트림 주소 (없으면 보내지 않음)
        ORCH_SOULSTREAM_TOKEN     — 소울스트림 인증 토큰 (없으면 보내지 않음)
        ORCH_INSPECTION_SESSION_ID — 알림을 받을 소울스트림 세션 id (없으면 보내지 않음)
        ORCH_INSPECTION_WEBHOOK_URL — 소울스트림 수신 웹훅 주소 (/api/hooks/<grant_id>)
        ORCH_INSPECTION_WEBHOOK_KEY — 해당 웹훅의 Bearer 키 (두 웹훅 설정이 모두 필요)
        ORCH_PUSH_RELAY_URL       — iOS 푸시 중계 서버 주소 (둘 다 있어야 켜짐)
        ORCH_PUSH_INSTANCE_KEY    — 중계 서버 인증 키 (둘 다 있어야 켜짐, 값은 로그에 남기지 않음)
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    install_query_token_redaction()

    token = os.environ.get("TOKEN")
    if not token:
        raise RuntimeError("TOKEN environment variable is required")

    config = OrchestratorConfig(
        token=token,
        source_commit=_read_source_commit(pathlib.Path(__file__).resolve().parent.parent.parent),
        auth_bearer_token=os.environ.get("AUTH_BEARER_TOKEN", ""),
        auth_read_token=os.environ.get("AUTH_READ_TOKEN", ""),
        history_retention_days=int(os.environ.get("ORCH_HISTORY_RETENTION_DAYS", "365")),
        db_path=os.environ.get("DB_PATH", "orchestrator.db"),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "9300")),
        heartbeat_timeout=float(os.environ.get("HEARTBEAT_TIMEOUT", "90")),
        dashboard_dir=os.environ.get("DASHBOARD_DIR"),
        audit_copy_url=os.environ.get("ORCH_AUDIT_COPY_URL", ""),
        audit_copy_client_id=os.environ.get("ORCH_AUDIT_COPY_CLIENT_ID", ""),
        audit_copy_client_secret=os.environ.get("ORCH_AUDIT_COPY_CLIENT_SECRET", ""),
        soulstream_url=os.environ.get("ORCH_SOULSTREAM_URL"),
        soulstream_token=os.environ.get("ORCH_SOULSTREAM_TOKEN"),
        inspection_session_id=os.environ.get("ORCH_INSPECTION_SESSION_ID"),
        inspection_webhook_url=os.environ.get("ORCH_INSPECTION_WEBHOOK_URL"),
        inspection_webhook_key=os.environ.get("ORCH_INSPECTION_WEBHOOK_KEY"),
        push=_push_config_from_env(),
    )
    # ORCH_COMMAND_TIMEOUT_SEC: optional override.
    # 기본값(30.0)은 OrchestratorConfig.command_timeout_sec 필드가 정본으로 보유
    # (env-variables.md §1: 코드에 fallback 기본값을 두지 않음).
    if "ORCH_COMMAND_TIMEOUT_SEC" in os.environ:
        timeout_override = float(os.environ["ORCH_COMMAND_TIMEOUT_SEC"])
        if timeout_override <= 0:
            raise ValueError(
                f"ORCH_COMMAND_TIMEOUT_SEC must be > 0, got {timeout_override}"
            )
        config = config.model_copy(update={"command_timeout_sec": timeout_override})

    # ORCH_DEPLOY_TIMEOUT_SEC: optional override.
    # 기본값(300.0)은 OrchestratorConfig.deploy_timeout_sec 필드가 정본으로 보유
    # (env-variables.md §1: 코드에 fallback 기본값을 두지 않음).
    if "ORCH_DEPLOY_TIMEOUT_SEC" in os.environ:
        deploy_override = float(os.environ["ORCH_DEPLOY_TIMEOUT_SEC"])
        if deploy_override <= 0:
            raise ValueError(
                f"ORCH_DEPLOY_TIMEOUT_SEC must be > 0, got {deploy_override}"
            )
        config = config.model_copy(update={"deploy_timeout_sec": deploy_override})

    # ORCH_SELF_UPDATE_POSTPONE_SEC: optional override.
    # 기본값(21600.0)은 OrchestratorConfig.self_update_postpone_sec 필드가 정본으로 보유
    # (env-variables.md §1: 코드에 fallback 기본값을 두지 않음).
    if "ORCH_SELF_UPDATE_POSTPONE_SEC" in os.environ:
        postpone_override = float(os.environ["ORCH_SELF_UPDATE_POSTPONE_SEC"])
        if postpone_override <= 0:
            raise ValueError(
                f"ORCH_SELF_UPDATE_POSTPONE_SEC must be > 0, got {postpone_override}"
            )
        config = config.model_copy(
            update={"self_update_postpone_sec": postpone_override}
        )

    # ORCH_PENDING_NODE_ABSENT_SEC: optional override.
    # 기본값(1209600.0)은 OrchestratorConfig.pending_node_absent_sec 필드가 정본으로 보유
    # (env-variables.md §1: 코드에 fallback 기본값을 두지 않음).
    if "ORCH_PENDING_NODE_ABSENT_SEC" in os.environ:
        absent_override = float(os.environ["ORCH_PENDING_NODE_ABSENT_SEC"])
        if absent_override <= 0:
            raise ValueError(
                f"ORCH_PENDING_NODE_ABSENT_SEC must be > 0, got {absent_override}"
            )
        config = config.model_copy(
            update={"pending_node_absent_sec": absent_override}
        )

    server = OrchestratorServer(config)
    return server.build_app()
