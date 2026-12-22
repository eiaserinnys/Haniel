import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from starlette.testclient import TestClient

from haniel_orch.audit_copy_sender import AuditCopySender, AuditCopyStore
from haniel_orch.change_history import Actor, ChangeHistory
from haniel_orch.event_store import EventStore
from haniel_orch.server import OrchestratorConfig, OrchestratorServer

SETTINGS = {
    "audit_copy_url": "https://soulstream.example/",
    "audit_copy_client_id": "haniel",
    "audit_copy_client_secret": "test-secret",
}
ACTOR = Actor("google", "Operator", "user-id")


@pytest.fixture
async def history(tmp_path):
    store = EventStore(str(tmp_path / "orch.db"))
    await store.initialize()
    try:
        yield ChangeHistory(store), AuditCopyStore(store)
    finally:
        await store.close()


def sender(copy_store):
    return AuditCopySender(copy_store, *SETTINGS.values())


async def test_batches_follow_insertion_order_and_acknowledge_only_200(history):
    history, copy_store = history
    for index in range(501):
        assert await history.append(
            ACTOR, "sign_in", "hub", "success", entry_id=str(index),
            at=datetime.now(UTC) - timedelta(seconds=index),
            node_id="node", body={"reported_by": {"person": "Operator"}},
        )

    batches = []

    async def post(request):
        assert str(request.url) == "https://soulstream.example/api/audit/ingest"
        assert request.headers["authorization"] == "Basic aGFuaWVsOnRlc3Qtc2VjcmV0"
        batches.append(json.loads(request.content)["entries"])
        return httpx.Response(202 if len(batches) == 1 else 200, json={"rejected": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        assert await sender(copy_store).send_batch(client) is None
        assert await copy_store.audit_copy_status() == {"pending": 501, "last_success_at": None}
        assert await sender(copy_store).send_batch(client) == 500
        status = await copy_store.audit_copy_status()
        assert status["pending"] == 1
        assert datetime.fromisoformat(status["last_success_at"]).tzinfo
        assert await sender(copy_store).send_batch(client) == 1
        assert await sender(copy_store).send_batch(client) == 0

    assert batches[0] == batches[1]
    assert [row["entry_id"] for row in batches[1] + batches[2]] == [str(i) for i in range(501)]
    assert batches[1][0] == {
        "entry_id": "0", "occurred_at": batches[1][0]["occurred_at"],
        "entry_type": "sign_in", "action": "sign_in", "result": "allowed",
        "actor": {"kind": "google", "name": "Operator"},
        "reported_by": {"person": "Operator"}, "node_id": "node", "target": "hub",
    }
    assert batches[1][0]["occurred_at"] > batches[2][0]["occurred_at"]


async def test_network_retry_and_terminal_rejection(history, caplog):
    history, copy_store = history
    assert await history.append(ACTOR, "sign_in", "hub", "refused", entry_id="refusal")
    batches = []

    async def post(request):
        entries = json.loads(request.content)["entries"]
        batches.append(entries)
        if len(batches) == 1:
            raise httpx.ReadTimeout("timed out after send", request=request)
        return httpx.Response(200, json={"rejected": [{"entry_id": "refusal", "reason": "example"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        with pytest.raises(httpx.ReadTimeout):
            await sender(copy_store).send_batch(client)
        assert (await copy_store.audit_copy_status())["pending"] == 1
        assert await sender(copy_store).send_batch(client) == 1
        assert await sender(copy_store).send_batch(client) == 0
    assert batches[0] == batches[1]
    assert batches[1][0]["entry_type"] == "refused"
    assert batches[1][0]["result"] == "refused"
    assert batches[1][0]["actor"]["user_id"] == "user-id"
    assert "Soulstream rejected audit entry 'refusal': 'example'" in caplog.text


async def test_copy_preserves_outcomes_with_bounded_detail(history):
    history, copy_store = history
    outcomes = [
        ("shared_secret", "enabled"), ("shared_secret", "disabled"),
        ("machine_key", "issued"), ("machine_key", "removed"),
        ("approve_all", "superseded"),
    ]
    for action, outcome in outcomes:
        detail = "x" * 512 if outcome == "superseded" else None
        assert await history.append(ACTOR, action, "hub", outcome, detail=detail)

    async def post(request):
        entries = json.loads(request.content)["entries"]
        assert [(row["action"], row["result"]) for row in entries] == [
            (action, "allowed") for action, _ in outcomes
        ]
        assert [row["detail"] for row in entries] == [
            "outcome=enabled", "outcome=disabled", "outcome=issued", "outcome=removed",
            ("outcome=superseded: " + "x" * 512)[:512],
        ]
        return httpx.Response(200, json={"rejected": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        assert await sender(copy_store).send_batch(client) == len(outcomes)


async def test_retention_cannot_reuse_in_flight_rowid(history):
    history, copy_store = history
    assert await history.append(
        ACTOR, "approve", "old", "approved", at=datetime.now(UTC) - timedelta(days=366)
    )
    targets = []

    async def post(request):
        targets.append(json.loads(request.content)["entries"][0]["target"])
        if targets == ["old"]:
            await history.sweep()
            assert await history.append(ACTOR, "approve", "new", "approved")
        return httpx.Response(200, json={"rejected": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(post)) as client:
        assert await sender(copy_store).send_batch(client) == 1
        assert (await copy_store.audit_copy_status())["pending"] == 1
        assert await sender(copy_store).send_batch(client) == 1
    assert targets == ["old", "new"]


@pytest.mark.parametrize("missing", SETTINGS)
def test_hub_runs_without_any_one_setting(tmp_path, monkeypatch, missing):
    async def unexpected_request(*args, **kwargs):
        pytest.fail("Disabled audit copy made a request")

    monkeypatch.setattr(httpx.AsyncClient, "post", unexpected_request)
    config = OrchestratorConfig(
        token="test", db_path=str(tmp_path / "orch.db"),
        **{**SETTINGS, missing: ""},
    )
    server = OrchestratorServer(config)
    with TestClient(server.build_app()) as client:
        assert client.get("/health").json() == {
            "status": "ok", "service": "haniel-orchestrator", "source_commit": None,
        }
        assert server._audit_copy._task is None


def test_configured_copy_status_requires_authentication(tmp_path, monkeypatch):
    async def no_send(self, client):
        return 0

    monkeypatch.setattr(AuditCopySender, "send_batch", no_send)
    config = OrchestratorConfig(
        token="test", db_path=str(tmp_path / "orch.db"),
        auth_bearer_token="approve-test", **SETTINGS,
    )
    server = OrchestratorServer(config)
    with TestClient(server.build_app()) as client:
        assert client.get("/health").json() == {
            "status": "ok", "service": "haniel-orchestrator", "source_commit": None,
        }
        path = "/api/orch/audit-copy/status"
        assert client.get(path, headers={"Authorization": "Bearer approve-test"}).json() == {
            "pending": 0, "last_success_at": None,
        }
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer approve-test"}).json() == {
            "pending": 1, "last_success_at": None,
        }


def test_copy_configuration_whitespace_and_warnings(caplog):
    assert not AuditCopySender(None, "   ", "client", "secret").configured
    assert "configuration is incomplete" in caplog.text
    caplog.clear()
    assert AuditCopySender(None, " http://[::1]:3000 ", " client ", " secret ").configured
    assert "non-loopback" not in caplog.text
    assert AuditCopySender(None, "http://soulstream.example", "client", "secret").configured
    assert "non-loopback" in caplog.text
