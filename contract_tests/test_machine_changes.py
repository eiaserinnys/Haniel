import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from haniel.config.model import SlackBotConfig
from haniel.core.machine_changes import MachineChanges, record
from haniel.core.service_lifecycle import PullOutcome
from haniel.dashboard import setup_dashboard
from haniel.integrations.mcp_server import HanielMcpServer
from haniel.integrations.slack_bot import SlackBot


async def test_local_restart(dashboard, http, nodes):
    client = nodes.start(approval_handler=lambda *_: None)
    await dashboard.wait_for(lambda e: e["type"] == "node_connected")
    runner = SimpleNamespace(
        _orch_client=client,
        get_status=lambda: {"services": {"web": {}}},
        restart_service=lambda name: None,
    )
    await HanielMcpServer(runner).call_tool("haniel_restart", {"service": "web"})
    for attempt in range(2):
        async with asyncio.timeout(10):
            while True:
                rows = (await http.get("/api/orch/records")).json()["records"]
                if rows and not await asyncio.wrap_future(client.changes.pending()):
                    break
                await asyncio.sleep(0.05)
        (row,) = rows
        assert (row["actor_name"], row["action"], row["target"], row["outcome"]) == (
            "Local page",
            "restart",
            "web",
            "ok",
        )
        if not attempt:
            await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(client._ws.close(), client._loop)
            )
            await dashboard.wait_for(lambda e: e["type"] == "node_connected")


def machine(tmp_path):
    return SimpleNamespace(
        _orch_client=SimpleNamespace(changes=MachineChanges(tmp_path)),
        get_status=lambda: {"services": {"web": {}}, "repos": {"repo": {}}},
        restart_service=Mock(),
        config_path=tmp_path / "haniel.yaml",
    )


def test_page(tmp_path):
    runner = machine(tmp_path)
    history = runner._orch_client.changes
    routes, middleware, _ = setup_dashboard(runner, token="page-secret", strict=True)
    with TestClient(Starlette(routes=routes, middleware=middleware)) as http:
        for headers in [{}, {"Authorization": "Bearer wrong-secret"}]:
            assert http.get("/api/status", headers=headers).status_code in (401, 403)
        assert http.post("/mcp").status_code == 401
        with (
            pytest.raises(WebSocketDisconnect),
            http.websocket_connect("/ws?token=wrong-secret"),
        ):
            pass
        http.headers["Authorization"] = "Bearer page-secret"
        assert http.get("/api/status").status_code == 200
        assert http.post("/api/services/web/restart").status_code == 200
        for action in ("start", "stop", "restart", "enable", "disable", "reload"):
            assert http.post(f"/api/services/missing/{action}").status_code >= 400
        for path in (
            "repos/missing/pull",
            "self/restart",
            "self-update/approve",
            "reload",
        ):
            assert http.post("/api/" + path).status_code >= 400
        for kind in ["services", "repos"]:
            for method in ["post", "put", "delete"]:
                path = "/api/config/" + kind + ("" if method == "post" else "/web")
                http.request(
                    method,
                    path,
                    json={"name": "web", "config": {"token": "setting-secret"}},
                )
        http.post("/api/config/services/register", json={"name": "web"})
    rows = history.pending().result()
    assert [(r["detail"], r["outcome"]) for r in rows[:3]] == [
        (s, "refused") for s in ("/api", "/mcp", "/ws")
    ]
    assert [r["action"] for r in rows[3:]] == [
        "restart",
        "start",
        "stop",
        "restart",
        "enable",
        "disable",
        "reload",
        "pull",
        "restart",
        "update",
        "reload",
        "post_service",
        "put_service",
        "delete_service",
        "post_repo",
        "put_repo",
        "delete_repo",
        "register_service",
    ]
    assert rows[3]["outcome"] == "ok"
    assert all(r["actor_name"] == "Local page" for r in rows)
    assert all(r["outcome"] == "failed" for r in rows[4:11])
    assert "secret" not in history.path.read_text()
    assert "404" in rows[4]["detail"]


async def test_mcp_registration_and_repo_targets(tmp_path):
    runner = machine(tmp_path)
    runner.trigger_pull = Mock(return_value=PullOutcome.PULLED)
    server = HanielMcpServer(runner)
    with (
        patch("haniel.integrations.mcp_server.register_service", return_value={}),
        patch("haniel.integrations.mcp_server.create_repo_config"),
        patch("haniel.integrations.mcp_server.update_repo_config"),
        patch("haniel.integrations.mcp_server.delete_repo_config"),
    ):
        await server.call_tool(
            "haniel_register_service",
            {"name": "web", "repo": "repo", "service_config": {}},
        )
        await server.call_tool("haniel_pull", {"repo": "repo"})
        await server.call_tool(
            "haniel_create_repo_config", {"name": "repo", "config": {}}
        )
        await server.call_tool(
            "haniel_update_repo_config", {"repo": "repo", "config": {}}
        )
        await server.call_tool("haniel_delete_repo_config", {"repo": "repo"})

    rows = runner._orch_client.changes.pending().result()
    assert [(row["action"], row["target"]) for row in rows] == [
        ("register_service", "web"),
        ("pull", "repo"),
        ("create_repo_config", "repo"),
        ("update_repo_config", "repo"),
        ("delete_repo_config", "repo"),
    ]


async def test_tools(tmp_path):
    runner = machine(tmp_path)
    server = HanielMcpServer(runner)
    actions = "start stop restart enable disable reload pull update register_service reset_circuit reload_service update_service_config create_service_config delete_service_config update_repo_config create_repo_config delete_repo_config".split()
    server._dispatch_tool = AsyncMock(return_value="ok")
    for action in actions + ["read_logs", "check_updates"]:
        await server.call_tool(
            "haniel_" + action, {"name": "web", "config": {"key": "secret"}}
        )
    server._dispatch_tool.side_effect = ValueError("secret")
    with pytest.raises(ValueError):
        await server.call_tool("haniel_restart", {"service": "web"})
    rows = runner._orch_client.changes.pending().result()
    assert [(r["actor_name"], r["action"], r["outcome"]) for r in rows] == [
        ("Local page", a, "ok") for a in actions
    ] + [("Local page", "restart", "failed")]
    assert "secret" not in str(rows)
    assert "ValueError" in rows[-1]["detail"]


def test_slack(tmp_path):
    runner = machine(tmp_path)
    runner.trigger_pull = Mock()
    runner.approve_self_update = Mock()
    handlers = {}

    def register(key):
        return lambda fn: handlers.setdefault(getattr(key, "pattern", key), fn)

    with (
        patch("haniel.integrations.slack_bot.App") as app,
        patch("haniel.integrations.slack_bot.SocketModeHandler"),
    ):
        app.return_value.action.side_effect = register
        app.return_value.event.side_effect = register
        SlackBot(
            SlackBotConfig(bot_token="test", app_token="test", notify_user="U1"),
            runner.trigger_pull,
            runner,
        )

    def immediate(target, args=(), **kwargs):
        return SimpleNamespace(start=lambda: target(*args))

    with patch(
        "haniel.integrations.slack_bot.threading", SimpleNamespace(Thread=immediate)
    ):
        for uid in ["U1", "U2"]:
            body = {
                "user": {"id": uid, "username": "Lee"},
                "actions": [
                    {"selected_option": {"value": "restart:web"}, "value": "pull:repo"}
                ],
            }
            handlers["approve_update"](Mock(), body, {"value": "repo"}, Mock())
            handlers["^svc_menu_"](Mock(), body, Mock(), Mock())
            for value in ["pull:repo", "update:haniel"]:
                body["actions"][0]["value"] = value
                handlers["^update_repo_"](Mock(), body, Mock(), Mock())
    rows = runner._orch_client.changes.pending().result()
    assert [
        (r["actor_id"], r["actor_name"], r["action"], r["outcome"]) for r in rows
    ] == [
        (uid, "Lee", a, outcome)
        for uid, outcome in [("U1", "ok"), ("U2", "refused")]
        for a in ["approve", "restart", "pull", "update"]
    ]

    from haniel.core.runner import ServiceRunner

    runner._start_service = Mock(return_value=False)
    runner.start_service = ServiceRunner.start_service.__get__(runner)
    body["user"]["id"] = "U1"
    body["actions"][0]["selected_option"]["value"] = "start:web"
    handlers["^svc_menu_"](Mock(), body, Mock(), Mock())
    failed = runner._orch_client.changes.pending().result()[-1]
    assert (failed["action"], failed["outcome"]) == ("start", "failed")
    assert "start" in failed["detail"]


async def test_offline(tmp_path):
    runner = machine(tmp_path)
    record(runner, "/api", "restart", "web")
    (first,) = runner._orch_client.changes.pending().result()
    changes = MachineChanges(tmp_path)
    assert changes.pending().result() == [first]
    sent = asyncio.Queue()
    socket = SimpleNamespace(send=sent.put)
    for _ in range(2):
        task = asyncio.create_task(changes.deliver(socket, "node"))
        assert json.loads(await asyncio.wait_for(sent.get(), 2))["records"] == [first]
        await socket.send("heartbeat")
        assert await sent.get() == "heartbeat"
        changes.ack(["other"])
        assert changes.pending().result() == [first]
        await asyncio.sleep(0.02)
        assert sent.empty()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    changes.ack([first["entry_id"]])
    assert changes.pending().result() == []
    assert MachineChanges(tmp_path).pending().result() == []


def test_cap_and_damage(tmp_path):
    runner = machine(tmp_path)
    history = runner._orch_client.changes
    history.path.parent.mkdir()
    history.path.write_text("bad")
    record(runner, "/api", "restart", "web")
    (row,) = history.pending().result()
    assert list(history.path.parent.glob("*.bad"))
    history.path.write_text(
        json.dumps(
            dict(records=[dict(row, entry_id=str(i)) for i in range(5000)], refused={})
        )
    )
    runner = machine(tmp_path)
    record(runner, "/api", "stop", "web")
    rows = runner._orch_client.changes.pending().result()
    assert (
        len(rows) == 5000
        and rows[0]["entry_id"] == "1"
        and rows[-1]["action"] == "stop"
    )


async def test_io_failure(tmp_path):
    runner = machine(tmp_path)
    changes = runner._orch_client.changes
    changes.path.parent.touch()
    server = HanielMcpServer(runner)
    assert "Success" in await server.call_tool("haniel_restart", {"service": "web"})
    changes.worker.submit(lambda: None).result()
    runner.restart_service.assert_called_once_with("web")
    del runner._orch_client
    assert "Success" in await server.call_tool("haniel_restart", {"service": "web"})


async def test_failed_send_and_hub_command(dashboard, nodes):
    handler = Mock(return_value={"ok": True})
    client = nodes.start(
        approval_handler=lambda *_: None, service_command_handler=handler
    )
    await dashboard.wait_for(lambda e: e["type"] == "node_connected")
    loop = client._loop

    async def command():
        await client._handle_service_command(
            dict(
                type="service_command",
                command_id="cmd",
                service_name="web",
                action="restart",
            )
        )

    await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(command(), loop))
    handler.assert_called_once()
    assert not client.changes.pending().result()
    real_send = client._ws.send
    attempted = asyncio.Event()
    here = asyncio.get_running_loop()

    async def failing_send(raw):
        if json.loads(raw)["type"] == "change_records":
            here.call_soon_threadsafe(attempted.set)
            raise OSError
        await real_send(raw)

    runner = SimpleNamespace(
        _orch_client=client, request_restart=Mock(return_value="accepted")
    )
    with patch.object(client._ws, "send", failing_send):
        assert "accepted" in await HanielMcpServer(runner).call_tool(
            "haniel_restart", {"service": "haniel"}
        )
        await asyncio.wait_for(attempted.wait(), 2)
        await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(client._send_heartbeat(), loop)
        )
    (row,) = client.changes.pending().result()
    assert row["target"] == "haniel" and row["outcome"] == "ok"


@pytest.mark.parametrize("source", ["/mcp", "/api", "Slack"])
async def test_shutdown_saves_before_signal_and_slow_notification(tmp_path, source):
    from threading import Event, RLock
    from haniel.core.runner import ServiceRunner

    runner = machine(tmp_path)
    history = runner._orch_client.changes
    runner._state_lock = RLock()
    runner._state = SimpleNamespace(self_update_pending=True)
    runner._self_repo = "repo"
    runner._stop_event = Event()
    runner.is_running = True
    runner._snapshot_config_state = Mock(
        return_value=SimpleNamespace(self_repo="repo", config=Mock())
    )
    runner._snapshot_repo_runtime = Mock()
    runner._self_update_prestager = Mock()
    runner._prepare_self_update_shutdown = Mock()
    runner._clear_self_update_pending_state = Mock()
    runner._ws_handler = None
    runner.approve_self_update = ServiceRunner.approve_self_update.__get__(runner)
    ready = Mock()
    observed = []

    def observe():
        observed.append(
            json.loads(history.path.read_text())["records"]
            if history.path.exists()
            else []
        )

    ready.set.side_effect = observe
    runner._arm_self_update_transition = Mock(return_value=(ready, Event(), Mock()))
    entered, release = Event(), Event()

    def slow():
        entered.set()
        release.wait(3)

    runner._notify_self_update_approved = slow
    server = HanielMcpServer(runner)

    async def issue(action):
        if source == "/mcp":
            await server.call_tool("haniel_" + action, {"service": "haniel"})
        elif source == "/api":
            routes, middleware, _ = setup_dashboard(runner)

            def post():
                with TestClient(
                    Starlette(routes=routes, middleware=middleware)
                ) as http:
                    response = http.post(
                        "/api/self-update/approve"
                        if action == "update"
                        else "/api/self/restart"
                    )
                    assert response.status_code == 200

            await asyncio.to_thread(post)
        else:
            bot = object.__new__(SlackBot)
            bot._app_home_controller = runner
            callback = (
                runner.approve_self_update
                if action == "update"
                else runner.request_restart
            )
            await asyncio.to_thread(
                bot._tracked(callback, {"user": {"id": "U1"}}, action, "haniel")
            )

    task = asyncio.create_task(issue("update"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        assert [r["action"] for r in observed[0]] == ["update"]
        assert observed[0][0]["detail"] == source
    finally:
        release.set()
        await task
    runner._restart_requested = Mock()
    runner._restart_requested.set.side_effect = observe
    runner.stop = Mock()
    runner.request_restart = ServiceRunner.request_restart.__get__(runner)
    await issue("restart")
    assert [r["action"] for r in observed[1]] == ["update", "restart"]
    assert history.pending().result() == observed[1]
    if source != "/mcp":
        return
    stalled = Event()
    history.worker.submit(stalled.wait, 3)
    try:
        await asyncio.wait_for(
            server.call_tool("haniel_restart", {"service": "haniel"}), 1
        )
    finally:
        stalled.set()
    assert runner.stop.call_count == 2
