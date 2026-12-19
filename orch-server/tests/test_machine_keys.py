import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest
from haniel_orch.protocol import parse_node_message
from haniel_orch.server import OrchestratorConfig, OrchestratorServer
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

PATH = "/api/orch/machine-keys"


@pytest.fixture
def client(tmp_path):
    path = tmp_path / "hub.db"
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("e4c7289.sql").read_text())
    server = OrchestratorServer(OrchestratorConfig(token="shared", db_path=str(path)))
    with TestClient(server.build_app()) as client:
        yield client


def hello(ws, name, token="shared"):
    ws.send_json(
        dict(
            type="node_hello",
            node_id=name,
            token=token,
            hostname=name,
            os="linux",
            arch="x64",
            haniel_version="1",
            deploy_protocol=1,
        )
    )


def refused(client, name, token):
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, name, token)
        closed(ws)


def closed(ws):
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4001


def create(client, name):
    return client.post(PATH, json={"machine": name}).json()["key"]


def test_keys(client, tmp_path):
    key = create(client, "a")
    assert key.encode() not in (tmp_path / "hub.db").read_bytes()
    with sqlite3.connect(tmp_path / "hub.db") as db:
        assert (
            db.execute("SELECT digest FROM machine_keys").fetchone()[0]
            == hashlib.sha256(key.encode()).digest()
        )
    assert key not in client.get(PATH).text
    refused(client, "b", key)
    with (
        client.websocket_connect("/ws/node") as a,
        client.websocket_connect("/ws/node") as b,
    ):
        hello(a, "a", key)
        hello(b, "b")
        refused(client, "a", "shared")
        client.post(PATH + "/remove", json={"machine": "a"})
        closed(a)
        refused(client, "a", "shared")
        refused(client, "a", key)
        rows = client.get(PATH).json()["machines"]
        assert any(row["machine"] == "b" and row["connected"] for row in rows)
        client.post(PATH + "/shared", json={"enabled": False})
        closed(b)
        refused(client, "b", "shared")
        refused(client, "c", "shared")
        client.post(PATH + "/shared", json={"enabled": True})
        with client.websocket_connect("/ws/node") as restored:
            hello(restored, "b")
            notice(restored, "b")
            approve(client)
            assert restored.receive_json()["type"] == "deploy_approval"


def notice(ws, name):
    ws.send_json(
        dict(
            type="change_notification",
            node_id=name,
            deploy_id="d",
            repo="r",
            branch="main",
            commits=["abc change"],
            affected_services=[],
            detected_at="2026-01-01T00:00:00Z",
            target_head="abc",
        )
    )


def approve(client):
    for _ in range(100):
        if client.get("/api/orch/pending").json()["deploys"]:
            break
        time.sleep(0.01)
    response = client.post("/api/orch/approve", json={"deploy_id": "d"})
    assert response.status_code == 200, response.text


def test_upgrade(client):
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "old")
        notice(ws, "old")
        approve(client)
        assert ws.receive_json()["type"] == "deploy_approval"


def test_rotation(client):
    key = create(client, "a")
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "a")
        notice(ws, "a")
        approve(client)
        ws.receive_json()
        client.post(PATH + "/remove", json={"machine": "a"})
        hello_key = create(client, "a")
        with client.websocket_connect("/ws/node") as own:
            hello(own, "a", hello_key)
            refused(client, "a", key)
            new = create(client, "a")
            closed(own)
            refused(client, "a", "shared")
            refused(client, "a", hello_key)
            assert new != hello_key


repo = dict(deploy_id="d", repo="r", branch="main")
attempt = dict(deploy_id="d", orchestrator_attempt_id="id", connection_generation="g")
heads = dict(local_head="a", remote_head="b")


@pytest.mark.parametrize(
    "message",
    [
        dict(
            type="node_hello",
            token="shared",
            hostname="x",
            arch="x",
            os="x",
            haniel_version="1",
        ),
        dict(type="node_status"),
        dict(
            type="change_notification",
            **repo,
            commits=[],
            affected_services=[],
            detected_at="now",
        ),
        dict(type="deploy_result", **attempt, status="success"),
        dict(type="deploy_progress", **attempt, stage="build"),
        dict(type="deploy_attempt_received", **attempt),
        dict(
            type="node_deploy_report",
            **repo,
            phase="started",
            node_attempt_id="id",
            target_head="b",
            local_head="a",
            trigger="local",
        ),
        dict(
            type="service_command_result",
            command_id="c",
            service_name="s",
            action="restart",
            success=True,
        ),
        dict(
            type="deploy_plan_proposal",
            **repo,
            mode="execute",
            reason="normal_pull",
            fingerprint="f",
            probe_id="p",
            connection_generation="g",
            target_head="b",
            current_head="a",
        ),
        dict(
            type="manifest_recovery_evidence",
            **attempt,
            repo="r",
            branch="main",
            source_orchestrator_attempt_id="old",
            journal_attempt_id="j",
            target_head="b",
            current_head="a",
            manifest_identity="m",
            manifest_digest="d",
            journal_status="success",
            journal_completed_at="now",
        ),
        *[
            dict(
                type="repo_reconciliation",
                **repo,
                **heads,
                phase=phase,
                orchestrator_attempt_id="id",
                connection_generation="g",
            )
            for phase in ("observed", "attempt_started", "settled")
        ],
        dict(
            type="deploy_attempt_terminal",
            **attempt,
            kind="not_executed",
            stage="admission",
            reason="no_waiter",
            error="x",
        ),
    ],
)
def test_wrong_machine(client, tmp_path, message, caplog):
    with (
        client.websocket_connect("/ws/node") as owner,
        client.websocket_connect("/ws/node") as other,
    ):
        hello(owner, "owner")
        notice(owner, "owner")
        approve(client)
        approval = owner.receive_json()
        if message["type"] == "deploy_attempt_terminal":
            message.update(
                orchestrator_attempt_id=approval["orchestrator_attempt_id"],
                connection_generation=approval["connection_generation"],
            )
        else:
            message["node_id"] = "owner"
        parse_node_message(json.dumps(message))
        hello(other, "other")
        refused(client, "other", "bad")
        with sqlite3.connect(tmp_path / "hub.db") as db:
            before = list(db.iterdump())
            caplog.set_level(logging.WARNING)
            other.send_json(message)
            for _ in range(100):
                if "connection identity mismatch" in caplog.text:
                    break
                time.sleep(0.01)
            assert "connection identity mismatch" in caplog.text
            assert list(db.iterdump()) == before
            other.send_json(message)
            for _ in range(100):
                if caplog.text.count("connection identity mismatch") == 2:
                    break
                time.sleep(0.01)
            assert caplog.text.count("connection identity mismatch") == 2
