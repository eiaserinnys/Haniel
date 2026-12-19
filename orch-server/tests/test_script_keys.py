import pytest
from starlette.responses import JSONResponse
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from haniel_orch.server import create_app

READS = {"/api/orch/" + name for name in ("pending", "nodes", "history")}


@pytest.fixture
def hub(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN", "machine")
    monkeypatch.setenv("DB_PATH", str(tmp_path / "hub.db"))

    def build(approve="", read=""):
        monkeypatch.setenv("AUTH_BEARER_TOKEN", approve)
        monkeypatch.setenv("AUTH_READ_TOKEN", read)
        return create_app()

    return build


@pytest.mark.parametrize("read", ["", "reader"])
def test_registered_routes(hub, read, caplog):
    app = hub("existing", read)
    seen = set()
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer existing"
        assert client.get("/api/orch/nodes").json()["keyless"] is False
        with client.websocket_connect("/ws/dashboard?token=existing"):
            pass
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/ws/dashboard?token=reader"):
                pytest.fail("read key accepted")
        assert exc.value.code == 4001
        client.headers.clear()

        # Observe dispatch and request state without sending actual commands.
        async def probe(scope, receive, send):
            await JSONResponse({}, headers={"X-Key": scope["state"]["key_scope"]})(scope, receive, send)

        for route in app._app.routes:
            if not route.path.startswith("/api/"):
                continue
            seen.add(route.path)
            route.app = probe
            for method in route.methods:
                def request(key):
                    headers = {"Authorization": f"Bearer {key}"} if key else {}
                    return client.request(method, route.path, headers=headers)

                assert request("").status_code == request("wrong").status_code == 401
                assert request("existing").headers["X-Key"] == "approve"
                if read:
                    response = request(read)
                    if method == "GET" and route.path in READS:
                        assert response.headers["X-Key"] == "read"
                    else:
                        assert response.status_code == 403
    assert READS | {"/api/orch/" + name for name in (
        "approve", "reject", "approve-all", "service-command"
    )} <= seen
    assert "existing" not in caplog.text and "reader" not in caplog.text


def test_open_hub(hub, caplog):
    with TestClient(hub()) as client:
        for path in READS:
            assert client.get(path).status_code == 200
        assert client.get("/api/orch/nodes").json()["keyless"] is True
    assert caplog.text.count("AUTH_BEARER_TOKEN") == 1


@pytest.mark.parametrize("approve", ["", "reader"])
def test_invalid_keys(hub, approve, caplog):
    with pytest.raises(ValueError, match="AUTH_READ_TOKEN.*AUTH_BEARER_TOKEN") as exc:
        hub(approve, "reader")
    assert "reader" not in str(exc.value) + caplog.text
