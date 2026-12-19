"""
REST API routes for the haniel dashboard.

Provides HTTP endpoints for service management, repo control, and status queries.
These routes are added to the Starlette app used by the MCP server.
"""

import asyncio
import logging
from typing import TYPE_CHECKING

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ..core.logs import get_log_tail
from ..core.machine_changes import page_change, restart_machine
from ..core.service_lifecycle import (
    disable_service,
    enable_service,
    pull_outcome_message,
    reload_service_definition,
)

if TYPE_CHECKING:
    from ..core.runner import ServiceRunner
    from .ws import DashboardWebSocket

logger = logging.getLogger(__name__)

MAX_LOG_LINES = 1000


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def create_api_routes(
    runner: "ServiceRunner", ws_handler: "DashboardWebSocket | None" = None
) -> list[Route]:
    """Create Starlette route definitions for the dashboard REST API.

    Args:
        runner: ServiceRunner instance to control via API
        ws_handler: Dashboard WebSocket that announces ``reload_complete``

    Returns:
        List of Starlette Route objects ready to be included in an app
    """

    def _get_service_names() -> set[str]:
        status = runner.get_status()
        return set(status.get("services", {}).keys())

    def _get_repo_names() -> set[str]:
        status = runner.get_status()
        return set(status.get("repos", {}).keys())

    # ── GET /api/status ──────────────────────────────────────────────────────

    async def get_status(request: Request) -> JSONResponse:
        loop = asyncio.get_running_loop()
        status = await loop.run_in_executor(None, runner.get_status)
        return JSONResponse(status)

    # ── GET /api/services ────────────────────────────────────────────────────

    async def get_services(request: Request) -> JSONResponse:
        loop = asyncio.get_running_loop()
        status = await loop.run_in_executor(None, runner.get_status)
        return JSONResponse(status["services"])

    # ── POST /api/services/{name}/start ─────────────────────────────────────

    @page_change(runner, "start")
    async def service_start(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if name not in _get_service_names():
            return _error(f"Service not found: {name}", status=404)
        loop = asyncio.get_running_loop()
        is_running = await loop.run_in_executor(
            None, runner.process_manager.is_running, name
        )
        if is_running:
            return JSONResponse(
                {"ok": False, "service": name, "message": "already running"}
            )
        try:
            started = await loop.run_in_executor(None, runner._start_service, name)
            if not started:
                running = await loop.run_in_executor(
                    None, runner.process_manager.is_running, name
                )
                message = "already running" if running else f"Failed to start {name}"
                return JSONResponse({"ok": False, "service": name, "message": message})
            return JSONResponse({"ok": True, "service": name, "action": "start"})
        except Exception as e:
            logger.error(f"Failed to start {name}: {e}")
            return _error(str(e))

    # ── POST /api/services/{name}/stop ──────────────────────────────────────

    @page_change(runner, "stop")
    async def service_stop(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if name not in _get_service_names():
            return _error(f"Service not found: {name}", status=404)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, runner.stop_service, name)
            return JSONResponse({"ok": True, "service": name, "action": "stop"})
        except Exception as e:
            logger.error(f"Failed to stop {name}: {e}")
            return _error(str(e))

    # ── POST /api/services/{name}/restart ────────────────────────────────────

    @page_change(runner, "restart")
    async def service_restart(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if name not in _get_service_names():
            return _error(f"Service not found: {name}", status=404)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, runner.restart_service, name)
            return JSONResponse({"ok": True, "service": name, "action": "restart"})
        except Exception as e:
            logger.error(f"Failed to restart {name}: {e}")
            return _error(str(e))

    # ── POST /api/services/{name}/enable ─────────────────────────────────────

    @page_change(runner, "enable")
    async def service_enable(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, enable_service, runner, name)
            return JSONResponse({**result, "action": "enable"})
        except KeyError as e:
            return _error(str(e.args[0]), status=404)
        except ValueError as e:
            return _error(str(e), status=400)
        except Exception as e:
            logger.error("Failed to enable %s: %s", name, e)
            return _error(str(e), status=500)

    # ── POST /api/services/{name}/disable ────────────────────────────────────

    @page_change(runner, "disable")
    async def service_disable(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, disable_service, runner, name)
            return JSONResponse(result)
        except KeyError as e:
            return _error(str(e), status=404)
        except ValueError as e:
            return _error(str(e), status=400)
        except RuntimeError as e:
            return _error(str(e), status=500)
        except Exception as e:
            logger.error("Failed to disable %s: %s", name, e)
            return _error(str(e), status=500)

    # ── POST /api/services/{name}/reload ─────────────────────────────────────

    @page_change(runner, "reload")
    async def service_reload(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(
                None,
                reload_service_definition,
                runner,
                name,
            )
            if ws_handler is not None:
                ws_handler.broadcast_reload_complete()
            return JSONResponse(result)
        except KeyError as e:
            return _error(str(e), status=404)
        except ValueError as e:
            return _error(str(e), status=400)
        except RuntimeError as e:
            return _error(str(e), status=500)
        except Exception as e:
            logger.error("Failed to reload %s: %s", name, e)
            return _error(str(e), status=500)

    # ── GET /api/services/{name}/logs ─────────────────────────────────────────

    async def service_logs(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if name not in _get_service_names():
            return _error(f"Service not found: {name}", status=404)
        try:
            lines = int(request.query_params.get("lines", "100"))
            lines = min(lines, MAX_LOG_LINES)
        except ValueError:
            return _error("lines must be an integer")

        try:
            log_lines = runner.process_manager.log_manager.get_log_tail(name, lines)
            return JSONResponse({"service": name, "lines": log_lines})
        except Exception as e:
            return _error(str(e))

    # ── GET /api/repos ────────────────────────────────────────────────────────

    async def get_repos(request: Request) -> JSONResponse:
        loop = asyncio.get_running_loop()
        status = await loop.run_in_executor(None, runner.get_status)
        return JSONResponse(status["repos"])

    # ── POST /api/repos/{name}/pull ───────────────────────────────────────────

    @page_change(runner, "pull")
    async def repo_pull(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if name not in _get_repo_names():
            return _error(f"Repository not found: {name}", status=404)
        try:
            loop = asyncio.get_running_loop()
            outcome = await loop.run_in_executor(None, runner.trigger_pull, name)

            repo_state = runner._repo_states.get(name)
            new_head = repo_state.last_head if repo_state else None

            return JSONResponse(
                {
                    "ok": True,
                    "repo": name,
                    "action": "pull",
                    "head": new_head,
                    "outcome": outcome.value,
                    "message": pull_outcome_message(name, outcome),
                }
            )
        except Exception as e:
            logger.error(f"Failed to pull {name}: {e}")
            return _error(str(e))

    # ── POST /api/self-update/approve ─────────────────────────────────────────

    @page_change(runner, "update")
    async def self_update_approve(request: Request) -> JSONResponse:
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, runner.approve_self_update)
            return JSONResponse({"ok": True, "message": result})
        except Exception as e:
            return _error(str(e))

    # ── GET /api/self/logs ────────────────────────────────────────────────────

    async def self_logs(request: Request) -> JSONResponse:
        try:
            lines = int(request.query_params.get("lines", "100"))
            lines = min(lines, MAX_LOG_LINES)
        except ValueError:
            return _error("lines must be an integer")

        log_file = runner.config_dir / "logs" / "haniel.log"
        try:
            log_lines = get_log_tail(log_file, lines)
            return JSONResponse({"service": "haniel", "lines": log_lines})
        except Exception as e:
            return _error(str(e))

    # ── POST /api/self/restart ──────────────────────────────────────────────

    async def self_restart(request: Request) -> JSONResponse:
        try:
            loop = asyncio.get_running_loop()
            result = await loop.run_in_executor(None, restart_machine, runner, "/api")
            return JSONResponse({"ok": True, "message": result})
        except Exception as e:
            return _error(str(e))

    # ── POST /api/reload ──────────────────────────────────────────────────────

    @page_change(runner, "reload")
    async def reload(request: Request) -> JSONResponse:
        if not hasattr(runner, "reload_config"):
            return _error("reload_config not supported", status=501)
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, runner.reload_config)
            if ws_handler is not None:
                ws_handler.broadcast_reload_complete()
            return JSONResponse({"ok": True, "action": "reload"})
        except Exception as e:
            return _error(str(e))

    return [
        Route("/api/status", get_status, methods=["GET"]),
        Route("/api/services", get_services, methods=["GET"]),
        Route("/api/services/{name}/start", service_start, methods=["POST"]),
        Route("/api/services/{name}/stop", service_stop, methods=["POST"]),
        Route("/api/services/{name}/restart", service_restart, methods=["POST"]),
        Route("/api/services/{name}/enable", service_enable, methods=["POST"]),
        Route("/api/services/{name}/disable", service_disable, methods=["POST"]),
        Route("/api/services/{name}/reload", service_reload, methods=["POST"]),
        Route("/api/services/{name}/logs", service_logs, methods=["GET"]),
        Route("/api/repos", get_repos, methods=["GET"]),
        Route("/api/repos/{name}/pull", repo_pull, methods=["POST"]),
        Route("/api/self/logs", self_logs, methods=["GET"]),
        Route("/api/self/restart", self_restart, methods=["POST"]),
        Route("/api/self-update/approve", self_update_approve, methods=["POST"]),
        Route("/api/reload", reload, methods=["POST"]),
    ]
