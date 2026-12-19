"""WebSocket hub — routes messages between nodes and dashboards."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from .deploy_attempt_coordinator import DeployAttemptCoordinator
from .event_store import EventStore
from .hub_canonicals import HubCanonicalFlows
from .hub_commands import HubServiceCommands, PendingCommand  # noqa: F401 (재노출)
from .inspection_notice_sender import InspectionNoticeSender
from .node_disconnect_workflow import NodeDisconnectWorkflow
from .node_registry import NodeRegistry
from .push import NullPushService, PushService
from .change_history import AUTOMATIC, READ, UNKNOWN, Actor, ChangeHistory
from .protocol import (
    ChangeRecords,
    ChangeRecordsAck,
    ChangeNotification,
    DeployAttemptReceived,
    DeployAttemptTerminal,
    DeployPlanProposal,
    DeployProgress,
    DeployResult,
    ManifestRecoveryEvidence,
    NodeDeployReport,
    NodeHello,
    NodeStatus,
    OrchestratorMessage,
    RepoReconciliation,
    ServiceCommandResult,
    parse_node_message,
)
from .reconciliation import RepoReconciler

logger = logging.getLogger(__name__)

# 하트비트 확인 주기. 끊김 판정과 노드 없음 훑기가 이 주기로 돈다
_HEARTBEAT_INTERVAL_SEC = 30.0
# 노드 없음 훑기 간격(기동 직후 한 번은 그와 별개로 돈다)
_ABSENT_SWEEP_INTERVAL_SEC = 3600.0


class WebSocketHub(HubCanonicalFlows, HubServiceCommands):
    """Central hub managing node and dashboard WebSocket connections."""

    def __init__(
        self,
        registry: NodeRegistry,
        store: EventStore,
        token: str,
        push_service: PushService | None = None,
        auth_bearer_token: str = "",
        command_timeout_sec: float = 30.0,
        deploy_timeout_sec: float = 300.0,
        self_update_postpone_sec: float = 21600.0,
        pending_node_absent_sec: float = 1209600.0,
        inspection_notice_sender: InspectionNoticeSender | None = None,
        history: ChangeHistory | None = None,
        auth_read_token: str = "",
    ) -> None:
        self._registry = registry
        self._store = store
        self.history = history or ChangeHistory(store, secrets=(token, auth_bearer_token))
        self._token = token
        self.machine_lock = asyncio.Lock()
        self._push: PushService = push_service or NullPushService()
        self._auth_bearer_token = auth_bearer_token
        self._auth_read_token = auth_read_token
        self._pending_node_absent_sec = pending_node_absent_sec
        self._inspection_notice_sender = inspection_notice_sender
        self._dashboard_connections: set[WebSocket] = set()
        self._heartbeat_task: asyncio.Task | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        # In-flight service commands: command_id → PendingCommand.
        # Single source of truth for command tracking — pop transfers ownership for race-safety.
        # Assumes a single asyncio event loop (no cross-thread access). For multi-loop/thread
        # deployments, an asyncio.Lock would be required.
        self._command_timeout_sec = command_timeout_sec
        self._pending_commands: dict[str, PendingCommand] = {}
        self._deploy_timeout_sec = deploy_timeout_sec
        self._self_update_postpone_sec = self_update_postpone_sec
        self._repo_reconciler = RepoReconciler(store, self.broadcast_to_dashboards)
        self.deploy_coordinator = DeployAttemptCoordinator(
            store,
            self.send_to_node_generation,
            lambda event: self.broadcast_to_dashboards(event),
            self._registry.has_connection_identity,
            probe_timeout_sec=min(deploy_timeout_sec, 30.0),
            attempt_timeout_sec=deploy_timeout_sec,
            terminal_callback=self._on_deploy_terminal,
            node_protocol=self._registry.deploy_protocol,
            history=self.history,
        )
        self._disconnects = NodeDisconnectWorkflow(
            self._registry,
            self.deploy_coordinator,
            self._on_current_node_disconnect,
        )

    @property
    def registry(self) -> NodeRegistry:
        """Public accessor for the node registry."""
        return self._registry

    @property
    def self_update_postpone_sec(self) -> float:
        """How long a rejected self-update stays postponed before revival."""
        return self._self_update_postpone_sec

    def _verify_dashboard_token(self, token: str | None) -> bool:
        """Verify dashboard WebSocket token. Empty auth_bearer_token = auth disabled."""
        if not self._auth_bearer_token:
            return True  # auth disabled — backward compat for tests
        if not token:
            return False
        return hmac.compare_digest(token.encode(), self._auth_bearer_token.encode())

    async def handle_node_ws(self, websocket: WebSocket) -> None:
        """Handle a node WebSocket connection lifecycle."""
        await websocket.accept()

        # 1. First message must be NodeHello with valid token
        try:
            raw = await websocket.receive_text()
            msg = parse_node_message(raw)
        except Exception:
            logger.warning("Node WS: invalid first message")
            await self.history.append(UNKNOWN, "join", "/ws/node", "refused")
            await websocket.close(code=4001, reason="invalid hello")
            return

        if not isinstance(msg, NodeHello):
            await self.history.append(UNKNOWN, "join", "/ws/node", "refused")
            await websocket.close(code=4001, reason="expected node_hello")
            return

        authenticated = False
        refused_node = None
        async with self.machine_lock:
            if await self._store.machine_keys.authenticate(msg.node_id, msg.token, self._token):
                authenticated = True
                # 2. Register node
                node_id = msg.node_id
                previous = self._registry.get_node(node_id)
                connection_lease = await self.deploy_coordinator.register_connection(
                    node_id,
                    activate=lambda lease: self._registry.register(
                        websocket,
                        msg,
                        lease.generation,
                        lease.connection_token,
                    ),
                )
            elif await self._store.machine_keys.is_known(msg.node_id):
                refused_node = msg.node_id

        if not authenticated:
            await self.history.append(
                UNKNOWN,
                "join",
                "/ws/node",
                "refused",
                node_id=refused_node,
                machine_key=msg.token,
            )
            await websocket.close(code=4001, reason="auth failed")
            return
        if previous is not None and previous.websocket is not websocket:
            try:
                await previous.websocket.close(code=4000, reason="node reconnected")
            except Exception as e:
                logger.debug(
                    "Failed to close replaced node %s websocket: %s", node_id, e
                )

        # 2b. hello 대조: 메시지 고리에 들어가기 전에 이 노드의 판 1 시도를 쥔 시도 목록과 견준다(wire-v1 1절, 7항)
        await self.deploy_coordinator.reconcile_hello(
            node_id, msg.deploy_protocol, msg.held_attempts
        )

        # 3. Broadcast node_connected
        await self.broadcast_to_dashboards(
            {"type": "node_connected", "node_id": node_id, "hostname": msg.hostname}
        )
        await self.cleanup_pending_for_renamed_nodes()

        # 4. Message loop
        try:
            while True:
                raw = await websocket.receive_text()
                if not self._registry.is_current_connection(
                    node_id,
                    websocket,
                    connection_lease.generation,
                    connection_lease.connection_token,
                ):
                    logger.debug(
                        "Ignoring message from stale node connection: %s", node_id
                    )
                    break
                try:
                    incoming = parse_node_message(raw)
                except Exception as exc:
                    # Validation errors may contain a token. Log only the category.
                    reason = "Unknown message type" if str(exc).startswith("Unknown message type:") else "invalid message"
                    logger.warning("Node %s: %s", node_id, reason)
                    continue

                if isinstance(incoming, DeployAttemptTerminal):
                    attempt = await self._store.attempts.get_attempt(incoming.orchestrator_attempt_id)
                    reported = attempt["node_id"] if attempt else None
                else:
                    reported = incoming.node_id
                if reported != node_id:
                    logger.warning(
                        "Ignoring %s with connection identity mismatch: connected=%s reported=%s attempt=%s",
                        incoming.type, node_id, reported, getattr(incoming, "orchestrator_attempt_id", None),
                    )
                    continue

                if isinstance(incoming, ChangeRecords):
                    ids = []
                    for row in incoming.records:
                        saved = await self.history.append(
                            Actor(row.actor_kind, row.actor_name, row.actor_id),
                            row.action, row.target, row.outcome, detail=row.detail,
                            node_id=node_id, entry_id=row.entry_id, at=row.at,
                            machine_key=msg.token,
                        )
                        if saved:
                            ids.append(row.entry_id)
                    await websocket.send_text(ChangeRecordsAck(entry_ids=ids).model_dump_json())
                elif isinstance(incoming, ChangeNotification):
                    await self._handle_change_notification(incoming)
                elif isinstance(incoming, NodeStatus):
                    await self._registry.heartbeat(
                        incoming.node_id,
                        services=incoming.services,
                        websocket=websocket,
                        repos=incoming.repos,
                        poll_interval=incoming.poll_interval,
                    )
                elif isinstance(incoming, DeployResult):
                    await self._handle_deploy_result(incoming)
                elif isinstance(incoming, NodeDeployReport):
                    if incoming.node_id != node_id:
                        logger.warning(
                            "Ignoring node deploy report with connection identity "
                            "mismatch: connected=%s reported=%s",
                            node_id,
                            incoming.node_id,
                        )
                        continue
                    try:
                        await self._handle_node_deploy_report(incoming)
                        if incoming.trigger == "startup" and incoming.phase != "started":
                            await self.history.append(
                                AUTOMATIC, "startup", incoming.deploy_id, incoming.phase,
                                node_id=node_id, entry_id="startup:" + incoming.node_attempt_id,
                                machine_key=msg.token,
                            )
                    except Exception as e:
                        logger.warning(
                            "Ignoring failed node deploy report: "
                            "node=%s node_attempt_id=%s error=%s",
                            node_id,
                            incoming.node_attempt_id,
                            e,
                        )
                        continue
                elif isinstance(incoming, DeployProgress):
                    await self.deploy_coordinator.handle_progress(incoming)
                elif isinstance(incoming, DeployAttemptReceived):
                    await self.deploy_coordinator.handle_received(incoming)
                elif isinstance(incoming, RepoReconciliation):
                    if incoming.phase == "observed":
                        await self._repo_reconciler.handle(incoming)
                    elif incoming.phase == "attempt_started":
                        await self.deploy_coordinator.handle_auto_request(incoming)
                    elif incoming.phase == "settled":
                        await self.deploy_coordinator.handle_settled(incoming)
                elif isinstance(incoming, DeployPlanProposal):
                    await self.deploy_coordinator.handle_proposal(
                        incoming,
                        connection_token=connection_lease.connection_token,
                    )
                elif isinstance(incoming, ManifestRecoveryEvidence):
                    await self.deploy_coordinator.handle_evidence(incoming)
                elif isinstance(incoming, DeployAttemptTerminal):
                    await self.deploy_coordinator.handle_terminal(incoming)
                elif isinstance(incoming, ServiceCommandResult):
                    await self._handle_service_command_result(incoming)

        except WebSocketDisconnect:
            pass
        finally:
            # 5. Cleanup on disconnect
            await self._disconnect_node(
                node_id,
                reason="ws_closed",
                error="node disconnected",
                close_ws=False,
                websocket=websocket,
                expected_generation=connection_lease.generation,
                expected_connection_token=connection_lease.connection_token,
            )

    async def handle_dashboard_ws(self, websocket: WebSocket) -> None:
        """Handle a dashboard WebSocket connection with optional token auth."""
        token = websocket.query_params.get("token")
        if not self._verify_dashboard_token(token):
            read_key = token and hmac.compare_digest(token.encode(), self._auth_read_token.encode())
            await self.history.append(READ if read_key else UNKNOWN, "dashboard", "/ws/dashboard", "refused")
            await websocket.close(code=4001, reason="auth failed")
            return

        await websocket.accept()
        self._dashboard_connections.add(websocket)
        logger.info(f"Dashboard connected ({len(self._dashboard_connections)} total)")

        try:
            while True:
                # Keep-alive: just wait for client messages (ping/pong handled by framework)
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            self._dashboard_connections.discard(websocket)
            logger.info(
                f"Dashboard disconnected ({len(self._dashboard_connections)} total)"
            )

    async def broadcast_to_dashboards(self, event: dict[str, Any]) -> None:
        """Send event to all connected dashboards. Individual failures are logged and ignored."""
        if not self._dashboard_connections:
            return

        payload = json.dumps(event)
        disconnected: list[WebSocket] = []

        for ws in self._dashboard_connections:
            try:
                await ws.send_text(payload)
            except Exception as e:
                logger.warning(f"Dashboard broadcast failed: {e}")
                disconnected.append(ws)

        for ws in disconnected:
            self._dashboard_connections.discard(ws)

    async def send_to_node(self, node_id: str, message: OrchestratorMessage) -> bool:
        """Send a message to a specific node. Returns False if node not connected."""
        node = self._registry.get_node(node_id)
        if node is None:
            return False
        try:
            await node.websocket.send_text(message.model_dump_json())
            return True
        except Exception as e:
            logger.warning(f"Failed to send to node {node_id}: {e}")
            await self._disconnect_node(
                node_id,
                reason="send_failed",
                error="node disconnected (send failed)",
                close_ws=True,
                websocket=node.websocket,
                expected_generation=node.connection_generation,
                expected_connection_token=node.connection_token,
            )
            return False

    async def send_to_node_generation(
        self, node_id: str, generation: str, message: OrchestratorMessage
    ) -> bool:
        """Send a deploy permit only through its coordinator-owned socket generation."""
        connection = self.deploy_coordinator.current_connection(node_id)
        if connection is None or connection.generation != generation:
            return False
        node = self._registry.get_node(node_id)
        if (
            node is None
            or node.connection_generation != generation
            or node.connection_token != connection.connection_token
        ):
            return False
        try:
            await node.websocket.send_text(message.model_dump_json())
            return True
        except Exception as exc:
            logger.warning("Failed generation-bound send to node %s: %s", node_id, exc)
            task = asyncio.create_task(
                self._disconnect_node(
                    node_id,
                    reason="send_failed",
                    error="node disconnected (generation-bound send failed)",
                    close_ws=True,
                    websocket=node.websocket,
                    expected_generation=generation,
                    expected_connection_token=connection.connection_token,
                )
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            return False

    async def _disconnect_node(
        self,
        node_id: str,
        *,
        reason: str,
        error: str,
        close_ws: bool,
        websocket: WebSocket,
        expected_generation: str,
        expected_connection_token: str,
    ) -> None:
        await self._disconnects.disconnect(
            node_id,
            reason=reason,
            error=error,
            close_ws=close_ws,
            websocket=websocket,
            expected_generation=expected_generation,
            expected_connection_token=expected_connection_token,
        )

    async def _on_current_node_disconnect(
        self, node_id: str, reason: str, error: str
    ) -> None:
        # 자기 갱신이 배포 중이면 곧 다시 붙는다. 화면이 장애 끊김과 가르게 그 deploy_id를 싣는다
        try:
            self_update_deploy_id = (
                await self._store.get_deploying_self_updates(node_id)
            ).get(node_id)
        except Exception as exc:
            logger.warning(
                "Self-update lookup failed on disconnect of node %s: %s", node_id, exc
            )
            self_update_deploy_id = None
        await self.broadcast_to_dashboards(
            {
                "type": "node_disconnected",
                "node_id": node_id,
                "reason": reason,
                "self_update_deploying": self_update_deploy_id is not None,
                "self_update_deploy_id": self_update_deploy_id,
            }
        )
        await self._cleanup_orphan_commands(node_id, error=error)

    async def _sweep_absent_node_requests(self) -> None:
        """기한 넘게 연결되지 않은 노드의 대기 요청을 내린다(어긋남 7).

        지금 연결된 노드의 요청은 내리지 않는다. 기준 시각은 nodes.last_seen이고, nodes 표에 없는 노드의 요청은
        그 요청의 created_at이다. 닫힘은 정의의 node_absent 사건으로만 일어난다.
        """
        absent_before = (
            datetime.now(timezone.utc) - timedelta(seconds=self._pending_node_absent_sec)
        ).isoformat()
        closed = await self._store.close_absent_node_requests(
            absent_before=absent_before,
            connected_node_ids={
                node.node_id for node in self._registry.get_connected_nodes()
            },
        )
        if not closed:
            return
        await self.deploy_coordinator.resolve_terminal_canonicals(
            {event["deploy_id"] for event in closed},
            message="request closed because its node stayed absent",
        )
        for event in closed:
            logger.info(
                "Closed absent-node request deploy_id=%s node_id=%s reason=%s",
                event["deploy_id"], event["node_id"], event["reject_reason"],
            )
            await self.broadcast_to_dashboards(
                {
                    "type": "status_change",
                    "deploy_id": event["deploy_id"],
                    "status": "rejected",
                    "node_id": event["node_id"],
                    "reject_reason": event["reject_reason"],
                }
            )

    async def _sweep_absent_node_requests_safely(self) -> None:
        """훑기 실패가 끊김 판정을 맡은 하트비트 작업을 멈추지 않게 한다(카드 #1260 검수)."""
        try:
            await self._sweep_absent_node_requests()
        except Exception:
            logger.exception("Absent node request sweep failed")

    async def _record_startup_inspection_notices_safely(self) -> None:
        """기동 보충 실패가 하트비트 작업과 알림 보내기를 멈추지 않게 한다."""
        try:
            await self._store.record_startup_inspection_notices()
        except Exception:
            logger.exception("Startup inspection notice backfill failed")

    async def start_heartbeat_checker(self) -> None:
        """Start periodic heartbeat check task (30s interval)."""
        # One explicit startup repair closes duplicate pending canonicals left by
        # pre-generation-time servers. Read APIs stay mutation-free.
        await self._store.supersede_stale_pending_deploys()
        await self.deploy_coordinator.restore_deadlines()
        # 기동 직후 한 번, 그 뒤 한 시간에 한 번 노드 없음 훑기(어긋남 7).
        # 훑기가 실패해도 끊김 판정은 계속 돌아야 한다
        await self._sweep_absent_node_requests_safely()
        # 훑기와 상태 보정이 끝난 뒤, 원장 줄이 없는 잠긴 열린 요청을 채운다. 그 뒤 보내기 루프를 켠다
        await self.history.sweep()
        await self._record_startup_inspection_notices_safely()
        if self._inspection_notice_sender is not None:
            self._inspection_notice_sender.start()

        async def _check_loop() -> None:
            next_absent_sweep = time.monotonic() + _ABSENT_SWEEP_INTERVAL_SEC
            while True:
                await asyncio.sleep(_HEARTBEAT_INTERVAL_SEC)
                stale_nodes = await self._registry.check_stale_connections()
                for node in stale_nodes:
                    await self._disconnect_node(
                        node.node_id,
                        reason="heartbeat_timeout",
                        error="node disconnected (heartbeat timeout)",
                        close_ws=False,
                        websocket=node.websocket,
                        expected_generation=node.connection_generation,
                        expected_connection_token=node.connection_token,
                    )
                if time.monotonic() >= next_absent_sweep:
                    # 실패해도 다음 시각을 한 시간 뒤로 민다. 30초마다 다시 시도하며 로그를 쏟지 않게 한다
                    next_absent_sweep = time.monotonic() + _ABSENT_SWEEP_INTERVAL_SEC
                    await self._sweep_absent_node_requests_safely()
                    await self.history.sweep()

        self._heartbeat_task = asyncio.create_task(_check_loop())

    async def shutdown(self) -> None:
        """Graceful shutdown: cancel pending timeouts, close all connections."""
        await self.deploy_coordinator.shutdown()
        # Cancel pending timeout tasks first; await for graceful unwind to avoid
        # RuntimeWarning: "coroutine was never awaited" on event-loop teardown.
        pending_tasks = [
            pending.timeout_task for pending in self._pending_commands.values()
        ]
        for t in pending_tasks:
            t.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._pending_commands.clear()

        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except asyncio.CancelledError:
                pass

        if self._inspection_notice_sender is not None:
            await self._inspection_notice_sender.stop()

        # Close all dashboard connections
        for ws in list(self._dashboard_connections):
            try:
                await ws.close(code=1001, reason="server shutdown")
            except Exception:
                pass
        self._dashboard_connections.clear()

        # Close all node connections
        for node in self._registry.get_connected_nodes():
            try:
                await node.websocket.close(code=1001, reason="server shutdown")
            except Exception:
                pass
