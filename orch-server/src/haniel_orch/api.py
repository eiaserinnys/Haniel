"""REST API routes for the Orchestrator dashboard."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .change_history import actor_for
from .event_store import EventStore
from .deploy_attempt_coordinator import PlanRejected
from .hub import WebSocketHub
from .protocol import DeployReject, DeployStatus, ServiceCommand

logger = logging.getLogger(__name__)

INSPECTION_REQUIRED_TEXT = "직전 배포가 실패해 일괄 승인에서 뺐다. 개별 승인으로 다시 돌린다."

SERVICE_SCOPED_COMMANDS = {"start", "restart", "stop", "reload"}
CONFIG_COMMANDS = {"reload-config", "register-service", "register-repo"}
SERVICE_COMMAND_ACTIONS = SERVICE_SCOPED_COMMANDS | CONFIG_COMMANDS


def create_api_routes(hub: WebSocketHub, store: EventStore) -> list[Route]:
    """Create REST API routes bound to the given hub and store."""

    async def _approve_one(event, request, body, source):
        actor = actor_for(request)
        action = "approve" if source == "manual_single" else "approve_all"
        try:
            attempt = await hub.deploy_coordinator.approve_manual(
                event, approved_by=actor, source=source
            )
        except (PlanRejected, ValueError):
            await hub.history.append(actor, action, event["deploy_id"], "failed",
                                     node_id=event["node_id"], body=body)
            raise
        await hub.history.append(actor, action, event["deploy_id"], "approved",
                                 node_id=event["node_id"], body=body)
        return attempt

    async def get_records(request: Request) -> JSONResponse:
        query = request.query_params
        try:
            limit = int(query.get("limit", "50"))
            if not 1 <= limit <= 500:
                raise ValueError
            rows = await hub.history.read(limit, query.get("before"), query.get("node_id"))
        except (ValueError, OverflowError):
            return JSONResponse({"error": "invalid limit or before"}, 400)
        return JSONResponse({"records": rows})

    async def get_pending(request: Request) -> JSONResponse:
        """GET /api/orch/pending — list active deploys (pending + deploying).

        PendingView shows both states so that a deploy stays visible after
        approval (DEPLOYING) until the node reports a terminal result.
        """
        deploys = await store.get_active_deploys()
        notices = await store.inspection_notice_summaries(
            [deploy["deploy_id"] for deploy in deploys]
        )
        for deploy in deploys:
            notice = notices.get(deploy["deploy_id"])
            deploy["inspection_notice"] = (
                {
                    "notice_id": notice["notice_id"],
                    "state": notice["state"],
                    "sent_at": notice["sent_at"],
                    "attempts": notice["attempts"],
                }
                if deploy.get("inspection_required") and notice is not None
                else None
            )
        return JSONResponse({"deploys": deploys})

    async def get_nodes(request: Request) -> JSONResponse:
        """GET /api/orch/nodes — list all registered nodes.

        services field semantics:
          - omitted (key absent): node hasn't reported services yet (pre-handshake
            or stale client without get_services_info callable wired)
          - [] (empty list): node has no services configured
          - [...]: list of service info dicts
        Distinguishing None vs [] lets the dashboard show "no services configured"
        for the empty case without conflating it with "information missing".

        Screen fields (#1896): serving (per repo, the last successful deploy's
        target_head), poll_interval and repo_fetches (latest hello/heartbeat of
        a connected node, else null), self_update_deploying/self_update_deploy_id.
        """
        nodes = await store.get_nodes()
        served = await store.get_served_commits()
        self_updates = await store.get_deploying_self_updates()
        for node in nodes:
            connected_node = hub.registry.get_node(node["node_id"])
            node["connected"] = 1 if connected_node is not None else 0
            if connected_node is not None and connected_node.services is not None:
                node["services"] = connected_node.services
            node["serving"] = served.get(node["node_id"], [])
            node["poll_interval"] = (
                connected_node.poll_interval if connected_node is not None else None
            )
            node["repo_fetches"] = (
                [fetch.model_dump() for fetch in connected_node.repos]
                if connected_node is not None and connected_node.repos is not None
                else None
            )
            self_update_deploy_id = self_updates.get(node["node_id"])
            node["self_update_deploying"] = self_update_deploy_id is not None
            node["self_update_deploy_id"] = self_update_deploy_id
        return JSONResponse({"nodes": nodes, "keyless": getattr(request.state, "key_scope", None) is None})

    async def get_history(request: Request) -> JSONResponse:
        """GET /api/orch/history — list deploy events, newest first.

        Default excludes auto-superseded entries (reject_reason starting with
        'superseded by ') so the dashboard history isn't drowned out by them.
        Pass ?include_superseded=1 to expose them for audit chains.
        """
        limit = int(request.query_params.get("limit", "50"))
        include_superseded = request.query_params.get("include_superseded") == "1"
        history = await store.get_deploy_history(
            limit=limit, include_superseded=include_superseded
        )
        return JSONResponse({"deploys": history})

    async def approve_deploy(request: Request) -> JSONResponse:
        """POST /api/orch/approve — approve a pending deploy.

        The coordinator either begins a normal attempt transaction or runs a
        retry preflight before beginning and sending the immutable approval.
        """
        body = await request.json()
        deploy_id = body.get("deploy_id")
        if not deploy_id:
            return JSONResponse({"error": "deploy_id is required"}, status_code=400)

        event = await store.get_deploy_event(deploy_id)
        if event is None:
            return JSONResponse(
                {"error": f"deploy {deploy_id} not found"}, status_code=404
            )

        if event["status"] != DeployStatus.PENDING.value:
            return JSONResponse(
                {"error": f"deploy is '{event['status']}', not pending"},
                status_code=409,
            )

        try:
            orchestrator_attempt_id = await _approve_one(
                event, request, body, "manual_single"
            )
            await hub.supersede_pending(
                event["node_id"], event["repo"], event["branch"]
            )
            return JSONResponse(
                {
                    "deploy_id": deploy_id,
                    "orchestrator_attempt_id": orchestrator_attempt_id,
                    "status": "deploying",
                }
            )
        except PlanRejected as exc:
            body: dict[str, Any] = {"error": str(exc), "deploy_id": deploy_id}
            if exc.blocking_self_update is not None:
                body["blocking_self_update"] = exc.blocking_self_update
            if exc.details is not None:
                body.update(exc.details)
            return JSONResponse(body, status_code=exc.status_code)

    async def reject_deploy(request: Request) -> JSONResponse:
        """POST /api/orch/reject — reject a pending deploy."""
        body = await request.json()
        deploy_id = body.get("deploy_id")
        if not deploy_id:
            return JSONResponse({"error": "deploy_id is required"}, status_code=400)

        event = await store.get_deploy_event(deploy_id)
        if event is None:
            return JSONResponse(
                {"error": f"deploy {deploy_id} not found"}, status_code=404
            )

        if event["status"] != DeployStatus.PENDING.value:
            return JSONResponse(
                {"error": f"deploy is '{event['status']}', not pending"},
                status_code=409,
            )

        reason = body.get("reason", "rejected by dashboard")
        if not await store.reject_deploy(deploy_id, reason):
            # 잠금 밖 확인 뒤에 승인이 먼저 시도를 열었다. 정의가 거절을 받지 않으면 위 확인과 같은 409를 낸다
            current = await store.get_deploy_event(deploy_id) or event
            return JSONResponse(
                {"error": f"deploy is '{current['status']}', not pending"},
                status_code=409,
            )
        await hub.history.append(actor_for(request), "reject", deploy_id, "rejected",
                                 node_id=event["node_id"], body=body)
        if event["is_self_update"]:
            postponed_until = datetime.now(timezone.utc) + timedelta(
                seconds=hub.self_update_postpone_sec
            )
            await store.set_deploy_postponed_until(
                deploy_id, postponed_until.isoformat()
            )
        await hub.deploy_coordinator.resolve_terminal_canonicals(
            {deploy_id}, message="deploy was rejected during preflight"
        )

        # Send rejection to node
        msg = DeployReject(deploy_id=deploy_id, reason=reason)
        await hub.send_to_node(event["node_id"], msg)

        await hub.broadcast_to_dashboards(
            {
                "type": "status_change",
                "deploy_id": deploy_id,
                "status": DeployStatus.REJECTED.value,
                "node_id": event["node_id"],
            }
        )

        return JSONResponse({"deploy_id": deploy_id, "status": "rejected"})

    async def approve_all(request: Request) -> JSONResponse:
        """POST /api/orch/approve-all — approve all pending deploys.

        Within each (node, repo, branch) group, only the latest canonical
        is approved; the others are auto-superseded so that a stale older
        deploy does not run after a newer one. Response includes ``superseded``
        list when any auto-supersede occurred.

        If no pending deploys: returns
        {approved: [], failed: [], message: "no pending deploys"}.
        """
        body = await request.json() if await request.body() else {}
        pending = await store.get_pending_deploys()

        if not pending:
            return JSONResponse(
                {
                    "approved": [],
                    "failed": [],
                    "message": "no pending deploys",
                }
            )

        # Group by (node, repo, branch). `pending` is ordered by canonical
        # detected_at, then insertion time, so the first occurrence is latest. Older
        # entries in the same group are auto-superseded via the single
        # source of truth (hub.supersede_pending) — keeps the reject_reason
        # format ("superseded by <id>") and broadcast payload identical to
        # the generation-time supersede path. See atom 260519.01.
        seen_groups: set[tuple[str, str, str]] = set()
        to_approve: list[dict[str, Any]] = []
        for ev in pending:
            key = (ev["node_id"], ev["repo"], ev["branch"])
            if key in seen_groups:
                # Older deploy in the same branch — handled below by
                # supersede_pending chooses the transaction-time latest row.
                continue
            seen_groups.add(key)
            to_approve.append(ev)

        # Supersede older PENDINGs in each group through the canonical hub
        # method. Defensive: by this point generation-time supersede should
        # have already covered most cases, but a stale row that slipped in
        # before the upgrade still gets cleaned up.
        auto_superseded: list[str] = []
        for ev in to_approve:
            superseded = await hub.supersede_pending(
                ev["node_id"], ev["repo"], ev["branch"]
            )
            auto_superseded.extend(superseded)
            for old_id in superseded:
                await hub.history.append(actor_for(request), "approve_all", old_id,
                                         "superseded", node_id=ev["node_id"], body=body)

        approved: list[str] = []
        failed: list[dict[str, Any]] = []
        needs_inspection: list[dict[str, Any]] = []

        for event in to_approve:
            deploy_id = event["deploy_id"]
            if await store.attempts.inspection_required(deploy_id):
                # 실패 잠금이 선 요청은 일괄 승인에서 건너뛴다.
                await hub.history.append(actor_for(request), "approve_all", deploy_id,
                                         "skipped", node_id=event["node_id"], body=body)
                needs_inspection.append(
                    {"deploy_id": deploy_id, "reason": INSPECTION_REQUIRED_TEXT}
                )
                continue

            try:
                await _approve_one(event, request, body, "manual_batch")
                approved.append(deploy_id)
            except (PlanRejected, ValueError) as exc:
                item: dict[str, Any] = {
                    "deploy_id": deploy_id,
                    "reason": str(exc),
                }
                blocking = getattr(exc, "blocking_self_update", None)
                if blocking is not None:
                    item["blocking_self_update"] = blocking
                failed.append(item)

        response: dict[str, Any] = {"approved": approved, "failed": failed}
        if auto_superseded:
            response["superseded"] = auto_superseded
        if needs_inspection:
            response["needs_inspection"] = needs_inspection
        return JSONResponse(response)

    async def service_command(request: Request) -> JSONResponse:
        """POST /api/orch/service-command — send lifecycle command to a node."""
        body = await request.json()
        node_id = body.get("node_id")
        service_name = body.get("service_name") or ""
        action = body.get("action")
        payload = body.get("payload")

        if not all([node_id, action]):
            return JSONResponse(
                {"error": "node_id and action required"}, status_code=400
            )
        if action not in SERVICE_COMMAND_ACTIONS:
            return JSONResponse(
                {
                    "error": (
                        "action must be one of "
                        f"{', '.join(sorted(SERVICE_COMMAND_ACTIONS))}"
                    )
                },
                status_code=400,
            )
        if payload is not None and not isinstance(payload, dict):
            return JSONResponse({"error": "payload must be an object"}, status_code=400)

        payload = payload or {}
        command_target = service_name

        if action in SERVICE_SCOPED_COMMANDS and not service_name:
            return JSONResponse(
                {"error": f"service_name is required for action '{action}'"},
                status_code=400,
            )
        if action == "reload-config":
            command_target = service_name or "config"
            service_name = command_target
        elif action == "register-service":
            command_target = service_name or payload.get("name", "")
            if not command_target:
                return JSONResponse(
                    {"error": "service_name or payload.name is required"},
                    status_code=400,
                )
            if payload.get("service_config", payload.get("config")) is None:
                return JSONResponse(
                    {"error": "payload.service_config is required"},
                    status_code=400,
                )
            service_name = command_target
        elif action == "register-repo":
            command_target = service_name or payload.get("name", "")
            if not command_target:
                return JSONResponse(
                    {"error": "service_name or payload.name is required"},
                    status_code=400,
                )
            if payload.get("repo_config", payload.get("config")) is None:
                return JSONResponse(
                    {"error": "payload.repo_config is required"},
                    status_code=400,
                )
            service_name = command_target

        command_id = f"{node_id}:{command_target}:{action}:{int(time.time())}"
        msg = ServiceCommand(
            command_id=command_id,
            service_name=service_name,
            action=action,
            payload=payload or None,
        )
        sent = await hub.send_to_node(node_id, msg)

        if not sent:
            return JSONResponse({"error": "node not connected"}, status_code=503)

        # Track in-flight command for timeout/disconnect handling.
        await hub.register_pending_command(command_id, node_id, command_target, action)
        await hub.history.append(actor_for(request), "service_command", command_target,
                                 "sent", node_id=node_id, body=body, detail=action)

        return JSONResponse({"command_id": command_id, "status": "sent"})

    return [
        Route("/api/orch/pending", get_pending, methods=["GET"]),
        Route("/api/orch/nodes", get_nodes, methods=["GET"]),
        Route("/api/orch/records", get_records, methods=["GET"]),
        Route("/api/orch/history", get_history, methods=["GET"]),
        Route("/api/orch/approve", approve_deploy, methods=["POST"]),
        Route("/api/orch/reject", reject_deploy, methods=["POST"]),
        Route("/api/orch/approve-all", approve_all, methods=["POST"]),
        Route("/api/orch/service-command", service_command, methods=["POST"]),
    ]
