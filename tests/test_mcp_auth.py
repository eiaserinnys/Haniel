"""MCP authentication on the assembled server."""

from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from haniel.config import DashboardConfig, HanielConfig, McpConfig
from haniel.core.runner import ServiceRunner
from haniel.integrations.mcp_server import HanielMcpServer


@pytest.mark.parametrize("dashboard_enabled", [True, False])
async def test_mcp_bearer_auth(tmp_path, dashboard_enabled):
    config = HanielConfig(
        mcp=McpConfig(),
        dashboard=DashboardConfig(enabled=dashboard_enabled, token="${secret:MCP}"),
    )
    config._secret_values = {"MCP": "resolved-test-token"}
    runner = ServiceRunner(config, config_dir=tmp_path)
    with patch("uvicorn.Server") as server:
        server.return_value.serve = AsyncMock()
        await HanielMcpServer(runner).start()
        app = server.call_args.args[0].app

    with TestClient(app) as client:
        assert client.get("/mcp", follow_redirects=False).status_code == 401
        assert client.get("/mcp/extra").status_code == 401
        assert client.get("/mcpx").status_code != 401
        assert (
            client.get("/mcp", headers={"Authorization": "Basic wrong"}).status_code
            == 401
        )
        assert (
            client.get("/mcp", headers={"Authorization": "Bearer wrong"}).status_code
            == 403
        )
        assert client.get(
            "/mcp", headers={"Authorization": "Bearer resolved-test-token"}
        ).status_code not in (401, 403)

    for address in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        client = TestClient(app, client=(address, 50000))
        assert client.get("/mcp", follow_redirects=False).status_code not in (401, 403)
        if dashboard_enabled:
            assert client.get("/api/status").status_code == 401


async def test_mcp_without_token_passes_through(tmp_path):
    runner = ServiceRunner(HanielConfig(mcp=McpConfig()), config_dir=tmp_path)
    with patch("uvicorn.Server") as server:
        server.return_value.serve = AsyncMock()
        await HanielMcpServer(runner).start()
        app = server.call_args.args[0].app
    with TestClient(app) as client:
        assert client.get("/mcp").status_code not in (401, 403)


async def test_dashboard_has_no_chat_websocket(tmp_path):
    from starlette.websockets import WebSocketDisconnect

    runner = ServiceRunner(
        HanielConfig(mcp=McpConfig(), dashboard=DashboardConfig(enabled=True)),
        config_dir=tmp_path,
    )
    with patch("uvicorn.Server") as server:
        server.return_value.serve = AsyncMock()
        await HanielMcpServer(runner).start()
        app = server.call_args.args[0].app

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "init"
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/chat"):
                pass


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    "required,key",
    [
        (None, None),
        (None, "secret"),
        (True, None),
        (True, "secret"),
        (False, "secret"),
        (False, None),
    ],
)
async def test_machine_key(tmp_path, caplog, enabled, required, key):
    from starlette.websockets import WebSocketDisconnect
    from click.testing import CliRunner
    from haniel.cli import main
    import yaml

    dashboard = {"enabled": enabled}
    if required is not None:
        dashboard["require_key"] = required
    if key:
        dashboard["token"] = key
    data = {"mcp": {"enabled": True}, "dashboard": dashboard, "services": {}}
    path = tmp_path / "haniel.yaml"
    path.write_text(yaml.safe_dump(data))
    runner = ServiceRunner(HanielConfig(**data), config_dir=tmp_path)
    with patch("uvicorn.Server") as server:
        server.return_value.serve = AsyncMock()
        await HanielMcpServer(runner).start()
        app = server.call_args.args[0].app
    warning = "require_key: true" if key else "dashboard.token"
    status = CliRunner().invoke(main, ["status", str(path)])
    if required is None:
        assert warning in caplog.text
        assert warning in status.output
    if required is False:
        assert warning not in caplog.text and warning not in status.output
        if key:
            assert (
                "ignores dashboard.token"
                in CliRunner().invoke(main, ["validate", str(path)]).output
            )
    if required and not key:
        assert "dashboard.token" in caplog.text
    locked = required or (required is None and bool(key))
    for address in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "192.0.2.1"):
        client = TestClient(app, client=(address, 50000))
        for supplied in (True, False):
            headers = {"Authorization": "Bearer secret"} if supplied else {}
            denied = locked and not (key and supplied)
            mcp_denied = denied and (required or address == "192.0.2.1")
            code = client.get(
                "/mcp", headers=headers, follow_redirects=False
            ).status_code
            # The built dashboard serves its SPA at the bare path. Without it Starlette redirects.
            assert code in ((401,) if mcp_denied else (200, 307))
            if enabled:
                response = client.get("/api/status", headers=headers)
                assert response.status_code == (401 if denied else 200)
                if not denied:
                    assert bool(response.json().get("access_warning")) == (
                        required is None
                    )
            if not enabled or denied:
                with (
                    pytest.raises(WebSocketDisconnect),
                    client.websocket_connect("/ws?token=secret" if supplied else "/ws"),
                ):
                    pytest.fail("unexpected connection")
            else:
                with client.websocket_connect(
                    "/ws?token=secret" if supplied else "/ws"
                ) as ws:
                    assert ws.receive_json()["type"] == "init"
    assert caplog.text.count("Allowed local MCP") == int(required is None and bool(key))


async def test_strict_local_mcp_initialize(tmp_path):
    runner = ServiceRunner(
        HanielConfig(
            mcp=McpConfig(), dashboard=DashboardConfig(token="secret", require_key=True)
        ),
        config_dir=tmp_path,
    )
    with patch("uvicorn.Server") as server:
        server.return_value.serve = AsyncMock()
        await HanielMcpServer(runner).start()
        app = server.call_args.args[0].app
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        request = {
            "jsonrpc": "2.0",
            "method": "initialize",
            "id": 1,
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
        assert client.post("/mcp/", json=request).status_code == 401
        response = client.post(
            "/mcp/",
            json=request,
            headers={
                "Authorization": "Bearer secret",
                "Accept": "application/json, text/event-stream",
            },
        )
        assert response.status_code == 200
        assert "serverInfo" in response.text


async def test_access_warning_follows_running_server_until_restart(tmp_path):
    import json

    from click.testing import CliRunner
    from haniel.cli import main
    from haniel.config import load_config

    path = tmp_path / "haniel.yaml"
    initial = "mcp: {enabled: true}\nservices: {}\ndashboard:\n  enabled: true\n  token: secret\n"
    path.write_text(initial)

    def check(client, locked):
        response = client.get("/api/status", headers={"Authorization": "Bearer secret"})
        assert response.status_code == 200
        warning = response.json()["access_warning"]
        assert bool(warning) is not locked
        assert (client.get("/mcp", follow_redirects=False).status_code == 401) is locked
        with client.websocket_connect("/ws?token=secret") as ws:
            assert ws.receive_json()["status"]["access_warning"] == warning
        with (
            patch("haniel.commands.status._find_owner", return_value=(True, 123, None)),
            patch("haniel.commands.status.httpx.get", return_value=response),
        ):
            cli = CliRunner()
            result = cli.invoke(main, ["status", str(path)])
            assert result.exit_code == 0
            assert ("Warning:" in result.output) is not locked
            if warning:
                assert warning in result.output
            data = cli.invoke(main, ["status", "--json", str(path)])
            assert json.loads(data.output)["access_warning"] == warning

    for restarted in (False, True):
        runner = ServiceRunner(load_config(path), config_dir=tmp_path, config_path=path)
        with patch("uvicorn.Server") as server:
            server.return_value.serve = AsyncMock()
            await HanielMcpServer(runner).start()
            app = server.call_args.args[0].app
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            check(client, restarted)
            path.write_text(initial if restarted else initial + "  require_key: true\n")
            check(client, restarted)
            runner.reload_config()
            assert bool(runner.config.dashboard.require_key) is not restarted
            check(client, restarted)
