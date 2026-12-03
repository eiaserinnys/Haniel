from unittest.mock import AsyncMock

import pytest

from haniel_orch.hub import WebSocketHub
from haniel_orch.node_registry import NodeRegistry
from haniel_orch.protocol import RepoReconciliation


@pytest.fixture
async def hub(store):
    return WebSocketHub(NodeRegistry(store), store, token="test-token")


def observed(node, repo, branch, local_head, remote_head):
    return RepoReconciliation(
        phase="observed",
        deploy_id=f"{node}:{repo}:{branch}:{remote_head}",
        node_id=node,
        repo=repo,
        branch=branch,
        local_head=local_head,
        remote_head=remote_head,
    )


async def seed_pending(store, node, repo, branch, head):
    deploy_id = f"{node}:{repo}:{branch}:{head}"
    await store.create_deploy_event(
        deploy_id=deploy_id,
        node_id=node,
        repo=repo,
        branch=branch,
        commits=[],
        affected_services=[],
        diff_stat=None,
        detected_at="2026-01-01T00:00:00Z",
        target_head=head,
    )
    return deploy_id


async def test_observed_creates_served_baseline_without_changing_pending(hub, store):
    local_head, remote_head = "a" * 40, "b" * 40
    pending_id = await seed_pending(store, "n1", "repo", "main", remote_head)
    dashboard = AsyncMock()
    hub._dashboard_connections = {dashboard}

    await hub._repo_reconciler.handle(
        observed("n1", "repo", "main", local_head, remote_head)
    )

    history = await store.get_deploy_history()
    success = [row for row in history if row["status"] == "success"]
    assert len(success) == 1
    assert (success[0]["node_id"], success[0]["repo"], success[0]["target_head"]) == (
        "n1",
        "repo",
        local_head,
    )
    serving = await store.get_served_commits()
    assert [(row["repo"], row["target_head"]) for row in serving["n1"]] == [
        ("repo", local_head)
    ]
    assert (await store.get_deploy_event(pending_id))["status"] == "pending"
    dashboard.send_text.assert_not_called()


async def test_observed_does_not_duplicate_existing_or_new_success(hub, store):
    old_head, new_head = "c" * 40, "d" * 40
    old_id = await seed_pending(store, "n1", "repo", "old-branch", old_head)
    await store.resolve_observed_pending(
        deploy_id=old_id,
        node_id="n1",
        repo="repo",
        branch="old-branch",
        local_head=old_head,
        remote_head=old_head,
    )
    before = await store.get_deploy_history()
    await hub._repo_reconciler.handle(
        observed("n1", "repo", "main", new_head, new_head)
    )
    assert await store.get_deploy_history() == before
    assert (await store.get_served_commits())["n1"][0]["target_head"] == old_head

    message = observed("n2", "repo", "main", new_head, new_head)
    await hub._repo_reconciler.handle(message)
    await hub._repo_reconciler.handle(message)
    history = await store.get_deploy_history()
    assert len([row for row in history if row["node_id"] == "n2"]) == 1
    assert (await store.get_served_commits())["n2"][0]["target_head"] == new_head
