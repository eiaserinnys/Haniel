import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from haniel_orch.event_store import EventStore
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


def deadline(seconds=60):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


async def seed_pending(store, node, repo, branch, head, detected_at="2026-01-01T00:00:00Z"):
    deploy_id = f"{node}:{repo}:{branch}:{head}"
    await store.create_deploy_event(
        deploy_id=deploy_id,
        node_id=node,
        repo=repo,
        branch=branch,
        commits=[],
        affected_services=[],
        diff_stat=None,
        detected_at=detected_at,
        target_head=head,
    )
    return deploy_id


async def seed_pending_with_baseline(hub, store, node, repo, branch, local_head, remote_head):
    pending_id = await seed_pending(store, node, repo, branch, remote_head)
    await hub._repo_reconciler.handle(
        observed(node, repo, branch, local_head, remote_head)
    )
    return pending_id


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


async def test_newer_baseline_does_not_block_approval_paths(hub, store):
    local_head, remote_head = "a" * 40, "b" * 40

    attempt_pending = await seed_pending_with_baseline(
        hub, store, "n1", "repo-attempt", "main", local_head, remote_head
    )
    attempt = await store.attempts.begin_normal_attempt(
        orchestrator_attempt_id="attempt-after-baseline",
        deploy_id=attempt_pending,
        connection_generation="g1",
        current_generation="g1",
        source="manual_single",
        approved_by="director",
        deadline_at=deadline(),
    )
    assert attempt["deploy_id"] == attempt_pending

    probe_pending = await seed_pending_with_baseline(
        hub, store, "n1", "repo-probe", "main", local_head, remote_head
    )
    probe = await store.attempts.create_probe(
        probe_id="probe-after-baseline",
        deploy_id=probe_pending,
        connection_generation="g1",
        deadline_at=deadline(),
        manual_retry=False,
        requested_orchestrator_attempt_id="requested-after-baseline",
    )
    assert probe["deploy_id"] == probe_pending

    supersede_pending = await seed_pending_with_baseline(
        hub, store, "n1", "repo-supersede", "main", local_head, remote_head
    )
    assert await store.supersede_pending_for_branch(
        "n1", "repo-supersede", "main"
    ) == []
    event = await store.get_deploy_event(supersede_pending)
    assert (event["status"], event["reject_reason"]) == ("pending", None)


async def test_older_pending_after_newer_baseline_stays_pending_and_approvable(store):
    node, repo, branch = "n1", "repo", "main"
    local_head, remote_head = "a" * 40, "b" * 40
    await store.create_served_baseline(
        node_id=node, repo=repo, branch=branch, local_head=local_head
    )
    baseline_id = f"{node}:{repo}:{branch}:{local_head}"
    baseline = await store.get_deploy_event(baseline_id)
    assert baseline["status"] == "success"
    assert baseline["detected_at"] > "2026-01-01T00:00:00Z"

    pending_id = await seed_pending(store, node, repo, branch, remote_head)
    event = await store.get_deploy_event(pending_id)
    assert (event["status"], event["reject_reason"]) == ("pending", None)

    attempt = await store.attempts.begin_normal_attempt(
        orchestrator_attempt_id="attempt-after-skew",
        deploy_id=pending_id,
        connection_generation="g1",
        current_generation="g1",
        source="manual_single",
        approved_by="director",
        deadline_at=deadline(),
    )
    assert attempt["deploy_id"] == pending_id


async def test_newer_non_baseline_row_still_rejects_pending_approval(store):
    node, repo, branch = "n1", "repo", "main"
    old_head, new_head = "b" * 40, "c" * 40
    pending_id = await seed_pending(store, node, repo, branch, old_head)
    await store._db.execute(
        "INSERT INTO deploy_events (deploy_id, node_id, repo, branch, status, sm_status, "
        "commits_json, affected_services_json, detected_at, created_at, updated_at, target_head) "
        "VALUES (?, ?, ?, ?, 'success', 'success', '[]', '[]', ?, ?, ?, ?)",
        (
            f"{node}:{repo}:{branch}:{new_head}",
            node,
            repo,
            branch,
            "2026-01-02T00:00:00Z",
            "2026-01-02T00:00:00Z",
            "2026-01-02T00:00:00Z",
            new_head,
        ),
    )
    await store._db.commit()

    with pytest.raises(ValueError, match="canonical is stale"):
        await store.attempts.begin_normal_attempt(
            orchestrator_attempt_id="stale-approval",
            deploy_id=pending_id,
            connection_generation="g1",
            current_generation="g1",
            source="manual_single",
            approved_by="director",
            deadline_at=deadline(),
        )


async def test_initialize_backfills_existing_baseline_rows(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    node, repo, branch = "n1", "repo", "main"
    local_head, remote_head = "a" * 40, "b" * 40
    pending_id = f"{node}:{repo}:{branch}:{remote_head}"
    baseline_id = f"{node}:{repo}:{branch}:{local_head}"

    seed = EventStore(str(path))
    await seed.initialize()
    await seed.create_deploy_event(
        deploy_id=pending_id,
        node_id=node,
        repo=repo,
        branch=branch,
        commits=[],
        affected_services=[],
        diff_stat=None,
        detected_at="2026-01-01T00:00:00Z",
        target_head=remote_head,
    )
    await seed.create_served_baseline(
        node_id=node, repo=repo, branch=branch, local_head=local_head
    )

    attempt_deploy_id = f"n2:repo-attempt:main:{'c' * 40}"
    await seed.create_deploy_event(
        deploy_id=attempt_deploy_id,
        node_id="n2",
        repo="repo-attempt",
        branch="main",
        commits=[],
        affected_services=[],
        diff_stat=None,
        detected_at="2026-01-02T00:00:00Z",
        target_head="c" * 40,
    )
    await seed.attempts.begin_normal_attempt(
        orchestrator_attempt_id="attempt-history",
        deploy_id=attempt_deploy_id,
        connection_generation="g1",
        current_generation="g1",
        source="manual_single",
        approved_by="director",
        deadline_at=deadline(),
    )
    await seed._db.execute(
        "UPDATE deploy_events SET status = 'success', sm_status = 'success', "
        "commits_json = '[]', affected_services_json = '[]', diff_stat = NULL, "
        "approved_by = NULL, duration_ms = NULL, "
        "detected_at = '2026-01-02T00:00:00Z', created_at = '2026-01-02T00:00:00Z', "
        "updated_at = '2026-01-02T00:00:00Z' WHERE deploy_id = ?",
        (attempt_deploy_id,),
    )
    await seed._db.commit()
    await seed.close()

    con = sqlite3.connect(path)
    columns = {row[1] for row in con.execute("PRAGMA table_info(deploy_events)")}
    if "is_baseline" in columns:
        con.execute("ALTER TABLE deploy_events DROP COLUMN is_baseline")
    con.commit()
    con.close()

    migrated = EventStore(str(path))
    await migrated.initialize()
    try:
        cursor = await migrated._db.execute(
            "SELECT deploy_id, is_baseline FROM deploy_events"
        )
        flags = dict(await cursor.fetchall())
        assert flags[baseline_id] == 1
        assert flags[pending_id] == 0
        assert flags[attempt_deploy_id] == 0

        attempt = await migrated.attempts.begin_normal_attempt(
            orchestrator_attempt_id="attempt-after-backfill",
            deploy_id=pending_id,
            connection_generation="g1",
            current_generation="g1",
            source="manual_single",
            approved_by="director",
            deadline_at=deadline(),
        )
        assert attempt["deploy_id"] == pending_id
    finally:
        await migrated.close()


async def test_baseline_served_commit_and_history_hide_internal_column(store):
    node, repo, branch = "n1", "repo", "main"
    local_head = "a" * 40
    await store.create_served_baseline(
        node_id=node, repo=repo, branch=branch, local_head=local_head
    )

    serving = (await store.get_served_commits())[node]
    assert [(row["repo"], row["branch"], row["target_head"]) for row in serving] == [
        (repo, branch, local_head)
    ]
    assert all("is_baseline" not in row for row in serving)

    history = await store.get_deploy_history()
    baseline = next(row for row in history if row["target_head"] == local_head)
    assert baseline["status"] == "success"
    assert all("is_baseline" not in row for row in history)
