"""Tests for the haniel runner module."""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

from haniel.config import (
    HanielConfig,
    RepoConfig,
    ServiceConfig,
    BackoffConfig,
    HooksConfig,
)
from haniel.core.deployment_errors import StableDeploymentError
from haniel.core.git import GitError, GitTimeoutError, get_head
from haniel.core.health import ServiceState
from haniel.core.legacy_build_marker import (
    read_completed_commits,
    write_completed_commits,
)
from haniel.core.runner import (
    ServiceRunner,
    DependencyGraph,
    topological_sort,
    CyclicDependencyError,
)


# --- DependencyGraph Tests ---


class TestDependencyGraph:
    """Tests for the DependencyGraph class."""

    def test_empty_graph(self):
        """Empty graph should return empty list."""
        graph = DependencyGraph({})
        order = graph.topological_sort()
        assert order == []

    def test_single_service_no_deps(self):
        """Single service with no dependencies."""
        services = {
            "web": ServiceConfig(run="python server.py"),
        }
        graph = DependencyGraph(services)
        order = graph.topological_sort()
        assert order == ["web"]

    def test_linear_dependencies(self):
        """Linear chain: a -> b -> c."""
        services = {
            "c": ServiceConfig(run="cmd", after=["b"]),
            "b": ServiceConfig(run="cmd", after=["a"]),
            "a": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)
        order = graph.topological_sort()

        # a must come before b, b must come before c
        assert order.index("a") < order.index("b")
        assert order.index("b") < order.index("c")

    def test_multiple_dependencies(self):
        """Service with multiple dependencies."""
        services = {
            "web": ServiceConfig(run="cmd", after=["db", "cache"]),
            "db": ServiceConfig(run="cmd"),
            "cache": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)
        order = graph.topological_sort()

        # db and cache must come before web
        assert order.index("db") < order.index("web")
        assert order.index("cache") < order.index("web")

    def test_complex_dependencies(self):
        """More complex dependency graph."""
        services = {
            "bot": ServiceConfig(run="cmd", after=["mcp-app"]),
            "mcp-app": ServiceConfig(run="cmd"),
            "mcp-slack": ServiceConfig(run="cmd"),
            "rescue-bot": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)
        order = graph.topological_sort()

        assert order.index("mcp-app") < order.index("bot")
        # mcp-slack and rescue-bot have no deps, can be anywhere

    def test_cyclic_dependency_detected(self):
        """Cyclic dependencies should raise error."""
        services = {
            "a": ServiceConfig(run="cmd", after=["b"]),
            "b": ServiceConfig(run="cmd", after=["a"]),
        }
        graph = DependencyGraph(services)

        with pytest.raises(CyclicDependencyError):
            graph.topological_sort()

    def test_missing_dependency_ignored(self):
        """Missing dependencies should be ignored (validated elsewhere)."""
        services = {
            "web": ServiceConfig(run="cmd", after=["nonexistent"]),
        }
        graph = DependencyGraph(services)
        order = graph.topological_sort()
        assert order == ["web"]

    def test_reverse_order(self):
        """Reverse topological order for shutdown."""
        services = {
            "c": ServiceConfig(run="cmd", after=["b"]),
            "b": ServiceConfig(run="cmd", after=["a"]),
            "a": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)
        order = graph.topological_sort(reverse=True)

        # Reverse: c, b, a (shutdown order)
        assert order.index("c") < order.index("b")
        assert order.index("b") < order.index("a")

    def test_get_dependents(self):
        """Get all services that depend on a given service."""
        services = {
            "bot": ServiceConfig(run="cmd", after=["mcp"]),
            "api": ServiceConfig(run="cmd", after=["mcp"]),
            "mcp": ServiceConfig(run="cmd"),
            "standalone": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)

        dependents = graph.get_dependents("mcp")
        assert set(dependents) == {"bot", "api"}

    def test_get_dependencies(self):
        """Get all dependencies of a service."""
        services = {
            "web": ServiceConfig(run="cmd", after=["db", "cache"]),
            "db": ServiceConfig(run="cmd"),
            "cache": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)

        deps = graph.get_dependencies("web")
        assert set(deps) == {"db", "cache"}


# --- Topological Sort Standalone Function Tests ---


class TestTopologicalSort:
    """Tests for the topological_sort function."""

    def test_simple_sort(self):
        """Simple topological sort."""
        services = {
            "b": ServiceConfig(run="cmd", after=["a"]),
            "a": ServiceConfig(run="cmd"),
        }
        order = topological_sort(services)
        assert order.index("a") < order.index("b")


# --- ServiceRunner Tests ---


class TestServiceRunner:
    """Tests for the ServiceRunner class."""

    @pytest.fixture
    def basic_config(self, tmp_path: Path) -> HanielConfig:
        """Create a basic config for testing."""
        return HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test-service": ServiceConfig(
                    run="python -c 'import time; time.sleep(100)'",
                    enabled=True,
                ),
            },
        )

    @pytest.fixture
    def config_with_deps(self, tmp_path: Path) -> HanielConfig:
        """Create a config with service dependencies."""
        return HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "mcp": ServiceConfig(run="sleep 100", enabled=True),
                "bot": ServiceConfig(run="sleep 100", after=["mcp"], enabled=True),
            },
        )

    @pytest.fixture
    def config_with_repo(self, tmp_path: Path) -> HanielConfig:
        """Create a config with a repository."""
        return HanielConfig(
            poll_interval=5,
            repos={
                "test-repo": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./test-repo",
                ),
            },
            services={
                "test-service": ServiceConfig(
                    run="echo hello",
                    repo="test-repo",
                    enabled=True,
                ),
            },
        )

    def test_runner_initialization(self, basic_config: HanielConfig, tmp_path: Path):
        """Test runner initialization."""
        runner = ServiceRunner(basic_config, config_dir=tmp_path)

        assert runner.config == basic_config
        assert runner.config_dir == tmp_path
        assert runner.poll_interval == 5
        assert not runner.is_running

    def test_runner_startup_order(self, config_with_deps: HanielConfig, tmp_path: Path):
        """Test that services start in correct dependency order."""
        runner = ServiceRunner(config_with_deps, config_dir=tmp_path)

        startup_order = runner.get_startup_order()
        assert startup_order.index("mcp") < startup_order.index("bot")

    def test_runner_shutdown_order(
        self, config_with_deps: HanielConfig, tmp_path: Path
    ):
        """Test that services stop in reverse dependency order."""
        runner = ServiceRunner(config_with_deps, config_dir=tmp_path)

        shutdown_order = runner.get_shutdown_order()
        assert shutdown_order.index("bot") < shutdown_order.index("mcp")

    def test_disabled_services_excluded(self, tmp_path: Path):
        """Disabled services should not be started."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "enabled": ServiceConfig(run="sleep 100", enabled=True),
                "disabled": ServiceConfig(run="sleep 100", enabled=False),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        order = runner.get_startup_order()
        assert "enabled" in order
        assert "disabled" not in order

    def test_get_affected_services(self, tmp_path: Path):
        """Test finding services affected by repo changes."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "main-repo": RepoConfig(
                    url="git@github.com:test/main.git",
                    branch="main",
                    path="./main",
                ),
                "other-repo": RepoConfig(
                    url="git@github.com:test/other.git",
                    branch="main",
                    path="./other",
                ),
            },
            services={
                "main-service": ServiceConfig(run="cmd", repo="main-repo"),
                "other-service": ServiceConfig(run="cmd", repo="other-repo"),
                "both-deps": ServiceConfig(
                    run="cmd", repo="main-repo", after=["main-service"]
                ),
                "no-repo": ServiceConfig(run="cmd"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        affected = runner.get_affected_services("main-repo")
        # main-service depends on main-repo
        # both-deps depends on main-repo AND depends on main-service
        assert "main-service" in affected
        assert "both-deps" in affected
        assert "other-service" not in affected
        assert "no-repo" not in affected


# --- Hook Execution Tests ---


class TestHookExecution:
    """Tests for hook execution in the runner."""

    @pytest.fixture
    def config_with_hooks(self, tmp_path: Path) -> HanielConfig:
        """Create a config with hooks."""
        return HanielConfig(
            poll_interval=5,
            repos={
                "test-repo": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./test-repo",
                ),
            },
            services={
                "test-service": ServiceConfig(
                    run="sleep 100",
                    repo="test-repo",
                    hooks=HooksConfig(post_pull="echo 'post pull executed'"),
                ),
            },
        )

    @patch("subprocess.run")
    def test_post_pull_hook_executed(
        self, mock_run: MagicMock, config_with_hooks: HanielConfig, tmp_path: Path
    ):
        """Test that post_pull hook is executed after pull."""
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)

        runner = ServiceRunner(config_with_hooks, config_dir=tmp_path)
        result = runner.execute_hook("test-service", "post_pull")

        assert result is True
        mock_run.assert_called_once()
        call_args = mock_run.call_args
        assert "echo" in call_args[0][0] or call_args[0][0][0] == "echo"

    @patch("subprocess.run")
    def test_hook_failure_reported(
        self, mock_run: MagicMock, config_with_hooks: HanielConfig, tmp_path: Path
    ):
        """Test that hook failures are reported but don't stop execution."""
        mock_run.side_effect = subprocess.CalledProcessError(1, "cmd")

        runner = ServiceRunner(config_with_hooks, config_dir=tmp_path)
        result = runner.execute_hook("test-service", "post_pull")

        assert result is False

    @patch("subprocess.run")
    def test_hook_failure_logs_stdout_only_evidence(
        self,
        mock_run: MagicMock,
        config_with_hooks: HanielConfig,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            1,
            "cmd",
            output="ERR_PNPM_FETCH_500 registry request failed",
            stderr="",
        )

        runner = ServiceRunner(config_with_hooks, config_dir=tmp_path)
        with caplog.at_level("ERROR"):
            result = runner.execute_hook("test-service", "post_pull")

        assert result is False
        assert "stdout (last 4096 chars)" in caplog.text
        assert "ERR_PNPM_FETCH_500 registry request failed" in caplog.text

    @patch("subprocess.run")
    def test_hook_failure_redacts_command_stderr_and_environment_secret(
        self,
        mock_run: MagicMock,
        config_with_hooks: HanielConfig,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = "database-password-from-child"
        monkeypatch.setenv("DATABASE_URL", f"postgres://owner:{secret}@db/app")
        config_with_hooks.services[
            "test-service"
        ].hooks.post_pull = f"echo TOKEN={secret}"
        mock_run.side_effect = subprocess.CalledProcessError(
            1,
            "cmd",
            stderr=(
                f"PASSWORD={secret} url=postgres://owner:{secret}@db/app AUTH={secret}"
            ),
        )

        runner = ServiceRunner(config_with_hooks, config_dir=tmp_path)
        with caplog.at_level("INFO"):
            result = runner.execute_hook("test-service", "post_pull")

        assert result is False
        assert secret not in caplog.text
        assert "[REDACTED]" in caplog.text

    @patch("subprocess.run")
    def test_hook_timeout_logs_redacted_stdout_and_stderr(
        self,
        mock_run: MagicMock,
        config_with_hooks: HanielConfig,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        secret = "database-password-from-child"
        monkeypatch.setenv("DATABASE_URL", f"postgres://owner:{secret}@db/app")
        mock_run.side_effect = subprocess.TimeoutExpired(
            "cmd",
            300,
            output=f"timed-out-stdout url=postgres://owner:{secret}@db/app".encode(),
            stderr=f"timed-out-stderr PASSWORD={secret}".encode(),
        )

        runner = ServiceRunner(config_with_hooks, config_dir=tmp_path)
        with caplog.at_level("ERROR"):
            result = runner.execute_hook("test-service", "post_pull")

        assert result is False
        assert "timed-out-stdout" in caplog.text
        assert "timed-out-stderr" in caplog.text
        assert secret not in caplog.text
        assert "[REDACTED]" in caplog.text

    def test_no_hook_returns_true(self, tmp_path: Path):
        """Service without hook should return True."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "no-hooks": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        result = runner.execute_hook("no-hooks", "post_pull")

        assert result is True

    @patch("haniel.core.process.ProcessManager.start_service")
    @patch("subprocess.run")
    def test_pre_start_hook_success_allows_start(
        self, mock_run: MagicMock, mock_start: MagicMock, tmp_path: Path
    ):
        """pre_start 훅 exit 0 → 서비스 정상 기동."""
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0)
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test-service": ServiceConfig(
                    run="sleep 100",
                    hooks=HooksConfig(pre_start="echo hi"),
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        result = runner._start_service("test-service")

        mock_run.assert_called_once()
        mock_start.assert_called_once()
        assert result is True

    @patch("haniel.core.process.ProcessManager.start_service")
    @patch("subprocess.run")
    def test_pre_start_hook_failure_aborts_start(
        self, mock_run: MagicMock, mock_start: MagicMock, tmp_path: Path
    ):
        """pre_start 훅 exit 1 → _start_service() False 반환, process_manager 미호출."""
        mock_run.side_effect = subprocess.CalledProcessError(1, "false")
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test-service": ServiceConfig(
                    run="sleep 100",
                    hooks=HooksConfig(pre_start="false"),
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        result = runner._start_service("test-service")

        mock_start.assert_not_called()
        assert result is False
        health = runner.health_manager.get_health("test-service")
        assert health.state == ServiceState.CRASHED
        assert health.consecutive_failures == 1
        with runner._restart_lock:
            assert "test-service" in runner._pending_restarts

    @patch("haniel.core.process.ProcessManager.start_service")
    def test_no_pre_start_hook_starts_normally(
        self, mock_start: MagicMock, tmp_path: Path
    ):
        """pre_start 훅 없을 때 → 서비스 정상 기동."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test-service": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        result = runner._start_service("test-service")

        mock_start.assert_called_once()
        assert result is True


# --- Status Tests ---


class TestRunnerStatus:
    """Tests for runner status reporting."""

    def test_get_status_when_stopped(self, tmp_path: Path):
        """Test status when runner is stopped."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        status = runner.get_status()
        assert status["running"] is False
        assert "services" in status
        assert "repos" in status

    def test_get_status_includes_services(self, tmp_path: Path):
        """Test that status includes service information."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "svc1": ServiceConfig(run="sleep 100"),
                "svc2": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        status = runner.get_status()
        assert "svc1" in status["services"]
        assert "svc2" in status["services"]

    def test_get_status_includes_repos(self, tmp_path: Path):
        """Test that status includes repo information."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "repo1": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./repo1",
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        status = runner.get_status()
        assert "repo1" in status["repos"]

    def test_get_status_includes_pulling_field(self, tmp_path: Path):
        """Test that repo status includes pulling field (False when idle)."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "repo1": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./repo1",
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        status = runner.get_status()
        assert "pulling" in status["repos"]["repo1"]
        assert status["repos"]["repo1"]["pulling"] is False

    def test_get_status_pulling_true_when_lock_held(self, tmp_path: Path):
        """Test that pulling is True when the pull lock is held."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "repo1": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./repo1",
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Simulate an in-progress pull by holding the lock
        runner._pull_locks["repo1"].acquire()
        try:
            status = runner.get_status()
            assert status["repos"]["repo1"]["pulling"] is True
        finally:
            runner._pull_locks["repo1"].release()


# --- Extended Runner Tests ---


class TestDependencyGraphExtended:
    """Extended tests for DependencyGraph."""

    def test_get_nonexistent_dependents(self):
        """Get dependents for nonexistent service."""
        services = {
            "web": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)

        dependents = graph.get_dependents("nonexistent")
        assert dependents == []

    def test_get_nonexistent_dependencies(self):
        """Get dependencies for nonexistent service."""
        services = {
            "web": ServiceConfig(run="cmd"),
        }
        graph = DependencyGraph(services)

        deps = graph.get_dependencies("nonexistent")
        assert deps == []

    def test_get_all_dependents_transitive(self):
        """Get all transitive dependents."""
        services = {
            "db": ServiceConfig(run="cmd"),
            "cache": ServiceConfig(run="cmd", after=["db"]),
            "api": ServiceConfig(run="cmd", after=["cache"]),
            "web": ServiceConfig(run="cmd", after=["api"]),
        }
        graph = DependencyGraph(services)

        all_deps = graph.get_all_dependents("db")
        assert all_deps == {"cache", "api", "web"}


class TestServiceRunnerExtended:
    """Extended tests for ServiceRunner."""

    @pytest.fixture
    def runner_with_repo(self, tmp_path: Path):
        """Create a runner with a repo."""
        # Create a fake git repo
        repo_path = tmp_path / "test-repo"
        repo_path.mkdir()
        git_dir = repo_path / ".git"
        git_dir.mkdir()

        config = HanielConfig(
            poll_interval=5,
            repos={
                "test-repo": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./test-repo",
                ),
            },
            services={
                "test-service": ServiceConfig(
                    run="echo hello",
                    repo="test-repo",
                    enabled=True,
                ),
            },
        )
        return ServiceRunner(config, config_dir=tmp_path)

    @patch("subprocess.run")
    def test_hook_timeout(self, mock_run: MagicMock, tmp_path: Path):
        """Test hook timeout handling."""
        mock_run.side_effect = subprocess.TimeoutExpired("cmd", 300)

        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test-service": ServiceConfig(
                    run="sleep 100",
                    hooks=HooksConfig(post_pull="slow_command"),
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        result = runner.execute_hook("test-service", "post_pull")

        assert result is False

    def test_restart_service_raises_without_start_when_stop_fails(self, tmp_path: Path):
        config = HanielConfig(services={"web": ServiceConfig(run="sleep 100")})
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner.process_manager.stop_service = MagicMock(return_value=False)

        with patch.object(runner, "_start_service") as start:
            with pytest.raises(
                RuntimeError, match="Failed to stop service 'web' before restart"
            ):
                runner.restart_service("web")

        start.assert_not_called()

    def test_stop_service_raises_when_stop_fails(self, tmp_path: Path):
        config = HanielConfig(services={"web": ServiceConfig(run="sleep 100")})
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner.process_manager.stop_service = MagicMock(return_value=False)

        with pytest.raises(RuntimeError, match="Failed to stop service 'web'"):
            runner.stop_service("web")

    @patch("subprocess.run")
    def test_hook_generic_exception(self, mock_run: MagicMock, tmp_path: Path):
        """Test hook generic exception handling."""
        mock_run.side_effect = Exception("Something went wrong")

        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test-service": ServiceConfig(
                    run="sleep 100",
                    hooks=HooksConfig(post_pull="bad_command"),
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        result = runner.execute_hook("test-service", "post_pull")

        assert result is False

    def test_execute_hook_disabled_service(self, tmp_path: Path):
        """Test hook execution for disabled service."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "disabled-service": ServiceConfig(
                    run="sleep 100",
                    enabled=False,
                    hooks=HooksConfig(post_pull="echo test"),
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        result = runner.execute_hook("disabled-service", "post_pull")

        # Should return True because service is not in enabled services
        assert result is True

    def test_get_status_structure(self, tmp_path: Path):
        """Test that get_status returns proper structure."""
        config = HanielConfig(
            poll_interval=60,
            repos={
                "repo1": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./repo1",
                ),
            },
            services={
                "svc1": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        status = runner.get_status()

        assert "running" in status
        assert "start_time" in status
        assert "last_poll" in status
        assert "poll_count" in status
        assert "poll_interval" in status
        assert "services" in status
        assert "repos" in status

    def test_runner_is_running_property(self, tmp_path: Path):
        """Test is_running property."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        assert runner.is_running is False

    @patch("haniel.core.runner.ServiceRunner._start_mcp_server")
    @patch("haniel.core.runner.ServiceRunner.start_services")
    def test_runner_start_stop(self, mock_start_services, mock_mcp, tmp_path: Path):
        """Test starting and stopping the runner."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Start
        runner.start()
        assert runner.is_running is True

        # Stop
        runner.stop()
        assert runner.is_running is False

    @patch("haniel.core.runner.ServiceRunner._start_mcp_server")
    @patch("haniel.core.runner.ServiceRunner.start_services")
    def test_runner_start_already_running(
        self, mock_start_services, mock_mcp, tmp_path: Path
    ):
        """Test starting when already running."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        runner.start()
        mock_start_services.reset_mock()

        # Start again - should not start services again
        runner.start()
        mock_start_services.assert_not_called()

        runner.stop()

    def test_runner_stop_not_running(self, tmp_path: Path):
        """Test stopping when not running."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Should not raise
        runner.stop()

    @patch("haniel.core.runner.ServiceRunner._start_mcp_server")
    @patch("haniel.core.runner.ServiceRunner.start_services")
    def test_concurrent_start_cannot_clear_a_stop_request(
        self, _start_services: MagicMock, _start_mcp: MagicMock, tmp_path: Path
    ) -> None:
        """The start transition holds the state lock while clearing stop state."""
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        clear_entered = threading.Event()
        release_clear = threading.Event()
        real_stop_event = runner._stop_event

        class BlockingClearEvent:
            def clear(self) -> None:
                clear_entered.set()
                assert release_clear.wait(timeout=2)
                real_stop_event.clear()

            def set(self) -> None:
                real_stop_event.set()

            def is_set(self) -> bool:
                return real_stop_event.is_set()

            def wait(self, timeout: float | None = None) -> bool:
                return real_stop_event.wait(timeout)

        runner._stop_event = BlockingClearEvent()  # type: ignore[assignment]
        starter = threading.Thread(target=runner.start)
        stopper = threading.Thread(target=runner.stop)

        starter.start()
        assert clear_entered.wait(timeout=2)
        stopper.start()
        release_clear.set()
        starter.join(timeout=2)
        stopper.join(timeout=2)

        assert not starter.is_alive()
        assert not stopper.is_alive()
        assert runner._stop_event.is_set()
        assert not runner.is_running

    def test_start_skips_startup_updates_when_stop_arrives_before_them(
        self, tmp_path: Path
    ) -> None:
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._start_mcp_server = MagicMock()
        runner._start_slack_bot = MagicMock()
        runner._start_orch_client = MagicMock(side_effect=runner._stop_event.set)
        runner._apply_startup_updates = MagicMock()
        runner.start_services = MagicMock()

        runner.start()

        runner._apply_startup_updates.assert_not_called()
        runner.start_services.assert_not_called()
        assert runner._poll_thread is None

    def test_start_releases_startup_locks_when_stop_arrives_during_updates(
        self, tmp_path: Path
    ) -> None:
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._start_mcp_server = MagicMock()
        runner._start_slack_bot = MagicMock()
        runner._start_orch_client = MagicMock()
        runner._apply_startup_updates = MagicMock(side_effect=runner._stop_event.set)
        runner._release_startup_repo_locks = MagicMock()
        runner.start_services = MagicMock()

        runner.start()

        runner.start_services.assert_not_called()
        runner._release_startup_repo_locks.assert_called_once_with()
        assert runner._poll_thread is None

    def test_start_does_not_create_poll_thread_when_stop_arrives_during_services(
        self, tmp_path: Path
    ) -> None:
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._start_mcp_server = MagicMock()
        runner._start_slack_bot = MagicMock()
        runner._start_orch_client = MagicMock()
        runner._apply_startup_updates = MagicMock()
        runner.start_services = MagicMock(side_effect=runner._stop_event.set)

        runner.start()

        runner.start_services.assert_called_once_with()
        assert runner._poll_thread is None

    def test_concurrent_stop_waits_for_cleanup_completion(self, tmp_path: Path):
        """A second stop caller must not return while the owner is still cleaning up."""
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._state.running = True
        cleanup_entered = threading.Event()
        release_cleanup = threading.Event()
        waiter_entered = threading.Event()
        waiter_returned = threading.Event()

        def blocking_stop_services(skip=frozenset()) -> bool:
            cleanup_entered.set()
            assert release_cleanup.wait(timeout=2)
            return True

        runner.stop_services = blocking_stop_services  # type: ignore[method-assign]
        owner = threading.Thread(target=runner.stop)
        owner.start()
        assert cleanup_entered.wait(timeout=2)

        def wait_for_same_stop() -> None:
            waiter_entered.set()
            runner.stop()
            waiter_returned.set()

        waiter = threading.Thread(target=wait_for_same_stop)
        waiter.start()
        assert waiter_entered.wait(timeout=2)
        assert not waiter_returned.wait(timeout=0.1)

        release_cleanup.set()
        owner.join(timeout=2)
        waiter.join(timeout=2)
        assert not owner.is_alive()
        assert not waiter.is_alive()
        assert waiter_returned.is_set()

    def test_stop_cancels_self_update_prestage_before_orchestrator(
        self, tmp_path: Path
    ):
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._state.running = True
        order: list[str] = []
        runner._self_update_prestager.cancel = MagicMock(
            side_effect=lambda: order.append("prestage")
        )
        runner._orch_client = MagicMock()
        runner._orch_client.stop.side_effect = lambda: order.append("orchestrator")
        runner.stop_services = MagicMock(return_value=True)

        runner.stop()

        assert order == ["prestage", "orchestrator"]

    def test_stop_records_prestage_cancel_failure_and_unblocks_waiters(
        self, tmp_path: Path
    ) -> None:
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._state.running = True
        cancel_error = OSError("taskkill failed")
        runner._self_update_prestager.cancel = MagicMock(side_effect=cancel_error)

        with pytest.raises(OSError, match="taskkill failed"):
            runner.stop()

        assert runner._stop_complete.is_set()
        assert runner._stop_error is cancel_error
        with pytest.raises(RuntimeError, match="ServiceRunner stop failed"):
            runner.stop()

    def test_stop_does_not_join_current_poll_thread(self, tmp_path: Path):
        """The poll thread may initiate shutdown without trying to join itself."""
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._state.running = True
        runner.stop_services = MagicMock(return_value=True)
        completed = threading.Event()

        def stop_from_poll_thread() -> None:
            runner._poll_thread = threading.current_thread()
            runner.stop()
            completed.set()

        poll = threading.Thread(target=stop_from_poll_thread)
        poll.start()
        poll.join(timeout=2)

        assert completed.is_set()
        assert not poll.is_alive()

    def test_poll_cycle_stops_between_phases(self, tmp_path: Path):
        """A stop observed after detection must suppress apply and restart work."""
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}),
            config_dir=tmp_path,
        )
        runner._apply_changes = MagicMock()
        runner._process_pending_restarts = MagicMock()

        def detect_then_stop() -> list[str]:
            runner._stop_event.set()
            return ["haniel"]

        runner._detect_changes = detect_then_stop  # type: ignore[method-assign]
        runner._poll_cycle()

        runner._apply_changes.assert_not_called()
        runner._process_pending_restarts.assert_not_called()

    def test_poll_detection_discards_fetch_result_after_stop(self, tmp_path: Path):
        """A fetch finishing after stop must not repopulate pending update state."""
        repo_path = tmp_path / "app"
        repo_path.mkdir()
        runner = ServiceRunner(
            HanielConfig(
                poll_interval=5,
                repos={"app": RepoConfig(url="unused", path="app")},
                services={},
            ),
            config_dir=tmp_path,
        )
        runner._repo_states["app"].last_head = "old-head"
        runner._repo_states["app"].pending_changes = {"commits": ["existing"]}

        def fetch_then_stop(**_kwargs) -> None:
            runner._stop_event.set()

        with (
            patch("haniel.core.runner.fetch_repo", side_effect=fetch_then_stop),
            patch("haniel.core.runner.get_head") as get_head_mock,
        ):
            changed = runner._detect_changes()

        assert changed == []
        get_head_mock.assert_not_called()
        assert runner._repo_states["app"].pending_changes == {"commits": ["existing"]}


class TestCyclicDependencyError:
    """Tests for CyclicDependencyError."""

    def test_error_message(self):
        """Test error message format."""
        cycle = ["a", "b", "a"]
        error = CyclicDependencyError(cycle)

        assert "a -> b -> a" in str(error)
        assert error.cycle == cycle


class TestServiceRunnerPollCycle:
    @patch(
        "haniel.core.runner.get_head",
        side_effect=AssertionError(
            "source checkout must not define deployed self state"
        ),
    )
    def test_self_repo_initializes_from_active_release(
        self,
        mock_head,
        tmp_path: Path,
    ) -> None:
        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        config = HanielConfig.model_validate(
            {
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
            }
        )
        runner = ServiceRunner(
            config,
            config_dir=tmp_path,
            active_self_head="active-head",
        )

        runner._init_repo_states()

        assert runner._repo_states["haniel"].last_head == "active-head"
        mock_head.assert_not_called()

    """Tests for ServiceRunner poll cycle."""

    @pytest.fixture
    def runner_with_mock_repo(self, tmp_path: Path):
        """Create a runner with a mock repo."""
        # Create a minimal real git repo so recovery can capture a valid HEAD.
        repo_path = tmp_path / "test-repo"
        repo_path.mkdir()
        subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=repo_path,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test User"],
            cwd=repo_path,
            check=True,
        )
        (repo_path / "README.md").write_text("test", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_path, check=True)

        config = HanielConfig(
            poll_interval=1,
            git_fetch_timeout=17,
            repos={
                "test-repo": RepoConfig(
                    url="git@github.com:test/test.git",
                    branch="main",
                    path="./test-repo",
                ),
            },
            services={
                "test-service": ServiceConfig(
                    run="echo hello",
                    repo="test-repo",
                    enabled=True,
                ),
            },
        )
        return ServiceRunner(config, config_dir=tmp_path)

    @patch("haniel.core.runner.fetch_repo")
    @patch("haniel.core.runner.get_head")
    @patch("haniel.core.runner.get_remote_head")
    def test_detect_changes_no_changes(
        self, mock_remote_head, mock_head, mock_fetch, runner_with_mock_repo
    ):
        """Test detecting no changes in repos."""
        mock_fetch.return_value = False  # No changes
        mock_head.return_value = "abc1234"
        mock_remote_head.return_value = "abc1234"  # Remote == current, no new commits

        runner_with_mock_repo._init_repo_states()
        changed = runner_with_mock_repo._detect_changes()

        assert changed == []
        mock_fetch.assert_called_once_with(
            path=runner_with_mock_repo.config_dir / "test-repo",
            branch="main",
            timeout=17,
            compare=False,
        )

    @patch("haniel.core.runner.get_pending_changes", return_value=None)
    @patch("haniel.core.runner.get_remote_head")
    @patch("haniel.core.runner.fetch_repo")
    @patch("haniel.core.runner.get_head")
    def test_detect_changes_with_changes(
        self,
        mock_head,
        mock_fetch,
        mock_remote_head,
        mock_pending,
        runner_with_mock_repo,
    ):
        """Test detecting changes in repos."""
        mock_fetch.return_value = True
        mock_head.return_value = "abc1234"
        mock_remote_head.return_value = "def5678"  # Remote ahead of current

        runner_with_mock_repo._init_repo_states()
        changed = runner_with_mock_repo._detect_changes()

        assert "test-repo" in changed

    @patch("haniel.core.runner.fetch_repo")
    @patch("haniel.core.runner.get_head")
    def test_detect_changes_fetch_error(
        self, mock_head, mock_fetch, runner_with_mock_repo
    ):
        """Test handling fetch errors."""
        mock_fetch.side_effect = GitError("Fetch failed")
        mock_head.return_value = "abc1234"

        runner_with_mock_repo._init_repo_states()
        changed = runner_with_mock_repo._detect_changes()

        assert changed == []
        # Check error was recorded
        state = runner_with_mock_repo._repo_states["test-repo"]
        assert state.fetch_error is not None

    @patch("haniel.core.runner.get_pending_changes", return_value=None)
    @patch("haniel.core.runner.get_remote_head")
    @patch("haniel.core.runner.fetch_repo")
    @patch("haniel.core.runner.get_head")
    def test_detect_changes_includes_repo_with_auto_apply_false(
        self, mock_head, mock_fetch, mock_remote_head, mock_pending, tmp_path: Path
    ):
        """Repos with auto_apply=false should still be detected for manual approval."""
        repo_path = tmp_path / "manual-repo"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()

        config = HanielConfig(
            poll_interval=5,
            repos={
                "manual-repo": RepoConfig(
                    url="git@github.com:test/manual.git",
                    branch="main",
                    path="./manual-repo",
                    auto_apply=False,
                ),
            },
            services={
                "manual-service": ServiceConfig(
                    run="echo hello",
                    repo="manual-repo",
                    enabled=True,
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._init_repo_states()
        mock_fetch.return_value = True
        mock_head.return_value = "abc1234"
        mock_remote_head.return_value = "def5678"

        changed = runner._detect_changes()

        assert changed == ["manual-repo"]
        mock_fetch.assert_called_once()

    @patch(
        "haniel.core.runner.get_applied_change_evidence",
        return_value={"commits": ["new-head External self update"], "stat": "1 file"},
    )
    @patch(
        "haniel.core.runner.get_pending_changes",
        return_value={"commits": [], "stat": None},
    )
    @patch("haniel.core.runner.get_remote_head", return_value="new-head")
    @patch("haniel.core.runner.get_head", return_value="new-head")
    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_external_self_pull_opens_pending_without_observed_auto_settlement(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        mock_between,
        tmp_path: Path,
    ):
        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig.model_validate(
            {
                "poll_interval": 1,
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "branch": "main",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
                "orchestrator_client": {
                    "url": "ws://localhost/ws/node",
                    "token": "test",
                    "node_id": "node-a",
                },
            }
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._repo_states["haniel"].last_head = "old-head"
        runner._orch_client = MagicMock()

        with (
            patch("haniel.core.repo_reconciliation.get_head", return_value="new-head"),
            patch(
                "haniel.core.repo_reconciliation.get_remote_head",
                return_value="new-head",
            ),
        ):
            runner._poll_cycle()
            runner._poll_cycle()

        assert runner._orch_client.notify_change.call_count == 2
        expected_change = call(
            repo="haniel",
            branch="main",
            commits=["new-head External self update"],
            affected_services=[],
            diff_stat="1 file",
            deploy_id="node-a:haniel:main:new-head",
            target_head="new-head",
            deployment_kind="legacy",
            expected_manifest_identity=None,
            expected_manifest_digest=None,
            is_self_update=True,
            apply_policy="approval",
            wait=True,
        )
        assert runner._orch_client.notify_change.call_args_list == [
            expected_change,
            expected_change,
        ]
        runner._orch_client.notify_repo_reconciliation.assert_not_called()
        assert runner._state.self_update_pending is True
        assert runner.self_update_requested is False
        assert runner._ws_handler is None
        assert runner._slack_bot is None
        mock_between.assert_called_once_with(repo_path, "old-head", "new-head")

        runner._self_update_requested.set()
        runner._repo_states["haniel"].last_head = "older-head"
        assert runner._detect_changes() == []
        assert runner._orch_client.notify_change.call_count == 2

    @patch(
        "haniel.core.runner.get_pending_changes",
        return_value={"commits": ["new-head Self update"], "stat": "1 file"},
    )
    @patch("haniel.core.runner.get_remote_head", return_value="new-head")
    @patch("haniel.core.runner.get_head", return_value="old-head")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_remote_ahead_self_repo_notifies_pending_and_observed_mismatch(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        tmp_path: Path,
    ):
        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig.model_validate(
            {
                "poll_interval": 1,
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "branch": "main",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
                "orchestrator_client": {
                    "url": "ws://localhost/ws/node",
                    "token": "test",
                    "node_id": "node-a",
                },
            }
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._repo_states["haniel"].last_head = "old-head"
        runner._orch_client = MagicMock()

        with (
            patch("haniel.core.repo_reconciliation.get_head", return_value="old-head"),
            patch(
                "haniel.core.repo_reconciliation.get_remote_head",
                return_value="new-head",
            ),
        ):
            runner._poll_cycle()

        runner._orch_client.notify_change.assert_called_once()
        assert (
            runner._orch_client.notify_change.call_args.kwargs["is_self_update"] is True
        )
        runner._orch_client.notify_repo_reconciliation.assert_called_once()
        snapshot = runner._orch_client.notify_repo_reconciliation.call_args.args[0]
        assert snapshot.deploy_id == "node-a:haniel:main:new-head"
        assert snapshot.in_sync is False
        assert runner._state.self_update_pending is True
        assert runner.self_update_requested is False

    @patch("haniel.core.runner.get_pending_changes")
    @patch("haniel.core.runner.get_remote_head", return_value="target-head")
    @patch("haniel.core.runner.get_head", return_value="old-source-head")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_active_self_release_prevents_stale_checkout_pending(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        tmp_path: Path,
    ) -> None:
        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig.model_validate(
            {
                "poll_interval": 1,
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "branch": "main",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
                "orchestrator_client": {
                    "url": "ws://localhost/ws/node",
                    "token": "test",
                    "node_id": "node-a",
                },
            }
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._active_self_head = "target-head"
        runner._repo_states["haniel"].last_head = "target-head"
        runner._orch_client = MagicMock()

        assert runner._detect_changes() == []
        assert runner._repo_states["haniel"].pending_changes is None
        runner._orch_client.notify_change.assert_not_called()
        mock_pending.assert_not_called()

    @patch(
        "haniel.core.runner.get_pending_changes",
        return_value={"commits": ["remote-head Self update"], "stat": "1 file"},
    )
    @patch("haniel.core.runner.get_remote_head", return_value="remote-head")
    @patch("haniel.core.runner.get_head", return_value="old-source-head")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_self_pending_range_starts_from_active_release(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        tmp_path: Path,
    ) -> None:
        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig.model_validate(
            {
                "poll_interval": 1,
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "branch": "main",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
            }
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._active_self_head = "active-head"
        runner._repo_states["haniel"].last_head = "active-head"

        assert runner._detect_changes() == ["haniel"]
        mock_pending.assert_called_once_with(
            path=repo_path,
            branch="main",
            local_ref="active-head",
        )

    @patch(
        "haniel.core.runner.get_pending_changes",
        return_value={"commits": [], "stat": None},
    )
    @patch("haniel.core.runner.get_remote_head", return_value="new-head")
    @patch("haniel.core.runner.get_head", return_value="new-head")
    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_external_pull_of_regular_repo_does_not_create_approval_event(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        tmp_path: Path,
    ):
        repo_path = tmp_path / "regular"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig(
            repos={
                "regular": RepoConfig(
                    url="git@github.com:test/regular.git",
                    branch="main",
                    path="./regular",
                )
            },
            services={},
            orchestrator_client={
                "url": "ws://localhost/ws/node",
                "token": "test",
                "node_id": "node-a",
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._repo_states["regular"].last_head = "old-head"
        runner._orch_client = MagicMock()

        with (
            patch("haniel.core.repo_reconciliation.get_head", return_value="new-head"),
            patch(
                "haniel.core.repo_reconciliation.get_remote_head",
                return_value="new-head",
            ),
        ):
            assert runner._detect_changes() == ["regular"]

        runner._orch_client.notify_change.assert_not_called()
        runner._orch_client.notify_repo_reconciliation.assert_called_once()
        snapshot = runner._orch_client.notify_repo_reconciliation.call_args.args[0]
        assert snapshot.in_sync

    @patch(
        "haniel.core.runner.get_pending_changes",
        return_value={"commits": [], "stat": None},
    )
    @patch("haniel.core.runner.get_remote_head", return_value="new-head")
    @patch("haniel.core.runner.get_head", return_value="new-head")
    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_pull_lock_owned_repo_skips_observed_reconciliation(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        tmp_path: Path,
    ):
        repo_path = tmp_path / "regular"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig(
            repos={
                "regular": RepoConfig(
                    url="git@github.com:test/regular.git",
                    branch="main",
                    path="./regular",
                )
            },
            services={},
            orchestrator_client={
                "url": "ws://localhost/ws/node",
                "token": "test",
                "node_id": "node-a",
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._repo_states["regular"].last_head = "old-head"
        runner._orch_client = MagicMock()
        lock = runner._pull_locks["regular"]
        lock.acquire()
        try:
            with (
                patch(
                    "haniel.core.repo_reconciliation.get_head",
                    return_value="new-head",
                ),
                patch(
                    "haniel.core.repo_reconciliation.get_remote_head",
                    return_value="new-head",
                ),
            ):
                assert runner._detect_changes() == ["regular"]
        finally:
            lock.release()

        runner._orch_client.notify_change.assert_not_called()
        runner._orch_client.notify_repo_reconciliation.assert_not_called()

    def test_schedule_restart(self, tmp_path: Path):
        """Test scheduling a service restart."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        runner._schedule_restart("test", 5.0)

        with runner._restart_lock:
            assert "test" in runner._pending_restarts

    def test_cancel_pending_restart(self, tmp_path: Path):
        """Test cancelling a queued service restart."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._pending_restarts["test"] = time.time() + 5

        assert runner._cancel_pending_restart("test") is True
        assert runner._cancel_pending_restart("test") is False
        with runner._restart_lock:
            assert "test" not in runner._pending_restarts

    def test_stop_service_cancels_pending_restart(self, tmp_path: Path):
        config = HanielConfig(services={"test": ServiceConfig(run="sleep 100")})
        runner = ServiceRunner(config, config_dir=tmp_path)
        deadline = time.time() + 5
        runner._pending_restarts["test"] = deadline

        with patch.object(runner, "_start_service") as start:
            runner.stop_service("test")
            assert "test" not in runner._pending_restarts
            with patch("haniel.core.runner.time.time", return_value=deadline + 1):
                runner._process_pending_restarts()
            start.assert_not_called()

    @patch("haniel.core.runner.ServiceRunner._start_service")
    def test_trigger_pull_cancels_pending_restart_for_affected_service(
        self,
        mock_start,
        runner_with_mock_repo,
    ):
        """Pull owns the restart timing, so stale scheduled restarts are removed."""
        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = {"commits": ["a"]}
        runner._pending_restarts["test-service"] = time.time() - 1

        with patch.object(runner, "_pull_repo", return_value=(True, [])):
            runner.trigger_pull("test-repo")

        with runner._restart_lock:
            assert "test-service" not in runner._pending_restarts
        mock_start.assert_called_once_with("test-service")

    @patch("haniel.core.runner.ServiceRunner._start_service")
    def test_trigger_pull_returns_pulled_after_restarting(
        self, mock_start, runner_with_mock_repo
    ):
        from haniel.core.service_lifecycle import PullOutcome

        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = {"commits": ["a"]}

        with patch.object(runner, "_pull_repo", return_value=(True, [])):
            outcome = runner.trigger_pull("test-repo")

        assert outcome is PullOutcome.PULLED

    def test_trigger_pull_returns_no_changes_without_pulling(
        self, runner_with_mock_repo
    ):
        from haniel.core.service_lifecycle import PullOutcome

        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = None

        with patch.object(runner, "_pull_repo") as pull:
            outcome = runner.trigger_pull("test-repo")

        assert outcome is PullOutcome.NO_CHANGES
        pull.assert_not_called()

    def test_trigger_pull_returns_already_pulling_for_duplicate_request(
        self, runner_with_mock_repo
    ):
        from haniel.core.service_lifecycle import PullOutcome

        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = {"commits": ["a"]}
        pull_lock = runner._pull_locks["test-repo"]
        assert pull_lock.acquire(blocking=False)
        try:
            with patch.object(runner, "_pull_repo") as pull:
                outcome = runner.trigger_pull("test-repo")
        finally:
            pull_lock.release()

        assert outcome is PullOutcome.ALREADY_PULLING
        pull.assert_not_called()

    def test_trigger_pull_of_self_repo_returns_self_update_requested(
        self, runner_with_mock_repo
    ):
        from haniel.core.service_lifecycle import PullOutcome

        runner = runner_with_mock_repo
        runner._self_repo = "test-repo"

        with patch.object(runner, "approve_self_update") as approve:
            outcome = runner.trigger_pull("test-repo")

        approve.assert_called_once()
        assert outcome is PullOutcome.SELF_UPDATE_REQUESTED

    def test_enable_service_message_comes_from_the_shared_enable(
        self, runner_with_mock_repo
    ):
        runner = runner_with_mock_repo
        with patch("haniel.core.runner.enable_service") as enable:
            enable.return_value = {"started": True}
            assert runner.enable_service("web") == "Service 'web' enabled and started"
            enable.return_value = {"started": False}
            assert (
                runner.enable_service("web")
                == "Service 'web' enabled (already running)"
            )
        enable.assert_called_with(runner, "web")

    @patch("haniel.core.runner.sha256_file_at_commit", return_value="manifest-digest")
    @patch("haniel.core.runner.get_remote_head", return_value="target-head")
    @patch("haniel.core.runner.run_manifest_deployment")
    def test_trigger_pull_routes_manifest_repo_through_state_machine(
        self,
        mock_deploy,
        mock_remote_head,
        mock_manifest_digest,
        runner_with_mock_repo,
    ):
        runner = runner_with_mock_repo
        state = runner._repo_states["test-repo"]
        state.config.release_manifest = "deploy/release.json"
        state.pending_changes = {"commits": ["a"]}
        previous_head = get_head(runner.config_dir / state.config.path)

        staged = MagicMock(
            target_head="target-head",
            manifest_digest="manifest-digest",
        )
        staged.manifest.release_id = "release-1"
        with (
            patch.object(runner, "_pull_repo", return_value=(True, [])),
            patch("haniel.core.runner.probe_manifest_target", return_value=staged),
            patch("haniel.core.runner.activate_repo_target", return_value=[]),
            patch(
                "haniel.core.runner.get_head",
                side_effect=[previous_head, "target-head"],
            ),
        ):
            runner.trigger_pull("test-repo")

        args, kwargs = mock_deploy.call_args
        assert args == (runner, "test-repo", ["test-service"], previous_head)
        assert kwargs["branch"] == "main"
        assert kwargs["journal_attempt_id"]
        assert kwargs["orchestrator_attempt_id"] is None
        assert kwargs["node_id"] is None
        assert kwargs["expected_operation"] == "upgrade"
        assert kwargs["request_id"].startswith("runtime-")
        mock_remote_head.assert_called_once()
        mock_manifest_digest.assert_not_called()

    @patch("haniel.core.runner.get_remote_head", return_value="target-head")
    @patch("haniel.core.runner.run_manifest_deployment")
    def test_trigger_pull_preserves_branch_when_handover_journal_is_activated(
        self,
        mock_deploy,
        _mock_remote_head,
        runner_with_mock_repo,
    ):
        runner = runner_with_mock_repo
        state = runner._repo_states["test-repo"]
        state.config.release_manifest = "deploy/release.json"
        state.pending_changes = {"commits": ["a"]}
        previous_head = get_head(runner.config_dir / state.config.path)

        staged = MagicMock(
            target_head="target-head",
            manifest_digest="manifest-digest",
        )
        staged.manifest.release_id = "release-1"

        def activate_journal(
            _runner,
            repo_name,
            _affected,
            deployment_previous_head,
            **kwargs,
        ):
            store = runner._deployment_state_store()
            journal = store.read(repo_name)
            assert journal is not None
            store.begin(
                repo_name,
                deployment_previous_head,
                journal["target_head"],
                journal["release_id"],
                orchestrator_attempt_id=kwargs["orchestrator_attempt_id"],
                node_id=kwargs["node_id"],
                branch=kwargs["branch"],
                manifest_identity=journal["manifest_identity"],
                manifest_digest=journal["manifest_digest"],
                journal_attempt_id=kwargs["journal_attempt_id"],
                request_id=kwargs["request_id"],
                expected_operation=kwargs["expected_operation"],
                config_digest=kwargs["config_digest"],
            )

        mock_deploy.side_effect = activate_journal
        with (
            patch("haniel.core.runner.probe_manifest_target", return_value=staged),
            patch("haniel.core.runner.activate_repo_target", return_value=[]),
            patch(
                "haniel.core.runner.get_head",
                side_effect=[previous_head, "target-head"],
            ),
        ):
            runner.trigger_pull("test-repo")

        journal = runner._deployment_state_store().read("test-repo")
        assert journal is not None
        assert journal["branch"] == "main"

    def test_trigger_pull_persists_and_logs_untyped_git_failure(
        self,
        runner_with_mock_repo,
        caplog,
    ):
        runner = runner_with_mock_repo
        state = runner._repo_states["test-repo"]
        state.config.release_manifest = "deploy/release.json"
        state.pending_changes = {"commits": ["a"]}
        previous_head = get_head(runner.config_dir / state.config.path)

        with (
            patch("haniel.core.runner.get_head", return_value=previous_head),
            patch("haniel.core.runner.get_remote_head", return_value="target-head"),
            patch(
                "haniel.core.runner.probe_manifest_target",
                side_effect=GitError("bare git failure"),
            ),
            pytest.raises(GitError, match="bare git failure"),
            caplog.at_level("ERROR", logger="haniel.core.runner"),
        ):
            runner.trigger_pull(
                "test-repo",
                orchestrator_attempt_id="request-git-failure",
            )

        journal = runner._deployment_state_store().read("test-repo")
        assert journal is not None
        assert journal["state"] == "failed"
        assert journal["error_code"] == "UNCLASSIFIED_DEPLOYMENT_ERROR"
        assert "UNCLASSIFIED_DEPLOYMENT_ERROR" in caplog.text

    @patch("haniel.core.runner.run_manifest_deployment")
    def test_manifest_pull_activates_the_exact_staged_target_without_repulling(
        self,
        mock_deploy,
        runner_with_mock_repo,
    ):
        runner = runner_with_mock_repo
        state = runner._repo_states["test-repo"]
        state.config.release_manifest = "deploy/release.json"
        state.pending_changes = {"commits": ["a"]}
        repo_path = runner.config_dir / state.config.path
        previous_head = get_head(repo_path)
        staged = MagicMock(
            target_head="staged-target",
            manifest_digest="manifest-digest",
        )
        staged.manifest.release_id = "release-1"

        with (
            patch.object(runner, "_pull_repo", return_value=(True, [])) as pull,
            patch("haniel.core.runner.probe_manifest_target", return_value=staged),
            patch(
                "haniel.core.runner.get_remote_head", return_value="remote-before-probe"
            ),
            patch(
                "haniel.core.runner.get_head",
                side_effect=[previous_head, "staged-target"],
            ),
            patch(
                "haniel.core.runner.activate_repo_target", return_value=[]
            ) as activate,
        ):
            runner.trigger_pull("test-repo")

        pull.assert_not_called()
        activate.assert_called_once_with(repo_path, "staged-target", strategy="merge")
        assert state.last_head == "staged-target"
        mock_deploy.assert_called_once()

    @patch("haniel.core.runner.sha256_file_at_commit", return_value="manifest-digest")
    @patch("haniel.core.runner.run_manifest_deployment")
    def test_orchestrated_pull_target_drift_restores_previous_before_hooks(
        self,
        mock_deploy,
        _mock_manifest_digest,
        runner_with_mock_repo,
    ):
        runner = runner_with_mock_repo
        state = runner._repo_states["test-repo"]
        state.config.release_manifest = "deploy/release.json"
        state.pending_changes = {"commits": ["a"]}
        repo_path = runner.config_dir / state.config.path
        previous_head = get_head(repo_path)

        staged = MagicMock(
            target_head="unapproved-target",
            manifest_digest="manifest-digest",
        )
        staged.manifest.release_id = "release-1"
        with (
            patch.object(runner, "_pull_repo", return_value=(True, [])) as pull,
            patch("haniel.core.runner.probe_manifest_target", return_value=staged),
            patch("haniel.core.runner.activate_repo_target") as activate,
            pytest.raises(Exception, match="approved target changed during staging"),
        ):
            runner.trigger_pull(
                "test-repo",
                orchestrator_attempt_id="orch-1",
                node_id="node-a",
                branch="main",
                target_head="different-target",
            )

        assert get_head(repo_path) == previous_head
        pull.assert_not_called()
        activate.assert_not_called()
        mock_deploy.assert_not_called()

    @patch("haniel.core.runner.ServiceRunner._start_service")
    def test_trigger_pull_blocks_restart_until_post_pull_finishes(
        self,
        mock_start,
        runner_with_mock_repo,
    ):
        """Pull owns restart timing even when a stale restart matures mid-hook."""
        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = {"commits": ["a"]}
        running = {"test-service": True}

        def is_running(name: str) -> bool:
            return running[name]

        def stop_service(name: str) -> bool:
            running[name] = False
            with runner._restart_lock:
                runner._pending_restarts[name] = time.time() - 1
            return True

        def execute_hook(name: str, hook: str) -> bool:
            if hook == "post_pull":
                assert running[name] is True
                runner._process_pending_restarts()
                assert mock_start.call_count == 0
            return True

        runner.process_manager.is_running = MagicMock(side_effect=is_running)
        runner.process_manager.stop_service = MagicMock(side_effect=stop_service)
        runner.execute_hook = MagicMock(side_effect=execute_hook)
        mock_start.return_value = True

        with patch.object(runner, "_pull_repo", return_value=(True, [])):
            runner.trigger_pull("test-repo")

        with runner._restart_lock:
            assert "test-service" not in runner._pending_restarts
        mock_start.assert_called_once_with("test-service")

    @patch("haniel.core.runner.ServiceRunner._start_service")
    def test_trigger_pull_replaces_service_that_started_before_post_pull_restart(
        self,
        mock_start,
        runner_with_mock_repo,
    ):
        """A raced old process must be stopped before starting the new artifact."""
        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = {"commits": ["a"]}
        running = {"test-service": True}

        def is_running(name: str) -> bool:
            return running[name]

        def stop_service(name: str) -> bool:
            running[name] = False
            return True

        def execute_hook(name: str, hook: str) -> bool:
            if hook == "post_pull":
                running[name] = True
            return True

        runner.process_manager.is_running = MagicMock(side_effect=is_running)
        runner.process_manager.stop_service = MagicMock(side_effect=stop_service)
        runner.execute_hook = MagicMock(side_effect=execute_hook)
        mock_start.return_value = True

        with patch.object(runner, "_pull_repo", return_value=(True, [])):
            runner.trigger_pull("test-repo")

        assert runner.process_manager.stop_service.call_count == 1
        mock_start.assert_called_once_with("test-service")

    @patch("haniel.core.runner.ServiceRunner._start_service")
    def test_trigger_pull_keeps_running_service_when_post_pull_fails(
        self,
        mock_start,
        runner_with_mock_repo,
    ):
        """A failed post_pull hook must not replace a still-running service."""
        runner = runner_with_mock_repo
        runner._repo_states["test-repo"].pending_changes = {"commits": ["a"]}
        runner.process_manager.is_running = MagicMock(return_value=True)
        runner.process_manager.stop_service = MagicMock(return_value=True)
        runner.execute_hook = MagicMock(return_value=False)

        with patch.object(runner, "_pull_repo", return_value=(True, [])):
            with pytest.raises(RuntimeError, match="post_pull hook failed"):
                runner.trigger_pull("test-repo")

        runner.process_manager.stop_service.assert_not_called()
        mock_start.assert_not_called()

    @patch("haniel.core.runner.get_remote_head", return_value="target-head")
    @patch("haniel.core.runner.run_manifest_deployment")
    def test_failed_manifest_deployment_schedules_restart_for_stopped_service(
        self, mock_deploy, _mock_remote_head, runner_with_mock_repo
    ):
        """A failed deployment that leaves a stopped service queues its restart."""
        runner = runner_with_mock_repo
        state = runner._repo_states["test-repo"]
        state.config.release_manifest = "deploy/release.json"
        state.pending_changes = {"commits": ["a"]}
        previous_head = get_head(runner.config_dir / state.config.path)
        running = {"test-service": True}
        runner.process_manager.is_running = MagicMock(
            side_effect=lambda name: running.get(name, False)
        )

        staged = MagicMock(
            target_head="target-head",
            manifest_digest="manifest-digest",
        )
        staged.manifest.release_id = "release-1"

        def fail_after_handover(*_args, **_kwargs):
            running["test-service"] = False
            raise StableDeploymentError("RECOVERY_FAILED", "rollback failed")

        mock_deploy.side_effect = fail_after_handover
        with (
            patch("haniel.core.runner.probe_manifest_target", return_value=staged),
            patch("haniel.core.runner.activate_repo_target", return_value=[]),
            patch(
                "haniel.core.runner.get_head",
                side_effect=[previous_head, "target-head"],
            ),
            pytest.raises(StableDeploymentError, match="rollback failed"),
        ):
            runner.trigger_pull("test-repo")

        with runner._restart_lock:
            assert "test-service" in runner._pending_restarts

    def test_failed_deployment_restart_skips_disabled_and_unknown_services(
        self, tmp_path: Path
    ):
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "running": ServiceConfig(run="sleep 1"),
                "disabled": ServiceConfig(run="sleep 1", enabled=False),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner.process_manager.is_running = MagicMock(return_value=False)

        runner._schedule_restarts_after_failed_deployment(
            {"running", "disabled", "missing"}
        )

        with runner._restart_lock:
            assert "running" in runner._pending_restarts
            assert "disabled" not in runner._pending_restarts
            assert "missing" not in runner._pending_restarts

    @patch("haniel.core.runner.ServiceRunner._start_service")
    def test_process_pending_restarts(self, mock_start, tmp_path: Path):
        """Test processing pending restarts."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Schedule restart in the past
        runner._pending_restarts["test"] = time.time() - 1

        runner._process_pending_restarts()

        mock_start.assert_called_with("test")

    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.get_head")
    def test_pull_repo_success(self, mock_head, mock_pull, runner_with_mock_repo):
        """Test pulling a repo successfully."""
        mock_head.return_value = "new_commit"
        mock_pull.return_value = []

        success, discarded = runner_with_mock_repo._pull_repo("test-repo")

        assert success is True
        assert discarded == []
        mock_pull.assert_called_once()

    @patch("haniel.core.runner.pull_repo")
    def test_pull_repo_failure(self, mock_pull, runner_with_mock_repo):
        """Test pulling a repo with failure."""
        mock_pull.side_effect = GitError("Pull failed")

        success, discarded = runner_with_mock_repo._pull_repo("test-repo")

        assert success is False
        assert discarded == []

    def test_pull_repo_unknown(self, tmp_path: Path):
        """Test pulling unknown repo."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        success, discarded = runner._pull_repo("unknown")

        assert success is False
        assert discarded == []


class TestSelfUpdateScopeFilter:
    """Self updates ignore commits that only touch node-unused paths."""

    def _runner(self, tmp_path: Path) -> ServiceRunner:
        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig.model_validate(
            {
                "poll_interval": 1,
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "branch": "main",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
                "orchestrator_client": {
                    "url": "ws://localhost/ws/node",
                    "token": "test",
                    "node_id": "node-a",
                },
            }
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._repo_states["haniel"].last_head = "old-head"
        runner._orch_client = MagicMock()
        return runner

    @pytest.mark.parametrize(
        ("changed_paths", "expected_changed", "notifies_self_update"),
        [
            (["orch-server/hub.py", "docs/adr.md"], [], False),
            (["orch-server/hub.py", "src/haniel/core/git.py"], ["haniel"], True),
            (None, ["haniel"], True),
        ],
    )
    @patch(
        "haniel.core.runner.get_pending_changes",
        return_value={"commits": ["remote-head docs"], "stat": "2 files"},
    )
    @patch("haniel.core.runner.get_remote_head", return_value="remote-head")
    @patch("haniel.core.runner.get_head", return_value="old-head")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_poll_cycle_filters_node_unused_self_update_paths(
        self,
        mock_fetch,
        mock_head,
        mock_remote_head,
        mock_pending,
        changed_paths,
        expected_changed,
        notifies_self_update,
        tmp_path: Path,
    ) -> None:
        runner = self._runner(tmp_path)

        with (
            patch(
                "haniel.core.runner.get_changed_paths",
                return_value=changed_paths,
            ),
            patch("haniel.core.repo_reconciliation.get_head", return_value="old-head"),
            patch(
                "haniel.core.repo_reconciliation.get_remote_head",
                return_value="remote-head",
            ),
        ):
            assert runner._detect_changes() == expected_changed

        if notifies_self_update:
            runner._orch_client.notify_change.assert_called_once()
            assert (
                runner._orch_client.notify_change.call_args.kwargs["is_self_update"]
                is True
            )
        else:
            runner._orch_client.notify_change.assert_not_called()
            assert runner._repo_states["haniel"].pending_changes is None
            assert runner._state.self_update_pending is False
            runner._orch_client.notify_repo_reconciliation.assert_called_once()
            assert (
                runner._orch_client.notify_repo_reconciliation.call_args.args[1]
                == "observed"
            )


class TestServiceRunnerMcp:
    """Tests for ServiceRunner MCP integration."""

    @patch("haniel.core.runner.ServiceRunner._start_mcp_server")
    @patch("haniel.core.runner.ServiceRunner.start_services")
    def test_start_with_mcp_disabled(
        self, mock_start_services, mock_mcp, tmp_path: Path
    ):
        """Test starting runner with MCP disabled."""
        from haniel.config import McpConfig

        config = HanielConfig(
            poll_interval=5,
            mcp=McpConfig(enabled=False),
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        runner.start()
        runner.stop()

        mock_mcp.assert_called_once()

    def test_start_mcp_server_disabled(self, tmp_path: Path):
        """Test _start_mcp_server when disabled."""
        from haniel.config import McpConfig

        config = HanielConfig(
            poll_interval=5,
            mcp=McpConfig(enabled=False),
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Should not raise
        runner._start_mcp_server()

        # MCP server should not be set
        assert runner._mcp_server is None

    def test_start_mcp_server_log_tells_how_to_enable_without_block(
        self, tmp_path: Path, caplog
    ):
        runner = ServiceRunner(
            HanielConfig(poll_interval=5, repos={}, services={}), config_dir=tmp_path
        )

        with caplog.at_level("INFO", logger="haniel.core.runner"):
            runner._start_mcp_server()

        assert runner._mcp_server is None
        assert "there is no mcp block in the config" in caplog.text
        assert "mcp: {enabled: true}" in caplog.text

    def test_start_mcp_server_log_tells_how_to_enable_when_false(
        self, tmp_path: Path, caplog
    ):
        from haniel.config import McpConfig

        runner = ServiceRunner(
            HanielConfig(
                poll_interval=5, mcp=McpConfig(enabled=False), repos={}, services={}
            ),
            config_dir=tmp_path,
        )

        with caplog.at_level("INFO", logger="haniel.core.runner"):
            runner._start_mcp_server()

        assert "mcp.enabled is false" in caplog.text
        assert "mcp: {enabled: true}" in caplog.text
        assert "there is no mcp block" not in caplog.text

    @patch("haniel.integrations.mcp_server.HanielMcpServer")
    def test_start_mcp_server_enabled(self, mock_mcp_class, tmp_path: Path):
        """Test _start_mcp_server when enabled."""
        from haniel.config import McpConfig

        config = HanielConfig(
            poll_interval=5,
            mcp=McpConfig(enabled=True, port=3200),
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        mock_server = MagicMock()
        mock_mcp_class.return_value = mock_server

        runner._start_mcp_server()

        mock_server.start_background.assert_called_once()

    @patch("haniel.integrations.mcp_server.HanielMcpServer")
    def test_start_mcp_server_import_error(self, mock_mcp_class, tmp_path: Path):
        """Test _start_mcp_server with import error."""
        from haniel.config import McpConfig

        config = HanielConfig(
            poll_interval=5,
            mcp=McpConfig(enabled=True, port=3200),
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        mock_mcp_class.side_effect = ImportError("No module")

        # Should not raise
        runner._start_mcp_server()

    @patch("haniel.integrations.mcp_server.HanielMcpServer")
    def test_start_mcp_server_exception(self, mock_mcp_class, tmp_path: Path):
        """Test _start_mcp_server with exception."""
        from haniel.config import McpConfig

        config = HanielConfig(
            poll_interval=5,
            mcp=McpConfig(enabled=True, port=3200),
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        mock_mcp_class.side_effect = Exception("Server failed")

        # Should not raise
        runner._start_mcp_server()


class TestServiceRunnerServices:
    """Tests for ServiceRunner service management."""

    @patch("haniel.core.process.ProcessManager.start_service")
    def test_start_services_order(self, mock_start, tmp_path: Path):
        """Test starting services in order."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "db": ServiceConfig(run="sleep 100"),
                "api": ServiceConfig(run="sleep 100", after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        started: list[str] = []

        def fake_start(name, **_kwargs):
            started.append(name)
            process = MagicMock()
            process.poll.return_value = None
            runner.process_manager._processes[name] = MagicMock(
                process=process, ready_event=None
            )

        mock_start.side_effect = fake_start

        runner.start_services()

        assert started == ["db", "api"]

    @patch("haniel.core.process.ProcessManager.start_service")
    def test_start_services_runs_startup_hook_only_for_updated_repos(
        self, mock_start, tmp_path: Path
    ):
        """Startup post_pull hooks should run only for repos pulled at startup."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "auto-repo": RepoConfig(
                    url="git@github.com:test/auto.git",
                    path="./auto-repo",
                ),
                "manual-repo": RepoConfig(
                    url="git@github.com:test/manual.git",
                    path="./manual-repo",
                    auto_apply=False,
                ),
            },
            services={
                "auto-service": ServiceConfig(
                    run="echo auto",
                    repo="auto-repo",
                    hooks={"post_pull": "echo auto build"},
                ),
                "manual-service": ServiceConfig(
                    run="echo manual",
                    repo="manual-repo",
                    hooks={"post_pull": "echo manual build"},
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._startup_updated_repos = {"manual-repo"}

        with patch.object(runner, "execute_hook", return_value=True) as mock_hook:
            runner.start_services()

        post_pull_calls = [
            call.args
            for call in mock_hook.call_args_list
            if call.args[1] == "post_pull"
        ]
        assert post_pull_calls == [
            ("manual-service", "post_pull"),
        ]
        assert mock_start.call_count == 2

    @patch("haniel.core.process.ProcessManager.start_service")
    def test_start_services_skips_startup_hooks_when_no_repos_updated(
        self, mock_start, tmp_path: Path
    ):
        """Unchanged repos should not rebuild on Haniel restart."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "app-repo": RepoConfig(
                    url="git@github.com:test/app.git",
                    path="./app-repo",
                ),
            },
            services={
                "app": ServiceConfig(
                    run="echo app",
                    repo="app-repo",
                    hooks={"post_pull": "echo build"},
                ),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        with patch.object(runner, "execute_hook", return_value=True) as mock_hook:
            runner.start_services()

        post_pull_calls = [
            call.args
            for call in mock_hook.call_args_list
            if call.args[1] == "post_pull"
        ]
        assert post_pull_calls == []
        assert mock_start.call_count == 1

    @patch("haniel.core.process.ProcessManager.stop_service")
    @patch("haniel.core.process.ProcessManager.is_running")
    def test_stop_services_order(self, mock_running, mock_stop, tmp_path: Path):
        """Test stopping services in order."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "db": ServiceConfig(run="sleep 100"),
                "api": ServiceConfig(run="sleep 100", after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        mock_running.return_value = True

        runner.stop_services()

        # Should be called in reverse order
        assert mock_stop.call_count == 2

    @patch("haniel.core.process.ProcessManager.start_service")
    def test_start_service_failure(self, mock_start, tmp_path: Path):
        """Test handling service start failure."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        mock_start.side_effect = Exception("Start failed")

        result = runner._start_service("test")

        assert result is False

    def test_start_service_not_enabled(self, tmp_path: Path):
        """Test starting a service that doesn't exist in enabled services."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "disabled": ServiceConfig(run="sleep 100", enabled=False),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        result = runner._start_service("disabled")

        assert result is False


class TestServiceRunnerCallbacks:
    """Tests for ServiceRunner callbacks."""

    def test_on_service_ready_callback(self, tmp_path: Path):
        """Test on_service_ready callback."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Should not raise
        runner._on_service_ready("test")

    @patch("haniel.core.runner.ServiceRunner._schedule_restart")
    def test_on_service_crash_with_restart(self, mock_schedule, tmp_path: Path):
        """Test on_service_crash when restart is allowed."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
            backoff=BackoffConfig(base_delay=1.0, max_delay=10.0),
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Mock should_restart to return True
        runner.health_manager.should_restart = MagicMock(return_value=True)
        runner.health_manager.get_health = MagicMock(
            return_value=MagicMock(get_restart_delay=MagicMock(return_value=1.0))
        )

        runner._on_service_crash("test", 1)

        mock_schedule.assert_called_once_with("test", 1.0)

    def test_on_service_crash_uses_latest_service_restart_delay(self, tmp_path: Path):
        config = HanielConfig(services={"test": ServiceConfig(run="sleep 100")})
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner.config.services["test"].restart_delay = 7
        runner.health_manager.should_restart = MagicMock(return_value=True)
        runner.health_manager.get_health = MagicMock(
            return_value=MagicMock(get_restart_delay=MagicMock(return_value=1.0))
        )
        runner._schedule_restart = MagicMock()

        runner._on_service_crash("test", 1)

        runner._schedule_restart.assert_called_once_with("test", 7)

    def test_on_service_crash_circuit_breaker_open(self, tmp_path: Path):
        """Test on_service_crash when circuit breaker is open."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "test": ServiceConfig(run="sleep 100"),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Mock should_restart to return False (circuit breaker open)
        runner.health_manager.should_restart = MagicMock(return_value=False)

        # Should not raise
        runner._on_service_crash("test", 1)


# --- reload_config Tests ---


class TestReloadConfig:
    """Tests for ServiceRunner.reload_config()."""

    def _write_yaml(self, path: Path, config: HanielConfig) -> None:
        import yaml

        data = config.model_dump(by_alias=True, exclude_none=True, mode="python")
        with open(path, "w", encoding="utf-8") as f:
            yaml.dump(
                data, f, default_flow_style=False, allow_unicode=True, sort_keys=False
            )

    def test_raises_when_config_path_not_set(self, tmp_path: Path):
        """reload_config() raises RuntimeError when config_path is None."""
        config = HanielConfig(poll_interval=5, repos={}, services={})
        runner = ServiceRunner(config, config_dir=tmp_path)  # no config_path
        with pytest.raises(RuntimeError, match="config_path is not set"):
            runner.reload_config()

    def test_updates_poll_interval(self, tmp_path: Path):
        """reload_config() picks up a changed poll_interval."""
        config_file = tmp_path / "haniel.yaml"
        original = HanielConfig(poll_interval=60, repos={}, services={})
        self._write_yaml(config_file, original)

        runner = ServiceRunner(original, config_dir=tmp_path, config_path=config_file)
        assert runner.poll_interval == 60

        updated = HanielConfig(poll_interval=30, repos={}, services={})
        self._write_yaml(config_file, updated)

        runner.reload_config()
        assert runner.poll_interval == 30

    def test_adds_new_service_to_enabled(self, tmp_path: Path):
        """reload_config() includes a newly added service in _enabled_services."""
        config_file = tmp_path / "haniel.yaml"
        original = HanielConfig(
            poll_interval=5,
            repos={},
            services={"web": ServiceConfig(run="python -m http.server")},
        )
        self._write_yaml(config_file, original)

        runner = ServiceRunner(original, config_dir=tmp_path, config_path=config_file)
        assert "worker" not in runner._enabled_services

        updated = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "web": ServiceConfig(run="python -m http.server"),
                "worker": ServiceConfig(run="python worker.py", after=["web"]),
            },
        )
        self._write_yaml(config_file, updated)

        runner.reload_config()
        assert "worker" in runner._enabled_services

    def test_removes_deleted_repo_from_states(self, tmp_path: Path):
        """reload_config() removes a repo that was deleted from config."""
        from haniel.config import RepoConfig

        config_file = tmp_path / "haniel.yaml"
        original = HanielConfig(
            poll_interval=5,
            repos={
                "main": RepoConfig(url="git@github.com:test/repo.git", path="./repo")
            },
            services={},
        )
        self._write_yaml(config_file, original)

        runner = ServiceRunner(original, config_dir=tmp_path, config_path=config_file)
        assert "main" in runner._repo_states

        updated = HanielConfig(poll_interval=5, repos={}, services={})
        self._write_yaml(config_file, updated)

        runner.reload_config()
        assert "main" not in runner._repo_states

    def test_preserves_repo_fetch_state(self, tmp_path: Path):
        """reload_config() preserves last_head / last_fetch for surviving repos."""
        from datetime import datetime
        from haniel.config import RepoConfig

        config_file = tmp_path / "haniel.yaml"
        original = HanielConfig(
            poll_interval=5,
            repos={
                "main": RepoConfig(url="git@github.com:test/repo.git", path="./repo")
            },
            services={},
        )
        self._write_yaml(config_file, original)

        runner = ServiceRunner(original, config_dir=tmp_path, config_path=config_file)
        # Simulate a fetch having occurred
        runner._repo_states["main"].last_head = "abc12345"
        runner._repo_states["main"].last_fetch = datetime(2026, 1, 1)

        # Reload with the same checkout identity and an operational flag change.
        updated = HanielConfig(
            poll_interval=5,
            repos={
                "main": RepoConfig(
                    url="git@github.com:test/repo.git",
                    path="./repo",
                    auto_apply=False,
                )
            },
            services={},
        )
        self._write_yaml(config_file, updated)

        runner.reload_config()

        assert runner._repo_states["main"].last_head == "abc12345"
        assert runner._repo_states["main"].last_fetch == datetime(2026, 1, 1)
        assert runner._repo_states["main"].config.auto_apply is False

    def test_initializes_new_repo_from_current_head(self, tmp_path: Path):
        """A newly registered checkout must not look like an external pull."""
        from haniel.config import RepoConfig

        config_file = tmp_path / "haniel.yaml"
        original = HanielConfig(poll_interval=5, repos={}, services={})
        self._write_yaml(config_file, original)

        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        runner = ServiceRunner(original, config_dir=tmp_path, config_path=config_file)

        updated = HanielConfig(
            poll_interval=5,
            repos={
                "main": RepoConfig(
                    url="git@github.com:test/repo.git", path="./repo", branch="main"
                )
            },
            services={},
        )
        self._write_yaml(config_file, updated)

        with patch("haniel.core.runner.get_head", return_value="current-head"):
            runner.reload_config()

        assert runner._repo_states["main"].last_head == "current-head"

    def test_initializes_new_self_repo_from_active_release(self, tmp_path: Path):
        """Config reload must not replace deployed self truth with source HEAD."""
        config_file = tmp_path / "haniel.yaml"
        original = HanielConfig(poll_interval=5, repos={}, services={})
        self._write_yaml(config_file, original)

        repo_path = tmp_path / "haniel"
        repo_path.mkdir()
        runner = ServiceRunner(
            original,
            config_dir=tmp_path,
            config_path=config_file,
            active_self_head="active-head",
        )
        updated = HanielConfig.model_validate(
            {
                "poll_interval": 5,
                "repos": {
                    "haniel": {
                        "url": "git@github.com:test/haniel.git",
                        "path": "./haniel",
                    }
                },
                "services": {},
                "self": {"repo": "haniel", "auto_update": False},
            }
        )
        self._write_yaml(config_file, updated)

        with patch(
            "haniel.core.runner.get_head",
            side_effect=AssertionError(
                "source checkout must not define deployed self state"
            ),
        ):
            runner.reload_config()

        assert runner._repo_states["haniel"].last_head == "active-head"


class TestRemoteServiceCommandHandler:
    """Tests for runner handling of orchestrator service-command actions."""

    def _runner(self, tmp_path: Path) -> ServiceRunner:
        config = HanielConfig(
            poll_interval=60,
            repos={},
            services={"web": ServiceConfig(run="python app.py")},
        )
        return ServiceRunner(config, config_dir=tmp_path)

    def test_start_action_starts_enabled_service(self, tmp_path: Path):
        runner = self._runner(tmp_path)
        runner._start_service = MagicMock(return_value=True)

        result = runner._handle_service_command("web", "start")

        assert result == {"ok": True, "service": "web", "action": "start"}
        runner._start_service.assert_called_once_with("web")

    def test_reload_config_action_does_not_require_service(self, tmp_path: Path):
        runner = self._runner(tmp_path)
        runner.reload_config = MagicMock()

        result = runner._handle_service_command("config", "reload-config")

        assert result == {"ok": True, "action": "reload-config"}
        runner.reload_config.assert_called_once()

    def test_reload_action_delegates_to_service_lifecycle(
        self, tmp_path: Path, monkeypatch
    ):
        runner = self._runner(tmp_path)
        reload_service = MagicMock(return_value={"ok": True, "service": "web"})

        import haniel.core.service_lifecycle as lifecycle

        monkeypatch.setattr(lifecycle, "reload_service_definition", reload_service)

        result = runner._handle_service_command("web", "reload")

        assert result == {"ok": True, "service": "web"}
        reload_service.assert_called_once_with(runner, "web")

    def test_register_service_action_delegates_to_service_lifecycle(
        self, tmp_path: Path, monkeypatch
    ):
        runner = self._runner(tmp_path)
        register = MagicMock(return_value={"ok": True, "service": "flux"})

        import haniel.core.service_lifecycle as lifecycle

        monkeypatch.setattr(lifecycle, "register_service", register)

        result = runner._handle_service_command(
            "",
            "register-service",
            {
                "name": "flux",
                "service_config": {"run": "node dist/index.js"},
                "start": False,
            },
        )

        assert result == {"ok": True, "service": "flux"}
        register.assert_called_once_with(
            runner,
            name="flux",
            service_config={"run": "node dist/index.js"},
            repo=None,
            repo_config=None,
            start=False,
        )

    def test_register_repo_action_delegates_to_service_lifecycle(
        self, tmp_path: Path, monkeypatch
    ):
        runner = self._runner(tmp_path)
        register = MagicMock(return_value={"ok": True, "repo": "flux"})

        import haniel.core.service_lifecycle as lifecycle

        monkeypatch.setattr(lifecycle, "register_repo", register)

        result = runner._handle_service_command(
            "",
            "register-repo",
            {
                "name": "flux",
                "repo_config": {
                    "url": "git@github.com:test/flux.git",
                    "path": "./flux",
                },
            },
        )

        assert result == {"ok": True, "repo": "flux"}
        register.assert_called_once_with(
            runner,
            name="flux",
            repo_config={"url": "git@github.com:test/flux.git", "path": "./flux"},
        )

    def test_register_command_and_config_writer_have_one_lock_order(
        self, tmp_path: Path, monkeypatch
    ):
        from haniel.core.service_lifecycle import CONFIG_WRITE_LOCK
        import haniel.core.service_lifecycle as lifecycle

        config_path = tmp_path / "haniel.yaml"
        config_path.write_text(
            "services:\n  web:\n    run: python app.py\n", encoding="utf-8"
        )
        config = HanielConfig(
            poll_interval=60,
            repos={},
            services={"web": ServiceConfig(run="python app.py")},
        )
        runner = ServiceRunner(config, config_dir=tmp_path, config_path=config_path)
        writer_holds_lock = threading.Event()
        register_entered = threading.Event()
        errors: list[BaseException] = []

        def register(*_args, **_kwargs):
            register_entered.set()
            assert writer_holds_lock.wait(timeout=2)
            with CONFIG_WRITE_LOCK:
                return {"ok": True, "service": "flux"}

        def config_writer() -> None:
            try:
                with CONFIG_WRITE_LOCK:
                    writer_holds_lock.set()
                    assert register_entered.wait(timeout=2)
                    runner.reload_config()
            except BaseException as error:
                errors.append(error)

        def orchestrator_register() -> None:
            try:
                runner._handle_service_command(
                    "",
                    "register-service",
                    {
                        "name": "flux",
                        "service_config": {"run": "node index.js"},
                        "start": False,
                    },
                )
            except BaseException as error:
                errors.append(error)

        monkeypatch.setattr(lifecycle, "register_service", register)
        writer_thread = threading.Thread(target=config_writer, daemon=True)
        command_thread = threading.Thread(target=orchestrator_register, daemon=True)
        writer_thread.start()
        assert writer_holds_lock.wait(timeout=1)
        command_thread.start()
        writer_thread.join(timeout=2)
        command_thread.join(timeout=2)

        assert not writer_thread.is_alive()
        assert not command_thread.is_alive()
        assert errors == []

    def test_service_scoped_action_rejects_unknown_service(self, tmp_path: Path):
        runner = self._runner(tmp_path)

        with pytest.raises(ValueError, match="Unknown service"):
            runner._handle_service_command("missing", "start")


# --- Startup Updates Tests ---


class TestStartupUpdates:
    """Tests for _apply_startup_updates() method."""

    @pytest.fixture
    def runner_with_repos(self, tmp_path: Path):
        """Create a runner with multiple repos (some with services, some without)."""
        from haniel.config import SelfUpdateConfig

        # Create fake repo directories
        for name in ["service-repo", "dev-repo", "haniel-repo"]:
            repo_path = tmp_path / name
            repo_path.mkdir()
            (repo_path / ".git").mkdir()

        config = HanielConfig(
            poll_interval=5,
            repos={
                "service-repo": RepoConfig(
                    url="git@github.com:test/service.git",
                    branch="main",
                    path="./service-repo",
                ),
                "dev-repo": RepoConfig(
                    url="git@github.com:test/dev.git",
                    branch="main",
                    path="./dev-repo",
                ),
                "haniel-repo": RepoConfig(
                    url="git@github.com:test/haniel.git",
                    branch="main",
                    path="./haniel-repo",
                ),
            },
            services={
                "test-service": ServiceConfig(
                    run="echo hello",
                    repo="service-repo",
                    enabled=True,
                ),
            },
            **{"self": SelfUpdateConfig(repo="haniel-repo")},
        )
        return ServiceRunner(config, config_dir=tmp_path)

    @patch("haniel.core.runner.get_head", return_value="new_commit_hash")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_pulls_repos_with_updates(
        self, mock_fetch, mock_pull, mock_head, runner_with_repos
    ):
        """Repos with remote changes should be fetched and pulled."""
        runner_with_repos._apply_startup_updates()

        # Should fetch service-repo and dev-repo (not haniel-repo)
        assert mock_fetch.call_count == 2
        # Should pull both since fetch returns True
        assert mock_pull.call_count == 2
        assert runner_with_repos._startup_updated_repos == {"service-repo", "dev-repo"}

    def _startup_repo_runner(
        self, tmp_path: Path, *, global_auto_apply: bool, repo_auto_apply: bool
    ) -> ServiceRunner:
        for name in ["auto-repo", "manual-repo"]:
            repo_path = tmp_path / name
            repo_path.mkdir()
            (repo_path / ".git").mkdir()

        config = HanielConfig(
            poll_interval=5,
            auto_apply=global_auto_apply,
            repos={
                "auto-repo": RepoConfig(
                    url="git@github.com:test/auto.git",
                    branch="main",
                    path="./auto-repo",
                ),
                "manual-repo": RepoConfig(
                    url="git@github.com:test/manual.git",
                    branch="main",
                    path="./manual-repo",
                    auto_apply=repo_auto_apply,
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._repo_states["auto-repo"].last_head = "auto-head"
        runner._repo_states["manual-repo"].last_head = "manual-head"
        return runner

    @patch("haniel.core.runner.get_head", return_value="new_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_startup_update_pulls_when_global_and_repo_auto_apply(
        self, mock_fetch, mock_pull, mock_head, tmp_path: Path
    ):
        """Both switches on: startup applies every repo with remote changes."""
        runner = self._startup_repo_runner(
            tmp_path, global_auto_apply=True, repo_auto_apply=True
        )

        runner._apply_startup_updates()

        assert mock_pull.call_count == 2
        assert runner._startup_updated_repos == {"auto-repo", "manual-repo"}

    @patch("haniel.core.runner.get_head", return_value="new_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_startup_update_skips_every_repo_when_global_auto_apply_false(
        self, mock_fetch, mock_pull, mock_head, tmp_path: Path
    ):
        """The global switch wins: startup pulls nothing and keeps HEAD records."""
        runner = self._startup_repo_runner(
            tmp_path, global_auto_apply=False, repo_auto_apply=True
        )

        runner._apply_startup_updates()

        mock_pull.assert_not_called()
        assert runner._startup_updated_repos == set()
        assert runner._repo_states["auto-repo"].last_head == "auto-head"
        assert runner._repo_states["manual-repo"].last_head == "manual-head"

    @patch("haniel.core.runner.get_head", return_value="new_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_startup_update_skips_repo_with_auto_apply_false(
        self, mock_fetch, mock_pull, mock_head, tmp_path: Path
    ):
        """A repo-level opt-out keeps its remote changes pending for approval."""
        runner = self._startup_repo_runner(
            tmp_path, global_auto_apply=True, repo_auto_apply=False
        )

        runner._apply_startup_updates()

        pulled_paths = [
            call.kwargs.get("path") or call.args[0] for call in mock_pull.call_args_list
        ]
        assert pulled_paths == [tmp_path / "auto-repo"]
        assert runner._startup_updated_repos == {"auto-repo"}
        assert runner._repo_states["manual-repo"].last_head == "manual-head"

    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_skips_pull_when_no_changes(self, mock_fetch, mock_pull, runner_with_repos):
        """Repos without remote changes should not be pulled."""
        runner_with_repos._apply_startup_updates()

        assert mock_fetch.call_count == 2  # Still fetches to check
        mock_pull.assert_not_called()  # But no pull needed
        assert runner_with_repos._startup_updated_repos == set()

    @patch("haniel.core.runner.fetch_repo")
    def test_excludes_self_update_repo(self, mock_fetch, runner_with_repos):
        """Self-update repo should be skipped entirely."""
        mock_fetch.return_value = False

        runner_with_repos._apply_startup_updates()

        # Verify haniel-repo was NOT fetched
        fetched_paths = [
            call.kwargs.get("path") or call.args[0]
            for call in mock_fetch.call_args_list
        ]
        haniel_path = runner_with_repos.config_dir / "haniel-repo"
        assert haniel_path not in fetched_paths

    @patch("haniel.core.runner.get_head", return_value="new_hash")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo")
    def test_failure_isolation(
        self, mock_fetch, mock_pull, mock_head, runner_with_repos
    ):
        """Failure in one repo should not block others."""

        # 미리 받기가 실패한 리포는 직렬 단계에서 다시 받으므로 경로로 결과를 가른다.
        def fetch(*, path: Path, branch: str, timeout: int) -> bool:
            if path.name == "service-repo":
                raise GitError("Network error")
            return True

        mock_fetch.side_effect = fetch

        runner_with_repos._apply_startup_updates()

        # pull should still be called for the successful repo
        assert mock_pull.call_count == 1

        # Verify fetch_error is set on the failed repo
        failed_repos = [
            name
            for name, state in runner_with_repos._repo_states.items()
            if state.fetch_error is not None and name != "haniel-repo"
        ]
        assert len(failed_repos) == 1
        failed_state = runner_with_repos._repo_states[failed_repos[0]]
        assert "Network error" in failed_state.fetch_error

    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo")
    def test_fetch_timeout_does_not_block_later_repos(
        self, mock_fetch, mock_pull, runner_with_repos
    ):
        """A timed-out repo is recorded and startup continues with the next repo."""

        # 미리 받기가 실패한 리포는 직렬 단계에서 다시 받으므로 경로로 결과를 가른다.
        def fetch(*, path: Path, branch: str, timeout: int) -> bool:
            if path.name == "service-repo":
                raise GitTimeoutError("Fetch timed out", timeout=17)
            return False

        mock_fetch.side_effect = fetch

        runner_with_repos._apply_startup_updates()

        # 실패한 리포는 미리 받기와 직렬 재시도에서 각각 한 번씩 받는다.
        assert mock_fetch.call_count == 3
        mock_pull.assert_not_called()
        assert any(
            state.fetch_error and "Fetch timed out" in state.fetch_error
            for state in runner_with_repos._repo_states.values()
        )

    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_startup_fetch_uses_configured_timeout(self, mock_fetch, tmp_path: Path):
        repo_path = tmp_path / "repo"
        (repo_path / ".git").mkdir(parents=True)
        runner = ServiceRunner(
            HanielConfig(
                git_fetch_timeout=17,
                repos={
                    "repo": RepoConfig(
                        url="git@github.com:test/repo.git",
                        path="./repo",
                    )
                },
                services={},
            ),
            config_dir=tmp_path,
        )

        runner._apply_startup_updates()

        mock_fetch.assert_called_once_with(
            path=repo_path,
            branch="main",
            timeout=17,
        )

    def test_skips_nonexistent_repo_path(self, tmp_path: Path):
        """Repos with non-existent paths should be skipped."""
        config = HanielConfig(
            poll_interval=5,
            repos={
                "missing-repo": RepoConfig(
                    url="git@github.com:test/missing.git",
                    branch="main",
                    path="./nonexistent",
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        # Should not raise
        runner._apply_startup_updates()

    @patch("haniel.core.runner.ServiceRunner._apply_startup_updates")
    @patch("haniel.core.runner.ServiceRunner._start_mcp_server")
    @patch("haniel.core.runner.ServiceRunner.start_services")
    def test_called_during_start(
        self, mock_start_services, mock_mcp, mock_startup_updates, tmp_path: Path
    ):
        """_apply_startup_updates should be called during start()."""
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        runner.start()
        mock_startup_updates.assert_called_once()
        runner.stop()

    @patch("haniel.core.runner.get_head", return_value="updated_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_updates_repo_state_after_pull(
        self, mock_fetch, mock_pull, mock_head, runner_with_repos
    ):
        """After pulling, repo state should be updated."""
        runner_with_repos._apply_startup_updates()

        # Check that non-self repos have updated state
        for name, state in runner_with_repos._repo_states.items():
            if name == "haniel-repo":
                continue
            assert state.last_head == "updated_head"
            assert state.pending_changes is None
            assert state.last_fetch is not None

    @patch("haniel.core.runner.get_head", return_value="new_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_startup_pull_uses_pull_strategy_force(
        self, mock_fetch, mock_pull, mock_head, tmp_path: Path
    ):
        """pull_strategy: force should be passed to pull_repo() during startup pull."""

        for name in ["repo-a"]:
            repo_path = tmp_path / name
            repo_path.mkdir()
            (repo_path / ".git").mkdir()

        config = HanielConfig(
            poll_interval=5,
            repos={
                "repo-a": RepoConfig(
                    url="git@github.com:test/a.git",
                    branch="main",
                    path="./repo-a",
                    pull_strategy="force",
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._apply_startup_updates()

        mock_pull.assert_called_once()
        _, kwargs = mock_pull.call_args
        assert kwargs.get("strategy") == "force"

    @patch("haniel.core.runner.get_head", return_value="new_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_startup_pull_defaults_to_merge_when_strategy_is_none(
        self, mock_fetch, mock_pull, mock_head, tmp_path: Path
    ):
        """pull_strategy: None should default to 'merge' during startup pull."""
        for name in ["repo-b"]:
            repo_path = tmp_path / name
            repo_path.mkdir()
            (repo_path / ".git").mkdir()

        config = HanielConfig(
            poll_interval=5,
            repos={
                "repo-b": RepoConfig(
                    url="git@github.com:test/b.git",
                    branch="main",
                    path="./repo-b",
                    pull_strategy=None,
                ),
            },
            services={},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner._apply_startup_updates()

        mock_pull.assert_called_once()
        _, kwargs = mock_pull.call_args
        assert kwargs.get("strategy") == "merge"

    @staticmethod
    def _legacy_repo_runner(
        tmp_path: Path, *, pull_strategy: str | None = None
    ) -> tuple[ServiceRunner, Path]:
        repo_path = tmp_path / "app-repo"
        repo_path.mkdir()
        (repo_path / ".git").mkdir()
        config = HanielConfig(
            poll_interval=5,
            repos={
                "app-repo": RepoConfig(
                    url="git@github.com:test/app.git",
                    branch="main",
                    path="./app-repo",
                    pull_strategy=pull_strategy,
                ),
            },
            services={
                "app": ServiceConfig(
                    run="echo app",
                    repo="app-repo",
                    hooks=HooksConfig(post_pull="echo build"),
                ),
            },
        )
        return ServiceRunner(config, config_dir=tmp_path), repo_path

    def test_marker_targets_skip_self_manifest_and_hookless_repos(
        self, tmp_path: Path
    ) -> None:
        """Only legacy repos whose post_pull runs at startup keep a build record."""
        from haniel.config import SelfUpdateConfig

        config = HanielConfig(
            pull_strategy=None,
            repos={
                "app-repo": RepoConfig(url="git@test/app", path="./app-repo"),
                "hookless-repo": RepoConfig(url="git@test/plain", path="./plain"),
                "manifest-repo": RepoConfig(
                    url="git@test/manifest",
                    path="./manifest",
                    release_manifest="deploy/release.json",
                ),
                "haniel-repo": RepoConfig(url="git@test/haniel", path="./haniel"),
            },
            services={
                "app": ServiceConfig(
                    run="echo app",
                    repo="app-repo",
                    hooks=HooksConfig(post_pull="echo build"),
                ),
                "plain": ServiceConfig(run="echo plain", repo="hookless-repo"),
                "manifest": ServiceConfig(run="echo manifest", repo="manifest-repo"),
            },
            **{"self": SelfUpdateConfig(repo="haniel-repo")},
        )
        runner = ServiceRunner(config, config_dir=tmp_path)

        targets = runner._legacy_post_pull_marker_repos(runner._snapshot_config_state())

        assert targets == {"app-repo"}

    @patch("haniel.core.runner.sync_disk")
    @patch("haniel.core.runner.reset_repo_to")
    @patch("haniel.core.runner._tracked_worktree_dirty", return_value=True)
    @patch("haniel.core.runner.get_head", return_value="new_head")
    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_interrupted_force_update_resets_and_reruns_post_pull(
        self,
        mock_fetch,
        mock_head,
        mock_dirty,
        mock_reset,
        mock_sync,
        tmp_path: Path,
    ) -> None:
        """A changed checkout whose build never completed is restored and rebuilt."""
        runner, repo_path = self._legacy_repo_runner(tmp_path, pull_strategy="force")
        write_completed_commits(tmp_path, {"app-repo": "old_head"})

        runner._apply_startup_updates()

        assert runner._startup_updated_repos == {"app-repo"}
        mock_reset.assert_called_once_with(repo_path, "new_head")

        with (
            patch.object(runner, "execute_hook", return_value=True) as mock_hook,
            patch.object(runner, "_start_service", return_value=True) as mock_start,
        ):
            runner.start_services()

        assert [hook.args for hook in mock_hook.call_args_list] == [
            ("app", "post_pull")
        ]
        mock_start.assert_called_once_with("app")
        assert read_completed_commits(tmp_path) == {"app-repo": "new_head"}
        assert mock_sync.call_count == 2

    @patch("haniel.core.runner.sync_disk")
    @patch("haniel.core.runner.get_head", return_value="head_one")
    @patch("haniel.core.runner.fetch_repo", return_value=False)
    def test_first_start_without_record_skips_post_pull_and_records_head(
        self, mock_fetch, mock_head, mock_sync, tmp_path: Path
    ) -> None:
        """A repo with no record and no remote update is not rebuilt, only recorded."""
        runner, _repo_path = self._legacy_repo_runner(tmp_path)

        runner._apply_startup_updates()

        assert runner._startup_updated_repos == set()

        with (
            patch.object(runner, "execute_hook", return_value=True) as mock_hook,
            patch.object(runner, "_start_service", return_value=True) as mock_start,
        ):
            runner.start_services()

        mock_hook.assert_not_called()
        mock_start.assert_called_once_with("app")
        assert read_completed_commits(tmp_path) == {"app-repo": "head_one"}

    @patch("haniel.core.runner.sync_disk")
    @patch("haniel.core.runner.reset_repo_to")
    @patch(
        "haniel.core.runner.get_head",
        side_effect=["old_head", "new_head", "new_head"],
    )
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_startup_hook_failure_rolls_back_to_previous_head_and_restarts(
        self,
        mock_fetch,
        mock_pull,
        mock_head,
        mock_reset,
        mock_sync,
        tmp_path: Path,
    ) -> None:
        """A failed startup build returns to the pre-pull commit and rebuilds it."""
        runner, repo_path = self._legacy_repo_runner(tmp_path)

        runner._apply_startup_updates()

        assert runner._startup_updated_repo_heads == {"app-repo": "old_head"}

        with (
            patch.object(
                runner, "execute_hook", side_effect=[False, True]
            ) as mock_hook,
            patch("haniel.core.runner._tracked_worktree_dirty", return_value=False),
            patch.object(runner, "_start_service", return_value=True) as mock_start,
        ):
            runner.start_services()

        assert len(mock_hook.call_args_list) == 2
        mock_reset.assert_called_once_with(repo_path, "old_head")
        mock_start.assert_called_once_with("app")
        assert read_completed_commits(tmp_path) == {"app-repo": "old_head"}

    @patch("haniel.core.runner.sync_disk")
    @patch("haniel.core.runner.reset_repo_to")
    @patch(
        "haniel.core.runner.get_head",
        side_effect=[
            "interrupted_head",
            "interrupted_head",
            "new_head",
            "new_head",
        ],
    )
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_rollback_failure_blocks_services_when_a_record_existed(
        self,
        mock_fetch,
        mock_pull,
        mock_head,
        mock_reset,
        mock_sync,
        tmp_path: Path,
    ) -> None:
        """A repo with a completed build never starts when its rebuild fails again."""
        runner, repo_path = self._legacy_repo_runner(tmp_path)
        write_completed_commits(tmp_path, {"app-repo": "old_head"})

        runner._apply_startup_updates()

        with (
            patch.object(runner, "execute_hook", return_value=False) as mock_hook,
            patch("haniel.core.runner._tracked_worktree_dirty", return_value=False),
            patch.object(runner, "_start_service", return_value=True) as mock_start,
        ):
            runner.start_services()

        assert mock_hook.call_count == 2
        mock_reset.assert_called_once_with(repo_path, "old_head")
        mock_start.assert_not_called()
        assert read_completed_commits(tmp_path) == {"app-repo": "old_head"}

    @patch("haniel.core.runner.sync_disk")
    @patch("haniel.core.runner.reset_repo_to")
    @patch("haniel.core.runner.get_head", return_value="pulled_head")
    @patch("haniel.core.runner.pull_repo")
    @patch("haniel.core.runner.fetch_repo", return_value=True)
    def test_first_start_pulled_repo_hook_failure_starts_with_error_only(
        self,
        mock_fetch,
        mock_pull,
        mock_head,
        mock_reset,
        mock_sync,
        tmp_path: Path,
    ) -> None:
        """A pulled repo with no record still starts when its rebuild keeps failing."""
        runner, repo_path = self._legacy_repo_runner(tmp_path)

        runner._apply_startup_updates()

        assert runner._startup_updated_repos == {"app-repo"}

        with (
            patch.object(runner, "execute_hook", return_value=False) as mock_hook,
            patch("haniel.core.runner._tracked_worktree_dirty", return_value=False),
            patch.object(runner, "_start_service", return_value=True) as mock_start,
        ):
            runner.start_services()

        assert mock_hook.call_count == 2
        mock_reset.assert_called_once_with(repo_path, "pulled_head")
        mock_start.assert_called_once_with("app")
        assert read_completed_commits(tmp_path) == {}

    @patch("haniel.core.runner.sync_disk")
    @patch("haniel.core.runner.get_head", return_value="approved_head")
    def test_approved_legacy_hook_success_records_new_head(
        self, mock_head, mock_sync, tmp_path: Path
    ) -> None:
        """The approval path records the built commit after its hooks succeed."""
        runner, _repo_path = self._legacy_repo_runner(tmp_path)

        with (
            patch.object(runner, "execute_hook", return_value=True),
            patch.object(runner, "_start_service", return_value=True),
        ):
            runner._restart_after_pull_legacy("app-repo", ["app"])

        assert read_completed_commits(tmp_path) == {"app-repo": "approved_head"}
        assert mock_sync.call_count == 2


class TestServiceRunnerCollectServicesInfo:
    """`_collect_services_info`는 orchestrator-server에 보내는 NodeStatus.services
    payload를 만든다. 단일 `status` 필드를 폐기하고 process_status/health_status/
    ready 3필드로 분리하여 process 상태와 readiness가 한 문자열로 섞이지 않도록
    보장한다. design-principles §3 (정본 하나)."""

    def _make_runner(self, tmp_path: Path, ready: str | None = None) -> ServiceRunner:
        config = HanielConfig(
            poll_interval=5,
            repos={},
            services={
                "svc": ServiceConfig(run="sleep 100", ready=ready),
            },
        )
        return ServiceRunner(config, config_dir=tmp_path)

    def _mock_health(self, runner: ServiceRunner, state_value: str) -> None:
        """health_manager.get_health()를 state.value=state_value인 객체로 교체."""
        health = MagicMock()
        state = MagicMock()
        state.value = state_value
        health.state = state
        health.get_uptime = MagicMock(return_value=0.0)
        runner.health_manager.get_health = MagicMock(return_value=health)

    def _mock_pid(self, runner: ServiceRunner, pid: int | None) -> None:
        runner.process_manager.get_pid = MagicMock(return_value=pid)

    def test_process_status_running_when_pid_present(self, tmp_path: Path):
        runner = self._make_runner(tmp_path)
        self._mock_pid(runner, 12345)
        self._mock_health(runner, "ready")

        services = runner._collect_services_info()

        assert len(services) == 1
        assert services[0]["pid"] == 12345
        assert services[0]["process_status"] == "running"

    def test_process_status_stopped_when_pid_none(self, tmp_path: Path):
        runner = self._make_runner(tmp_path)
        self._mock_pid(runner, None)
        self._mock_health(runner, "stopped")

        services = runner._collect_services_info()

        assert services[0]["pid"] is None
        assert services[0]["process_status"] == "stopped"

    def test_health_status_reflects_state_value(self, tmp_path: Path):
        runner = self._make_runner(tmp_path)
        self._mock_pid(runner, 99)
        self._mock_health(runner, "starting")

        services = runner._collect_services_info()

        assert services[0]["health_status"] == "starting"

    def test_ready_is_true_only_when_running_and_ready(self, tmp_path: Path):
        runner = self._make_runner(tmp_path)

        # case A: pid present + state=ready → ready=True
        self._mock_pid(runner, 100)
        self._mock_health(runner, "ready")
        assert runner._collect_services_info()[0]["ready"] is True

        # case B: pid present + state=starting → ready=False
        self._mock_health(runner, "starting")
        assert runner._collect_services_info()[0]["ready"] is False

        # case C: pid None + state=ready (race window) → ready=False
        # (process_status=stopped takes precedence)
        self._mock_pid(runner, None)
        self._mock_health(runner, "ready")
        assert runner._collect_services_info()[0]["ready"] is False

    def test_ready_true_when_running_without_ready_condition(self, tmp_path: Path):
        """ready 조건이 없는 서비스는 health가 RUNNING이 정상 상태다."""
        runner = self._make_runner(tmp_path)
        self._mock_pid(runner, 100)
        self._mock_health(runner, "running")

        assert runner._collect_services_info()[0]["ready"] is True

    def test_ready_false_when_running_with_ready_condition(self, tmp_path: Path):
        """ready 조건이 있는데 health가 RUNNING에 머문 서비스(조건 해석 실패)는 ready가 아니다."""
        runner = self._make_runner(tmp_path, ready="port:9999")
        self._mock_pid(runner, 100)
        self._mock_health(runner, "running")

        assert runner._collect_services_info()[0]["ready"] is False

    def test_status_field_removed(self, tmp_path: Path):
        """기존 단일 `status` 키는 폐기. 호출자(dashboard)는 process_status /
        health_status / ready 세 키만 사용한다."""
        runner = self._make_runner(tmp_path)
        self._mock_pid(runner, 7)
        self._mock_health(runner, "ready")

        services = runner._collect_services_info()

        assert "status" not in services[0], (
            "legacy 'status' key must be removed — see atom "
            "260519.01.오케스트레이터-대시보드-supersede-status-history"
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_start_restricts_existing_install_state(tmp_path: Path):
    state_file = tmp_path / "install.state"
    state_file.write_text("{}", encoding="utf-8")
    state_file.chmod(0o644)
    runner = ServiceRunner(HanielConfig(services={}), config_dir=tmp_path)
    with patch.object(runner, "_sweep_stale_staging", side_effect=RuntimeError("stop")):
        with pytest.raises(RuntimeError, match="stop"):
            runner.start()
    assert state_file.stat().st_mode & 0o777 == 0o600


def _python_service(
    code: str = "import time; time.sleep(60)", **kwargs
) -> ServiceConfig:
    return ServiceConfig(run=f'{sys.executable} -c "{code}"', **kwargs)


class TestStartupDependencyWait:
    """`after` means the earlier service is ready, not merely launched."""

    @staticmethod
    def _record_starts(runner: ServiceRunner) -> dict[str, float]:
        started: dict[str, float] = {}
        real_start = runner._start_service

        def recording_start(name, **kwargs):
            started[name] = time.monotonic()
            return real_start(name, **kwargs)

        runner._start_service = recording_start  # type: ignore[method-assign]
        return started

    def test_dependent_waits_for_ready_and_independent_service_does_not(
        self, tmp_path: Path
    ):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service(ready="delay:1.5"),
                "api": _python_service(after=["db"]),
                "cache": _python_service(),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        started = self._record_starts(runner)
        try:
            runner.start_services()
            assert started["api"] - started["db"] >= 1.3
            assert started["api"] - started["cache"] >= 1.0
            assert runner.process_manager.is_running("api")
        finally:
            runner.process_manager.stop_all(timeout=5)

    def test_service_without_ready_counts_as_ready_while_running(self, tmp_path: Path):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service(),
                "api": _python_service(after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        started = self._record_starts(runner)
        try:
            runner.start_services()
            assert started["api"] - started["db"] < 1.0
            assert runner.process_manager.is_running("api")
        finally:
            runner.process_manager.stop_all(timeout=5)

    def test_failed_dependency_skips_dependent(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service("import sys; sys.exit(1)", ready="delay:30"),
                "api": _python_service(after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        started = self._record_starts(runner)
        try:
            runner.start_services()
        finally:
            runner.process_manager.stop_all(timeout=5)

        assert "api" not in started
        assert "api skipped: dependency db not ready" in caplog.text

    def test_dependency_not_ready_in_time_skips_dependent(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service(ready="log:never-printed", ready_timeout=1),
                "api": _python_service(after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        started = self._record_starts(runner)
        try:
            runner.start_services()
        finally:
            runner.process_manager.stop_all(timeout=5)

        assert "api" not in started
        assert "api skipped: dependency db not ready" in caplog.text

    def test_restart_after_pull_waits_for_dependency_and_skips_on_failure(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service(ready="log:never-printed", ready_timeout=1),
                "api": _python_service(after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner.process_manager.start_service("db", config.services["db"])
        try:
            with (
                patch.object(runner, "execute_repo_hook", return_value=True),
                patch.object(runner, "execute_hook", return_value=True),
                patch.object(runner, "_start_service", return_value=True) as start,
                pytest.raises(StableDeploymentError, match="skipped"),
            ):
                runner._restart_after_pull_legacy("app", ["api"])
        finally:
            runner.process_manager.stop_all(timeout=5)

        start.assert_not_called()
        assert "api skipped: dependency db not ready" in caplog.text

    LATE_READY_CODE = (
        "import time; time.sleep(2); print('READY', flush=True); time.sleep(60)"
    )

    @staticmethod
    def _wait_until_started(runner: ServiceRunner, name: str) -> bool:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            runner._process_pending_restarts()
            if runner.process_manager.is_running(name):
                return True
            time.sleep(0.1)
        return False

    def test_startup_skipped_dependent_starts_after_late_ready(self, tmp_path: Path):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service(
                    self.LATE_READY_CODE, ready="log:READY", ready_timeout=1
                ),
                "api": _python_service(after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        try:
            runner.start_services()
            assert not runner.process_manager.is_running("api")

            assert self._wait_until_started(runner, "api")
        finally:
            runner.process_manager.stop_all(timeout=5)

    def test_restart_after_pull_skipped_dependent_starts_after_late_ready(
        self, tmp_path: Path
    ):
        config = HanielConfig(
            repos={},
            services={
                "db": _python_service(
                    self.LATE_READY_CODE, ready="log:READY", ready_timeout=1
                ),
                "api": _python_service(after=["db"]),
            },
        )
        runner = ServiceRunner(config, config_dir=tmp_path)
        runner.process_manager.start_service(
            "db",
            config.services["db"],
            ready_timeout=1,
            on_ready=lambda: runner._on_service_ready("db"),
        )
        try:
            with (
                patch.object(runner, "execute_repo_hook", return_value=True),
                patch.object(runner, "execute_hook", return_value=True),
                pytest.raises(StableDeploymentError, match="skipped"),
            ):
                runner._restart_after_pull_legacy("app", ["api"])
            assert not runner.process_manager.is_running("api")

            assert self._wait_until_started(runner, "api")
        finally:
            runner.process_manager.stop_all(timeout=5)


class TestPollingSchedule:
    """Polls keep their period and restarts do not wait for them."""

    @staticmethod
    def _runner(tmp_path: Path, poll_interval: int = 60) -> ServiceRunner:
        return ServiceRunner(
            HanielConfig(
                poll_interval=poll_interval,
                repos={},
                services={"svc": _python_service()},
            ),
            config_dir=tmp_path,
        )

    def test_scheduled_restart_does_not_wait_for_next_poll(self, tmp_path: Path):
        runner = self._runner(tmp_path)
        poll_starts: list[float] = []
        restarted = threading.Event()
        runner._poll_cycle = lambda: poll_starts.append(time.monotonic())  # type: ignore[method-assign]
        runner._start_service = lambda name, **_kw: restarted.set() or True  # type: ignore[method-assign]
        runner._detect_changes = MagicMock(return_value=[])  # type: ignore[method-assign]
        thread = threading.Thread(target=runner._poll_loop, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not poll_starts:
                assert time.monotonic() < deadline
                time.sleep(0.01)

            runner._schedule_restart("svc", 0.2)

            assert restarted.wait(timeout=5), "restart waited for the poll interval"
            assert len(poll_starts) == 1
            runner._detect_changes.assert_not_called()
        finally:
            runner._stop_event.set()
            runner._poll_wakeup.set()
            thread.join(timeout=5)

    def test_poll_period_is_measured_from_poll_start(self, tmp_path: Path):
        runner = self._runner(tmp_path, poll_interval=1)
        poll_starts: list[float] = []

        def slow_cycle() -> None:
            poll_starts.append(time.monotonic())
            time.sleep(0.5)
            if len(poll_starts) == 3:
                runner._stop_event.set()

        runner._poll_cycle = slow_cycle  # type: ignore[method-assign]
        thread = threading.Thread(target=runner._poll_loop, daemon=True)
        thread.start()
        thread.join(timeout=10)

        assert len(poll_starts) == 3
        for earlier, later in zip(poll_starts, poll_starts[1:]):
            assert 0.9 <= later - earlier < 1.35

    def test_overlong_poll_is_followed_by_the_next_one_at_once(self, tmp_path: Path):
        runner = self._runner(tmp_path)

        started = time.monotonic()
        runner._wait_for_next_poll(started - 5)

        assert time.monotonic() - started < 0.5


def _git(*args: str, cwd: Path | None = None) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


class TestStartupClone:
    """A repository whose path is missing is cloned when haniel runs."""

    @staticmethod
    def _origin(tmp_path: Path) -> Path:
        origin = tmp_path / "origin"
        origin.mkdir()
        _git("init", "-b", "develop", cwd=origin)
        (origin / "README.md").write_text("hello")
        _git("add", ".", cwd=origin)
        _git("commit", "-m", "init", cwd=origin)
        return origin

    @staticmethod
    def _runner(tmp_path: Path, url: str) -> ServiceRunner:
        return ServiceRunner(
            HanielConfig(
                repos={"app": RepoConfig(url=url, path="app", branch="develop")},
                services={"web": ServiceConfig(run="true", repo="app")},
            ),
            config_dir=tmp_path / "root",
        )

    def test_missing_repo_is_cloned_on_the_configured_branch(self, tmp_path: Path):
        origin = self._origin(tmp_path)
        (tmp_path / "root").mkdir()
        runner = self._runner(tmp_path, str(origin))

        runner._apply_startup_updates()

        clone = tmp_path / "root" / "app"
        assert (clone / "README.md").read_text() == "hello"
        assert get_head(clone) == get_head(origin)
        assert "app" in runner._startup_updated_repos

    def test_existing_repo_is_left_alone(self, tmp_path: Path):
        origin = self._origin(tmp_path)
        (tmp_path / "root").mkdir()
        clone = tmp_path / "root" / "app"
        _git("clone", "--branch", "develop", str(origin), str(clone))
        (clone / "local.txt").write_text("keep")
        runner = self._runner(tmp_path, str(origin))

        runner._apply_startup_updates()

        assert (clone / "local.txt").read_text() == "keep"
        assert "app" not in runner._startup_updated_repos

    def test_failed_clone_logs_error_with_repo_name_and_url(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ):
        (tmp_path / "root").mkdir()
        url = str(tmp_path / "no-such-origin")
        runner = self._runner(tmp_path, url)

        runner._apply_startup_updates()

        assert not (tmp_path / "root" / "app").exists()
        errors = [
            record.getMessage()
            for record in caplog.records
            if record.levelname == "ERROR"
        ]
        assert any("app" in message and url in message for message in errors)


class TestServiceRunnerOrchestratorScreenData:
    """승인 화면이 읽는 값: 변경 알림의 적용 방식과 노드 상태의 저장소별 fetch 시각."""

    def _runner(
        self,
        tmp_path: Path,
        *,
        global_auto_apply: bool = True,
        repo_auto_apply: bool = True,
        self_auto_update: bool | None = None,
    ) -> ServiceRunner:
        from haniel.config.model import OrchestratorClientConfig, SelfUpdateConfig

        for name in ["app", "haniel"]:
            (tmp_path / name).mkdir()
            (tmp_path / name / ".git").mkdir()
        config = HanielConfig(
            poll_interval=45,
            auto_apply=global_auto_apply,
            repos={
                "app": RepoConfig(
                    url="git@github.com:test/app.git",
                    branch="main",
                    path="./app",
                    auto_apply=repo_auto_apply,
                ),
                "haniel": RepoConfig(
                    url="git@github.com:test/haniel.git",
                    branch="main",
                    path="./haniel",
                ),
            },
            services={},
            orchestrator_client=OrchestratorClientConfig(
                url="ws://localhost/ws/node", token="test", node_id="node-a"
            ),
            **(
                {}
                if self_auto_update is None
                else {
                    "self": SelfUpdateConfig(
                        repo="haniel", auto_update=self_auto_update
                    )
                }
            ),
        )
        return ServiceRunner(config, config_dir=tmp_path)

    @pytest.mark.parametrize(
        ("global_auto", "repo_auto", "expected"),
        [(True, True, "auto"), (True, False, "approval"), (False, True, "approval")],
    )
    def test_repo_policy_follows_global_and_repo_auto_apply(
        self, tmp_path: Path, global_auto, repo_auto, expected
    ):
        runner = self._runner(
            tmp_path, global_auto_apply=global_auto, repo_auto_apply=repo_auto
        )

        assert (
            runner._change_apply_policy("app", runner._snapshot_config_state())
            == expected
        )

    @pytest.mark.parametrize(
        ("auto_update", "expected"), [(False, "approval"), (True, "auto")]
    )
    def test_self_repo_policy_follows_self_update_not_auto_apply(
        self, tmp_path: Path, auto_update, expected
    ):
        runner = self._runner(
            tmp_path, global_auto_apply=True, self_auto_update=auto_update
        )

        assert (
            runner._change_apply_policy("haniel", runner._snapshot_config_state())
            == expected
        )

    def test_notify_sends_the_policy(self, tmp_path: Path):
        runner = self._runner(tmp_path, repo_auto_apply=False)
        runner._orch_client = MagicMock()
        runner._repo_states["app"].pending_changes = {
            "commits": ["new-head change"],
            "stat": "1 file",
        }
        runner._repo_states["app"].last_head = "old-head"

        with (
            patch("haniel.core.runner.get_head", return_value="old-head"),
            patch("haniel.core.repo_reconciliation.get_head", return_value="old-head"),
            patch(
                "haniel.core.repo_reconciliation.get_remote_head",
                return_value="new-head",
            ),
        ):
            runner._notify_orchestrator_change("app")

        runner._orch_client.notify_change.assert_called_once()
        assert (
            runner._orch_client.notify_change.call_args.kwargs["apply_policy"]
            == "approval"
        )

    def test_repo_fetch_info_lists_each_repo_with_its_last_fetch(self, tmp_path: Path):
        from datetime import datetime, timezone

        runner = self._runner(tmp_path)
        fetched = datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc)
        runner._repo_states["app"].last_fetch = fetched

        info = runner._collect_repo_fetch_info()

        assert info["poll_interval"] == 45
        assert sorted(info["repos"], key=lambda row: row["repo"]) == [
            {"repo": "app", "last_fetch": fetched.isoformat()},
            {"repo": "haniel", "last_fetch": None},
        ]

    def test_repo_fetch_info_reports_aware_last_fetch_in_utc(self, tmp_path: Path):
        from datetime import datetime, timedelta, timezone

        runner = self._runner(tmp_path)
        kst = timezone(timedelta(hours=9))
        runner._repo_states["app"].last_fetch = datetime(
            2026, 11, 26, 18, 0, tzinfo=kst
        )

        rows = {r["repo"]: r for r in runner._collect_repo_fetch_info()["repos"]}

        assert rows["app"]["last_fetch"] == "2026-11-26T09:00:00+00:00"

    @pytest.mark.skipif(
        not hasattr(time, "tzset"), reason="time.tzset is not available on Windows"
    )
    def test_repo_fetch_info_reports_naive_local_last_fetch_in_utc(
        self, tmp_path: Path, monkeypatch
    ):
        from datetime import datetime, timezone

        monkeypatch.setenv("TZ", "Asia/Seoul")
        time.tzset()
        try:
            runner = self._runner(tmp_path)
            local_naive = datetime(2026, 11, 26, 22, 23, 16, 292007)
            runner._repo_states["app"].last_fetch = local_naive

            rows = {r["repo"]: r for r in runner._collect_repo_fetch_info()["repos"]}
        finally:
            monkeypatch.undo()
            time.tzset()

        sent = rows["app"]["last_fetch"]
        assert sent == "2026-11-26T13:23:16.292007+00:00"
        assert datetime.fromisoformat(sent) == datetime(
            2026, 11, 26, 13, 23, 16, 292007, tzinfo=timezone.utc
        )
