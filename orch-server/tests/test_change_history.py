import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from haniel_orch.api import create_api_routes
from haniel_orch.auth import AuthConfig
from haniel_orch.change_history import ChangeHistory, KEYLESS
from haniel_orch.hub import WebSocketHub
from haniel_orch.node_registry import NodeRegistry
from haniel_orch.protocol import DeployPlanProposal, parse_node_message
from haniel_orch.server import AuthMiddleware, OrchestratorServer, OrchestratorConfig
from test_deploy_attempt_coordinator import (
    Harness,
    make_retry,
    seed,
    wait_for_send,
    auto_request,
)
from test_machine_keys import hello, notice, approve, refused, create, PATH

EMAIL = "admin@example.org"
API = "/api/orch/"
RECORDS = API + "records"
HEADER = {"Authorization": "Bearer test-approval-secret"}
REPORT = {"person": "claimed", "session": "sid", "agent": "bot"}


@pytest.fixture
def oauth(monkeypatch):
    for k, v in dict(
        GOOGLE_CLIENT_ID="test",
        GOOGLE_CLIENT_SECRET="test",
        ALLOWED_EMAIL=EMAIL,
        SESSION_SECRET="local-test-secret",
        AUTH_BEARER_TOKEN="test-approval-secret",
        BASE_URL="http://testserver",
    ).items():
        monkeypatch.setenv(k, v)
    return AuthConfig()


@pytest.mark.parametrize("retry", [True, False])
@pytest.mark.parametrize(
    "mode,name,kind",
    [
        ("none", "Approval key", "approve_key"),
        ("valid", EMAIL, "google"),
        ("expired", "Approval key", "approve_key"),
        ("forged", "Approval key", "approve_key"),
        ("keyless", "No key", "keyless"),
    ],
)
async def test_checked_approval(store, oauth, mode, name, kind, retry, monkeypatch):
    event = await seed(store)
    harness = Harness(store)
    hub = WebSocketHub(NodeRegistry(store), store, token="test-node-secret")
    hub.deploy_coordinator = harness.coordinator
    app = Starlette(routes=create_api_routes(hub, store))
    if mode != "keyless":
        app = AuthMiddleware(
            app, oauth.bearer_token, history=hub.history, auth_config=oauth
        )
    if mode == "expired":
        monkeypatch.setattr("haniel_orch.auth.SESSION_MAX_AGE", -5)
    token = oauth.create_session_token(EMAIL)
    if mode == "forged":
        token = token.split(".")[0] + "." + "0" * 64
    cookies = {} if mode == "none" else {"orch_session": token}
    try:
        if retry:
            await make_retry(store, harness.generation)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            cookies=cookies,
        ) as client:
            task = asyncio.create_task(
                client.post(
                    API + "approve",
                    headers=HEADER,
                    json={
                        "deploy_id": event["deploy_id"],
                        "approved_by": "made up",
                        "reported_by": REPORT,
                    },
                )
            )
            if retry:
                probe = await wait_for_send(harness)
                await harness.handle_proposal(
                    DeployPlanProposal(
                        mode="execute",
                        probe_id=probe.probe_id,
                        connection_generation=harness.generation,
                        deploy_id=probe.deploy_id,
                        node_id="n",
                        repo="r",
                        branch="main",
                        target_head="target",
                        current_head="target",
                        reason="legacy_retry",
                        fingerprint="retry",
                    )
                )
            result = await task
            assert result.status_code == 200, result.text
            attempt = await store.attempts.get_attempt(
                result.json()["orchestrator_attempt_id"]
            )
            assert attempt["approved_by"] == harness.sent[-1][1].approved_by == name
            assert (await store.get_deploy_event(event["deploy_id"]))[
                "approved_by"
            ] == name
            assert attempt["approved_by_kind"] == kind
            assert attempt["approved_by_user_id"] == (
                EMAIL if kind == "google" else None
            )
            (row,) = (await client.get(RECORDS, headers=HEADER)).json()["records"]
            assert (row["actor_kind"], row["actor_name"], row["actor_id"]) == (
                kind,
                name,
                attempt["approved_by_user_id"],
            )
            assert (row["action"], row["target"], row["outcome"]) == (
                "approve",
                event["deploy_id"],
                "approved",
            )
            assert row["reported_approved_by"] == "made up"
            assert row["reported_by"] == REPORT
    finally:
        await harness.close()


@pytest.fixture
def client(tmp_path, oauth):
    server = OrchestratorServer(
        OrchestratorConfig(
            token="test-node-secret",
            auth_bearer_token=oauth.bearer_token,
            auth_read_token="test-read-secret",
            db_path=str(tmp_path / "hub.db"),
        )
    )
    with TestClient(server.build_app(), headers=HEADER) as client:
        yield client


def records(client, **params):
    response = client.get(RECORDS, params=params)
    for secret in (
        "test-read-secret",
        "test-approval-secret",
        "test-node-secret",
        "wrong-secret",
    ):
        assert secret not in response.text
    return response.json()["records"]


def test_auth_events(client, monkeypatch):
    assert records(client) == []
    for _ in range(2):
        assert (
            client.get(
                RECORDS, headers={"Authorization": "Bearer wrong-secret"}
            ).status_code
            == 401
        )
        assert (
            client.get(
                RECORDS, headers={"Authorization": "Bearer test-read-secret"}
            ).status_code
            == 403
        )
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/dashboard?token=wrong-secret"):
                pass
        refused(client, "m", "wrong-secret")
        assert client.get("/auth/callback").status_code == 400
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(return_value=httpx.Response(200, json={"access_token": "test"})),
    )
    monkeypatch.setattr(
        httpx.AsyncClient,
        "get",
        AsyncMock(return_value=httpx.Response(200, json={"email": EMAIL})),
    )
    assert (
        client.get("/auth/callback?code=test", follow_redirects=False).status_code
        == 302
    )
    client.get("/auth/logout", follow_redirects=False)
    assert [
        (r["actor_name"], r["action"], r["target"], r["outcome"])
        for r in records(client)
    ] == [
        (EMAIL, "sign_out", "hub", "success"),
        (EMAIL, "sign_in", "hub", "success"),
        ("Unknown", "sign_in", "hub", "refused"),
        ("Unknown", "join", "/ws/node", "refused"),
        ("Unknown", "dashboard", "/ws/dashboard", "refused"),
        ("Read key", "api", RECORDS, "refused"),
        ("Unknown", "api", RECORDS, "refused"),
    ]


def test_key_events(client):
    key = create(client, "m")
    client.post(PATH + "/remove", json={"machine": "m"})
    client.post(PATH + "/shared", json={"enabled": False})
    rows = records(client)
    assert key not in json.dumps(rows)
    assert [
        (r["actor_kind"], r["action"], r["target"], r["outcome"]) for r in rows
    ] == [
        ("approve_key", "shared_secret", "hub", "disabled"),
        ("approve_key", "machine_key", "m", "removed"),
        ("approve_key", "machine_key", "m", "issued"),
    ]
    assert records(client, node_id="m", limit=1) == rows[1:2]
    assert records(client, before=rows[1]["cursor"]) == rows[2:]


def entry(i):
    return dict(
        entry_id=str(i),
        at=datetime.now(UTC).isoformat(),
        actor_kind="local",
        actor_name="Local page",
        actor_id=None,
        action="stop",
        target="svc",
        outcome="sent",
        detail="test-node-secret",
    )


def sync(ws, rows):
    ws.send_json(dict(type="change_records", node_id="m", records=rows))
    assert ws.receive_json() == {
        "type": "change_records_ack",
        "entry_ids": [r["entry_id"] for r in rows],
    }


def test_machine_replay(client):
    rows = [entry(1), entry(2)]
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "m", "test-node-secret")
        ws.send_json(dict(type="change_records", node_id="wrong", records=[entry(3)]))
        sync(ws, rows)
        sync(ws, rows)
        saved = records(client)
        assert [r["entry_id"] for r in saved] == ["2", "1"]
        assert all(r["node_id"] == "m" and r["source"] == "machine" for r in saved)
    with pytest.raises(ValueError):
        parse_node_message(
            json.dumps(
                dict(type="change_records", node_id="m", records=[rows[0]] * 101)
            )
        )


@pytest.mark.parametrize(
    "action,outcome",
    [("approve-all", "approved"), ("reject", "rejected"), ("service-command", "sent")],
)
def test_manual_events(client, action, outcome):
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "m", "test-node-secret")
        notice(ws, "m")
        sync(ws, [])
        body = dict(
            deploy_id="d",
            node_id="m",
            service_name="svc",
            action="restart",
            reported_by=REPORT,
        )
        assert client.post(API + action, json=body).status_code == 200
        (row,) = records(client)
        assert row["reported_by"] == REPORT
        assert (row["actor_kind"], row["action"], row["target"], row["outcome"]) == (
            "approve_key",
            action.replace("-", "_"),
            "svc" if action == "service-command" else "d",
            outcome,
        )


def test_batch_records_each_update_and_limits_claims(client):
    key = create(client, "m")
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "m", key)
        notice(ws, "m")
        ws.send_json(
            dict(
                type="change_notification",
                node_id="m",
                deploy_id="two",
                repo="other",
                branch="main",
                commits=["abc change"],
                affected_services=[],
                detected_at=datetime.now(UTC).isoformat(),
                target_head="abc",
            )
        )
        sync(ws, [])
        response = client.post(
            API + "approve-all",
            json={
                "reported_by": {
                    "agent": "a" * 300,
                    "person": "test-approval-secret",
                    "session": key,
                }
            },
        )
        assert set(response.json()["approved"]) == {"d", "two"}
        rows = [r for r in records(client) if r["action"] == "approve_all"]
        assert sorted(r["target"] for r in rows) == ["d", "two"]
        assert key not in json.dumps(rows)
        assert all(r["reported_by"]["agent"] == "a" * 256 for r in rows)


def test_startup(client):
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "m", "test-node-secret")
        for phase in ("started", "succeeded", "succeeded"):
            ws.send_json(
                dict(
                    type="node_deploy_report",
                    node_id="m",
                    node_attempt_id="na",
                    phase=phase,
                    deploy_id="deploy",
                    repo="r",
                    branch="main",
                    target_head="abc",
                    local_head="abc",
                    trigger="startup",
                    duration_ms=None if phase == "started" else 1,
                )
            )
            if phase != "started":
                assert ws.receive_json()["type"] == "deploy_terminal_received"
        sync(ws, [])
        (row,) = records(client)
        assert (row["actor_kind"], row["action"], row["target"], row["outcome"]) == (
            "automatic",
            "startup",
            "deploy",
            "succeeded",
        )


async def test_retention(store):
    assert OrchestratorConfig(token="t").history_retention_days == 365
    with pytest.raises(ValueError):
        OrchestratorConfig(token="t", history_retention_days=0)
    history = ChangeHistory(store, days=3)
    for age in (2, 4):
        await history.append(
            KEYLESS,
            "approve",
            str(age),
            "approved",
            node_id="m",
            at=datetime.now(UTC) - timedelta(days=age),
        )
    assert len(await history.read()) == 2
    await history.sweep()
    assert [row["target"] for row in await history.read()] == ["2"]
    assert {n for n in dir(history) if not n.startswith("_")} == {
        "append",
        "read",
        "sweep",
    }


def test_failed_write_does_not_block_approval(client, tmp_path, caplog):
    with sqlite3.connect(tmp_path / "hub.db") as db:
        db.execute(
            "CREATE TRIGGER broken BEFORE INSERT ON change_records BEGIN SELECT RAISE(FAIL,'broken'); END"
        )
    with client.websocket_connect("/ws/node") as ws:
        hello(ws, "m", "test-node-secret")
        notice(ws, "m")
        approve(client)
        assert ws.receive_json()["approved_by"] == "Approval key"
        assert "Could not append change record" in caplog.text


def test_old_database_and_machine(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.executescript(Path(__file__).with_name("e4c7289.sql").read_text())
        db.execute("""INSERT INTO deploy_attempts
            (orchestrator_attempt_id,deploy_id,node_id,repo,branch,target_head,source,
             execution_mode,approved_by,connection_generation,outcome,commits_json,
             affected_services_json,detected_at,started_at,deadline_at,completed_at)
            VALUES ('old','old-deploy','old-node','r','main','old','manual_single',
                    'execute','legacy','g','failed','[]','[]','2026-01-01T00:00:00Z',
                    '2026-01-01T00:00:00Z','2026-01-01T00:01:00Z','2026-01-01T00:00:30Z')""")
    server = OrchestratorServer(OrchestratorConfig(token="shared", db_path=str(path)))
    with (
        TestClient(server.build_app()) as client,
        client.websocket_connect("/ws/node") as ws,
    ):
        with sqlite3.connect(path) as db:
            assert db.execute(
                "SELECT approved_by,approved_by_kind,approved_by_user_id FROM deploy_attempts"
            ).fetchall() == [("legacy", None, None)]
        ws.send_json(
            dict(
                type="node_hello",
                node_id="n",
                token="shared",
                hostname="n",
                os="linux",
                arch="x64",
                haniel_version="1",
            )
        )
        notice(ws, "n")
        approve(client)
        assert ws.receive_json()["approved_by"] == "No key"
        ws.send_json(
            dict(
                type="change_notification",
                node_id="n",
                repo="other",
                branch="main",
                deploy_id="n:other:main:target",
                target_head="target",
                commits=["target change"],
                affected_services=[],
                detected_at=datetime.now(UTC).isoformat(),
            )
        )
        ws.send_json(
            dict(
                auto_request().model_dump(exclude_none=True),
                repo="other",
                deploy_id="n:other:main:target",
            )
        )
        probe = ws.receive_json()
        assert probe["type"] == "deploy_plan_probe"
        ws.send_json(
            dict(
                type="deploy_plan_proposal",
                mode="execute",
                probe_id=probe["probe_id"],
                connection_generation=probe["connection_generation"],
                deploy_id=probe["deploy_id"],
                node_id="n",
                repo="other",
                branch="main",
                target_head="target",
                current_head="old",
                reason="normal_pull",
                fingerprint="auto",
            )
        )
        ack = ws.receive_json()
        assert ack["type"] == "deploy_attempt_ack" and ack["accepted"] is True
        assert set(ack) == {
            "type",
            "accepted",
            "requested_orchestrator_attempt_id",
            "begun_orchestrator_attempt_id",
            "deploy_id",
            "connection_generation",
            "probe_id",
            "execution_mode",
            "preflight_fingerprint",
        }
        row, manual = records(client)
        assert (row["actor_name"], row["action"], row["target"], row["outcome"]) == (
            "Automatic update",
            "automatic",
            probe["deploy_id"],
            "started",
        )
        assert manual["actor_name"] == "No key"


def test_logout_without_valid_session_skips_history(client, oauth, monkeypatch):
    assert records(client) == []

    # Anonymous logout (no cookie)
    resp = client.get("/auth/logout", follow_redirects=False)
    assert resp.status_code == 307
    assert records(client) == []

    # Forged session cookie
    forged = oauth.create_session_token(EMAIL).split(".")[0] + "." + "0" * 64
    client.cookies.set("orch_session", forged)
    resp = client.get("/auth/logout", follow_redirects=False)
    assert resp.status_code == 307
    assert records(client) == []

    # Expired session cookie
    monkeypatch.setattr("haniel_orch.auth.SESSION_MAX_AGE", -5)
    expired = oauth.create_session_token(EMAIL)
    client.cookies.set("orch_session", expired)
    resp = client.get("/auth/logout", follow_redirects=False)
    assert resp.status_code == 307
    assert records(client) == []

    # Valid session cookie logs sign_out once
    monkeypatch.setattr("haniel_orch.auth.SESSION_MAX_AGE", 3600)
    valid = oauth.create_session_token(EMAIL)
    client.cookies.set("orch_session", valid)
    resp = client.get("/auth/logout", follow_redirects=False)
    assert resp.status_code == 307
    rows = records(client)
    assert [
        (r["actor_kind"], r["actor_name"], r["action"], r["target"], r["outcome"])
        for r in rows
    ] == [("google", EMAIL, "sign_out", "hub", "success")]


def test_unauth_api_and_ws_node_refusals_are_normalized_and_bounded(client):
    bad_auth = {"Authorization": "Bearer wrong-secret"}

    # Random unknown /api/* paths collapse into one /api/* refusal per hour
    for path in ("/api/probe-1", "/api/probe-2", "/api/orch/records/extra"):
        assert client.get(path, headers=bad_auth).status_code == 401

    # Non-standard HTTP methods collapse into OTHER
    for method in ("SCAN1", "SCAN2"):
        assert client.request(method, "/api/probe-3", headers=bad_auth).status_code == 401
        assert client.request(method, RECORDS, headers=bad_auth).status_code == 401

    # Known API route preserves its route path and still deduplicates
    for _ in range(2):
        assert client.get(RECORDS, headers=bad_auth).status_code == 401

    # Random unverified /ws/node node_ids collapse into a single node_id=None refusal
    for fake_id in ("probe-node-1", "probe-node-2", "probe-node-3"):
        refused(client, fake_id, "wrong-secret")

    # Known machine retains its node_id and deduplicates
    create(client, "known-node")
    for _ in range(2):
        refused(client, "known-node", "wrong-secret")

    refusal_rows = [r for r in records(client) if r["outcome"] == "refused"]
    assert [
        (r["node_id"], r["actor_kind"], r["action"], r["target"], r["detail"])
        for r in refusal_rows
    ] == [
        ("known-node", "unknown", "join", "/ws/node", None),
        (None, "unknown", "join", "/ws/node", None),
        (None, "unknown", "api", RECORDS, "GET"),
        (None, "unknown", "api", RECORDS, "OTHER"),
        (None, "unknown", "api", "/api/*", "OTHER"),
        (None, "unknown", "api", "/api/*", "GET"),
    ]


async def test_deduped_refusal_skips_db_lock(store):
    from haniel_orch.change_history import UNKNOWN

    history = ChangeHistory(store)
    assert await history.append(UNKNOWN, "api", "/api/*", "refused", detail="GET")

    # Holding the DB mutation lock proves a duplicate refusal returns from cache
    # without waiting on the DB write lock.
    async with store._mutation_lock:
        saved = await asyncio.wait_for(
            history.append(UNKNOWN, "api", "/api/*", "refused", detail="GET"),
            timeout=1.0,
        )
        assert saved is True

    # A fresh ChangeHistory (simulating restart) still deduplicates against SQLite.
    restarted = ChangeHistory(store)
    assert await restarted.append(UNKNOWN, "api", "/api/*", "refused", detail="GET")
    assert len(await restarted.read()) == 1
