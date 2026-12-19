"""
haniel runner module.

Implements the poll → pull → restart cycle:
- Phase 1: Change detection (git fetch)
- Phase 2: Change application (shutdown → pull → hooks → restart)
- Phase 3: Health check (process survival)

haniel doesn't care what it runs. It polls, pulls, and restarts as configured.

This legacy orchestration module remains above 500 lines while its runtime
surfaces are extracted incrementally. New release lifecycle logic belongs in
one_shot_handover.py; this file only wires existing callers to that boundary.
"""

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from ..config import (
    BackoffConfig,
    HanielConfig,
    RepoConfig,
    ServiceConfig,
    ShutdownConfig,
    validate_config,
)
from ..config.release_activation import (
    ReleaseManifestActivationRequired,
    activate_release_manifest,
    discover_remote_release_manifest,
    plan_release_manifest_activation,
)
from ..defaults import DEFAULT_GIT_TIMEOUT
from .child_env import sanitized_child_env
from .change_evidence import get_applied_change_evidence
from .git import (
    GitError,
    activate_repo_target,
    clone_repo,
    fetch_repo,
    get_changed_paths,
    get_changed_paths_between,
    get_head,
    get_local_ancestors,
    get_pending_changes,
    get_remote_head,
    read_file_at_commit,
    reset_repo_to,
    pull_repo,
    sha256_file_at_commit,
)
from .health import HealthManager, ServiceState
from .legacy_build_marker import (
    read_completed_commits as read_legacy_post_pull_commits,
    sync_disk,
    write_completed_commits as write_legacy_post_pull_commits,
)
from .machine_changes import save_before_exit
from .process import ProcessManager, relay_capable
from .stale_instance import pid_matches_service
from .deployment import DeploymentError, DeploymentStateStore
from .deployment_command_runner import (
    CommandSpec,
    _command_failure_message,
    _command_timeout_message,
)
from .deployment_errors import (
    StableDeploymentError,
    stable_deployment_error_code,
)
from .deployment_budget import (
    effective_ready_timeout,
    expected_deployment_budget,
    repo_owned_services,
)
from .runner_config_snapshot import (
    RepoObservation,
    RepoRuntimeSnapshot,
    RunnerConfigSnapshot,
)
from .repo_reconciliation import (
    RepoReconciliationSnapshot,
    capture_repo_snapshot,
    deterministic_deploy_id,
)
from .node_deploy_reporting import (
    NodeDeployReportContext,
    enqueue_startup_retro_reports,
)
from .runner_deployment import run_manifest_deployment
from .one_shot_handover import probe_manifest_target
from .release_staging import ReleaseStagingError, sweep_staging_root
from .release_manifest import ReleaseManifest
from .restart_filter import (
    RestartFilterCandidates,
    paths_all_ignored,
    plan_restart_skips,
)
from .handover_config import (
    HandoverConfigError,
    require_handover_config_digest,
)
from .safety_redaction import bounded_redact_text, redact_text, sensitive_values
from .service_lifecycle import PullOutcome, enable_service
from .lifecycle_control import DeploymentLease, LifecycleConflict, LifecycleControl
from .deploy_retry_planner import DeployRetryPlanner
from .orchestrated_deploy_execution import (
    OrchestratedDeployRegistry,
    assert_remote_target,
    build_recovery_evidence,
    execute_approved_plan,
    validate_approved_plan,
)
from .self_update_marker import (
    SelfUpdateResult,
    read_and_consume as _read_self_update_marker,
)
from .orch_pending_deploy import (
    discard as _discard_orch_pending_deploy,
    read as _read_orch_pending_deploy,
    write as _write_orch_pending_deploy,
)
from .self_update_prestage import SelfUpdatePrestager, SelfUpdatePrestageResult
from .self_update_handover import (
    HandoverServiceState,
    discard as discard_self_update_handover,
    read_and_clear as read_self_update_handover,
    write as write_self_update_handover,
)
from ..integrations.deploy_reporting import AdmissionRefused, ApprovalRevalidationError
from ..integrations.deploy_attempt_gate import DeployPermissionError
from .thread_shutdown import join_thread_with_timeout

if TYPE_CHECKING:
    from ..integrations.orchestrator_client import OrchestratorClient
    from ..integrations.slack_bot import SlackBot
    from .handover_config import HandoverReloadPlan
    from .service_environment import ServiceEnvironmentFile

logger = logging.getLogger(__name__)

_OPERATIONAL_DEPLOYMENT_ERRORS = (
    ApprovalRevalidationError,
    DeploymentError,
    DeployPermissionError,
    GitError,
    HandoverConfigError,
    LifecycleConflict,
    ReleaseManifestActivationRequired,
    StableDeploymentError,
)

# Branches of the haniel repo that a node never runs. A commit touching only
# these does not change what the node executes, so it must not open a
# self-update that blocks the node's other deployments.
SELF_UPDATE_UNUSED_PATH_PREFIXES = (
    "orch-server/",
    "relay/",
    "docs/",
    "examples/",
    ".github/",
    "tests/",
)


def is_self_update_unused_path(path: str) -> bool:
    """Return True when a changed path cannot change what a node runs."""
    normalized = path.replace("\\", "/")
    return normalized.startswith(SELF_UPDATE_UNUSED_PATH_PREFIXES)


def _tracked_worktree_dirty(repo_path: Path) -> bool:
    """Return True when tracked files differ from HEAD or git status fails."""
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("git status failed in %s: %s", repo_path, error)
        return True
    if result.returncode != 0:
        logger.warning("git status failed in %s: %s", repo_path, result.stderr.strip())
        return True
    return bool(result.stdout.strip())


class CyclicDependencyError(Exception):
    """Raised when a cyclic dependency is detected in service dependencies."""

    def __init__(self, cycle: list[str]):
        self.cycle = cycle
        super().__init__(f"Cyclic dependency detected: {' -> '.join(cycle)}")


class DependencyGraph:
    """Represents service dependency relationships.

    Used for:
    - Topological sort for startup order
    - Reverse sort for shutdown order
    - Finding affected services when a repo changes
    """

    def __init__(self, services: dict[str, ServiceConfig]):
        """Initialize the dependency graph.

        Args:
            services: Dict of service name to config
        """
        self._services = services
        self._build_graph()

    def _build_graph(self) -> None:
        """Build adjacency lists for the graph."""
        # Forward edges: service -> services it depends on
        self._dependencies: dict[str, set[str]] = {}
        # Reverse edges: service -> services that depend on it
        self._dependents: dict[str, set[str]] = {}

        for name in self._services:
            self._dependencies[name] = set()
            self._dependents[name] = set()

        for name, config in self._services.items():
            for dep in config.after:
                if dep in self._services:  # Only track existing services
                    self._dependencies[name].add(dep)
                    self._dependents[dep].add(name)

    def topological_sort(self, reverse: bool = False) -> list[str]:
        """Return services in topological order.

        Args:
            reverse: If True, return reverse order (for shutdown)

        Returns:
            List of service names in dependency order

        Raises:
            CyclicDependencyError: If a cycle is detected
        """
        if not self._services:
            return []

        # Kahn's algorithm
        in_degree: dict[str, int] = {name: 0 for name in self._services}
        for name in self._services:
            for dep in self._dependencies[name]:
                in_degree[name] += 1

        # Pre-compute order indices for O(1) lookup in sorting
        order_index = {name: i for i, name in enumerate(self._services.keys())}

        # Start with nodes that have no dependencies
        queue = [name for name, degree in in_degree.items() if degree == 0]
        result: list[str] = []

        while queue:
            # Sort queue for deterministic order (YAML order preserved for ties)
            queue.sort(key=lambda x: order_index[x])
            node = queue.pop(0)
            result.append(node)

            for dependent in self._dependents[node]:
                in_degree[dependent] -= 1
                if in_degree[dependent] == 0:
                    queue.append(dependent)

        if len(result) != len(self._services):
            # Cycle detected - find it for error message
            remaining = [n for n in self._services if n not in result]
            raise CyclicDependencyError(remaining)

        if reverse:
            result.reverse()

        return result

    def get_dependents(self, service: str) -> list[str]:
        """Get all services that depend on the given service.

        Args:
            service: Service name

        Returns:
            List of dependent service names
        """
        if service not in self._dependents:
            return []
        return list(self._dependents[service])

    def get_dependencies(self, service: str) -> list[str]:
        """Get all services that the given service depends on.

        Args:
            service: Service name

        Returns:
            List of dependency service names
        """
        if service not in self._dependencies:
            return []
        return list(self._dependencies[service])

    def get_all_dependents(self, service: str) -> set[str]:
        """Get all services that transitively depend on the given service.

        Args:
            service: Service name

        Returns:
            Set of all dependent service names (transitive closure)
        """
        result: set[str] = set()
        queue = list(self._dependents.get(service, set()))

        while queue:
            dep = queue.pop(0)
            if dep not in result:
                result.add(dep)
                queue.extend(self._dependents.get(dep, set()))

        return result


def topological_sort(
    services: dict[str, ServiceConfig], reverse: bool = False
) -> list[str]:
    """Standalone topological sort function.

    Args:
        services: Dict of service name to config
        reverse: If True, return reverse order

    Returns:
        List of service names in dependency order
    """
    graph = DependencyGraph(services)
    return graph.topological_sort(reverse=reverse)


@dataclass
class RepoState:
    """Tracks the state of a repository."""

    name: str
    config: RepoConfig
    last_head: str | None = None
    last_fetch: datetime | None = None
    fetch_error: str | None = None
    pending_changes: dict | None = None  # {"commits": [...], "stat": "..."}


@dataclass
class RunnerState:
    """Overall runner state."""

    running: bool = False
    start_time: datetime | None = None
    last_poll: datetime | None = None
    poll_count: int = 0
    self_update_pending: bool = False


@dataclass(frozen=True)
class _StartupLane:
    """Updated repositories that build and start together with their services."""

    repos: tuple[str, ...]
    services: tuple[str, ...]


class _StartupStarts:
    """Startup service starts, where a service with dependencies waits on its own.

    A service without ``after`` starts inline. One with ``after`` waits in its
    own thread until its dependencies' starts have settled, so it never holds
    back a service that does not depend on it.
    """

    def __init__(self) -> None:
        self._settled: dict[str, threading.Event] = {}
        self._threads: list[threading.Thread] = []
        self._errors: list[BaseException] = []
        self._lock = threading.Lock()

    def submit(
        self,
        name: str,
        dependencies: Sequence[str],
        start: Callable[[], None],
    ) -> None:
        settled = threading.Event()
        with self._lock:
            self._settled[name] = settled
        if not dependencies:
            try:
                start()
            finally:
                settled.set()
            return

        def wait_then_start() -> None:
            try:
                for dependency in dependencies:
                    with self._lock:
                        dependency_settled = self._settled.get(dependency)
                    if dependency_settled is not None:
                        dependency_settled.wait()
                start()
            except BaseException as error:
                with self._lock:
                    self._errors.append(error)
            finally:
                settled.set()

        thread = threading.Thread(
            target=wait_then_start, name=f"startup-after-{name}", daemon=True
        )
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def wait_settled(self, names: Iterable[str]) -> None:
        for name in names:
            with self._lock:
                settled = self._settled.get(name)
            if settled is not None:
                settled.wait()

    def join(self) -> None:
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            thread.join()
        with self._lock:
            errors = list(self._errors)
            self._errors.clear()
        if errors:
            raise errors[0]


class ServiceRunner:
    """Manages the poll → pull → restart cycle.

    Responsibilities:
    - Start services in dependency order
    - Poll repositories for changes
    - Restart affected services when repos change
    - Handle process crashes (via HealthManager)
    """

    DEFERRED_RESTART_RETRY_SECONDS = 1.0
    mcp_access_warning: str | None = None

    def __init__(
        self,
        config: HanielConfig,
        config_dir: Path,
        log_dir: Path | None = None,
        config_path: Path | None = None,
        active_self_head: str | None = None,
    ):
        """Initialize the runner.

        Args:
            config: Haniel configuration
            config_dir: Base directory for resolving relative paths
            log_dir: Directory for log files (default: config_dir/logs)
            config_path: Absolute path to the haniel.yaml file. When set, the
                dashboard config API can read/write the file and reload_config()
                is operational. When None, config API returns 501.
            active_self_head: Commit of the validated atomic release executing
                this process. The source checkout remains fetch-only.
        """
        self.config = config
        self.config_dir = config_dir
        self.log_dir = log_dir or config_dir / "logs"
        self.config_path = config_path
        self._active_self_head = active_self_head
        self.lifecycle_control = LifecycleControl(
            config_path or (config_dir / "haniel.yaml")
        )
        self.lifecycle_instance_id: str | None = None

        self.poll_interval = config.poll_interval

        # Extract backoff config
        backoff = config.backoff or BackoffConfig()
        shutdown = config.shutdown or ShutdownConfig()

        # Initialize managers
        self.health_manager = HealthManager(
            base_delay=backoff.base_delay,
            max_delay=backoff.max_delay,
            circuit_breaker_threshold=backoff.circuit_breaker,
            circuit_breaker_window=backoff.circuit_window,
        )
        self.process_manager = ProcessManager(
            config_dir=config_dir,
            log_dir=self.log_dir,
            shutdown_config=shutdown,
            health_manager=self.health_manager,
        )
        # One per-service lock set orders deployments and lifecycle commands.
        self.service_locks = self.process_manager.service_locks

        # Build dependency graph for enabled services only
        self._enabled_services = {
            name: svc for name, svc in config.services.items() if svc.enabled
        }
        self._dependency_graph = DependencyGraph(self._enabled_services)
        self._startup_order = tuple(self._dependency_graph.topological_sort())
        self._shutdown_order = tuple(reversed(self._startup_order))

        # Initialize repo states
        self._repo_states: dict[str, RepoState] = {}
        for name, repo_config in config.repos.items():
            self._repo_states[name] = RepoState(name=name, config=repo_config)

        # Runner state
        self._state = RunnerState()
        self._state_lock = threading.Lock()
        self._config_reload_lock = threading.RLock()
        self._config_generation = 0
        self._stop_event = threading.Event()
        self._stop_complete = threading.Event()
        self._stop_complete.set()
        self._stop_owner_thread_id: int | None = None
        self._stop_error: BaseException | None = None
        self._poll_thread: threading.Thread | None = None

        # Restart scheduling
        self._pending_restarts: dict[str, float] = {}  # service -> restart_time
        self._poll_wakeup = threading.Event()
        self._startup_starts = _StartupStarts()
        self._restart_suppressed: set[str] = set()
        self._dependency_skipped: set[str] = set()
        self._restart_lock = threading.Lock()

        # MCP server (lazy initialized)
        self._mcp_server = None

        # WebSocket handler (set by MCP server after dashboard setup)
        self._ws_handler = None

        # Slack bot (initialized in start() if configured)
        self._slack_bot: "SlackBot | None" = None

        # Orchestrator client (initialized in start() if configured)
        self._orch_client: "OrchestratorClient | None" = None
        self._orchestrated_deploys = OrchestratedDeployRegistry()

        # Per-repo pull locks: acquire(blocking=False) for atomic duplicate guard
        self._pull_locks: dict[str, threading.Lock] = {
            name: threading.Lock() for name in self._repo_states
        }

        # Deduplication: track last notified pending_changes hash per repo
        # to avoid spamming Slack on every poll when content hasn't changed.
        self._last_pending_hash: dict[str, str] = {}

        # Last self-repo remote head skipped because it only touched paths a
        # node never runs; keeps the info log to one line per head.
        self._self_update_unused_head: str | None = None
        self._change_ignore_info_heads: dict[str, str] = {}
        self._change_ignore_warning_heads: dict[str, str] = {}
        self._pending_remote_heads: dict[str, str] = {}
        self._pending_remote_info_heads: dict[str, str] = {}
        self._pending_global_info_heads: dict[str, str] = {}
        self._pending_repo_info_heads: dict[str, str] = {}

        # Track whether startup post_pull hooks have been considered.
        self._post_pull_executed = False
        self._startup_updated_repos: set[str] = set()
        # Pre-pull HEAD of each legacy repo pulled during this startup, used to
        # roll back a post_pull failure that has no earlier completed build.
        self._startup_updated_repo_heads: dict[str, str] = {}
        self._startup_manifest_updates: dict[str, str] = {}
        self._startup_manifest_request_ids: dict[str, str] = {}
        self._startup_manifest_operations: dict[str, str] = {}
        self._startup_manifest_reload_plans: dict[str, "HandoverReloadPlan"] = {}
        self._startup_manifest_config_snapshots: dict[str, RunnerConfigSnapshot] = {}
        self._startup_node_deploy_reports: dict[str, NodeDeployReportContext] = {}
        self._startup_deployment_leases: dict[str, DeploymentLease] = {}
        self._startup_repo_locks: set[str] = set()
        self._startup_pull_locks: dict[str, threading.Lock] = {}
        # Lanes merge completed legacy builds into one marker file concurrently.
        self._startup_marker_lock = threading.Lock()

        # Self-update (see ADR-0002)
        self._self_repo: str | None = (
            config.self_update.repo if config.self_update else None
        )
        self._self_update_requested = threading.Event()
        self._restart_requested = threading.Event()
        self._self_update_prestager = SelfUpdatePrestager(self.config_dir)
        # Relay-backed services kept alive through this process's own
        # self-update, and the entries a previous Haniel left behind.
        self._self_update_handover_services: frozenset[str] = frozenset()
        self._pending_handover: dict[str, HandoverServiceState] = {}
        self._handover_lock = threading.Lock()

        # Self-update result from previous wrapper iteration (consumed on start)
        self._last_self_update_result: SelfUpdateResult | None = None

    @property
    def is_running(self) -> bool:
        """Check if the runner is active."""
        return self._state.running

    def reload_config(self) -> None:
        """Reload configuration from disk and apply changes.

        Re-reads haniel.yaml, updates poll_interval, enabled services,
        dependency graph, and repo states. Running processes are not stopped;
        the new config takes effect on the next poll cycle.

        Raises:
            RuntimeError: If config_path was not provided at construction time.
        """
        from ..config import load_config
        from ..config.input_checks import log_config_issues
        from .service_lifecycle import CONFIG_WRITE_LOCK

        if not self.config_path:
            raise RuntimeError("config_path is not set — cannot reload configuration")

        with CONFIG_WRITE_LOCK:
            snapshot = self._snapshot_config_state()
            new_config = load_config(self.config_path)
            log_config_issues(self.config_path, new_config)
            self._replace_config_snapshot(new_config, snapshot.generation)

        logger.info("Configuration reloaded from %s", self.config_path)

    def prepare_handover_config(self, repo_name: str, expected_digest: str):
        """Reload exactly the config snapshot bound to a handover request."""

        from .handover_config import prepare_runner_handover_config

        return prepare_runner_handover_config(self, repo_name, expected_digest)

    def _prepare_current_manifest_config(
        self, repo_name: str
    ) -> "HandoverReloadPlan | None":
        """Bind resident manifest callers to the current config byte snapshot."""

        if self.config_path is None:
            return None
        from .handover_config import handover_config_digest

        digest = handover_config_digest(self.config_path)
        return self.prepare_handover_config(repo_name, digest)

    def _snapshot_config_state(self) -> RunnerConfigSnapshot:
        """Copy config-derived memory while holding the resident lock briefly."""

        with self._config_reload_lock:
            return RunnerConfigSnapshot(
                generation=self._config_generation,
                config=self.config.model_copy(deep=True),
                enabled_services=deepcopy(self._enabled_services),
                repo_identity={
                    name: state.config.model_copy(deep=True)
                    for name, state in self._repo_states.items()
                },
                self_repo=self._self_repo,
                startup_order=self._startup_order,
                shutdown_order=self._shutdown_order,
            )

    def _snapshot_repo_runtime(self, name: str) -> RepoRuntimeSnapshot:
        """Copy one repo state and its stable pull-lock reference."""

        with self._config_reload_lock:
            state = self._repo_states.get(name)
            if state is None:
                raise ValueError(f"Unknown repo: {name}")
            directly_affected = {
                service
                for service, config in self._enabled_services.items()
                if config.repo == name
            }
            affected = set(directly_affected)
            for service in directly_affected:
                affected.update(self._dependency_graph.get_all_dependents(service))
            return RepoRuntimeSnapshot(
                generation=self._config_generation,
                repo_name=name,
                config=state.config.model_copy(deep=True),
                last_head=state.last_head,
                last_fetch=state.last_fetch,
                fetch_error=state.fetch_error,
                pending_changes=deepcopy(state.pending_changes),
                pull_lock=self._pull_locks[name],
                affected_services=tuple(affected),
            )

    def _snapshot_repo_and_config(
        self, name: str
    ) -> tuple[RunnerConfigSnapshot, RepoRuntimeSnapshot]:
        """Capture config identity and one repo from the same generation."""

        with self._config_reload_lock:
            return self._snapshot_config_state(), self._snapshot_repo_runtime(name)

    def _commit_repo_observation(self, observation: RepoObservation) -> bool:
        """CAS one completed external observation into resident memory."""

        if self._stop_event.is_set():
            return False

        with self._config_reload_lock:
            state = self._repo_states.get(observation.repo_name)
            if (
                observation.generation != self._config_generation
                or state is None
                or state.config != observation.repo_config
            ):
                return False
            clear_pending_logs = (
                observation.changed
                and observation.pending_changes is None
                and observation.last_head != state.last_head
            )
            state.last_fetch = observation.last_fetch
            state.fetch_error = observation.fetch_error
            state.last_head = observation.last_head
            state.pending_changes = deepcopy(observation.pending_changes)
        if clear_pending_logs:
            self._clear_pending_log_heads(observation.repo_name)
        return True

    def _commit_pulled_head(
        self,
        runtime: RepoRuntimeSnapshot,
        repo_name: str,
        head: str,
        last_fetch: datetime | None,
    ) -> bool:
        """Commit a freshly pulled head with its pending changes cleared."""

        return self._commit_repo_observation(
            RepoObservation(
                generation=runtime.generation,
                repo_name=repo_name,
                repo_config=runtime.config,
                last_fetch=last_fetch,
                fetch_error=None,
                last_head=head,
                pending_changes=None,
                changed=True,
            )
        )

    def _replace_config_snapshot(
        self,
        candidate: HanielConfig,
        expected_generation: int,
    ) -> int:
        """Prepare outside the lock, then atomically replace one generation."""

        prepared_config = candidate.model_copy(deep=True)
        semantic_errors = validate_config(prepared_config)
        if semantic_errors:
            raise StableDeploymentError(
                "CONFIG_SEMANTIC_INVALID",
                "; ".join(str(error) for error in semantic_errors),
            )
        enabled_services = {
            name: svc for name, svc in prepared_config.services.items() if svc.enabled
        }
        dependency_graph = DependencyGraph(enabled_services)
        try:
            startup_order = tuple(dependency_graph.topological_sort())
        except CyclicDependencyError as error:
            raise StableDeploymentError(
                "CONFIG_SEMANTIC_INVALID",
                str(error),
            ) from error
        shutdown_order = tuple(reversed(startup_order))
        resident_identity = self._snapshot_config_state().repo_identity
        self_update_repo = (
            prepared_config.self_update.repo if prepared_config.self_update else None
        )
        prepared_identity_states: dict[str, RepoState] = {}
        prepared_new_locks: dict[str, threading.Lock] = {}
        for name, repo_cfg in prepared_config.repos.items():
            old_config = resident_identity.get(name)
            checkout_identity_unchanged = old_config is not None and (
                old_config.url,
                old_config.path,
                old_config.branch,
            ) == (repo_cfg.url, repo_cfg.path, repo_cfg.branch)
            if checkout_identity_unchanged:
                continue
            state = RepoState(name=name, config=repo_cfg.model_copy(deep=True))
            repo_path = self.config_dir / repo_cfg.path
            if repo_path.exists():
                try:
                    state.last_head = (
                        self._active_self_head
                        if name == self_update_repo
                        and self._active_self_head is not None
                        else get_head(repo_path)
                    )
                except GitError as error:
                    state.fetch_error = bounded_redact_text(str(error))
            prepared_identity_states[name] = state
            if old_config is None:
                prepared_new_locks[name] = threading.Lock()
        with self._config_reload_lock:
            if self._config_generation != expected_generation:
                raise StableDeploymentError(
                    "CONFIG_GENERATION_CHANGED",
                    "resident config changed while preparing a replacement",
                )
            repo_states: dict[str, RepoState] = {}
            pull_locks: dict[str, threading.Lock] = {}
            for name, repo_cfg in prepared_config.repos.items():
                current = self._repo_states.get(name)
                prepared = prepared_identity_states.get(name)
                if prepared is not None:
                    repo_states[name] = prepared
                    pull_locks[name] = (
                        prepared_new_locks[name]
                        if current is None
                        else self._pull_locks[name]
                    )
                    continue
                assert current is not None
                repo_states[name] = RepoState(
                    name=name,
                    config=repo_cfg.model_copy(deep=True),
                    last_head=current.last_head,
                    last_fetch=current.last_fetch,
                    fetch_error=current.fetch_error,
                    pending_changes=deepcopy(current.pending_changes),
                )
                pull_locks[name] = self._pull_locks[name]
            self.config = prepared_config
            self.poll_interval = prepared_config.poll_interval
            self._enabled_services = enabled_services
            self._dependency_graph = dependency_graph
            self._startup_order = startup_order
            self._shutdown_order = shutdown_order
            self._repo_states = repo_states
            self._pull_locks = pull_locks
            self._self_repo = self_update_repo
            self._config_generation += 1
            return self._config_generation

    def _require_config_generation(self, snapshot: RunnerConfigSnapshot) -> None:
        """Fail closed before an irreversible action after config drift."""

        with self._config_reload_lock:
            if snapshot.generation != self._config_generation:
                raise StableDeploymentError(
                    "CONFIG_GENERATION_CHANGED",
                    "resident config changed during release preparation",
                )

    @staticmethod
    def _restore_failed_activation(repo_path: Path, previous_head: str) -> None:
        """Restore and verify the checkout before propagating activation failure."""

        try:
            if get_head(repo_path) != previous_head:
                reset_repo_to(repo_path, previous_head)
            if get_head(repo_path) != previous_head:
                raise RuntimeError("previous HEAD equality verification failed")
        except Exception as recovery_error:
            raise StableDeploymentError(
                "RECOVERY_FAILED",
                f"failed to restore checkout after activation error: {recovery_error}",
            ) from recovery_error

    def get_startup_order(self) -> list[str]:
        """Get the order in which services should start.

        Returns:
            List of service names in startup order
        """
        return list(self._snapshot_config_state().startup_order)

    def get_shutdown_order(self) -> list[str]:
        """Get the order in which services should stop.

        Returns:
            List of service names in shutdown order (reverse of startup)
        """
        return list(self._snapshot_config_state().shutdown_order)

    def get_affected_services(self, repo_name: str) -> list[str]:
        """Get services affected by changes to a repository.

        Args:
            repo_name: Name of the repository

        Returns:
            List of service names that depend on this repo
        """
        return list(self._snapshot_repo_runtime(repo_name).affected_services)

    def execute_hook(self, service_name: str, hook_name: str) -> bool:
        """Execute a lifecycle hook for a service.

        Args:
            service_name: Name of the service
            hook_name: Name of the hook (e.g., "post_pull")

        Returns:
            True if hook executed successfully or doesn't exist
        """
        snapshot = self._snapshot_config_state()
        if service_name not in snapshot.enabled_services:
            return True

        config = snapshot.enabled_services[service_name]
        if not config.hooks:
            return True

        hook_cmd = getattr(config.hooks, hook_name, None)
        if not hook_cmd:
            return True

        # Determine working directory
        cwd = self.config_dir
        if config.cwd:
            cwd = self.config_dir / config.cwd

        return self._execute_hook_command(
            service_name, hook_name, hook_cmd, cwd, config.hooks.timeout
        )

    def execute_repo_hook(self, repo_name: str, hook_name: str) -> bool:
        """Run a repository hook from the repository directory."""
        config = self._snapshot_repo_runtime(repo_name).config
        if not config.hooks:
            return True
        hook_cmd = getattr(config.hooks, hook_name, None)
        if not hook_cmd:
            return True
        return self._execute_hook_command(
            repo_name,
            hook_name,
            hook_cmd,
            self.config_dir / config.path,
            config.hooks.timeout,
        )

    def _execute_hook_command(
        self, owner: str, hook_name: str, hook_cmd: str, cwd: Path, timeout: int
    ) -> bool:
        # Substitute {root} placeholder with the absolute config directory path,
        # mirroring the same pattern used in installer/mechanical.py _apply_config_template
        hook_cmd = hook_cmd.replace("{root}", str(self.config_dir))

        # On Windows, cmd.exe cannot parse "./path" — it treats "." as a command
        # name and fails with "'.' is not recognized".  Resolve all "./" prefixes
        # to the absolute config directory so cmd.exe receives a valid path.
        if os.name == "nt":
            config_prefix = str(self.config_dir).replace("\\", "/") + "/"
            hook_cmd = re.sub(r"(?<![.\w])\./", config_prefix, hook_cmd)

        redaction_values = sensitive_values(os.environ)
        logger.info(
            "Executing %s hook for %s: %s",
            hook_name,
            owner,
            redact_text(hook_cmd, redaction_values),
        )

        try:
            # Use shell=True when the command contains shell operators (&&, ||,
            # ;, |) so they are interpreted correctly on all platforms.
            # On Windows this is always needed for .cmd/.bat executables too.
            shell_operators = re.search(r"&&|\|\||[;|]", hook_cmd)
            if os.name == "nt" or shell_operators:
                run_cmd: str | list[str] = hook_cmd
                shell = True
            else:
                run_cmd = shlex.split(hook_cmd)
                shell = False

            subprocess.run(
                run_cmd,
                cwd=cwd,
                check=True,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=shell,
                env=sanitized_child_env(),
            )
            logger.info(f"Hook {hook_name} for {owner} completed successfully")
            return True
        except subprocess.CalledProcessError as e:
            logger.error(
                "Hook %s for %s failed: %s",
                hook_name,
                owner,
                _command_failure_message(
                    CommandSpec(name="lifecycle-hook", command=hook_cmd),
                    e,
                    redaction_values,
                ),
            )
            return False
        except subprocess.TimeoutExpired as e:
            logger.error(
                "Hook %s for %s timed out: %s",
                hook_name,
                owner,
                _command_timeout_message(
                    CommandSpec(name="lifecycle-hook", command=hook_cmd),
                    e,
                    redaction_values,
                    timeout_seconds=timeout,
                ),
            )
            return False
        except Exception as e:
            logger.error(
                "Hook %s for %s failed: %s",
                hook_name,
                owner,
                redact_text(str(e), redaction_values),
            )
            return False

    def start_services(self) -> None:
        """Start services and always release startup deployment leases."""
        self._load_self_update_handover()
        try:
            self._start_services_in_dependency_order()
        finally:
            for repo_name, context in tuple(self._startup_node_deploy_reports.items()):
                self._startup_node_deploy_reports.pop(repo_name, None)
                try:
                    runtime = self._snapshot_repo_runtime(repo_name)
                    local_head = get_head(self.config_dir / runtime.config.path)
                except Exception:
                    local_head = context.started_local_head
                self._finish_node_deploy_report(
                    context,
                    local_head=local_head,
                    error="startup deployment did not reach a terminal service state",
                )
            self._release_startup_repo_locks()
            self._discard_unclaimed_handover_entries()

    def _start_services_in_dependency_order(self) -> None:
        """Start all enabled services in dependency order.

        On first start, executes post_pull hooks only for services whose repos
        were actually updated during the startup pull pass. Restarting Haniel is
        a controlled downtime window for pulling all repos, but unchanged repos
        should not pay rebuild cost.

        Services that do not need an updated repository start first. Each group
        of services tied to an updated repository then builds and starts on its
        own lane, so one slow post_pull build cannot hold the rest down.
        """
        config_snapshot = self._snapshot_config_state()
        enabled_services = config_snapshot.enabled_services
        startup_order = list(config_snapshot.startup_order)
        startup_report_errors: dict[str, list[str]] = {}
        logger.info(f"Starting services in order: {startup_order}")

        if self._stop_event.is_set():
            logger.info("Skipping service startup because shutdown was requested")
            return

        run_startup_hooks = not self._post_pull_executed
        self._post_pull_executed = True
        updated_repos = set(self._startup_updated_repos) | set(
            self._startup_manifest_updates
        )
        marker_repos = (
            self._legacy_post_pull_marker_repos(config_snapshot)
            if run_startup_hooks
            else set()
        )
        if run_startup_hooks:
            # Repos not updated at this startup and never recorded keep their
            # current build: record HEAD as the baseline instead of rebuilding.
            self._record_startup_legacy_baselines(marker_repos, updated_repos)

        immediate_services, lanes = self._split_startup_service_groups(
            enabled_services, startup_order
        )
        if immediate_services:
            logger.info(
                "Starting services without startup repository updates: %s",
                immediate_services,
            )
        self._startup_starts = _StartupStarts()
        try:
            for name in immediate_services:
                if self._stop_event.is_set():
                    logger.info(
                        "Stopping service startup because shutdown was requested"
                    )
                    return
                self._start_startup_service(
                    name, enabled_services, set(), startup_report_errors
                )

            if lanes:
                self._run_startup_lanes(
                    lanes,
                    enabled_services,
                    startup_order,
                    startup_report_errors,
                    run_startup_hooks=run_startup_hooks,
                    marker_repos=marker_repos,
                )
        finally:
            self._startup_starts.join()

    def _split_startup_service_groups(
        self,
        enabled_services: dict[str, ServiceConfig],
        startup_order: list[str],
    ) -> tuple[list[str], list[_StartupLane]]:
        """Split startup work into the immediate group and updated-repo lanes.

        A service joins a lane when it shares an updated repository, is a
        deployment target of an updated release-manifest repository, or depends
        on a lane service through ``after``. Services that a lane service
        depends on are not pulled in: an unchanged prerequisite starts with the
        immediate group before any lane runs.
        """
        updated_repos = set(self._startup_updated_repos) | set(
            self._startup_manifest_updates
        )
        adjacency: dict[str, set[str]] = {}
        dependents: dict[str, list[str]] = {}

        def link(left: str, right: str) -> None:
            adjacency.setdefault(left, set()).add(right)
            adjacency.setdefault(right, set()).add(left)

        for repo_name in updated_repos:
            adjacency.setdefault(f"repo:{repo_name}", set())

        for service_name in startup_order:
            service = enabled_services[service_name]
            service_node = f"service:{service_name}"
            adjacency.setdefault(service_node, set())
            if service.repo in updated_repos:
                link(service_node, f"repo:{service.repo}")
            for dependency in service.after:
                if dependency in enabled_services:
                    dependents.setdefault(dependency, []).append(service_name)

        for repo_name in self._startup_manifest_updates:
            for service_name in self._startup_manifest_affected_services(
                repo_name, enabled_services, startup_order
            ):
                if service_name in enabled_services:
                    link(f"repo:{repo_name}", f"service:{service_name}")

        groups: list[set[str]] = []
        remaining = set(adjacency)
        while remaining:
            root = remaining.pop()
            group = {root}
            stack = [root]
            while stack:
                node = stack.pop()
                for neighbor in adjacency[node]:
                    if neighbor in remaining:
                        remaining.discard(neighbor)
                        group.add(neighbor)
                        stack.append(neighbor)
            groups.append(group)

        # Pull dependents into the lane of the service they wait for. A
        # dependent that reaches two lanes merges them, because one service may
        # only start once.
        owner: dict[str, int] = {}
        for index, group in enumerate(groups):
            for node in group:
                owner[node] = index
        pending = [
            node.split(":", 1)[1]
            for group in groups
            if any(node.startswith("repo:") for node in group)
            for node in group
            if node.startswith("service:")
        ]
        while pending:
            service_name = pending.pop()
            target = owner[f"service:{service_name}"]
            for dependent in dependents.get(service_name, ()):
                source = owner[f"service:{dependent}"]
                if source == target:
                    continue
                for node in groups[source]:
                    owner[node] = target
                    groups[target].add(node)
                groups[source] = set()
                pending.extend(
                    node.split(":", 1)[1]
                    for node in groups[target]
                    if node.startswith("service:")
                )

        order_index = {name: index for index, name in enumerate(startup_order)}
        immediate: list[str] = []
        lane_entries: list[tuple[int, str, _StartupLane]] = []
        for group in groups:
            repos = sorted(
                node.split(":", 1)[1] for node in group if node.startswith("repo:")
            )
            services = sorted(
                (
                    node.split(":", 1)[1]
                    for node in group
                    if node.startswith("service:")
                ),
                key=order_index.__getitem__,
            )
            if not repos:
                immediate.extend(services)
                continue
            lane_entries.append(
                (
                    order_index[services[0]] if services else len(startup_order),
                    repos[0],
                    _StartupLane(repos=tuple(repos), services=tuple(services)),
                )
            )
        immediate.sort(key=order_index.__getitem__)
        lane_entries.sort(key=lambda entry: (entry[0], entry[1]))
        return immediate, [entry[2] for entry in lane_entries]

    def _startup_manifest_affected_services(
        self,
        repo_name: str,
        enabled_services: dict[str, ServiceConfig],
        startup_order: list[str],
    ) -> list[str]:
        """Services a startup manifest deployment restarts for one repository."""
        reload_plan = self._startup_manifest_reload_plans.get(repo_name)
        if reload_plan is not None:
            return list(reload_plan.new_affected)
        return [
            name for name in startup_order if enabled_services[name].repo == repo_name
        ]

    def _record_startup_legacy_baselines(
        self,
        marker_repos: set[str],
        updated_repos: set[str],
    ) -> None:
        """Record the current HEAD of unmodified marker repos as their baseline."""
        recorded = read_legacy_post_pull_commits(self.config_dir)
        baselines: dict[str, str] = {}
        for repo_name in sorted(marker_repos - updated_repos):
            if repo_name in recorded:
                continue
            try:
                runtime = self._snapshot_repo_runtime(repo_name)
                baselines[repo_name] = get_head(self.config_dir / runtime.config.path)
            except (GitError, ValueError) as error:
                logger.warning(
                    "Cannot record baseline post_pull commit for %s: %s",
                    repo_name,
                    error,
                )
        if self._persist_legacy_build_completions(baselines):
            sync_disk()

    def _run_startup_lanes(
        self,
        lanes: list[_StartupLane],
        enabled_services: dict[str, ServiceConfig],
        startup_order: list[str],
        startup_report_errors: dict[str, list[str]],
        *,
        run_startup_hooks: bool,
        marker_repos: set[str],
    ) -> None:
        """Run updated-repository lanes concurrently and merge their reports."""
        lane_reports: list[dict[str, list[str]]] = []
        errors: list[BaseException] = []
        errors_lock = threading.Lock()

        def run_lane(lane: _StartupLane, lane_report: dict[str, list[str]]) -> None:
            try:
                self._run_startup_lane(
                    lane,
                    enabled_services,
                    startup_order,
                    lane_report,
                    run_startup_hooks=run_startup_hooks,
                    marker_repos=marker_repos,
                )
            except BaseException as error:
                with errors_lock:
                    errors.append(error)

        with ThreadPoolExecutor(
            max_workers=min(4, len(lanes)),
            thread_name_prefix="startup-lane",
        ) as executor:
            futures = []
            for lane in lanes:
                lane_report: dict[str, list[str]] = {}
                lane_reports.append(lane_report)
                futures.append(executor.submit(run_lane, lane, lane_report))
            for future in futures:
                future.result()

        for lane_report in lane_reports:
            for repo_name, messages in lane_report.items():
                startup_report_errors.setdefault(repo_name, []).extend(messages)
        if errors:
            raise errors[0]

    def _run_startup_lane(
        self,
        lane: _StartupLane,
        enabled_services: dict[str, ServiceConfig],
        startup_order: list[str],
        startup_report_errors: dict[str, list[str]],
        *,
        run_startup_hooks: bool,
        marker_repos: set[str],
    ) -> None:
        logger.info(
            "Starting startup lane: repos=%s services=%s",
            list(lane.repos),
            list(lane.services),
        )
        try:
            blocked_repos = (
                self._run_lane_startup_post_pull(
                    lane,
                    enabled_services,
                    startup_report_errors,
                    marker_repos=marker_repos,
                )
                if run_startup_hooks
                else set()
            )
            self._start_lane_services(
                lane,
                enabled_services,
                startup_order,
                blocked_repos,
                startup_report_errors,
            )
            # A stop request leaves startup reports to start_services so the
            # finalizer closes them as not reaching a terminal state.
            if not self._stop_event.is_set():
                for repo_name in sorted(
                    self._startup_updated_repos.intersection(lane.repos)
                ):
                    node_report = self._startup_node_deploy_reports.pop(repo_name, None)
                    if node_report is None:
                        continue
                    errors = startup_report_errors.get(repo_name, [])
                    self._finish_node_deploy_report(
                        node_report,
                        local_head=get_head(
                            self.config_dir
                            / self._snapshot_repo_runtime(repo_name).config.path
                        ),
                        error="; ".join(errors) if errors else None,
                    )
        finally:
            logger.info(
                "Startup lane complete: repos=%s services=%s",
                list(lane.repos),
                list(lane.services),
            )

    def _run_lane_startup_post_pull(
        self,
        lane: _StartupLane,
        enabled_services: dict[str, ServiceConfig],
        startup_report_errors: dict[str, list[str]],
        *,
        marker_repos: set[str],
    ) -> set[str]:
        """Run this lane's startup post_pull hooks and record its build results."""
        legacy_repos = self._startup_updated_repos.intersection(lane.repos)
        if not legacy_repos:
            return set()
        hook_failures: dict[str, list[str]] = {}
        for repo_name in sorted(legacy_repos):
            if self._stop_event.is_set():
                logger.info("Stopping startup hooks because shutdown was requested")
                return set()
            if not self.execute_repo_hook(repo_name, "post_pull"):
                hook_failures.setdefault(repo_name, []).append(repo_name)
                startup_report_errors.setdefault(repo_name, []).append(
                    f"post_pull hook failed for repository {repo_name}"
                )
        for name in lane.services:
            if self._stop_event.is_set():
                logger.info("Stopping startup hooks because shutdown was requested")
                return set()
            service = enabled_services[name]
            if service.repo in legacy_repos:
                if not self.execute_hook(name, "post_pull"):
                    hook_failures.setdefault(service.repo, []).append(name)
                    startup_report_errors.setdefault(service.repo, []).append(
                        f"post_pull hook failed for {name}"
                    )

        blocked_repos, recovered = self._resolve_startup_post_pull_failures(
            hook_failures,
            list(lane.services),
            enabled_services,
            startup_report_errors,
        )
        sync_disk()
        completed: dict[str, str] = dict(recovered)
        for repo_name in sorted(legacy_repos):
            if (
                repo_name not in marker_repos
                or repo_name in hook_failures
                or repo_name in blocked_repos
            ):
                continue
            try:
                runtime = self._snapshot_repo_runtime(repo_name)
                completed[repo_name] = get_head(self.config_dir / runtime.config.path)
            except (GitError, ValueError) as error:
                logger.warning(
                    "Cannot record completed post_pull for %s: %s",
                    repo_name,
                    error,
                )
        if self._persist_legacy_build_completions(completed):
            sync_disk()
        return blocked_repos

    def _start_startup_service(
        self,
        name: str,
        enabled_services: dict[str, ServiceConfig],
        blocked_repos: set[str],
        startup_report_errors: dict[str, list[str]],
    ) -> None:
        """Start one non-manifest service during startup.

        A service with ``after`` is started once its dependencies are ready,
        without holding back services that do not depend on it.
        """
        dependencies = [
            dependency
            for dependency in enabled_services[name].after
            if dependency in enabled_services
        ]
        self._startup_starts.submit(
            name,
            dependencies,
            lambda: self._start_startup_service_now(
                name, enabled_services, blocked_repos, startup_report_errors
            ),
        )

    def _start_startup_service_now(
        self,
        name: str,
        enabled_services: dict[str, ServiceConfig],
        blocked_repos: set[str],
        startup_report_errors: dict[str, list[str]],
    ) -> None:
        if self._stop_event.is_set():
            return
        if self.process_manager.is_running(name):
            logger.info("Service already running after handover: %s", name)
            return
        repo_name = enabled_services[name].repo
        if repo_name in blocked_repos:
            logger.error(
                "Not starting %s: repository %s has no completed post_pull build",
                name,
                repo_name,
            )
            startup_report_errors.setdefault(repo_name, []).append(
                f"service start skipped for {name}"
            )
            return
        unready = self._unready_dependencies(name, enabled_services)
        if unready:
            if self._stop_event.is_set():
                return
            logger.error(
                "%s skipped: dependency %s not ready; will start when it becomes ready",
                name,
                ", ".join(unready),
            )
            self._remember_dependency_skip(name)
            startup_report_errors.setdefault(repo_name, []).append(
                f"service start skipped for {name}: dependency "
                f"{', '.join(unready)} failed"
            )
            not_running = [
                dependency
                for dependency in unready
                if not self.process_manager.is_running(dependency)
            ]
            if not_running:
                self._schedule_restart_after_dependency_block(name, not_running)
            return
        if not self._start_service(name):
            startup_report_errors.setdefault(repo_name, []).append(
                f"service start failed for {name}"
            )

    def _unready_dependencies(
        self,
        name: str,
        services: dict[str, ServiceConfig],
    ) -> list[str]:
        """Wait for each enabled ``after`` dependency; return those that failed.

        A dependency is ready when it is running and, if it has a ``ready``
        condition, that condition holds within its ``ready_timeout``.
        """
        return [
            dependency
            for dependency in services[name].after
            if dependency in services
            and not self._wait_for_service_ready(dependency, services[dependency])
        ]

    def _wait_for_service_ready(self, name: str, config: ServiceConfig) -> bool:
        timeout = effective_ready_timeout(
            config, self.process_manager.DEFAULT_READY_TIMEOUT
        )
        deadline = time.monotonic() + timeout
        while self.process_manager.is_running(name):
            remaining = deadline - time.monotonic()
            if self.process_manager.wait_for_ready(
                name, timeout=min(1.0, max(remaining, 0.05))
            ):
                return self.process_manager.is_running(name)
            if remaining <= 0 or self._stop_event.is_set():
                return False
        return False

    def _start_lane_services(
        self,
        lane: _StartupLane,
        enabled_services: dict[str, ServiceConfig],
        startup_order: list[str],
        blocked_repos: set[str],
        startup_report_errors: dict[str, list[str]],
    ) -> None:
        """Start a lane's services and run its manifest deployments in order."""
        manifest_services = {
            repo_name: self._startup_manifest_affected_services(
                repo_name, enabled_services, startup_order
            )
            for repo_name in lane.repos
            if repo_name in self._startup_manifest_updates
        }
        handled_manifest_services: set[str] = set()
        for name in lane.services:
            if self._stop_event.is_set():
                logger.info("Stopping service startup because shutdown was requested")
                break
            if name in handled_manifest_services:
                continue
            repo_name = enabled_services[name].repo
            if repo_name in self._startup_manifest_updates:
                if self.process_manager.is_running(name):
                    logger.info("Service already running after handover: %s", name)
                    continue
                reload_plan = self._startup_manifest_reload_plans.get(repo_name)
                affected = (
                    list(reload_plan.new_affected)
                    if reload_plan is not None
                    else manifest_services[repo_name]
                )
                handled_manifest_services.update(affected)
                self._run_startup_manifest_deployment(repo_name, affected, reload_plan)
                continue
            self._start_startup_service(
                name, enabled_services, blocked_repos, startup_report_errors
            )
        self._startup_starts.wait_settled(lane.services)

    def _run_startup_manifest_deployment(
        self,
        repo_name: str,
        affected: list[str],
        reload_plan: "HandoverReloadPlan | None",
    ) -> None:
        """Run one startup manifest deployment and close its node report."""
        config_kwargs = (
            {
                "quiesce_services": list(reload_plan.quiesce_services),
                "config_digest": reload_plan.config_digest,
                "service_environment_bindings": (reload_plan.service_environment_map()),
            }
            if reload_plan is not None
            else {}
        )
        try:
            startup_snapshot = self._startup_manifest_config_snapshots.get(repo_name)
            if startup_snapshot is not None:
                self._require_config_generation(startup_snapshot)
            snapshot_kwargs = (
                {"config_snapshot": startup_snapshot}
                if startup_snapshot is not None
                else {}
            )
            run_manifest_deployment(
                self,
                repo_name,
                affected,
                self._startup_manifest_updates[repo_name],
                desired_running=set(affected),
                branch=self._snapshot_repo_runtime(repo_name).config.branch,
                expected_operation=self._startup_manifest_operations.get(
                    repo_name, "upgrade"
                ),
                request_id=self._startup_manifest_request_ids.get(
                    repo_name, f"startup-resume-{repo_name}"
                ),
                **snapshot_kwargs,
                **config_kwargs,
            )
            node_report = self._startup_node_deploy_reports.pop(repo_name, None)
            if node_report is not None:
                self._finish_node_deploy_report(
                    node_report,
                    local_head=get_head(
                        self.config_dir
                        / self._snapshot_repo_runtime(repo_name).config.path
                    ),
                )
        except _OPERATIONAL_DEPLOYMENT_ERRORS as error:
            code = stable_deployment_error_code(error)
            request_id = self._startup_manifest_request_ids.get(
                repo_name, f"startup-resume-{repo_name}"
            )
            try:
                self._deployment_state_store().fail_handover_if_current(
                    repo_name,
                    request_id,
                    code,
                    str(error),
                )
            except Exception as journal_error:
                logger.error(
                    "Failed to persist startup deployment failure for %s [%s]: %s",
                    repo_name,
                    code,
                    journal_error,
                )
            logger.error(
                "Startup deployment failed for %s [%s]; continuing service "
                "lifecycle: %s",
                repo_name,
                code,
                bounded_redact_text(str(error)),
            )
            node_report = self._startup_node_deploy_reports.pop(repo_name, None)
            if node_report is not None:
                try:
                    report_local_head = get_head(
                        self.config_dir
                        / self._snapshot_repo_runtime(repo_name).config.path
                    )
                except Exception:
                    report_local_head = node_report.started_local_head
                self._finish_node_deploy_report(
                    node_report,
                    local_head=report_local_head,
                    error=f"{code}: {error}",
                )
            if code == "CONFIG_GENERATION_CHANGED":
                current_services = self._snapshot_config_state().enabled_services
                for service_name in affected:
                    if (
                        service_name in current_services
                        and not self.process_manager.is_running(service_name)
                    ):
                        if not self._start_service(service_name):
                            raise RuntimeError(
                                "failed to restore startup service after "
                                f"config generation drift: {service_name}"
                            )
        except Exception as error:
            node_report = self._startup_node_deploy_reports.pop(repo_name, None)
            if node_report is not None:
                try:
                    report_local_head = get_head(
                        self.config_dir
                        / self._snapshot_repo_runtime(repo_name).config.path
                    )
                except Exception:
                    report_local_head = node_report.started_local_head
                self._finish_node_deploy_report(
                    node_report,
                    local_head=report_local_head,
                    error=str(error),
                )
            raise

    def _legacy_post_pull_marker_repos(
        self, snapshot: RunnerConfigSnapshot
    ) -> set[str]:
        """Repos whose completed legacy post_pull build must be recorded."""
        targets: set[str] = set()
        for repo_name, repo_config in snapshot.repo_identity.items():
            if repo_name == snapshot.self_repo or repo_config.release_manifest:
                continue
            if repo_config.hooks is not None and repo_config.hooks.post_pull:
                targets.add(repo_name)
                continue
            for service_name in snapshot.startup_order:
                service = snapshot.enabled_services[service_name]
                if (
                    service.repo == repo_name
                    and service.hooks is not None
                    and service.hooks.post_pull
                ):
                    targets.add(repo_name)
                    break
        return targets

    def _resolve_startup_post_pull_failures(
        self,
        hook_failures: dict[str, list[str]],
        startup_order: list[str],
        enabled_services: dict[str, ServiceConfig],
        startup_report_errors: dict[str, list[str]],
    ) -> tuple[set[str], dict[str, str]]:
        """Roll failed startup post_pull builds back to the last completed commit.

        Returns the repos that may not start and the commits whose build was
        restored by rollback.
        """
        blocked: set[str] = set()
        recovered: dict[str, str] = {}
        if not hook_failures:
            return blocked, recovered
        markers = read_legacy_post_pull_commits(self.config_dir)
        for repo_name in sorted(hook_failures):
            try:
                runtime = self._snapshot_repo_runtime(repo_name)
            except ValueError:
                continue
            repo_path = self.config_dir / runtime.config.path
            recorded = markers.get(repo_name)
            try:
                current_head = get_head(repo_path)
            except GitError as error:
                logger.warning(
                    "Cannot read HEAD of %s after post_pull failure: %s",
                    repo_name,
                    error,
                )
                current_head = None
            if recorded is not None and recorded != current_head:
                recover_to: str | None = recorded
            else:
                recover_to = self._startup_updated_repo_heads.get(repo_name)

            rerun_failed: list[str] = []
            if recover_to is not None:
                if (
                    runtime.config.pull_strategy or "merge"
                ) == "merge" and _tracked_worktree_dirty(repo_path):
                    blocked.add(repo_name)
                    message = (
                        f"post_pull failed; not rolling back {repo_name}: "
                        "merge checkout has uncommitted tracked changes"
                    )
                    startup_report_errors.setdefault(repo_name, []).append(message)
                    logger.error(message)
                    continue
                try:
                    reset_repo_to(repo_path, recover_to)
                except GitError as error:
                    logger.error(
                        "Failed to roll %s back to %s: %s",
                        repo_name,
                        recover_to,
                        error,
                    )
                    rerun_failed = ["rollback failed"]
                else:
                    if not self.execute_repo_hook(repo_name, "post_pull"):
                        rerun_failed.append(repo_name)
                    rerun_failed.extend(
                        name
                        for name in startup_order
                        if enabled_services[name].repo == repo_name
                        and not self.execute_hook(name, "post_pull")
                    )

            if recover_to is not None and not rerun_failed:
                recovered[repo_name] = recover_to
                startup_report_errors.setdefault(repo_name, []).append(
                    f"post_pull failed; rolled back to {recover_to}"
                )
                logger.warning(
                    "Rolled %s back to completed post_pull commit %s",
                    repo_name,
                    recover_to,
                )
                continue

            if recorded is not None:
                blocked.add(repo_name)
                startup_report_errors.setdefault(repo_name, []).append(
                    f"post_pull failed after rollback to {recover_to}; "
                    f"services using {repo_name} were not started"
                )
                logger.error(
                    "post_pull failed for %s even after rollback; not starting "
                    "its services",
                    repo_name,
                )
            else:
                logger.warning(
                    "post_pull failed for %s on the first startup after upgrade; "
                    "starting anyway because no completed build was recorded",
                    repo_name,
                )
        return blocked, recovered

    def _persist_legacy_build_completions(self, completions: dict[str, str]) -> bool:
        """Merge completed post_pull commits into the marker file."""
        if not completions:
            return False
        with self._startup_marker_lock:
            markers = read_legacy_post_pull_commits(self.config_dir)
            markers.update(completions)
            try:
                write_legacy_post_pull_commits(self.config_dir, markers)
            except OSError as error:
                logger.warning(
                    "Failed to record completed legacy post_pull builds: %s", error
                )
                return False
        return True

    def _record_legacy_build_completion(self, repo_name: str) -> None:
        """Sync and record one repo whose approved legacy post_pull succeeded."""
        try:
            runtime = self._snapshot_repo_runtime(repo_name)
        except ValueError:
            return
        if repo_name == self._self_repo or runtime.config.release_manifest:
            return
        repo_path = self.config_dir / runtime.config.path
        try:
            completed_head = get_head(repo_path)
        except GitError as error:
            logger.warning(
                "Cannot record completed post_pull for %s: %s", repo_name, error
            )
            return
        sync_disk()
        if self._persist_legacy_build_completions({repo_name: completed_head}):
            sync_disk()

    def _release_startup_repo_locks(self) -> None:
        """Release repo leases retained across startup manifest handover."""
        for repo_name, lease in tuple(self._startup_deployment_leases.items()):
            lease.__exit__(None, None, None)
            self._startup_deployment_leases.pop(repo_name, None)
            self._startup_manifest_reload_plans.pop(repo_name, None)
            self._startup_manifest_config_snapshots.pop(repo_name, None)
        for repo_name in tuple(self._startup_repo_locks):
            lock = self._startup_pull_locks.pop(repo_name, None)
            if lock is None:
                try:
                    lock = self._snapshot_repo_runtime(repo_name).pull_lock
                except ValueError:
                    lock = None
            if lock is not None and lock.locked():
                lock.release()
            self._startup_repo_locks.discard(repo_name)

    def _start_service(
        self,
        name: str,
        *,
        expected_env_path: str | None = None,
        expected_env_sha256: str | None = None,
        approved_env_snapshot: "ServiceEnvironmentFile | None" = None,
        propagate_failure: bool = False,
    ) -> bool:
        """Start a single service while holding its lifecycle lock.

        Args:
            name: Service name

        Returns:
            True if started successfully
        """
        with self.service_locks.hold(name):
            snapshot = self._snapshot_config_state()
            if name not in snapshot.enabled_services:
                return False

            if self.process_manager.is_running(name):
                logger.info("Service %s is already running; skipping start", name)
                return False

            config = snapshot.enabled_services[name]
            logger.info(f"Starting service: {name}")

            try:
                if not self.execute_hook(name, "pre_start"):
                    logger.error(f"pre_start hook failed for {name}, aborting start")
                    self._record_start_failure(name, "pre_start hook failed")
                    return False
                handover = self._take_handover_entry(name)
                if handover is not None and self._adopt_self_update_handover(
                    name, config, handover
                ):
                    return True
                self.process_manager.start_service(
                    name=name,
                    config=config,
                    ready_timeout=effective_ready_timeout(
                        config,
                        self.process_manager.DEFAULT_READY_TIMEOUT,
                    ),
                    on_ready=lambda n=name: self._on_service_ready(n),
                    on_crash=lambda exit_code, n=name: self._on_service_crash(
                        n, exit_code
                    ),
                    expected_env_path=expected_env_path,
                    expected_env_sha256=expected_env_sha256,
                    approved_env_snapshot=approved_env_snapshot,
                    log_relay=self._is_log_relay_target(name, config),
                )
                return True
            except Exception as e:
                failure = str(e)
                if not failure.startswith(f"Failed to start service {name}"):
                    failure = f"Failed to start service {name}: {failure}"
                logger.error(failure)
                if propagate_failure:
                    raise
                if self.process_manager.is_running(name):
                    logger.info(
                        "Service %s is already running; not scheduling a retry", name
                    )
                    return False
                self._schedule_start_failure_retry(name, str(e))
                return False

    def _is_log_relay_target(self, name: str, config: ServiceConfig) -> bool:
        """Whether this service's log stream must survive a Haniel replacement."""
        if config.repo is None or not relay_capable(config):
            return False
        try:
            runtime = self._snapshot_repo_runtime(config.repo)
        except ValueError:
            return False
        if not runtime.config.release_manifest:
            return False
        try:
            manifest = self._current_release_manifest(runtime)
        except (OSError, ValueError) as error:
            logger.warning(
                "Cannot read the release manifest of %s for %s; using direct pipes: %s",
                config.repo,
                name,
                error,
            )
            return False
        strategy = manifest.service_restart_strategies.get(name)
        return strategy is not None and strategy.mode in ("overlap", "adopt")

    def _current_release_manifest(
        self, runtime: RepoRuntimeSnapshot
    ) -> ReleaseManifest:
        assert runtime.config.release_manifest is not None
        repo_path = self.config_dir / runtime.config.path
        return ReleaseManifest.load(repo_path / runtime.config.release_manifest)

    def _load_self_update_handover(self) -> None:
        """Read and delete the handover state once before services start."""
        entries = read_self_update_handover(self.config_dir)
        with self._handover_lock:
            self._pending_handover = {entry.name: entry for entry in entries}
        if entries:
            logger.info(
                "Loaded self-update handover for: %s",
                ", ".join(sorted(entry.name for entry in entries)),
            )

    def _take_handover_entry(self, name: str) -> HandoverServiceState | None:
        with self._handover_lock:
            return self._pending_handover.pop(name, None)

    def _discard_unclaimed_handover_entries(self) -> None:
        with self._handover_lock:
            remaining = sorted(self._pending_handover)
            self._pending_handover.clear()
        for name in remaining:
            logger.warning(
                "Self-update handover for %s was not adopted because the "
                "service did not start in this startup",
                name,
            )

    def _adopt_self_update_handover(
        self,
        name: str,
        config: ServiceConfig,
        entry: HandoverServiceState,
    ) -> bool:
        """Take over the process the previous Haniel kept.

        ``overlap`` starts a replacement beside it; ``adopt`` keeps the same
        PID and only checks that it is still the service.
        """
        reason = self._handover_mismatch(name, config, entry)
        if reason is not None:
            logger.info(
                "Self-update handover for %s skipped: %s; starting normally",
                name,
                reason,
            )
            if entry.mode == "adopt":
                self.process_manager.retire_inherited_pid(name, config, entry.pid)
            return False
        if entry.mode == "adopt":
            return self._adopt_inherited_process(name, config, entry)
        ready_timeout = effective_ready_timeout(
            config, self.process_manager.DEFAULT_READY_TIMEOUT
        )
        try:
            adopted = self.process_manager.adopt_handover_service(
                name,
                config,
                previous_pid=entry.pid,
                exit_timeout=entry.exit_timeout_sec,
                ready_timeout=ready_timeout,
                on_ready=lambda n=name: self._on_service_ready(n),
                on_crash=lambda exit_code, n=name: self._on_service_crash(n, exit_code),
                log_relay=self._is_log_relay_target(name, config),
            )
        except Exception as error:
            logger.warning(
                "Self-update handover for %s failed: %s; starting normally",
                name,
                bounded_redact_text(str(error)),
            )
            return False
        if not adopted:
            logger.info("Self-update handover for %s fell back to a normal start", name)
        return adopted

    def _adopt_inherited_process(
        self,
        name: str,
        config: ServiceConfig,
        entry: HandoverServiceState,
    ) -> bool:
        """Keep the previous Haniel's process running under this Haniel."""
        try:
            adopted = self.process_manager.adopt_inherited_pid(
                name,
                config,
                pid=entry.pid,
                on_ready=lambda n=name: self._on_service_ready(n),
                on_crash=lambda exit_code, n=name: self._on_service_crash(n, exit_code),
            )
        except Exception as error:
            logger.warning(
                "Self-update adoption of %s failed: %s; starting normally",
                name,
                bounded_redact_text(str(error)),
            )
            self.process_manager.retire_inherited_pid(name, config, entry.pid)
            return False
        if not adopted:
            logger.info("Self-update handover for %s fell back to a normal start", name)
        return adopted

    def _handover_mismatch(
        self,
        name: str,
        config: ServiceConfig,
        entry: HandoverServiceState,
    ) -> str | None:
        """Return the first reason the recorded process cannot be adopted."""
        if config.repo is None:
            return "service has no repository"
        if entry.repo != config.repo:
            return f"repository changed from {entry.repo} to {config.repo}"
        try:
            runtime = self._snapshot_repo_runtime(config.repo)
        except ValueError:
            return f"repository {config.repo} is not configured"
        if not runtime.config.release_manifest:
            return f"repository {config.repo} has no release manifest"
        try:
            head = get_head(self.config_dir / runtime.config.path)
        except GitError as error:
            return f"cannot read the repository HEAD: {error}"
        if head != entry.head:
            return f"repository HEAD moved from {entry.head[:12]} to {head[:12]}"
        try:
            manifest = self._current_release_manifest(runtime)
        except (OSError, ValueError) as error:
            return f"cannot read the release manifest: {error}"
        strategy = manifest.service_restart_strategies.get(name)
        if strategy is None:
            return "the release manifest no longer declares a handover mode"
        if strategy.mode != entry.mode:
            return f"the handover mode changed from {entry.mode} to {strategy.mode}"
        if not self.process_manager.platform.is_pid_running(entry.pid):
            return f"previous process {entry.pid} is gone"
        if self.process_manager.platform.is_pid_zombie(entry.pid):
            return f"previous process {entry.pid} is gone"
        if not pid_matches_service(self.process_manager.platform, entry.pid, config):
            return f"previous process {entry.pid} does not match the service"
        return None

    def _on_service_ready(self, name: str) -> None:
        """Called when a service becomes ready."""
        logger.info(f"Service {name} is ready")
        self._schedule_dependents_skipped_for(name)

    def _remember_dependency_skip(self, name: str) -> None:
        with self._restart_lock:
            self._dependency_skipped.add(name)

    def _schedule_dependents_skipped_for(self, ready_name: str) -> None:
        """Queue a start for services skipped because ``ready_name`` was not ready.

        A service stays remembered until every enabled dependency is running
        and ready; the polling loop performs the actual start.
        """
        with self._restart_lock:
            skipped = sorted(self._dependency_skipped)
        if not skipped:
            return
        enabled = self._snapshot_config_state().enabled_services
        for name in skipped:
            if name not in enabled:
                with self._restart_lock:
                    self._dependency_skipped.discard(name)
                continue
            dependencies = [d for d in enabled[name].after if d in enabled]
            if ready_name not in dependencies:
                continue
            if not all(self._is_ready_now(d) for d in dependencies):
                continue
            with self._restart_lock:
                self._dependency_skipped.discard(name)
            logger.info("Dependencies of %s are ready; scheduling its start", name)
            self._schedule_restart(name, 0)

    def _is_ready_now(self, name: str) -> bool:
        return self.process_manager.is_running(
            name
        ) and self.process_manager.wait_for_ready(name, timeout=0.05)

    def _record_start_failure(self, name: str, reason: str) -> None:
        """Record a pre-process start failure and schedule retry via backoff."""
        delay = self.health_manager.record_crash(name, exit_code=None, reason=reason)
        if delay > 0 and self.health_manager.should_restart(name):
            logger.info(
                "Scheduling restart of %s in %ss after start failure",
                name,
                delay,
            )
            self._schedule_restart(name, delay)
        else:
            logger.error("Circuit breaker open for %s, not restarting", name)

    def _schedule_start_failure_retry(self, name: str, reason: str) -> None:
        health = self.health_manager.get_health(name)
        if health.state != ServiceState.CRASHED:
            self._record_start_failure(name, reason)
            return

        if self.health_manager.should_restart(name):
            delay = health.get_restart_delay()
            logger.info(
                "Scheduling restart of %s in %ss after start failure",
                name,
                delay,
            )
            self._schedule_restart(name, delay)
        else:
            logger.error("Circuit breaker open for %s, not restarting", name)

    def _blocked_start_dependencies(self, name: str) -> list[str]:
        snapshot = self._snapshot_config_state()
        dependency_graph = DependencyGraph(snapshot.enabled_services)
        blockers = []
        for dependency in dependency_graph.get_dependencies(name):
            if (
                dependency in snapshot.enabled_services
                and not self.process_manager.is_running(dependency)
            ):
                blockers.append(dependency)
        return sorted(blockers)

    def _schedule_restart_after_dependency_block(
        self,
        name: str,
        blockers: list[str],
    ) -> None:
        circuit_open = []
        for dependency in blockers:
            health = self.health_manager.get_health(dependency)
            if health.state == ServiceState.CIRCUIT_OPEN:
                circuit_open.append(dependency)
        if circuit_open:
            logger.error(
                "Skipping restart of %s because dependency circuit is open: %s",
                name,
                ", ".join(circuit_open),
            )
            return

        with self._restart_lock:
            pending_recovery = [
                dependency
                for dependency in blockers
                if dependency in self._pending_restarts
                or dependency in self._restart_suppressed
            ]

        if not pending_recovery:
            logger.error(
                "Skipping restart of %s because dependencies are not running and "
                "not queued for recovery: %s",
                name,
                ", ".join(blockers),
            )
            return

        dependency_delays = [
            self.health_manager.get_health(dependency).get_restart_delay()
            for dependency in pending_recovery
        ]
        delay = max([self.health_manager.base_delay, *dependency_delays])
        logger.warning(
            "Skipping restart of %s until dependencies recover: %s. Retrying in %ss",
            name,
            ", ".join(blockers),
            delay,
        )
        self._schedule_restart(name, delay)

    def _on_service_crash(self, name: str, exit_code: int | None) -> None:
        """Called when a service crashes.

        Args:
            name: Service name
            exit_code: Exit code (None if signal)
        """
        logger.warning(f"Service {name} crashed with exit code {exit_code}")

        if self.health_manager.get_health(name).state == ServiceState.STOPPING:
            logger.info("Skipping restart schedule for intentionally stopping %s", name)
            return

        # record_crash returns the delay and handles circuit breaker atomically
        # Note: The crash is already recorded by ProcessManager's crash monitor,
        # so we just need to check if we should restart
        if self.health_manager.should_restart(name):
            health = self.health_manager.get_health(name)
            service = self._snapshot_config_state().config.services.get(name)
            delay = (
                service.restart_delay
                if service is not None and service.restart_delay is not None
                else health.get_restart_delay()
            )
            logger.info(f"Scheduling restart of {name} in {delay}s")
            self._schedule_restart(name, delay)
        else:
            logger.error(f"Circuit breaker open for {name}, not restarting")

    def _schedule_restart(self, name: str, delay: float) -> None:
        """Schedule a service restart after a delay.

        Args:
            name: Service name
            delay: Delay in seconds
        """
        with self._restart_lock:
            restart_time = time.time() + delay
            self._pending_restarts[name] = restart_time
        self._poll_wakeup.set()

    def _cancel_pending_restart(self, name: str) -> bool:
        """Cancel a pending service restart if one is queued.

        Returns:
            True when a queued restart was removed.
        """
        with self._restart_lock:
            if name not in self._pending_restarts:
                return False
            del self._pending_restarts[name]

        logger.info("Cancelled pending restart for %s", name)
        return True

    def _suppress_pending_restarts(self, names: list[str]) -> None:
        """Prevent scheduled restarts from racing a pull-owned restart."""
        if not names:
            return

        with self._restart_lock:
            for name in names:
                self._pending_restarts.pop(name, None)
            self._restart_suppressed.update(names)

    def _release_restart_suppression(self, names: list[str]) -> None:
        """Allow scheduled restarts again after pull restart ownership ends."""
        if not names:
            return

        with self._restart_lock:
            for name in names:
                self._restart_suppressed.discard(name)

    def _schedule_restarts_after_failed_deployment(
        self, stopped_services: set[str]
    ) -> None:
        """Bring back services a failed deployment stopped and left down.

        Recovery can fail after the handover stopped its writers, and the
        stop/start paths cancel their queued restarts. Suppression is already
        released when this runs, so the ordinary crash restart (with backoff)
        can take over. Services that were already stopped before the deployment
        and services that were disabled are left alone.
        """
        if not stopped_services:
            return

        snapshot = self._snapshot_config_state()
        for name in sorted(stopped_services):
            if name not in snapshot.enabled_services:
                logger.info(
                    "Not restarting %s after the failed deployment: service is "
                    "disabled",
                    name,
                )
                continue
            if self.process_manager.is_running(name):
                continue
            with self._restart_lock:
                suppressed = name in self._restart_suppressed
                queued = name in self._pending_restarts
            if suppressed or queued:
                continue
            logger.warning(
                "Scheduling restart of %s after the failed deployment left it stopped",
                name,
            )
            self._record_start_failure(
                name, "deployment failed while the service was stopped"
            )

    def stop_services(self, skip: frozenset[str] = frozenset()) -> bool:
        """Stop all services in reverse dependency order.

        ``skip`` names relay-backed services that the self-update handover
        keeps running; their pending restarts are still cancelled.
        """
        shutdown_order = self.get_shutdown_order()
        logger.info(f"Stopping services in order: {shutdown_order}")
        all_stopped = True

        for name in shutdown_order:
            self._cancel_pending_restart(name)
            if name in skip:
                if self.process_manager.is_running(name):
                    logger.info("Keeping %s running for the self-update handover", name)
                continue
            if self.process_manager.is_running(name):
                logger.info(f"Stopping service: {name}")
                if not self.process_manager.stop_service(name):
                    logger.error("Failed to stop service: %s", name)
                    all_stopped = False

        return all_stopped

    def _prepare_self_update_shutdown(self) -> None:
        """Stop managed services before allowing Haniel itself to update."""
        kept = self._arm_self_update_handover()
        if not self.stop_services(skip=kept):
            raise RuntimeError("Failed to stop all services for self-update")

    def _arm_self_update_handover(self) -> frozenset[str]:
        """Keep relay-backed services running and record what to adopt."""
        self._self_update_handover_services = frozenset()
        entries = self._self_update_handover_entries()
        if not entries:
            return frozenset()
        try:
            path = write_self_update_handover(self.config_dir, entries)
        except OSError as error:
            logger.warning(
                "Cannot write the self-update handover state; stopping every "
                "service: %s",
                error,
            )
            return frozenset()
        self._self_update_handover_services = frozenset(entry.name for entry in entries)
        logger.info(
            "Self-update handover prepared at %s for: %s",
            path,
            ", ".join(sorted(self._self_update_handover_services)),
        )
        return self._self_update_handover_services

    def _discard_self_update_handover(self) -> None:
        """Forget a prepared handover after the self-update was cancelled."""
        if not self._self_update_handover_services:
            return
        discard_self_update_handover(self.config_dir)
        self._self_update_handover_services = frozenset()
        logger.info("Discarded the self-update handover state after cancellation")

    def _self_update_handover_entries(self) -> list[HandoverServiceState]:
        entries: list[HandoverServiceState] = []
        for name, managed in self.process_manager.relay_backed_processes():
            config = managed.config
            if config.repo is None or managed.process is None:
                continue
            try:
                runtime = self._snapshot_repo_runtime(config.repo)
                if not runtime.config.release_manifest:
                    continue
                manifest = self._current_release_manifest(runtime)
                strategy = manifest.service_restart_strategies.get(name)
                if strategy is None:
                    continue
                head = get_head(self.config_dir / runtime.config.path)
            except (ValueError, OSError, GitError) as error:
                logger.warning(
                    "Not handing over %s: cannot resolve its repository state: %s",
                    name,
                    error,
                )
                continue
            entries.append(
                HandoverServiceState(
                    name=name,
                    pid=managed.process.pid,
                    repo=config.repo,
                    head=head,
                    exit_timeout_sec=strategy.exit_timeout_sec,
                    mode=strategy.mode,
                )
            )
        return entries

    def start(self) -> None:
        """Start the runner (services + poll loop + MCP server)."""
        with self._state_lock:
            if self._state.running:
                return
            if not self._stop_complete.is_set():
                raise RuntimeError(
                    "Cannot start ServiceRunner while stop is in progress"
                )
            self._stop_complete.clear()
            self._stop_error = None
            self._stop_event.clear()
            self._state.running = True
            self._state.start_time = datetime.now()

        logger.info("Starting ServiceRunner")

        if os.name == "posix":
            state_file = self.config_dir / "install.state"
            try:
                if state_file.exists() and state_file.stat().st_mode & 0o7177:
                    state_file.chmod(0o600)
            except OSError as error:
                logger.warning("Cannot restrict install state permissions: %s", error)

        # Initialize repo states (get current HEAD)
        self._init_repo_states()
        self._recover_interrupted_deployment_journals()
        self._sweep_stale_staging()
        self.lifecycle_control.cleanup_stale_runtime()

        # Consume self-update result from previous wrapper iteration (if any).
        # Done before MCP server starts so ws_handler.setup(loop) can broadcast it.
        pending_self_report = _read_orch_pending_deploy(self.config_dir) is not None
        self._last_self_update_result = _read_self_update_marker(
            self.config_dir, consume=not pending_self_report
        )
        if self._last_self_update_result is not None:
            logger.info(
                "Loaded self-update result: ok=%s err=%s",
                self._last_self_update_result.ok,
                self._last_self_update_result.error,
            )

        # Start MCP server if enabled
        self._start_mcp_server()

        # Start Slack bot if configured
        self._start_slack_bot()

        # Start orchestrator client if configured
        self._start_orch_client()

        if self._stop_event.is_set():
            logger.info("Skipping startup updates because shutdown was requested")
            return

        # Apply pending updates before starting services
        self._apply_startup_updates()

        if self._stop_event.is_set():
            logger.info("Skipping service startup because shutdown was requested")
            self._release_startup_repo_locks()
            return

        # Start services
        self.start_services()

        enqueue_startup_retro_reports(
            config=self._snapshot_config_state().config,
            config_dir=self.config_dir,
            orchestrator_client=self._orch_client,
            journal_store=self._deployment_state_store(),
            get_local_head=get_head,
        )

        if self._stop_event.is_set():
            logger.info("Skipping poll thread because shutdown was requested")
            return

        # Start poll loop in background
        self._poll_thread = threading.Thread(
            target=self._poll_loop,
            daemon=True,
        )
        self._poll_thread.start()

    def stop(self) -> None:
        """Stop the runner and wait for an already-running stop to finish."""
        current_thread_id = threading.get_ident()
        with self._state_lock:
            if self._state.running:
                self._state.running = False
                self._stop_complete.clear()
                self._stop_owner_thread_id = current_thread_id
                self._stop_error = None
                owns_stop = True
            elif self._stop_owner_thread_id == current_thread_id:
                # A cleanup callback may re-enter stop() on the owner thread.
                # The outer invocation remains responsible for completion.
                return
            else:
                owns_stop = False

        if not owns_stop:
            self._stop_complete.wait()
            with self._state_lock:
                stop_error = self._stop_error
            if stop_error is not None:
                raise RuntimeError("ServiceRunner stop failed") from stop_error
            return

        logger.info("Stopping ServiceRunner")
        self._stop_event.set()
        self._poll_wakeup.set()
        try:
            self._self_update_prestager.cancel()

            # Stop Slack bot
            if self._slack_bot:
                self._slack_bot.notify_shutdown()  # best-effort, internally handled
                try:
                    self._slack_bot.stop()
                except Exception as e:
                    logger.warning("Error stopping Slack bot: %s", e)

            # Stop MCP server and wait for its event loop to close.
            if self._mcp_server:
                try:
                    self._mcp_server.stop_sync()
                except Exception as e:
                    logger.warning("Error stopping MCP server: %s", e)

            # Wait for the poll thread unless it owns this stop invocation.
            join_thread_with_timeout(
                self._poll_thread,
                name="runner poll thread",
            )

            # Stop orchestrator client after polling can no longer notify it.
            if self._orch_client:
                self._orch_client.stop()

            handover = (
                self._self_update_handover_services
                if self._self_update_requested.is_set()
                else frozenset()
            )
            self.stop_services(skip=handover)
        except BaseException as error:
            with self._state_lock:
                self._stop_error = error
            raise
        finally:
            with self._state_lock:
                self._stop_owner_thread_id = None
            self._stop_complete.set()

    def _start_mcp_server(self) -> None:
        """Start the MCP server if enabled."""
        config = self._snapshot_config_state().config
        if config.mcp is None:
            logger.info(
                "MCP server not started: there is no mcp block in the config. "
                "To enable it, write mcp: {enabled: true}"
            )
            return
        if not config.mcp.enabled:
            logger.info(
                "MCP server not started: mcp.enabled is false. "
                "To enable it, write mcp: {enabled: true}"
            )
            return

        try:
            from ..integrations.mcp_server import HanielMcpServer

            self._mcp_server = HanielMcpServer(self)
            self._mcp_server.start_background()
            logger.info(f"MCP server starting on port {self._mcp_server.port}")
        except ImportError as e:
            logger.warning(f"MCP dependencies not available: {e}")
        except Exception as e:
            logger.error(f"Failed to start MCP server: {e}")

    def _start_slack_bot(self) -> None:
        """Start the Slack bot if configured and enabled."""
        config = self._snapshot_config_state().config
        if not config.slack or not config.slack.enabled:
            logger.info("Slack bot is disabled")
            return

        try:
            from ..integrations.slack_bot import SlackBot
        except ImportError:
            logger.error(
                "slack-bolt package is required for Slack integration. "
                "Install it with: pip install slack-bolt"
            )
            self._slack_bot = None
            return

        try:
            self._slack_bot = SlackBot(
                config=config.slack.model_copy(
                    update={
                        "bot_token": config.resolve_secret(
                            config.slack.bot_token, "slack.bot_token"
                        ),
                        "app_token": config.resolve_secret(
                            config.slack.app_token, "slack.app_token"
                        ),
                    }
                ),
                approve_callback=self.trigger_pull,
                app_home_controller=self,
            )
            self._slack_bot.start()
        except Exception as e:
            logger.error("Failed to start Slack bot: %s", config.redact_secrets(str(e)))
            self._slack_bot = None

    def _start_orch_client(self) -> None:
        """Start orchestrator client if configured."""
        config = self._snapshot_config_state().config
        orch_cfg = config.orchestrator_client
        if orch_cfg is None or not orch_cfg.enabled:
            return
        try:
            from ..integrations.orchestrator_client import OrchestratorClient
            import haniel

            self._orch_client = OrchestratorClient(
                config=orch_cfg.model_copy(
                    update={
                        "token": config.resolve_secret(
                            orch_cfg.token, "orchestrator_client.token"
                        ),
                    }
                ),
                haniel_version=haniel.__version__,
                get_services_info=self._collect_services_info,
                get_repo_fetch_info=self._collect_repo_fetch_info,
                service_command_handler=self._handle_service_command,
                deploy_approval_handler=self._handle_deploy_approval,
                deploy_plan_probe_handler=self._handle_deploy_plan_probe,
                repo_snapshot_handler=self._capture_orchestrator_repo_snapshot,
                expected_budget_handler=self._expected_deployment_budget_sec,
                config_dir=self.config_dir,
                deploy_prepare_handler=self._prepare_deploy_approval,
            )
            # Map any self-update result from the previous wrapper iteration
            # into a buffered DeployResult before the client connects. The
            # buffer is flushed on the first successful WS connection so the
            # orch-server gets a definitive result instead of a stuck DEPLOYING.
            self._enqueue_pending_self_deploy_result()
            enqueue_startup_retro_reports(
                config=self._snapshot_config_state().config,
                config_dir=self.config_dir,
                orchestrator_client=self._orch_client,
                journal_store=self._deployment_state_store(),
                get_local_head=get_head,
                prune_correlations=True,
            )
            self._orch_client.start()
            logger.info("Orchestrator client started")
        except Exception as e:
            logger.warning(
                "Failed to start orchestrator client: %s", config.redact_secrets(str(e))
            )
            self._orch_client = None

    def _collect_repo_fetch_info(self) -> dict:
        """Collect per-repo last fetch times and the poll interval for node_status."""
        snapshot = self._snapshot_config_state()
        repos = []
        for name in snapshot.repo_identity:
            try:
                runtime = self._snapshot_repo_runtime(name)
            except ValueError:
                continue
            repos.append(
                {
                    "repo": name,
                    "last_fetch": runtime.last_fetch.astimezone(
                        timezone.utc
                    ).isoformat()
                    if runtime.last_fetch
                    else None,
                }
            )
        return {"repos": repos, "poll_interval": snapshot.config.poll_interval}

    def _collect_services_info(self) -> list[dict]:
        """Collect service info for orchestrator reporting.

        Status fields are split into three axes so the dashboard can show
        process state and readiness independently — the previous single
        ``status`` field conflated ``running`` (HealthState) with the
        action-button trigger and hid edge cases like
        ``pid=None`` + ``health.state=ready`` (race window).

        - ``process_status``: ``'running'`` when pid is reported by the
          process manager, ``'stopped'`` when absent.
        - ``health_status``: ``HealthManager`` state value
          (``ready`` / ``running`` / ``starting`` / ``stopping`` /
          ``crashed`` / ``stopped`` / ``circuit_open``).
        - ``ready``: True iff process is running AND (health state is
          ready, OR health state is running and the service has no ready
          condition configured). A service without a ready condition is
          recorded as ``running`` (never ``ready``) by the process manager,
          so ``running`` is its normal steady state. A service with a ready
          condition that stays ``running`` (condition unresolved) is not ready.

        The legacy ``status`` key is removed; orch-server's dashboard now
        consumes ``process_status`` (action buttons) and ``health_status``
        (display) separately. See atom 260519.01.
        """
        snapshot = self._snapshot_config_state()
        services = []
        for name, svc_config in snapshot.config.services.items():
            health = self.health_manager.get_health(name)
            # Extract port from ready condition (format: "port:N")
            port = None
            if svc_config.ready and svc_config.ready.startswith("port:"):
                try:
                    port = int(svc_config.ready.split(":")[1])
                except (ValueError, IndexError):
                    pass
            # Get PID via public method
            pid = self.process_manager.get_pid(name)
            process_status = "running" if pid is not None else "stopped"
            health_status = health.state.value
            ready = process_status == "running" and (
                health_status == "ready"
                or (health_status == "running" and not svc_config.ready)
            )
            services.append(
                {
                    "name": name,
                    "port": port,
                    "pid": pid,
                    "process_status": process_status,
                    "health_status": health_status,
                    "ready": ready,
                    "role": svc_config.repo or "",
                    "uptime_ms": int(health.get_uptime() * 1000)
                    if health.get_uptime()
                    else 0,
                    "enabled": svc_config.enabled,
                    "deps": svc_config.after,
                }
            )
        return services

    def _prepare_deploy_approval(
        self, approval: dict
    ) -> tuple[dict | None, object | None]:
        """Consume and revalidate the approval before the first progress event."""
        deploy_id = approval["deploy_id"]
        _node, repo, branch, target = deploy_id.split(":", 3)
        _config, runtime = self._snapshot_repo_and_config(repo)
        if branch != runtime.config.branch:
            raise ApprovalRevalidationError("approval branch changed")
        probe = self._orchestrated_deploys.consume_approval(approval)
        plan = None
        if probe is not None:
            plan = validate_approved_plan(
                self._deploy_retry_planner(repo), probe, approval
            )
        elif (
            approval.get("probe_id") is not None
            or approval.get("execution_mode") != "execute"
        ):
            raise ApprovalRevalidationError(
                "approval references a missing or invalid preflight probe"
            )
        assert_remote_target(self, repo, target)
        return probe, plan

    def _handle_deploy_approval(
        self,
        approval: dict,
        progress_callback: Callable[[str], None] | None = None,
    ) -> str | dict | None:
        """Revalidate the immutable plan, then enter its sole allowed mode."""
        deploy_id = approval["deploy_id"]
        _node_id, repo, branch, _target = deploy_id.split(":", 3)
        config_snapshot, runtime = self._snapshot_repo_and_config(repo)
        configured_branch = runtime.config.branch
        is_self_repo = config_snapshot.self_repo == repo
        if branch != configured_branch:
            raise ApprovalRevalidationError(
                f"approval branch {branch!r} differs from configured "
                f"branch {configured_branch!r} for {repo!r}"
            )

        prepared = approval.get("_prepared", False)
        probe, prepared_plan = (
            approval.get("_prepared_probe", (None, None))
            if prepared
            else (self._orchestrated_deploys.consume_approval(approval), None)
        )
        planner = self._deploy_retry_planner(repo)
        if probe is not None:
            plan = (
                prepared_plan
                if prepared
                else validate_approved_plan(planner, probe, approval)
            )
            if plan.mode == "evidence_recovery":
                return build_recovery_evidence(approval, probe, plan)

        if is_self_repo:
            # Self-update path. trigger_pull(self_repo) calls self.stop()
            # which calls self._orch_client.stop(), which joins the
            # orch_client thread. We are running on an orch_client executor
            # thread, so calling trigger_pull here would deadlock the join.
            # Instead: persist the deploy_id so the next runner can
            # correlate the marker result with this deploy, signal the
            # self-update via approve_self_update, and stop on a
            # separate daemon thread after a small delay (gives the
            # caller coroutine time to return "deferred" and let the
            # orch_client coroutine finish cleanly).
            if not prepared:
                assert_remote_target(self, repo, _target)
            # Mark self-update pending so approve_self_update() proceeds
            # even if the polling loop hasn't yet detected the change.
            with self._state_lock:
                self._state.self_update_pending = True

            def record_prepared(_result: SelfUpdatePrestageResult) -> None:
                _write_orch_pending_deploy(
                    self.config_dir,
                    deploy_id=deploy_id,
                    started_at=datetime.now(timezone.utc).isoformat(),
                    orchestrator_attempt_id=approval["orchestrator_attempt_id"],
                    connection_generation=approval["connection_generation"],
                    execution_mode=approval["execution_mode"],
                    probe_id=approval.get("probe_id"),
                    preflight_fingerprint=approval.get("preflight_fingerprint"),
                )

            def discard_prepared() -> None:
                _discard_orch_pending_deploy(
                    self.config_dir, expected_deploy_id=deploy_id
                )

            self.approve_self_update(
                target_commit=_target,
                on_prepared=record_prepared,
                on_abort=discard_prepared,
                progress_callback=progress_callback,
            )
            return "deferred"
        return execute_approved_plan(
            self,
            approval,
            probe,
            planner,
            progress_callback=progress_callback,
            **(
                {"prevalidated": True, "validated_plan": prepared_plan}
                if prepared
                else {}
            ),
        )

    def _handle_deploy_plan_probe(self, probe: dict) -> dict:
        """Return a side-effect-free proposal and retain its immutable snapshot."""
        repo = probe["repo"]
        planner = self._deploy_retry_planner(repo)
        plan = planner.plan(probe)
        self._orchestrated_deploys.record_probe(probe)
        return plan.proposal(probe)

    def _deploy_retry_planner(self, repo: str) -> DeployRetryPlanner:
        state = self._snapshot_repo_runtime(repo)
        return DeployRetryPlanner(
            repo_path=(self.config_dir / state.config.path).resolve(),
            manifest_path=state.config.release_manifest,
            journal_store=self._deployment_state_store(),
            deployed_head=(
                self._active_self_head
                if repo == self._self_repo and self._active_self_head is not None
                else None
            ),
        )

    def _expected_deployment_budget_sec(self, deploy_id: str) -> int | None:
        """Calculate the target manifest budget without mutating the checkout."""

        parts = deploy_id.split(":", 3)
        if len(parts) != 4:
            raise ValueError(f"invalid deploy_id format: {deploy_id!r}")
        _node_id, repo, _branch, target_head = parts
        config_snapshot, runtime = self._snapshot_repo_and_config(repo)
        if repo == config_snapshot.self_repo:
            self_update = config_snapshot.config.self_update
            if self_update is None:
                raise RuntimeError("self_update config required for self repo budget")
            self._require_config_generation(config_snapshot)
            logger.info(
                "Declaring self-update preparation budget for %s: %ss",
                deploy_id,
                self_update.prepare_timeout,
            )
            return self_update.prepare_timeout
        manifest_path = runtime.config.release_manifest
        if manifest_path is None:
            return None
        repo_path = (self.config_dir / runtime.config.path).resolve()
        payload = read_file_at_commit(repo_path, target_head, manifest_path)
        manifest = ReleaseManifest.model_validate_json(payload)
        budget = expected_deployment_budget(
            repo_name=repo,
            affected=runtime.affected_services,
            services=config_snapshot.enabled_services,
            manifest=manifest,
        )
        staging_sec = runtime.config.staging_checkout_timeout
        activation_sec = (
            DEFAULT_GIT_TIMEOUT if runtime.config.pull_strategy == "force" else 0
        )
        total_sec = budget.total_sec + staging_sec + activation_sec
        self._require_config_generation(config_snapshot)
        logger.info(
            "Declaring expected deployment budget for %s: %ss (%s + staging=%ss + activation=%ss)",
            deploy_id,
            total_sec,
            budget.breakdown(),
            staging_sec,
            activation_sec,
        )
        return total_sec

    def _capture_orchestrator_repo_snapshot(
        self,
        repo: str,
        branch: str,
        deploy_id: str | None = None,
    ) -> RepoReconciliationSnapshot:
        """Capture the one Git-truth contract shared by every trigger."""
        config_snapshot, state = self._snapshot_repo_and_config(repo)
        orchestrator = config_snapshot.config.orchestrator_client
        if orchestrator is None:
            raise RuntimeError("orchestrator client is not configured")
        snapshot = capture_repo_snapshot(
            node_id=orchestrator.node_id,
            repo=repo,
            branch=state.config.branch,
            path=self.config_dir / state.config.path,
            deploy_id=deploy_id,
            local_head=self._effective_repo_head(
                repo,
                self.config_dir / state.config.path,
            ),
        )
        self._require_config_generation(config_snapshot)
        return snapshot

    def _effective_repo_head(self, repo: str, path: Path) -> str:
        """Return deployed code truth; source HEAD remains the default."""
        if repo == self._self_repo and self._active_self_head is not None:
            return self._active_self_head
        return get_head(path)

    def _begin_node_deploy_report(
        self,
        *,
        repo: str,
        branch: str,
        target_head: str,
        local_head: str,
        trigger: str,
        node_attempt_id: str,
        journal_attempt_id: str | None,
    ) -> NodeDeployReportContext | None:
        """Queue one node-owned start report without coupling deployment success."""
        config_snapshot = self._snapshot_config_state()
        orchestrator = config_snapshot.config.orchestrator_client
        if (
            self._orch_client is None
            or orchestrator is None
            or not orchestrator.enabled
        ):
            return None
        context = NodeDeployReportContext(
            node_attempt_id=node_attempt_id,
            journal_attempt_id=journal_attempt_id,
            deploy_id=deterministic_deploy_id(
                orchestrator.node_id, repo, branch, target_head
            ),
            node_id=orchestrator.node_id,
            repo=repo,
            branch=branch,
            target_head=target_head,
            started_local_head=local_head,
            trigger=trigger,
            started_monotonic=time.monotonic(),
        )
        try:
            self._orch_client.enqueue_node_deploy_report(
                phase="started",
                node_attempt_id=context.node_attempt_id,
                journal_attempt_id=context.journal_attempt_id,
                deploy_id=context.deploy_id,
                repo=context.repo,
                branch=context.branch,
                target_head=context.target_head,
                local_head=context.started_local_head,
                trigger=context.trigger,
            )
        except Exception as error:
            logger.warning(
                "Failed to queue node deploy start report for %s: %s",
                repo,
                bounded_redact_text(str(error)),
            )
        return context

    def _finish_node_deploy_report(
        self,
        context: NodeDeployReportContext | None,
        *,
        local_head: str,
        error: str | None = None,
    ) -> None:
        """Queue terminal node-owned evidence while isolating reporting failures."""
        if context is None or self._orch_client is None:
            return
        terminal_error = error
        if terminal_error is None and local_head != context.target_head:
            terminal_error = (
                "completed checkout does not match reported target: "
                f"local={local_head} target={context.target_head}"
            )
        phase = "failed" if terminal_error is not None else "succeeded"
        try:
            self._orch_client.enqueue_node_deploy_report(
                phase=phase,
                node_attempt_id=context.node_attempt_id,
                journal_attempt_id=context.journal_attempt_id,
                deploy_id=context.deploy_id,
                repo=context.repo,
                branch=context.branch,
                target_head=context.target_head,
                local_head=local_head,
                trigger=context.trigger,
                error=(
                    bounded_redact_text(terminal_error)
                    if terminal_error is not None
                    else None
                ),
                duration_ms=max(
                    0, int((time.monotonic() - context.started_monotonic) * 1000)
                ),
            )
        except Exception as report_error:
            logger.warning(
                "Failed to queue node deploy terminal report for %s: %s",
                context.repo,
                bounded_redact_text(str(report_error)),
            )

    def _deferred_stop_for_self_update(
        self, ready: threading.Event, aborted: threading.Event
    ) -> None:
        """Commit exit 10 independently of the originating request lifetime."""
        ready.wait()
        if aborted.is_set():
            return
        time.sleep(0.5)
        self._self_update_requested.set()
        try:
            self.stop()
        except Exception as e:
            logger.warning("Deferred stop for self-update failed: %s", e)

    def _arm_self_update_transition(
        self,
    ) -> tuple[threading.Event, threading.Event, threading.Thread]:
        """Start a gated transition worker before managed services stop."""
        ready = threading.Event()
        aborted = threading.Event()
        worker = threading.Thread(
            target=self._deferred_stop_for_self_update,
            args=(ready, aborted),
            name="haniel-deferred-stop",
            daemon=False,
        )
        worker.start()
        return ready, aborted, worker

    def _enqueue_pending_self_deploy_result(self) -> None:
        """Map a consumed self-update marker to a buffered DeployResult.

        Called from _start_orch_client after _read_self_update_marker so
        self._last_self_update_result is already populated. The buffered
        result is flushed when orch_client connects.

        Skips silently in these cases:
          - no orch_pending_deploy marker → nothing to report
          - orch_client is None → orchestrator integration disabled
          - marker present but self_update_result missing → defensive
            failed report (the wrapper didn't write a marker, so the
            update either never ran or crashed before completing)
        """
        pending = _read_orch_pending_deploy(self.config_dir)
        if pending is None:
            return
        if self._orch_client is None:
            logger.info(
                "orch_pending_deploy marker present but orch_client is "
                "disabled — discarding deploy_id=%s",
                pending.deploy_id,
            )
            return
        last = self._last_self_update_result
        if last is None:
            logger.warning(
                "orch_pending_deploy marker present but self_update_result "
                "missing — sending failed for deploy_id=%s",
                pending.deploy_id,
            )
            persisted = self._orch_client.enqueue_deploy_result(
                pending.deploy_id,
                status="failed",
                error="self-update result marker missing after restart",
                orchestrator_attempt_id=pending.orchestrator_attempt_id,
                connection_generation=pending.connection_generation,
            )
            if persisted:
                _discard_orch_pending_deploy(
                    self.config_dir, expected_deploy_id=pending.deploy_id
                )
                _read_self_update_marker(self.config_dir)
            return

        duration_ms: int | None = None
        try:
            t0 = datetime.fromisoformat(pending.started_at)
            t1 = datetime.fromisoformat(last.finished_at)
            duration_ms = int((t1 - t0).total_seconds() * 1000)
            if duration_ms < 0:
                duration_ms = None
        except Exception:
            duration_ms = None

        status = "success" if last.ok else "failed"
        error = None if last.ok else (last.error or "self-update reported failure")
        config_snapshot = self._snapshot_config_state()
        self_repo = config_snapshot.self_repo
        if self_repo is not None:
            config_snapshot, self_runtime = self._snapshot_repo_and_config(self_repo)
        else:
            self_runtime = None
        persisted = self._orch_client.enqueue_deploy_result(
            pending.deploy_id,
            status=status,
            error=error,
            duration_ms=duration_ms,
            orchestrator_attempt_id=pending.orchestrator_attempt_id,
            connection_generation=pending.connection_generation,
            settled_snapshot=self._capture_orchestrator_repo_snapshot(
                self_repo,
                self_runtime.config.branch,
                pending.deploy_id,
            )
            if self_repo is not None and self_runtime is not None
            else None,
        )
        if persisted:
            _discard_orch_pending_deploy(
                self.config_dir, expected_deploy_id=pending.deploy_id
            )
            _read_self_update_marker(self.config_dir)
        logger.info(
            "Enqueued DeployResult for self-update: deploy_id=%s status=%s",
            pending.deploy_id,
            status,
        )

    def _handle_service_command(
        self,
        service_name: str,
        action: str,
        payload: dict | None = None,
    ) -> dict | str | None:
        """Handle remote service command from orchestrator.

        Raises ValueError for unknown service or action (caught by OrchestratorClient).
        """
        payload = payload or {}
        if action == "reload-config":
            self.reload_config()
            return {"ok": True, "action": action}
        if action == "register-service":
            from .service_lifecycle import register_service

            name = payload.get("name") or service_name
            service_config = payload.get("service_config", payload.get("config"))
            if not name:
                raise ValueError("Service name is required")
            if service_config is None:
                raise ValueError("service_config is required")
            return register_service(
                self,
                name=name,
                service_config=service_config,
                repo=payload.get("repo"),
                repo_config=payload.get("repo_config"),
                start=payload.get("start", True),
            )
        if action == "register-repo":
            from .service_lifecycle import register_repo

            name = payload.get("name") or service_name
            repo_config = payload.get("repo_config", payload.get("config"))
            if not name:
                raise ValueError("Repo name is required")
            if repo_config is None:
                raise ValueError("repo_config is required")
            return register_repo(self, name=name, repo_config=repo_config)

        if action == "reload":
            from .service_lifecycle import reload_service_definition

            self._wait_for_deployments_touching(service_name)
            return reload_service_definition(self, service_name)

        if not service_name:
            raise ValueError("Service name is required")
        if service_name not in self._snapshot_config_state().config.services:
            raise ValueError(f"Unknown service: {service_name}")

        self._wait_for_deployments_touching(service_name)
        if action == "restart":
            message = self.restart_service(service_name)
            return {"ok": True, "service": service_name, "message": message}
        if action == "stop":
            self.stop_service(service_name)
            return {"ok": True, "service": service_name, "action": action}
        if action == "start":
            if not self._start_service(service_name):
                if self.process_manager.is_running(service_name):
                    raise RuntimeError(f"Service {service_name} is already running")
                raise RuntimeError(f"Failed to start service: {service_name}")
            return {"ok": True, "service": service_name, "action": action}
        raise ValueError(f"Unknown action: {action}")

    def _wait_for_deployments_touching(self, service_name: str) -> None:
        """Let a running deployment that may stop or start this service finish first.

        A deployment holds its repository's pull lock from pull to readiness,
        so a lifecycle command for a service that deployment can restart (the
        repository's own services and their dependents) waits for that lock
        instead of interleaving with it. The lock is released again at once:
        the command only orders itself after the deployment, it does not block
        the next one. Config commands never come here.
        """
        for repo_name in self._snapshot_config_state().repo_identity:
            try:
                runtime = self._snapshot_repo_runtime(repo_name)
            except ValueError:
                continue
            if service_name not in runtime.affected_services:
                continue
            lock = runtime.pull_lock
            if not lock.locked():
                continue
            logger.info(
                "Service command for %s waits for the running deployment of %s",
                service_name,
                repo_name,
            )
            lock.acquire()
            lock.release()

    def _restart_filter_candidates(
        self,
        *,
        repo_path: Path,
        previous_head: str,
        target_head: str,
        manifest: ReleaseManifest,
        affected: list[str],
    ) -> RestartFilterCandidates | None:
        """Plan which affected services this deployment may leave running.

        Returns None when the target manifest declares no filters, both heads
        are the same commit, the diff is unavailable or empty, or no affected
        service matches every changed path.
        """
        filters = manifest.service_restart_filters
        if not filters or previous_head == target_head:
            return None
        changed_paths = get_changed_paths_between(repo_path, previous_head, target_head)
        if not changed_paths:
            return None
        services = plan_restart_skips(
            affected=affected,
            filters=filters,
            changed_paths=changed_paths,
            dependencies={
                name: self._dependency_graph.get_dependencies(name) for name in affected
            },
        )
        if not services:
            return None
        return RestartFilterCandidates(
            services=services,
            changed_path_count=len(changed_paths),
        )

    def trigger_pull(
        self,
        repo_name: str,
        auto: bool = False,
        *,
        orchestrator_attempt_id: str | None = None,
        node_id: str | None = None,
        branch: str | None = None,
        target_head: str | None = None,
        progress_callback: Callable[[str], None] | None = None,
    ) -> PullOutcome:
        """Pull changes for a repository and restart affected services.

        This is the canonical pull path for non-self repos and auto-update.
        Manual self-repo pulls are intercepted before the source checkout moves
        and delegated to the canonical self-update prestager.

        User-facing triggers include:
        - Dashboard "Pull" button (via api.py run_in_executor)
        - Slack "배포 승인" button (via approve_callback in Phase 2)
        - auto_apply=True (via _apply_changes)

        Thread safety: uses one per-repo lock. Non-orchestrated duplicates return;
        orchestrated attempts wait only for the bounded startup deployment owner.

        Args:
            repo_name: Repository to pull
            auto: True if triggered automatically (affects Slack message wording)
        """
        config_snapshot, runtime = self._snapshot_repo_and_config(repo_name)
        if repo_name == config_snapshot.self_repo and not auto:
            with self._state_lock:
                self._state.self_update_pending = True
            self.approve_self_update(progress_callback=progress_callback)
            return PullOutcome.SELF_UPDATE_REQUESTED
        pull_lock = runtime.pull_lock
        if (
            orchestrator_attempt_id is not None
            and repo_name in self._startup_repo_locks
        ):
            if pull_lock.locked():
                logger.info(
                    "Waiting for startup deployment of %s before orchestrated attempt %s",
                    repo_name,
                    orchestrator_attempt_id,
                )
            pull_lock.acquire()
        elif not pull_lock.acquire(blocking=False):
            if orchestrator_attempt_id is not None:
                raise StableDeploymentError(
                    "DEPLOYMENT_LEASE_CONFLICT", f"already pulling {repo_name}"
                )
            logger.info("Already pulling %s, ignoring duplicate request", repo_name)
            return PullOutcome.ALREADY_PULLING

        captured_changes: dict | None = None
        deployment_lease: DeploymentLease | None = None
        node_report_context: NodeDeployReportContext | None = None
        deployment_running: set[str] = set()
        lifecycle_request_id = orchestrator_attempt_id or f"runtime-{uuid4()}"
        try:
            deployment_lease = self.lifecycle_control.acquire_deployment(
                repo_name, lifecycle_request_id
            )
            runtime = self._snapshot_repo_runtime(repo_name)
            if branch is not None and branch != runtime.config.branch:
                raise ApprovalRevalidationError(
                    f"approval branch {branch!r} differs from configured "
                    f"branch {runtime.config.branch!r} for {repo_name!r}"
                )

            # Guard: skip if no pending changes (e.g. pull just completed, re-entry)
            if not runtime.pending_changes:
                logger.info("No pending changes for %s, skipping", repo_name)
                return PullOutcome.NO_CHANGES

            if orchestrator_attempt_id is not None and progress_callback is not None:
                progress_callback("preparing")

            # _pull_repo() clears state.pending_changes → capture before any ops
            captured_changes = runtime.pending_changes

            if self._ws_handler is not None:
                self._ws_handler.broadcast_repo_pulling(repo_name, True)

            if self._slack_bot:
                self._slack_bot.notify_pulling(repo_name, auto=auto)

            self._ensure_release_manifest_activation(repo_name)
            runtime = self._snapshot_repo_runtime(repo_name)
            reload_plan = (
                self._prepare_current_manifest_config(repo_name)
                if runtime.config.release_manifest
                else None
            )
            config_snapshot, runtime = self._snapshot_repo_and_config(repo_name)
            affected = (
                list(reload_plan.new_affected)
                if reload_plan is not None
                else list(runtime.affected_services)
            )
            quiesce_services = (
                list(reload_plan.quiesce_services)
                if reload_plan is not None
                else affected
            )
            # Services this deployment may stop. A failed deployment must be
            # able to bring back whatever it took down.
            deployment_running = {
                service
                for service in set(quiesce_services) | set(affected)
                if self.process_manager.is_running(service)
            }
            self._suppress_pending_restarts(quiesce_services)
            # Hold every service this deployment may stop, start, or restore
            # for the whole execution section. Sorted acquisition keeps
            # overlapping deployments from deadlocking each other.
            deployment_service_locks = self.service_locks.acquire(
                set(quiesce_services) | set(affected)
            )
            try:
                for svc in quiesce_services:
                    self._cancel_pending_restart(svc)

                repo_path = self.config_dir / runtime.config.path
                previous_head = (
                    get_head(repo_path)
                    if (runtime.config.release_manifest or target_head is not None)
                    else None
                )
                reporting_node_id = node_id
                if (
                    reporting_node_id is None
                    and config_snapshot.config.orchestrator_client is not None
                ):
                    reporting_node_id = (
                        config_snapshot.config.orchestrator_client.node_id
                    )
                restart_candidates: RestartFilterCandidates | None = None
                if runtime.config.release_manifest:
                    assert previous_head is not None
                    resolved_branch = branch or runtime.config.branch
                    intended_target = target_head or get_remote_head(
                        repo_path, runtime.config.branch
                    )
                    manifest_identity = runtime.config.release_manifest
                    journal_store = self._deployment_state_store()
                    journal_attempt_id = journal_store.begin_handover(
                        repo_name,
                        previous_head=previous_head,
                        target_ref=intended_target,
                        manifest_identity=manifest_identity,
                        request_id=lifecycle_request_id,
                        expected_operation="upgrade",
                        branch=resolved_branch,
                        node_id=reporting_node_id,
                        orchestrator_attempt_id=orchestrator_attempt_id,
                        config_digest=(
                            reload_plan.config_digest
                            if reload_plan is not None
                            else None
                        ),
                    )
                    if (
                        orchestrator_attempt_id is None
                        and self._orch_client is not None
                        and config_snapshot.config.orchestrator_client is not None
                        and config_snapshot.config.orchestrator_client.enabled
                    ):
                        node_report_context = self._begin_node_deploy_report(
                            repo=repo_name,
                            branch=resolved_branch,
                            target_head=intended_target,
                            local_head=previous_head,
                            trigger="local",
                            node_attempt_id=journal_attempt_id,
                            journal_attempt_id=journal_attempt_id,
                        )
                    staged = probe_manifest_target(
                        self,
                        repo_name,
                        target_ref=intended_target,
                        expected_operation="upgrade",
                        request_id=lifecycle_request_id,
                        config_digest=(
                            reload_plan.config_digest
                            if reload_plan is not None
                            else None
                        ),
                        service_environment_bindings=(
                            reload_plan.service_environment_map()
                            if reload_plan is not None
                            else None
                        ),
                    )
                    journal_store.bind_handover_target(
                        repo_name,
                        request_id=lifecycle_request_id,
                        target_head=staged.target_head,
                        release_id=staged.manifest.release_id,
                        manifest_digest=staged.manifest_digest,
                    )
                    if target_head is not None and staged.target_head != target_head:
                        raise ApprovalRevalidationError(
                            "approved target changed during staging: "
                            f"approved={target_head} staged={staged.target_head}"
                        )
                    restart_candidates = self._restart_filter_candidates(
                        repo_path=repo_path,
                        previous_head=previous_head,
                        target_head=staged.target_head,
                        manifest=staged.manifest,
                        affected=affected,
                    )
                else:
                    journal_attempt_id = None
                    resolved_branch = branch or runtime.config.branch
                    if (
                        orchestrator_attempt_id is None
                        and self._orch_client is not None
                        and config_snapshot.config.orchestrator_client is not None
                        and config_snapshot.config.orchestrator_client.enabled
                    ):
                        commits = captured_changes.get("commits", [])
                        report_target = target_head or (
                            commits[0].split()[0] if commits else None
                        )
                        if report_target is not None:
                            node_report_context = self._begin_node_deploy_report(
                                repo=repo_name,
                                branch=resolved_branch,
                                target_head=report_target,
                                local_head=get_head(repo_path),
                                trigger="local",
                                node_attempt_id=lifecycle_request_id,
                                journal_attempt_id=None,
                            )
                if runtime.config.release_manifest:
                    assert previous_head is not None
                    try:
                        self._require_config_generation(config_snapshot)
                        discarded = activate_repo_target(
                            repo_path,
                            staged.target_head,
                            strategy=runtime.config.pull_strategy or "merge",
                        )
                        actual_head = get_head(repo_path)
                        if actual_head != staged.target_head:
                            raise StableDeploymentError(
                                "PULL_FAILED",
                                "activated checkout differs from staged target",
                            )
                        if not self._commit_pulled_head(
                            runtime, repo_name, actual_head, runtime.last_fetch
                        ):
                            raise StableDeploymentError(
                                "CONFIG_GENERATION_CHANGED",
                                "config changed before activation commit for "
                                f"{repo_name}",
                            )
                    except Exception:
                        self._restore_failed_activation(repo_path, previous_head)
                        raise
                else:
                    self._require_config_generation(config_snapshot)
                    if target_head is None:
                        success, discarded = self._pull_repo(repo_name)
                        if not success:
                            raise StableDeploymentError(
                                "PULL_FAILED", f"git pull failed for {repo_name}"
                            )
                    else:
                        assert previous_head is not None
                        try:
                            discarded = activate_repo_target(
                                repo_path,
                                target_head,
                                strategy=runtime.config.pull_strategy or "merge",
                            )
                        except GitError as error:
                            logger.error(
                                "Failed to activate approved target for %s: %s",
                                repo_name,
                                bounded_redact_text(str(error)),
                            )
                            raise StableDeploymentError(
                                "PULL_FAILED",
                                f"git pull failed for {repo_name}",
                            ) from error
                        head = get_head(repo_path)
                        if not self._commit_pulled_head(
                            runtime, repo_name, head, runtime.last_fetch
                        ):
                            self._restore_failed_activation(repo_path, previous_head)
                            raise StableDeploymentError(
                                "CONFIG_GENERATION_CHANGED",
                                f"config changed before pull result commit for {repo_name}",
                            )
                        head_short = head[:8] if head else "unknown"
                        logger.info(
                            "Activated approved target for %s, new HEAD: %s",
                            repo_name,
                            head_short,
                        )

                if runtime.config.release_manifest:
                    assert previous_head is not None
                    progress_kwargs = (
                        {"progress_callback": progress_callback}
                        if progress_callback is not None
                        else {}
                    )
                    run_manifest_deployment(
                        self,
                        repo_name,
                        affected,
                        previous_head,
                        orchestrator_attempt_id=orchestrator_attempt_id,
                        node_id=node_id,
                        branch=resolved_branch,
                        journal_attempt_id=journal_attempt_id,
                        expected_operation="upgrade",
                        request_id=lifecycle_request_id,
                        quiesce_services=quiesce_services,
                        config_digest=(
                            reload_plan.config_digest
                            if reload_plan is not None
                            else None
                        ),
                        service_environment_bindings=(
                            reload_plan.service_environment_map()
                            if reload_plan is not None
                            else None
                        ),
                        config_snapshot=config_snapshot,
                        restart_candidates=restart_candidates,
                        **progress_kwargs,
                    )
                else:
                    self._restart_after_pull_legacy(repo_name, affected)
            finally:
                self._release_restart_suppression(quiesce_services)
                self.service_locks.release(deployment_service_locks)

            if node_report_context is not None:
                self._finish_node_deploy_report(
                    node_report_context,
                    local_head=get_head(repo_path),
                )
                node_report_context = None

            if repo_name == config_snapshot.self_repo:
                # Self-update: signal wrapper to restart Haniel with new code.
                # notify_done is skipped — startup notification fires after restart.
                self._require_config_generation(config_snapshot)
                self._prepare_self_update_shutdown()
                self._require_config_generation(config_snapshot)
                self._notify_self_update_approved()
                self._require_config_generation(config_snapshot)
                self._self_update_requested.set()
                self._clear_self_update_pending_state()
                self.stop()
                return PullOutcome.SELF_UPDATE_REQUESTED

            if self._slack_bot:
                self._slack_bot.notify_done(
                    repo_name,
                    success=True,
                    pending_changes=captured_changes,
                    discarded_changes=discarded,
                )
            return PullOutcome.PULLED

        except Exception as e:
            code = stable_deployment_error_code(e)
            if node_report_context is not None:
                try:
                    report_local_head = get_head(self.config_dir / runtime.config.path)
                except Exception:
                    report_local_head = node_report_context.started_local_head
                self._finish_node_deploy_report(
                    node_report_context,
                    local_head=report_local_head,
                    error=f"{code}: {e}",
                )
                node_report_context = None
            if code != "HANDOVER_FAILED":
                logger.error(
                    "Pull failed for %s [%s]: %s",
                    repo_name,
                    code,
                    bounded_redact_text(str(e)),
                )
                try:
                    self._deployment_state_store().fail_handover_if_current(
                        repo_name,
                        lifecycle_request_id,
                        code,
                        str(e),
                    )
                except Exception as journal_error:
                    logger.error(
                        "Failed to persist pull failure for %s [%s]: %s",
                        repo_name,
                        code,
                        journal_error,
                    )
            if self._slack_bot:
                self._slack_bot.notify_done(
                    repo_name,
                    success=False,
                    pending_changes=captured_changes,
                    error=bounded_redact_text(str(e)),
                )
            self._schedule_restarts_after_failed_deployment(deployment_running)
            raise
        finally:
            # Broadcast before release to preserve state propagation order
            if self._ws_handler is not None:
                self._ws_handler.broadcast_repo_pulling(repo_name, False)
            # Clear pending hash so new changes after this pull trigger fresh notifications
            self._last_pending_hash.pop(repo_name, None)
            if deployment_lease is not None:
                deployment_lease.__exit__(None, None, None)
            pull_lock.release()

    def _restart_after_pull_legacy(self, repo_name: str, affected: list[str]) -> None:
        """Preserve the pre-manifest restart contract for unrelated repositories."""

        snapshot = self._snapshot_config_state()
        hook_services = repo_owned_services(
            repo_name,
            affected,
            snapshot.enabled_services,
        )
        failed_hooks = []
        if not self.execute_repo_hook(repo_name, "post_pull"):
            failed_hooks.append(repo_name)
        failed_hooks.extend(
            service
            for service in hook_services
            if not self.execute_hook(service, "post_pull")
        )
        if failed_hooks:
            failed = ", ".join(sorted(failed_hooks))
            logger.error(
                "Skipping restart after pull for repo %s because post_pull "
                "failed for: %s. Existing service processes were left running.",
                repo_name,
                failed,
            )
            raise StableDeploymentError(
                "APPLY_FAILED", f"post_pull hook failed for: {failed}"
            )

        self._record_legacy_build_completion(repo_name)

        shutdown_order = [s for s in self.get_shutdown_order() if s in affected]
        for service in shutdown_order:
            self._cancel_pending_restart(service)
            if self.process_manager.is_running(service):
                logger.info("Stopping %s for post-pull restart", service)
                if not self.process_manager.stop_service(service):
                    raise StableDeploymentError(
                        "QUIESCENCE_REQUIRED",
                        f"failed to stop {service} after pull",
                    )
            self._cancel_pending_restart(service)

        failed_starts: list[str] = []
        skipped_starts: dict[str, list[str]] = {}
        startup_order = [s for s in self.get_startup_order() if s in affected]
        for service in startup_order:
            self._cancel_pending_restart(service)
            blockers = self._blocked_start_dependencies(service)
            if blockers:
                logger.error(
                    "Skipping restart of %s after pull because dependencies "
                    "are not running: %s",
                    service,
                    ", ".join(blockers),
                )
                skipped_starts[service] = blockers
                self._schedule_restart_after_dependency_block(service, blockers)
                continue

            unready = self._unready_dependencies(service, snapshot.enabled_services)
            if unready:
                logger.error(
                    "%s skipped: dependency %s not ready; "
                    "will start when it becomes ready",
                    service,
                    ", ".join(unready),
                )
                self._remember_dependency_skip(service)
                skipped_starts[service] = unready
                continue

            if self.process_manager.is_running(service):
                logger.warning(
                    "%s is already running before post-pull restart; "
                    "stopping it so the new artifacts are started",
                    service,
                )
                if not self.process_manager.stop_service(service):
                    raise StableDeploymentError(
                        "QUIESCENCE_REQUIRED",
                        f"failed to stop already-running {service} after pull",
                    )
                self._cancel_pending_restart(service)

            logger.info("Restarting %s after pull", service)
            if not self._start_service(service):
                failed_starts.append(service)

        if failed_starts or skipped_starts:
            details = []
            if failed_starts:
                details.append(f"failed: {', '.join(sorted(failed_starts))}")
            if skipped_starts:
                skipped = ", ".join(
                    f"{service} blocked by {', '.join(blockers)}"
                    for service, blockers in sorted(skipped_starts.items())
                )
                details.append(f"skipped: {skipped}")
            raise StableDeploymentError(
                "APPLY_FAILED",
                "failed to restart services after pull for "
                f"{repo_name}: {'; '.join(details)}",
            )

    @staticmethod
    def _hash_pending(pending: dict) -> str:
        """Return a stable SHA-256 hex digest of a pending_changes dict."""
        return hashlib.sha256(json.dumps(pending, sort_keys=True).encode()).hexdigest()

    def _init_repo_states(self) -> None:
        """Initialize repo states with current HEAD."""
        for name in self._snapshot_config_state().repo_identity:
            self._initialize_repo_state(name, self._snapshot_repo_runtime(name))

    def _initialize_repo_state(self, name: str, state: RepoRuntimeSnapshot) -> None:
        """Set a repository baseline from an existing local checkout."""
        repo_path = self.config_dir / state.config.path
        if repo_path.exists():
            try:
                head = self._effective_repo_head(name, repo_path)
                self._commit_repo_observation(
                    RepoObservation(
                        generation=state.generation,
                        repo_name=name,
                        repo_config=state.config,
                        last_fetch=state.last_fetch,
                        fetch_error=None,
                        last_head=head,
                        pending_changes=state.pending_changes,
                    )
                )
                logger.info("Repo %s at HEAD: %s", name, head[:8])
            except GitError as e:
                logger.warning(f"Failed to get HEAD for {name}: {e}")

    def _clear_self_update_pending_state(self) -> None:
        """Clear user-visible self-update pending state.

        After approval the wrapper owns the update. The old process can still
        live long enough to run another poll cycle, so pending UI/Slack state
        must be cleared before the process actually exits.
        """
        with self._state_lock:
            self._state.self_update_pending = False

        self_repo = self._snapshot_config_state().self_repo
        if self_repo is None:
            return
        try:
            state = self._snapshot_repo_runtime(self_repo)
        except ValueError:
            return
        self._commit_repo_observation(
            RepoObservation(
                generation=state.generation,
                repo_name=self_repo,
                repo_config=state.config,
                last_fetch=state.last_fetch,
                fetch_error=state.fetch_error,
                last_head=state.last_head,
                pending_changes=None,
            )
        )
        self._last_pending_hash.pop(self_repo, None)

    def _prefetch_startup_repo_updates(
        self,
        startup_snapshot: RunnerConfigSnapshot,
        startup_repo_names: tuple[str, ...],
    ) -> dict[str, bool]:
        """Fetch every startup target repo in parallel before the serial pass.

        Repos whose prefetch raises are left out of the result so the serial
        pass retries them with the existing lease and error handling.
        """
        fetch_timeout = startup_snapshot.config.git_fetch_timeout
        targets: list[tuple[str, Path, str]] = []
        for name in startup_repo_names:
            if name == startup_snapshot.self_repo:
                continue
            try:
                runtime = self._snapshot_repo_runtime(name)
            except ValueError:
                continue
            repo_path = self.config_dir / runtime.config.path
            if not repo_path.exists():
                continue
            targets.append((name, repo_path, runtime.config.branch))
        if not targets:
            return {}

        prefetched: dict[str, bool] = {}
        with ThreadPoolExecutor(
            max_workers=min(8, len(targets)),
            thread_name_prefix="startup-fetch",
        ) as executor:
            futures = {
                executor.submit(
                    fetch_repo,
                    path=repo_path,
                    branch=branch,
                    timeout=fetch_timeout,
                ): name
                for name, repo_path, branch in targets
            }
            for future, name in futures.items():
                try:
                    prefetched[name] = future.result()
                except Exception as error:
                    logger.debug(
                        "Startup prefetch failed for %s; retrying in the pull pass: %s",
                        name,
                        bounded_redact_text(str(error)),
                    )
        return prefetched

    def _clone_missing_startup_repos(
        self,
        startup_snapshot: RunnerConfigSnapshot,
        startup_repo_names: tuple[str, ...],
    ) -> set[str]:
        """Clone configured repositories whose path does not exist yet.

        Returns the repos cloned now. A failed clone is logged and leaves the
        path missing, so the repo's services fail to start as they do for any
        missing path.
        """
        cloned: set[str] = set()
        for name in startup_repo_names:
            if self._stop_event.is_set():
                break
            if name == startup_snapshot.self_repo:
                continue
            try:
                runtime = self._snapshot_repo_runtime(name)
            except ValueError:
                continue
            repo_path = self.config_dir / runtime.config.path
            if repo_path.exists() or not runtime.config.url:
                continue
            logger.info(
                "Cloning missing repository %s from %s to %s",
                name,
                runtime.config.url,
                repo_path,
            )
            try:
                clone_repo(
                    url=runtime.config.url,
                    branch=runtime.config.branch,
                    path=repo_path,
                )
            except Exception as error:
                logger.error(
                    "Failed to clone repository %s from %s: %s",
                    name,
                    runtime.config.url,
                    bounded_redact_text(str(error)),
                )
                continue
            self._initialize_repo_state(name, self._snapshot_repo_runtime(name))
            if not runtime.config.release_manifest:
                cloned.add(name)
        return cloned

    def _apply_startup_updates(self) -> None:
        """Fetch and pull repos whose effective auto_apply allows it.

        Called once during start(), before start_services().
        Self-update repo is excluded (handled by haniel-runner.ps1).
        Startup follows the same approval policy as polling: a repo is pulled
        only when the global auto_apply and the repo-level auto_apply are both
        on. Repos that may not apply keep their remote changes pending for
        approval, and their observed HEAD is left untouched so the next poll
        still detects and reports the change. Manifest activation and resuming
        an interrupted manifest deployment still run either way.
        Individual repo failures are logged but do not block other repos.
        """
        logger.info("Checking for pending updates on startup...")
        updated: list[str] = []
        failed: list[str] = []
        self._startup_updated_repos.clear()
        self._startup_updated_repo_heads.clear()
        self._startup_manifest_updates.clear()
        self._startup_manifest_request_ids.clear()
        self._startup_manifest_operations.clear()
        self._startup_manifest_reload_plans.clear()
        self._startup_manifest_config_snapshots.clear()
        self._startup_node_deploy_reports.clear()
        for lease in self._startup_deployment_leases.values():
            lease.__exit__(None, None, None)
        self._startup_deployment_leases.clear()

        startup_snapshot = self._snapshot_config_state()
        startup_repo_names = tuple(startup_snapshot.repo_identity)
        self._startup_updated_repos.update(
            self._clone_missing_startup_repos(startup_snapshot, startup_repo_names)
        )
        marker_repos = self._legacy_post_pull_marker_repos(startup_snapshot)
        markers = read_legacy_post_pull_commits(self.config_dir)
        prefetched_updates = self._prefetch_startup_repo_updates(
            startup_snapshot, startup_repo_names
        )

        for name in startup_repo_names:
            if name == self._snapshot_config_state().self_repo:
                continue

            try:
                runtime = self._snapshot_repo_runtime(name)
            except ValueError:
                continue
            pull_lock = runtime.pull_lock

            self._startup_repo_locks.add(name)
            self._startup_pull_locks[name] = pull_lock
            pull_lock.acquire()
            retain_for_manifest_handover = False
            deployment_lease: DeploymentLease | None = None
            startup_request_id = f"startup-{name}-{uuid4()}"
            try:
                deployment_lease = self.lifecycle_control.acquire_deployment(
                    name, startup_request_id
                )
                runtime = self._snapshot_repo_runtime(name)
                repo_path = self.config_dir / runtime.config.path
                if not repo_path.exists():
                    logger.warning(
                        "Repo %s path does not exist: %s, skipping",
                        name,
                        repo_path,
                    )
                    continue
                has_updates = prefetched_updates.get(name)
                if has_updates is None:
                    has_updates = fetch_repo(
                        path=repo_path,
                        branch=runtime.config.branch,
                        timeout=startup_snapshot.config.git_fetch_timeout,
                    )
                observed_at = datetime.now()

                activated = self._ensure_release_manifest_activation(name)
                runtime = self._snapshot_repo_runtime(name)
                reload_plan = (
                    self._prepare_current_manifest_config(name)
                    if runtime.config.release_manifest
                    else None
                )
                config_snapshot, runtime = self._snapshot_repo_and_config(name)
                repo_path = self.config_dir / runtime.config.path
                interrupted_legacy_update = self._recover_interrupted_legacy_update(
                    name,
                    repo_path,
                    runtime.config,
                    marker_repos,
                    markers.get(name),
                )
                auto_apply_allowed = self._effective_auto_apply(name, config_snapshot)
                if has_updates and auto_apply_allowed:
                    logger.info("Startup update: pulling %s", name)
                    previous_head = get_head(repo_path)
                    startup_target: str | None = None
                    journal_attempt_id: str | None = None
                    if runtime.config.release_manifest:
                        startup_target = get_remote_head(
                            repo_path, runtime.config.branch
                        )
                        manifest_identity = runtime.config.release_manifest
                        assert manifest_identity is not None
                        journal_store = self._deployment_state_store()
                        orchestrator = config_snapshot.config.orchestrator_client
                        journal_attempt_id = journal_store.begin_handover(
                            name,
                            previous_head=previous_head,
                            target_ref=startup_target,
                            manifest_identity=manifest_identity,
                            request_id=startup_request_id,
                            expected_operation="upgrade",
                            branch=runtime.config.branch,
                            node_id=(orchestrator.node_id if orchestrator else None),
                            config_digest=(
                                reload_plan.config_digest
                                if reload_plan is not None
                                else None
                            ),
                        )
                        node_report = self._begin_node_deploy_report(
                            repo=name,
                            branch=runtime.config.branch,
                            target_head=startup_target,
                            local_head=previous_head,
                            trigger="startup",
                            node_attempt_id=journal_attempt_id,
                            journal_attempt_id=journal_attempt_id,
                        )
                        if node_report is not None:
                            self._startup_node_deploy_reports[name] = node_report
                        staged = probe_manifest_target(
                            self,
                            name,
                            target_ref=startup_target,
                            expected_operation="upgrade",
                            request_id=startup_request_id,
                            config_digest=(
                                reload_plan.config_digest
                                if reload_plan is not None
                                else None
                            ),
                            service_environment_bindings=(
                                reload_plan.service_environment_map()
                                if reload_plan is not None
                                else None
                            ),
                        )
                        journal_store.bind_handover_target(
                            name,
                            request_id=startup_request_id,
                            target_head=staged.target_head,
                            release_id=staged.manifest.release_id,
                            manifest_digest=staged.manifest_digest,
                        )
                    else:
                        orchestrator = config_snapshot.config.orchestrator_client
                        if (
                            self._orch_client is not None
                            and orchestrator is not None
                            and orchestrator.enabled
                        ):
                            try:
                                startup_target = get_remote_head(
                                    repo_path, runtime.config.branch
                                )
                            except GitError as report_error:
                                logger.warning(
                                    "Cannot identify startup report target for %s: %s",
                                    name,
                                    bounded_redact_text(str(report_error)),
                                )
                            if startup_target is not None:
                                node_report = self._begin_node_deploy_report(
                                    repo=name,
                                    branch=runtime.config.branch,
                                    target_head=startup_target,
                                    local_head=previous_head,
                                    trigger="startup",
                                    node_attempt_id=startup_request_id,
                                    journal_attempt_id=None,
                                )
                                if node_report is not None:
                                    self._startup_node_deploy_reports[name] = (
                                        node_report
                                    )
                    if runtime.config.release_manifest:
                        try:
                            if reload_plan is not None:
                                assert self.config_path is not None
                                require_handover_config_digest(
                                    self.config_path, reload_plan.config_digest
                                )
                            self._require_config_generation(config_snapshot)
                            activate_repo_target(
                                repo_path,
                                staged.target_head,
                                strategy=runtime.config.pull_strategy or "merge",
                            )
                            actual_head = get_head(repo_path)
                            if actual_head != staged.target_head:
                                raise StableDeploymentError(
                                    "PULL_FAILED",
                                    "activated checkout differs from staged target",
                                )
                            if not self._commit_pulled_head(
                                runtime, name, actual_head, observed_at
                            ):
                                raise StableDeploymentError(
                                    "CONFIG_GENERATION_CHANGED",
                                    "config changed before startup result commit for "
                                    f"{name}",
                                )
                        except Exception:
                            assert previous_head is not None
                            self._restore_failed_activation(repo_path, previous_head)
                            raise
                    else:
                        try:
                            self._require_config_generation(config_snapshot)
                            pull_repo(
                                path=repo_path,
                                branch=runtime.config.branch,
                                strategy=runtime.config.pull_strategy or "merge",
                            )
                            actual_head = get_head(repo_path)
                            if not self._commit_pulled_head(
                                runtime, name, actual_head, observed_at
                            ):
                                raise StableDeploymentError(
                                    "CONFIG_GENERATION_CHANGED",
                                    "config changed before startup result commit for "
                                    f"{name}",
                                )
                        except Exception:
                            self._restore_failed_activation(repo_path, previous_head)
                            raise
                    updated.append(name)
                    if runtime.config.release_manifest:
                        assert previous_head is not None
                        self._startup_manifest_updates[name] = previous_head
                        self._startup_manifest_request_ids[name] = startup_request_id
                        self._startup_manifest_operations[name] = "upgrade"
                        if reload_plan is not None:
                            self._startup_manifest_reload_plans[name] = reload_plan
                        self._startup_manifest_config_snapshots[name] = config_snapshot
                    else:
                        self._startup_updated_repos.add(name)
                        assert previous_head is not None
                        self._startup_updated_repo_heads[name] = previous_head
                else:
                    if has_updates:
                        logger.info(
                            "Startup update: %s has remote changes but auto_apply is "
                            "off; leaving them pending for approval",
                            name,
                        )
                    else:
                        logger.debug("Startup update: %s is up to date", name)
                    if interrupted_legacy_update:
                        self._startup_updated_repos.add(name)
                    self._commit_repo_observation(
                        RepoObservation(
                            generation=runtime.generation,
                            repo_name=name,
                            repo_config=runtime.config,
                            last_fetch=observed_at,
                            fetch_error=None,
                            last_head=runtime.last_head,
                            pending_changes=runtime.pending_changes,
                        )
                    )
                    self._queue_interrupted_manifest_deployment(
                        name,
                        activated,
                        request_id=startup_request_id,
                        reload_plan=reload_plan,
                        config_snapshot=config_snapshot,
                    )

                if name in self._startup_manifest_updates:
                    retain_for_manifest_handover = True
                    if deployment_lease is not None:
                        self._startup_deployment_leases[name] = deployment_lease
                        deployment_lease = None

            except _OPERATIONAL_DEPLOYMENT_ERRORS as e:
                code = stable_deployment_error_code(e, default="STARTUP_UPDATE_FAILED")
                logger.error(
                    "Startup update failed for %s [%s]: %s",
                    name,
                    code,
                    bounded_redact_text(str(e)),
                )
                try:
                    failed_runtime = self._snapshot_repo_runtime(name)
                    self._commit_repo_observation(
                        RepoObservation(
                            generation=failed_runtime.generation,
                            repo_name=name,
                            repo_config=failed_runtime.config,
                            last_fetch=failed_runtime.last_fetch,
                            fetch_error=bounded_redact_text(str(e)),
                            last_head=failed_runtime.last_head,
                            pending_changes=failed_runtime.pending_changes,
                        )
                    )
                except ValueError:
                    pass
                if isinstance(e, StableDeploymentError):
                    try:
                        self._deployment_state_store().fail_handover_if_current(
                            name,
                            startup_request_id,
                            code,
                            str(e),
                        )
                    except Exception as journal_error:
                        logger.error(
                            "Failed to persist startup failure for %s [%s]: %s",
                            name,
                            code,
                            journal_error,
                        )
                node_report = self._startup_node_deploy_reports.pop(name, None)
                if node_report is not None:
                    try:
                        report_local_head = get_head(
                            self.config_dir / runtime.config.path
                        )
                    except Exception:
                        report_local_head = node_report.started_local_head
                    self._finish_node_deploy_report(
                        node_report,
                        local_head=report_local_head,
                        error=f"{code}: {e}",
                    )
                failed.append(name)
            except Exception as error:
                node_report = self._startup_node_deploy_reports.pop(name, None)
                if node_report is not None:
                    try:
                        report_local_head = get_head(
                            self.config_dir / runtime.config.path
                        )
                    except Exception:
                        report_local_head = node_report.started_local_head
                    self._finish_node_deploy_report(
                        node_report,
                        local_head=report_local_head,
                        error=str(error),
                    )
                raise
            finally:
                if not retain_for_manifest_handover:
                    pull_lock.release()
                    self._startup_repo_locks.discard(name)
                    self._startup_pull_locks.pop(name, None)
                if deployment_lease is not None:
                    deployment_lease.__exit__(None, None, None)

        if updated:
            logger.info(
                "Startup update complete: %d repos updated (%s)",
                len(updated),
                ", ".join(updated),
            )
        else:
            logger.info("Startup update complete: all repos up to date")

        if failed:
            logger.warning(
                "Startup update: %d repos failed (%s)",
                len(failed),
                ", ".join(failed),
            )

    def _recover_interrupted_legacy_update(
        self,
        repo_name: str,
        repo_path: Path,
        repo_config: RepoConfig,
        marker_repos: set[str],
        recorded_commit: str | None,
    ) -> bool:
        """Detect an update that stopped before its post_pull build finished.

        Returns True when the repository must be treated as updated so its
        post_pull hook runs again. A repository with no record at all is not
        treated as interrupted: there is nothing to compare against, and
        rebuilding every such repository would hold the node's services down
        for the whole first start. Its current HEAD becomes the baseline record.
        """
        if repo_name not in marker_repos or repo_config.release_manifest:
            return False
        if recorded_commit is None:
            logger.info(
                "No completed legacy post_pull record for %s; "
                "recording the current HEAD as the completed baseline",
                repo_name,
            )
            return False
        current_head = get_head(repo_path)
        if recorded_commit == current_head:
            return False
        logger.warning(
            "Interrupted legacy update in %s: HEAD %s is not the completed "
            "post_pull commit %s",
            repo_name,
            current_head,
            recorded_commit,
        )
        if (repo_config.pull_strategy or "merge") == "force":
            if _tracked_worktree_dirty(repo_path):
                logger.warning(
                    "Discarding tracked changes in %s before retrying post_pull",
                    repo_name,
                )
                reset_repo_to(repo_path, current_head)
        else:
            logger.warning(
                "Leaving merge-strategy checkout %s in place; re-running post_pull",
                repo_name,
            )
        return True

    def _ensure_release_manifest_activation(self, repo_name: str) -> bool:
        """Activate a conventional remote manifest before any new code is pulled."""
        runtime = self._snapshot_repo_runtime(repo_name)
        if runtime.config.release_manifest:
            return False
        repo_path = self.config_dir / runtime.config.path
        discovered = discover_remote_release_manifest(repo_path, runtime.config.branch)
        if discovered is None:
            return False
        if self.config_path is None:
            raise ReleaseManifestActivationRequired(
                f"release manifest discovered for {repo_name}, but config_path is unavailable"
            )
        from .service_lifecycle import CONFIG_WRITE_LOCK

        with CONFIG_WRITE_LOCK:
            plan = plan_release_manifest_activation(
                self.config_path, repo_name, discovered
            )
            result = activate_release_manifest(
                self.config_path,
                repo_name,
                discovered,
                expected_sha256=plan.config_sha256,
            )
            self.reload_config()
        logger.warning(
            "Activated release manifest for %s before pull (changed=%s, backup=%s)",
            repo_name,
            result.changed,
            result.backup_path,
        )
        return result.changed

    def _deployment_state_store(self) -> DeploymentStateStore:
        return DeploymentStateStore(self.config_dir / ".haniel" / "deployments")

    def _recover_interrupted_deployment_journals(self) -> None:
        """Close attempts left nonterminal by a previous runner process."""
        store = self._deployment_state_store()
        reason = "runner restarted before deployment completed"
        for repo_name in self._snapshot_config_state().repo_identity:
            try:
                runtime = self._snapshot_repo_runtime(repo_name)
            except ValueError:
                continue
            if not runtime.config.release_manifest:
                continue
            journal = store.read(repo_name)
            if journal is None:
                continue
            prior_state = journal.get("state")
            if store.mark_interrupted(repo_name, reason=reason):
                logger.warning(
                    "Closed interrupted deployment journal for %s from %s",
                    repo_name,
                    prior_state,
                )

    def _sweep_stale_staging(self) -> None:
        """Remove staging checkouts left behind by earlier processes.

        Staging folders of lifecycle requests that are still queued (a request
        record without a terminal result) are kept for their owner.
        """
        snapshot = self._snapshot_config_state()
        repo_paths = []
        for repo_config in snapshot.repo_identity.values():
            repo_path = self.config_dir / repo_config.path
            if repo_path.exists():
                repo_paths.append(repo_path)
        removed, kept = sweep_staging_root(
            staging_root=self.config_dir / ".haniel" / "staging",
            repo_paths=repo_paths,
            keep_request_ids=self._inflight_staging_request_ids(),
        )
        logger.info(
            "Startup staging sweep: removed %d, kept %d in-progress request(s)",
            removed,
            kept,
        )

    def _inflight_staging_request_ids(self) -> set[str]:
        """Request ids whose lifecycle record has no terminal result yet."""
        control = self.lifecycle_control
        requests_dir = control.requests_dir
        if not requests_dir.is_dir():
            return set()
        inflight: set[str] = set()
        for path in requests_dir.glob("*.json"):
            try:
                result = control.read_result(path.stem)
            except Exception as error:
                logger.warning(
                    "Cannot read lifecycle result for %s; keeping its staging: %s",
                    path.stem,
                    error,
                )
                inflight.add(path.stem)
                continue
            if not result.get("terminal"):
                inflight.add(path.stem)
        return inflight

    def _queue_interrupted_manifest_deployment(
        self,
        repo_name: str,
        activated: bool,
        *,
        request_id: str,
        reload_plan: "HandoverReloadPlan | None",
        config_snapshot: RunnerConfigSnapshot,
    ) -> None:
        """Queue current-head manifest work under caller-owned startup locks."""

        runtime = self._snapshot_repo_runtime(repo_name)
        if not runtime.config.release_manifest:
            return
        repo_path = self.config_dir / runtime.config.path
        current_head = get_head(repo_path)
        store = self._deployment_state_store()
        journal = store.read(repo_name)
        if activated:
            previous_head = current_head
        else:
            if journal is None or journal.get("state") == "success":
                return
            previous_head = journal.get("previous_head")
            if not isinstance(previous_head, str) or current_head == previous_head:
                return
        manifest_identity = runtime.config.release_manifest
        assert manifest_identity is not None
        operation = journal.get("expected_operation") if journal is not None else None
        if operation not in {"fresh_install", "upgrade"}:
            operation = "upgrade"
        orchestrator = config_snapshot.config.orchestrator_client
        journal_attempt_id = store.begin_handover(
            repo_name,
            previous_head=previous_head,
            target_ref=current_head,
            manifest_identity=manifest_identity,
            request_id=request_id,
            expected_operation=operation,
            branch=runtime.config.branch,
            node_id=(orchestrator.node_id if orchestrator else None),
            config_digest=(
                reload_plan.config_digest if reload_plan is not None else None
            ),
        )
        staged = probe_manifest_target(
            self,
            repo_name,
            target_ref=current_head,
            expected_operation=operation,
            request_id=request_id,
            config_digest=(
                reload_plan.config_digest if reload_plan is not None else None
            ),
            service_environment_bindings=(
                reload_plan.service_environment_map()
                if reload_plan is not None
                else None
            ),
        )
        if staged.target_head != current_head:
            raise ReleaseStagingError(
                "startup resume target differs from detached staging evidence"
            )
        if reload_plan is not None:
            assert self.config_path is not None
            require_handover_config_digest(self.config_path, reload_plan.config_digest)
        store.bind_handover_target(
            repo_name,
            request_id=request_id,
            target_head=staged.target_head,
            release_id=staged.manifest.release_id,
            manifest_digest=staged.manifest_digest,
        )
        node_report = self._begin_node_deploy_report(
            repo=repo_name,
            branch=runtime.config.branch,
            target_head=staged.target_head,
            local_head=current_head,
            trigger="startup",
            node_attempt_id=journal_attempt_id,
            journal_attempt_id=journal_attempt_id,
        )
        if node_report is not None:
            self._startup_node_deploy_reports[repo_name] = node_report
        logger.warning(
            "Resuming staged manifest deployment for %s from %s at %s",
            repo_name,
            previous_head[:8],
            current_head[:8],
        )
        self._startup_manifest_updates[repo_name] = previous_head
        self._startup_manifest_request_ids[repo_name] = request_id
        self._startup_manifest_operations[repo_name] = operation
        self._startup_manifest_config_snapshots[repo_name] = config_snapshot
        if reload_plan is not None:
            self._startup_manifest_reload_plans[repo_name] = reload_plan

    def _poll_loop(self) -> None:
        """Main poll loop.

        A poll starts ``poll_interval`` after the previous poll started, not
        after it finished. Scheduled restarts do not wait for the next poll.
        """
        while not self._stop_event.is_set():
            interval = self.poll_interval
            cycle_started = time.monotonic()
            try:
                self._poll_cycle()
                interval = self._snapshot_config_state().config.poll_interval
            except _OPERATIONAL_DEPLOYMENT_ERRORS as error:
                if self._stop_event.is_set():
                    break
                code = stable_deployment_error_code(error, default="POLL_CYCLE_FAILED")
                logger.error(
                    "Poll cycle failed [%s]: %s",
                    code,
                    bounded_redact_text(str(error)),
                )
            except Exception as error:
                if self._stop_event.is_set():
                    break
                code = stable_deployment_error_code(
                    error,
                    default="POLL_CYCLE_FAILED",
                )
                logger.exception(
                    "Poll cycle crashed [%s] and will retry: %s",
                    code,
                    bounded_redact_text(str(error)),
                )

            self._wait_for_next_poll(cycle_started + interval)

    def _wait_for_next_poll(self, next_poll_at: float) -> None:
        """Wait until ``next_poll_at`` (monotonic), running due restarts early.

        A scheduled restart wakes the wait and runs alone: the repository
        fetch stays on the poll schedule.
        """
        while not self._stop_event.is_set():
            self._poll_wakeup.clear()
            wait = next_poll_at - time.monotonic()
            if wait <= 0:
                return
            restart_in = self._seconds_until_next_restart()
            if restart_in is not None and restart_in <= 0:
                try:
                    self._process_pending_restarts()
                except Exception:
                    logger.exception("Scheduled restart processing failed")
                restart_in = self._seconds_until_next_restart()
                if restart_in is not None:
                    restart_in = max(restart_in, self.DEFERRED_RESTART_RETRY_SECONDS)
            if restart_in is not None:
                wait = min(wait, restart_in)
            self._poll_wakeup.wait(timeout=wait)

    def _seconds_until_next_restart(self) -> float | None:
        """Seconds until the earliest scheduled restart, or None if none."""
        with self._restart_lock:
            times = [
                restart_time
                for name, restart_time in self._pending_restarts.items()
                if name not in self._restart_suppressed
            ]
        if not times:
            return None
        return min(times) - time.time()

    def _poll_cycle(self) -> None:
        """Execute one poll cycle.

        Phase 1: Check for changes (git fetch)
        Phase 2: Apply changes (shutdown → pull → hooks → restart)
        Phase 3: Health check (process pending restarts)
        """
        if self._stop_event.is_set():
            return

        with self._state_lock:
            self._state.last_poll = datetime.now()
            self._state.poll_count += 1

        # Phase 1: external observation and generation-checked memory commit
        changed_repos = self._detect_changes()
        if self._stop_event.is_set():
            return

        # Phase 2: Apply changes
        if changed_repos:
            self._apply_changes(changed_repos)
        if self._stop_event.is_set():
            return

        # Phase 3: Process pending restarts
        self._process_pending_restarts()

    def _detect_changes(self) -> list[str]:
        """Detect changes in all repositories.

        Uses a three-way comparison: last_head (haniel's last processed HEAD)
        vs current_head (repo's actual HEAD, which may have been advanced by
        an external process) vs remote_head (origin after fetch).

        This ensures changes are detected even when an external process
        (e.g. Claude Code session) pulls the repo directly.

        Returns:
            List of repo names that have changes
        """
        changed: list[str] = []
        cycle_snapshot = self._snapshot_config_state()

        for name in cycle_snapshot.repo_identity:
            if self._stop_event.is_set():
                break
            try:
                config_snapshot, runtime = self._snapshot_repo_and_config(name)
            except ValueError:
                continue
            repo_path = self.config_dir / runtime.config.path

            if (
                name == config_snapshot.self_repo
                and self._self_update_requested.is_set()
            ):
                self._clear_self_update_pending_state()
                continue

            if not repo_path.exists():
                logger.warning(f"Repo {name} path does not exist: {repo_path}")
                continue

            try:
                fetch_repo(
                    path=repo_path,
                    branch=runtime.config.branch,
                    timeout=config_snapshot.config.git_fetch_timeout,
                    compare=False,
                )
                if self._stop_event.is_set():
                    break
                observed_at = datetime.now()

                # Read deployed HEAD. For self-update releases this is the active
                # atomic release, not the fetch-only source checkout.
                current_head = self._effective_repo_head(name, repo_path)
                self_uses_active_release = (
                    name == config_snapshot.self_repo
                    and self._active_self_head is not None
                )
                pending_changes = runtime.pending_changes
                repo_changed = False
                should_notify_pending = False
                # Range the pending evidence was built from, used to tell
                # whether the change can affect what this node runs.
                pending_scope_base: str | None = None
                pending_scope_target: str | None = None

                if current_head != runtime.last_head:
                    # External pull or other process advanced HEAD
                    self._clear_pending_log_heads(name)
                    previous_head = runtime.last_head
                    self_checkout_matches_remote = False
                    if (
                        name == config_snapshot.self_repo
                        and not self_uses_active_release
                        and previous_head
                    ):
                        remote_head = get_remote_head(repo_path, runtime.config.branch)
                        self_checkout_matches_remote = current_head == remote_head
                    last_short = runtime.last_head[:8] if runtime.last_head else "None"
                    logger.info(
                        f"Changes detected in repo: {name} "
                        f"(last_head={last_short} → current={current_head[:8]})"
                    )
                    changed.append(name)
                    repo_changed = True
                    if (
                        name == config_snapshot.self_repo
                        and previous_head
                        and self_checkout_matches_remote
                    ):
                        pending_changes = get_applied_change_evidence(
                            repo_path, previous_head, current_head
                        )
                        should_notify_pending = True
                        pending_scope_base = previous_head
                        pending_scope_target = current_head
                    else:
                        pending_changes = get_pending_changes(
                            path=repo_path,
                            branch=runtime.config.branch,
                            **(
                                {"local_ref": current_head}
                                if self_uses_active_release
                                else {}
                            ),
                        )
                        pending_scope_base = (
                            current_head if self_uses_active_release else "HEAD"
                        )
                else:
                    # current == last_head, check if remote has new commits
                    remote_head = get_remote_head(repo_path, runtime.config.branch)
                    if remote_head != current_head:
                        self._pending_remote_heads[name] = remote_head
                        level = (
                            logging.DEBUG
                            if self._pending_remote_info_heads.get(name) == remote_head
                            else logging.INFO
                        )
                        self._pending_remote_info_heads[name] = remote_head
                        logger.log(
                            level,
                            f"Remote changes available for repo: {name} "
                            f"(current={current_head[:8]} → remote={remote_head[:8]})",
                        )
                        changed.append(name)
                        repo_changed = True
                        should_notify_pending = True
                        pending_changes = get_pending_changes(
                            path=repo_path,
                            branch=runtime.config.branch,
                            **(
                                {"local_ref": current_head}
                                if self_uses_active_release
                                else {}
                            ),
                        )
                        pending_scope_base = (
                            current_head if self_uses_active_release else "HEAD"
                        )
                    else:
                        self._clear_pending_log_heads(name)
                        # A self checkout can already match origin while the running
                        # process still uses the previous code. Preserve the restart
                        # evidence so reconnecting orchestrators can recover the same
                        # deterministic Pending until approval restarts Haniel.
                        if not (
                            name == config_snapshot.self_repo
                            and self._state.self_update_pending
                        ):
                            pending_changes = None

                # A self-repo commit that only touches branches this node
                # never runs is not a self update; keep it from blocking the
                # node's other deployments without any approval round trip.
                if (
                    name == config_snapshot.self_repo
                    and pending_changes
                    and pending_scope_base is not None
                    and self._only_unused_self_update_paths(
                        repo_path,
                        runtime.config.branch,
                        pending_scope_base,
                        pending_scope_target,
                    )
                ):
                    if name in changed:
                        changed.remove(name)
                    repo_changed = False
                    pending_changes = None

                if (
                    name != config_snapshot.self_repo
                    and runtime.config.release_manifest
                    and current_head == runtime.last_head
                    and pending_scope_base == "HEAD"
                    and pending_changes
                    and self._only_ignored_remote_changes(
                        name,
                        repo_path,
                        runtime.config.branch,
                        runtime.config.release_manifest,
                        remote_head,
                    )
                ):
                    changed.remove(name)
                    repo_changed = False
                    pending_changes = None

                observation = RepoObservation(
                    generation=runtime.generation,
                    repo_name=name,
                    repo_config=runtime.config,
                    last_fetch=observed_at,
                    fetch_error=None,
                    last_head=current_head,
                    pending_changes=pending_changes,
                    changed=repo_changed,
                )
                if self._stop_event.is_set():
                    break
                if not self._commit_repo_observation(observation):
                    logger.info(
                        "Discarded stale repo observation for %s at generation %s",
                        name,
                        runtime.generation,
                    )
                    if name in changed:
                        changed.remove(name)
                    continue

                _committed_config, committed = self._snapshot_repo_and_config(name)
                if self._stop_event.is_set():
                    break
                if committed.generation != runtime.generation:
                    if name in changed:
                        changed.remove(name)
                    continue
                if repo_changed and self._ws_handler is not None:
                    self._ws_handler.broadcast_repo_change(
                        name, committed.pending_changes or {}
                    )
                if (
                    should_notify_pending
                    and self._slack_bot
                    and committed.pending_changes
                    and not committed.pull_lock.locked()
                ):
                    content_hash = self._hash_pending(committed.pending_changes)
                    if self._last_pending_hash.get(name) != content_hash:
                        self._last_pending_hash[name] = content_hash
                        self._slack_bot.notify_pending(name, committed.pending_changes)

                self._notify_orchestrator_change(name)

            except GitError as e:
                if self._stop_event.is_set():
                    break
                safe_error = bounded_redact_text(str(e))
                logger.error("Failed to fetch %s: %s", name, safe_error)
                self._commit_repo_observation(
                    RepoObservation(
                        generation=runtime.generation,
                        repo_name=name,
                        repo_config=runtime.config,
                        last_fetch=runtime.last_fetch,
                        fetch_error=safe_error,
                        last_head=runtime.last_head,
                        pending_changes=runtime.pending_changes,
                    )
                )

        return changed

    def _clear_pending_log_heads(self, name: str) -> None:
        """Forget pending log history after the repository catches up."""
        self._pending_remote_heads.pop(name, None)
        self._pending_remote_info_heads.pop(name, None)
        self._pending_global_info_heads.pop(name, None)
        self._pending_repo_info_heads.pop(name, None)

    def _only_ignored_remote_changes(
        self,
        name: str,
        repo_path: Path,
        branch: str,
        manifest_path: str,
        target_head: str,
    ) -> bool:
        """Skip remote changes only when their manifest and paths are known."""
        try:
            if (
                Path(manifest_path).is_absolute()
                or PureWindowsPath(manifest_path).anchor
                or not (repo_path / manifest_path)
                .resolve()
                .is_relative_to(repo_path.resolve())
            ):
                raise ValueError("manifest path must stay inside the repository")
            payload = read_file_at_commit(repo_path, f"origin/{branch}", manifest_path)
            manifest = ReleaseManifest.model_validate_json(payload)
            if not manifest.change_ignore_paths:
                return False
            paths = get_changed_paths(path=repo_path, branch=branch, local_ref="HEAD")
            if not paths:
                raise ValueError("cannot determine changed paths")
            if not paths_all_ignored(paths, manifest.change_ignore_paths):
                return False
        except Exception as exc:
            if self._change_ignore_warning_heads.get(name) != target_head:
                self._change_ignore_warning_heads[name] = target_head
                logger.warning(
                    "Cannot filter changes for %s at %s: %s", name, target_head[:8], exc
                )
            return False

        if self._change_ignore_info_heads.get(name) != target_head:
            self._change_ignore_info_heads[name] = target_head
            logger.info(
                "Ignoring changes for %s at %s: all changed paths match "
                "change_ignore_paths",
                name,
                target_head[:8],
            )
        return True

    def _only_unused_self_update_paths(
        self,
        repo_path: Path,
        branch: str,
        local_ref: str,
        target_head: str | None,
    ) -> bool:
        """True when every changed path is outside the node's own code."""
        paths = get_changed_paths(
            path=repo_path,
            branch=branch,
            local_ref=local_ref,
        )
        if not paths or not all(is_self_update_unused_path(item) for item in paths):
            return False
        if target_head is None:
            try:
                target_head = get_remote_head(repo_path, branch)
            except GitError:
                target_head = None
        if target_head is not None and target_head != self._self_update_unused_head:
            self._self_update_unused_head = target_head
            logger.info(
                "Self repo changes at %s only touch node-unused paths (%s); "
                "not reporting a self update",
                target_head[:8],
                ", ".join(sorted(paths)),
            )
        return True

    def _notify_orchestrator_change(self, name: str) -> None:
        if not self._orch_client:
            return
        config_snapshot, state = self._snapshot_repo_and_config(name)
        orchestrator = config_snapshot.config.orchestrator_client
        if orchestrator is None:
            return
        snapshot = capture_repo_snapshot(
            node_id=orchestrator.node_id,
            repo=name,
            branch=state.config.branch,
            path=self.config_dir / state.config.path,
            local_head=self._effective_repo_head(
                name,
                self.config_dir / state.config.path,
            ),
        )
        self_restart_required = name == config_snapshot.self_repo and (
            self._state.self_update_pending
            or (snapshot.in_sync and bool(state.pending_changes))
        )
        deployment_owns_repo = (
            state.pull_lock.locked() or name in self._startup_repo_locks
        )
        if state.pending_changes and (
            (not snapshot.in_sync and not deployment_owns_repo) or self_restart_required
        ):
            commits = state.pending_changes.get("commits", [])
            if commits:
                manifest_identity = state.config.release_manifest
                manifest_digest = None
                if manifest_identity:
                    try:
                        manifest_digest = sha256_file_at_commit(
                            self.config_dir / state.config.path,
                            snapshot.remote_head,
                            manifest_identity,
                        )
                    except GitError as exc:
                        logger.warning(
                            "Cannot snapshot release manifest for %s at %s: %s",
                            name,
                            snapshot.remote_head,
                            exc,
                        )
                try:
                    self._require_config_generation(config_snapshot)
                except StableDeploymentError:
                    logger.info(
                        "Discarded stale orchestrator change report for %s", name
                    )
                    return
                self._orch_client.notify_change(
                    repo=name,
                    branch=state.config.branch,
                    commits=commits,
                    affected_services=list(state.affected_services),
                    diff_stat=state.pending_changes.get("stat"),
                    deploy_id=snapshot.deploy_id,
                    target_head=snapshot.remote_head,
                    deployment_kind="manifest" if manifest_identity else "legacy",
                    expected_manifest_identity=manifest_identity,
                    expected_manifest_digest=manifest_digest,
                    is_self_update=name == config_snapshot.self_repo,
                    apply_policy=self._change_apply_policy(name, config_snapshot),
                    wait=True,
                )
        if self_restart_required:
            return
        try:
            self._require_config_generation(config_snapshot)
        except StableDeploymentError:
            logger.info("Discarded stale reconciliation report for %s", name)
            return
        if deployment_owns_repo:
            logger.info(
                "Skipping reconciliation observation for %s while a deployment owns it",
                name,
            )
            return
        if name == config_snapshot.self_repo:
            snapshot = replace(
                snapshot,
                local_ancestors=get_local_ancestors(
                    self.config_dir / state.config.path, snapshot.local_head
                ),
            )
        self._orch_client.notify_repo_reconciliation(snapshot, "observed", wait=True)

    def _effective_auto_apply(
        self, repo_name: str, config_snapshot: RunnerConfigSnapshot
    ) -> bool:
        """Return whether changes for this repo may be applied without approval.

        The global switch wins: when it is off no repo applies on its own. A
        repo can disable itself even when the global switch is on.
        """
        if not config_snapshot.config.auto_apply:
            return False
        try:
            return self._snapshot_repo_runtime(repo_name).config.auto_apply
        except ValueError:
            return True

    def _change_apply_policy(
        self, repo_name: str, config_snapshot: RunnerConfigSnapshot
    ) -> str:
        """Return ``auto`` when this node applies the repo's changes itself, else ``approval``.

        The self repo ignores ``auto_apply`` and follows ``self_update.auto_update``.
        """
        if repo_name == config_snapshot.self_repo:
            self_update = config_snapshot.config.self_update
            return (
                "auto"
                if self_update is not None and self_update.auto_update
                else "approval"
            )
        return (
            "auto"
            if self._effective_auto_apply(repo_name, config_snapshot)
            else "approval"
        )

    def _log_pending_manual_approval(
        self,
        repos: list[str],
        message: str,
        info_heads: dict[str, str],
        other_info_heads: dict[str, str],
    ) -> None:
        """Log newly pending heads at INFO, and repeats at DEBUG."""
        newly_pending = []
        for repo in repos:
            other_info_heads.pop(repo, None)
            head = self._pending_remote_heads.get(repo)
            if head is None or info_heads.get(repo) != head:
                newly_pending.append(repo)
                if head is not None:
                    info_heads[repo] = head
        logger.log(
            logging.INFO if newly_pending else logging.DEBUG,
            message,
            newly_pending or repos,
        )

    def _apply_changes(self, changed_repos: list[str]) -> None:
        """Apply changes from the specified repositories.

        If the self-update repo is among the changed repos, it is handled
        separately via _initiate_self_update() instead of the normal
        pull → restart flow. See ADR-0002 for architecture details.

        Args:
            changed_repos: List of repo names with changes
        """
        config_snapshot = self._snapshot_config_state()
        self_repo = config_snapshot.self_repo

        # Check for self-update repo
        if self_repo and self_repo in changed_repos:
            self._initiate_self_update(config_snapshot)
            # Remove self-repo from list; remaining repos still get normal treatment
            changed_repos = [r for r in changed_repos if r != self_repo]
            if not changed_repos:
                return

        # auto_apply=false: detection only, skip stop→pull→restart
        if not config_snapshot.config.auto_apply:
            self._log_pending_manual_approval(
                changed_repos,
                "global auto_apply=false overrides repo auto_apply, "
                "pending manual approval for: %s",
                self._pending_global_info_heads,
                self._pending_repo_info_heads,
            )
            return

        repo_auto_apply = {
            repo: self._effective_auto_apply(repo, config_snapshot)
            for repo in changed_repos
        }
        manual_repos = [repo for repo in changed_repos if not repo_auto_apply[repo]]
        changed_repos = [repo for repo in changed_repos if repo_auto_apply[repo]]
        if manual_repos:
            self._log_pending_manual_approval(
                manual_repos,
                "repo auto_apply=false, pending manual approval for: %s",
                self._pending_repo_info_heads,
                self._pending_global_info_heads,
            )
        if not changed_repos:
            return

        for repo in changed_repos:
            try:
                self._run_auto_deploy(repo)
            except _OPERATIONAL_DEPLOYMENT_ERRORS as error:
                code = stable_deployment_error_code(error, default="AUTO_DEPLOY_FAILED")
                logger.error(
                    "Auto-deploy failed for %s [%s]: %s",
                    repo,
                    code,
                    bounded_redact_text(str(error)),
                )

    def _run_auto_deploy(self, repo: str) -> None:
        """Run auto_apply through the same settled-HEAD reporting contract."""
        config_snapshot, runtime = self._snapshot_repo_and_config(repo)
        has_orchestrator = not (
            getattr(self, "_orch_client", None) is None
            or config_snapshot.config.orchestrator_client is None
        )
        configured_branch = runtime.config.branch
        if not has_orchestrator:
            self.trigger_pull(repo, auto=True)
            return
        before = self._capture_orchestrator_repo_snapshot(repo, configured_branch)
        permit = self._orch_client.request_auto_attempt(before)
        approval = {
            "deploy_id": permit["deploy_id"],
            "orchestrator_attempt_id": permit["begun_orchestrator_attempt_id"],
            "execution_mode": permit["execution_mode"],
            "probe_id": permit["probe_id"],
            "connection_generation": permit["connection_generation"],
            "preflight_fingerprint": permit["preflight_fingerprint"],
        }
        try:
            probe, plan = self._prepare_deploy_approval(approval)
        except Exception:
            self._orch_client.begin_auto(permit, reason="approval_revalidation_failed")
            raise
        progress = None
        execution_started = False

        def start_progress(stage):
            nonlocal execution_started, progress
            if not execution_started:
                if not self._orch_client.begin_auto(permit):
                    raise AdmissionRefused("automatic permission refused by node guard")
                execution_started = True
                if permit["execution_mode"] != "evidence_recovery":
                    progress = self._orch_client.start_deploy_progress(permit)
            if progress is not None and stage != "preparing":
                progress.transition(stage)

        started = time.monotonic()
        operation_error: str | None = None
        caught_error: Exception | None = None
        result = None
        try:
            result = execute_approved_plan(
                self,
                approval,
                probe,
                self._deploy_retry_planner(repo),
                progress_callback=start_progress,
                prevalidated=True,
                validated_plan=plan,
            )
            if not execution_started:
                start_progress("preparing")
        except Exception as exc:
            if not execution_started:
                if not isinstance(exc, AdmissionRefused):
                    self._orch_client.begin_auto(
                        permit, reason="approval_revalidation_failed"
                    )
                raise
            operation_error = str(exc)
            caught_error = exc
        finally:
            if progress is not None:
                progress.stop()
        if (
            isinstance(result, dict)
            and result.get("type") == "manifest_recovery_evidence"
        ):
            self._orch_client.report_auto_recovery(permit, result)
            return
        duration_ms = int((time.monotonic() - started) * 1000)
        try:
            settled = self._capture_orchestrator_repo_snapshot(
                repo, configured_branch, before.deploy_id
            )
        except Exception as exc:
            error = (
                f"{operation_error}; snapshot failed: {exc}"
                if operation_error
                else f"snapshot failed: {exc}"
            )
            self._orch_client.report_auto_failure(permit, error, duration_ms)
            raise
        if self._orch_client:
            self._orch_client.report_deploy_attempt(
                settled, operation_error, duration_ms, permit
            )
        if caught_error is not None:
            raise caught_error

    def _initiate_self_update(
        self, snapshot: RunnerConfigSnapshot | None = None
    ) -> None:
        """Handle detection of changes in haniel's own repo.

        If auto_update is true, immediately signals the main thread to exit
        for update. Otherwise, sets pending state and sends a webhook notification.
        The actual update is deferred until approve_self_update() is called.

        This method is called from the poll thread, so it cannot raise
        SelfUpdateExit directly (SystemExit in a daemon thread terminates
        only that thread). Instead, it signals the main thread via an event.

        See ADR-0002 for the full self-update architecture.
        """
        snapshot = snapshot or self._snapshot_config_state()
        self._require_config_generation(snapshot)
        self_update = snapshot.config.self_update
        if self_update is None:
            raise RuntimeError("self_update config required for self-update")

        if self_update.auto_update:
            logger.info("Self-update: auto_update=true, exiting for update")
            self._require_config_generation(snapshot)
            self._notify_self_update_detected(auto=True)
            self._require_config_generation(snapshot)
            self._prepare_self_update_shutdown()
            self._require_config_generation(snapshot)
            self._self_update_requested.set()
            threading.Thread(
                target=self.stop,
                name="haniel-auto-update-stop",
                daemon=False,
            ).start()
            return

        # Manual approval mode
        self._require_config_generation(snapshot)
        with self._state_lock:
            if self._state.self_update_pending:
                logger.debug("Self-update already pending, skipping duplicate")
                return
            self._state.self_update_pending = True

        logger.info("Self-update: changes detected, awaiting approval")
        self._require_config_generation(snapshot)
        self._notify_self_update_detected(auto=False)

        if self._ws_handler is not None and snapshot.self_repo:
            self._require_config_generation(snapshot)
            self._ws_handler.broadcast_self_update_pending(snapshot.self_repo)

    def approve_self_update(
        self,
        *,
        target_commit: str | None = None,
        on_prepared: Callable[[SelfUpdatePrestageResult], None] | None = None,
        on_abort: Callable[[], None] | None = None,
        progress_callback: Callable[[str], None] | None = None,
    ) -> str:
        """Approve a pending self-update.

        Owns the deferred runner stop so request cancellation cannot strand
        managed services after preparation succeeds. The worker is armed before
        service shutdown, then released only after the handoff is committed.

        Returns:
            Status message
        """
        with self._state_lock:
            if not self._state.self_update_pending:
                return "No self-update pending."

        snapshot = self._snapshot_config_state()
        self_repo = snapshot.self_repo
        self_update = snapshot.config.self_update
        if self_repo is None or self_update is None:
            raise RuntimeError("self_update config required for approval")
        runtime = self._snapshot_repo_runtime(self_repo)
        if progress_callback is not None:
            try:
                progress_callback("preparing")
            except Exception as progress_error:
                logger.warning(
                    "Failed to report self-update preparation progress: %s",
                    progress_error,
                )
        handoff_started = False
        transition: tuple[threading.Event, threading.Event, threading.Thread] | None = (
            None
        )
        try:
            if target_commit is None:
                target_commit = self._self_update_prestager.freeze_target(
                    runtime.config,
                    timeout=self_update.prepare_timeout,
                )
            logger.info("Self-update approved, preparing target %s", target_commit)
            prepared = self._self_update_prestager.prepare(
                runtime.config,
                target_commit=target_commit,
                timeout=self_update.prepare_timeout,
            )
            if self._stop_event.is_set():
                raise RuntimeError("runner stopped during self-update preparation")
            if self.is_running:
                transition = self._arm_self_update_transition()
            if on_prepared is not None:
                handoff_started = True
                on_prepared(prepared)
            if self._stop_event.is_set():
                raise RuntimeError("runner stopped before self-update handoff")
            self._prepare_self_update_shutdown()
            if self._stop_event.is_set():
                raise RuntimeError("runner stopped during self-update handoff")
        except Exception:
            if transition is not None:
                ready, aborted, worker = transition
                aborted.set()
                ready.set()
                worker.join()
            self._discard_self_update_handover()
            self._self_update_prestager.discard_result()
            if handoff_started and on_abort is not None:
                try:
                    on_abort()
                except Exception as abort_error:
                    logger.error(
                        "Failed to discard self-update handoff: %s", abort_error
                    )
            logger.exception("Self-update approval aborted before exit 10")
            raise

        save_before_exit(self)
        if transition is None:
            self._self_update_requested.set()
        else:
            ready, _aborted, _worker = transition
            ready.set()

        if progress_callback is not None:
            try:
                progress_callback("starting")
            except Exception as progress_error:
                logger.warning(
                    "Failed to report self-update activation progress: %s",
                    progress_error,
                )

        try:
            self._clear_self_update_pending_state()
        except Exception as state_error:
            logger.warning("Failed to clear self-update pending state: %s", state_error)
        slack_bot = getattr(self, "_slack_bot", None)
        if slack_bot is not None and self_repo:
            try:
                slack_bot.notify_pulling(self_repo, auto=False)
            except Exception as slack_error:
                logger.warning("Failed to notify Slack of self-update: %s", slack_error)
        self._notify_self_update_approved()
        # Notify dashboard that the update work is now starting (server about
        # to shut down). This is the canonical signal for the dashboard's
        # 'Updating…' overlay — the API response alone is insufficient.
        # ws_handler가 None이면(대시보드 비활성) broadcast 스킵 — 의도된 동작.
        if self._ws_handler is not None and self_repo:
            try:
                self._ws_handler.broadcast_self_update_started(self_repo)
            except Exception as ws_error:
                logger.warning("Failed to broadcast self-update start: %s", ws_error)
        return "Self-update approved. Shutting down for update."

    @property
    def self_update_requested(self) -> bool:
        """Check if self-update exit has been requested."""
        return self._self_update_requested.is_set()

    def request_restart(self) -> str:
        """Request a clean restart without update.

        Signals the main thread to exit with code 11, which tells the
        wrapper script to restart without performing a git pull.

        Returns:
            Status message
        """
        logger.info("Restart requested, shutting down for restart")
        save_before_exit(self)
        self._restart_requested.set()
        self.stop()
        return "Restart initiated. Shutting down..."

    # ── AppHomeController interface methods ──────────────────────────────────

    def restart_service(self, name: str) -> str:
        """Restart a managed service (or request haniel restart).

        Satisfies AppHomeController protocol (duck-typed, no import needed).
        """
        if name == "haniel":
            return self.request_restart()
        with self.service_locks.hold(name):
            if not self.process_manager.stop_service(name):
                raise RuntimeError(f"Failed to stop service '{name}' before restart")
            if not self._start_service(name):
                raise RuntimeError(f"Failed to start service '{name}' during restart")
        return f"Service '{name}' restarted"

    def start_service(self, name: str) -> bool:
        """Start a managed service.

        Satisfies AppHomeController protocol (duck-typed, no import needed).
        """
        return self._start_service(name)

    def stop_service(self, name: str) -> None:
        """Stop a managed service while holding its lifecycle lock.

        Satisfies AppHomeController protocol (duck-typed, no import needed).
        """
        with self.service_locks.hold(name):
            self._cancel_pending_restart(name)
            if not self.process_manager.stop_service(name):
                raise RuntimeError(f"Failed to stop service '{name}'")

    def enable_service(self, name: str) -> str:
        """Enable a service again: persist enabled, reset circuit, start it.

        Satisfies AppHomeController protocol (duck-typed, no import needed).
        """
        result = enable_service(self, name)
        if result["started"]:
            return f"Service '{name}' enabled and started"
        return f"Service '{name}' enabled (already running)"

    @property
    def restart_requested(self) -> bool:
        """Check if restart exit has been requested."""
        return self._restart_requested.is_set()

    def _notify_self_update(
        self,
        event_type_name: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        """Send a self-update webhook notification.

        Args:
            event_type_name: EventType enum value name (e.g., "SELF_UPDATE_DETECTED")
            message: Human-readable message
            details: Optional details dict
        """
        config = self._snapshot_config_state().config
        try:
            from ..integrations.webhook import (
                EventType,
                WebhookMessage,
                WebhookNotifier,
            )

            webhooks = config.webhooks
            if not webhooks:
                return

            event_type = EventType[event_type_name]
            msg = WebhookMessage(
                event_type=event_type,
                service_name="haniel",
                message=message,
                details=details or {},
            )
            notifier = WebhookNotifier(
                [
                    webhook.model_copy(
                        update={
                            "url": config.resolve_secret(
                                webhook.url, f"webhooks.{index}.url"
                            )
                        }
                    )
                    for index, webhook in enumerate(webhooks)
                ]
            )
            notifier.notify_sync(msg)
        except Exception as e:
            logger.warning(
                "Failed to send self-update notification: %s",
                config.redact_secrets(str(e)),
            )

    def _notify_self_update_detected(self, *, auto: bool) -> None:
        """Send webhook notification for self-update detection."""
        mode = "auto-updating" if auto else "awaiting approval"
        self_repo = self._snapshot_config_state().self_repo
        self._notify_self_update(
            "SELF_UPDATE_DETECTED",
            f"Changes detected in haniel's own repository. {mode.capitalize()}.",
            {"repo": self_repo, "mode": mode},
        )

    def _notify_self_update_approved(self) -> None:
        """Send webhook notification for self-update approval."""
        self._notify_self_update(
            "SELF_UPDATE_APPROVED",
            "Self-update approved. Shutting down for update.",
        )

    def _pull_repo(self, repo_name: str) -> tuple[bool, list[str]]:
        """Pull changes for a repository.

        Args:
            repo_name: Name of the repository

        Returns:
            Tuple of (success, discarded_files). discarded_files is non-empty only
            when pull_strategy is 'force' and local changes were discarded.
        """
        try:
            state = self._snapshot_repo_runtime(repo_name)
        except ValueError:
            return False, []
        self._ensure_release_manifest_activation(repo_name)
        config_snapshot, state = self._snapshot_repo_and_config(repo_name)
        repo_path = self.config_dir / state.config.path
        strategy = state.config.pull_strategy or "merge"

        try:
            previous_head = get_head(repo_path)
            self._require_config_generation(config_snapshot)
            discarded = pull_repo(
                path=repo_path,
                branch=state.config.branch,
                strategy=strategy,
            )
            head = get_head(repo_path)
            if not self._commit_pulled_head(state, repo_name, head, state.last_fetch):
                self._restore_failed_activation(repo_path, previous_head)
                raise StableDeploymentError(
                    "CONFIG_GENERATION_CHANGED",
                    f"config changed before pull result commit for {repo_name}",
                )
            head_short = head[:8] if head else "unknown"
            logger.info(f"Pulled {repo_name}, new HEAD: {head_short}")
            return True, discarded
        except GitError as e:
            logger.error(f"Failed to pull {repo_name}: {e}")
            return False, []

    def _process_pending_restarts(self) -> None:
        """Process any pending service restarts.

        A restart whose service lock is busy stays queued for the next poll
        cycle instead of interleaving with the running command or deployment.
        """
        now = time.time()

        with self._restart_lock:
            ready = [
                name
                for name, restart_time in self._pending_restarts.items()
                if restart_time <= now and name not in self._restart_suppressed
            ]

        for name in ready:
            with self.service_locks.try_hold(name) as acquired:
                if not acquired:
                    logger.info(
                        "Deferring scheduled restart for %s: service is busy", name
                    )
                    continue
                with self._restart_lock:
                    if name in self._restart_suppressed:
                        continue
                    self._pending_restarts.pop(name, None)
                if self.process_manager.is_running(name):
                    logger.info(
                        "Skipping scheduled restart for %s: already running", name
                    )
                    continue
                blockers = self._blocked_start_dependencies(name)
                if blockers:
                    self._schedule_restart_after_dependency_block(name, blockers)
                    continue
                logger.info(f"Executing scheduled restart for {name}")
                if not self._start_service(name):
                    logger.error("Scheduled restart for %s failed", name)

    def get_status(self) -> dict:
        """Get current status of the runner.

        Returns:
            Status dict with runner state, services, repos, and dependency graph
        """
        config_snapshot = self._snapshot_config_state()
        enabled_services = config_snapshot.enabled_services
        dependency_model = DependencyGraph(enabled_services)

        # Service states from health manager — includes config for dashboard
        service_status = {}
        for name, svc_config in enabled_services.items():
            health = self.health_manager.get_health(name)
            service_status[name] = {
                "state": health.state.value,
                "uptime": health.get_uptime(),
                "restart_count": health.restart_count,
                "consecutive_failures": health.consecutive_failures,
                # Config info for dashboard
                "config": {
                    "run": svc_config.run,
                    "cwd": svc_config.cwd,
                    "repo": svc_config.repo,
                    "after": svc_config.after,
                    "ready": svc_config.ready,
                    "enabled": svc_config.enabled,
                },
            }

        # Pending restarts — snapshot under lock
        with self._restart_lock:
            pending_restarts = list(self._pending_restarts.keys())

        # Dependency graph
        dependency_graph = {}
        for name in enabled_services:
            dependency_graph[name] = {
                "dependencies": sorted(dependency_model.get_dependencies(name)),
                "dependents": sorted(dependency_model.get_dependents(name)),
            }

        # Repo states
        repo_status = {}
        for name in config_snapshot.repo_identity:
            try:
                runtime = self._snapshot_repo_runtime(name)
            except ValueError:
                continue
            head_short = runtime.last_head[:8] if runtime.last_head else None
            repo_status[name] = {
                "path": str(runtime.config.path),
                "branch": runtime.config.branch,
                "last_head": head_short,
                "last_fetch": runtime.last_fetch.isoformat()
                if runtime.last_fetch
                else None,
                "fetch_error": runtime.fetch_error,
                "pending_changes": runtime.pending_changes,
                "pulling": runtime.pull_lock.locked(),
            }

        # Read runner state with lock for thread safety
        with self._state_lock:
            result = {
                "running": self._state.running,
                "start_time": self._state.start_time.isoformat()
                if self._state.start_time
                else None,
                "last_poll": self._state.last_poll.isoformat()
                if self._state.last_poll
                else None,
                "poll_count": self._state.poll_count,
                "poll_interval": config_snapshot.config.poll_interval,
                "access_warning": self.mcp_access_warning,
                "services": service_status,
                "pending_restarts": pending_restarts,
                "dependency_graph": dependency_graph,
                "repos": repo_status,
            }
            if config_snapshot.self_repo:
                last_result = (
                    self._last_self_update_result.to_dict()
                    if self._last_self_update_result is not None
                    else None
                )
                result["self_update"] = {
                    "repo": config_snapshot.self_repo,
                    "pending": self._state.self_update_pending,
                    "auto_update": config_snapshot.config.self_update.auto_update
                    if config_snapshot.config.self_update
                    else False,
                    "last_result": last_result,
                }
            return result
