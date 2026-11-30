"""
Tests for the haniel installer module.

Tests cover:
- InstallState persistence and resumption
- MechanicalInstaller operations (directories, git, venv, npm)
- InteractiveInstaller MCP tools
- Finalizer operations (config generation, service registration)
- InstallOrchestrator flow control
"""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock

import pytest

# Some installer requirement checks assert Windows-specific guidance
# (winget commands, install-haniel.ps1 paths) or invoke ``python`` which
# does not exist as a binary alias on plain Linux. Mark them skipped off
# Windows so the cross-platform test suite stays green; the install
# pathways themselves are Windows-only.
_WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32", reason="Windows-specific installer behavior"
)

from haniel.config import (  # noqa: E402
    HanielConfig,
    InstallConfig,
    RepoConfig,
    EnvironmentConfig,
    ConfigFileConfig,
    ConfigKeyConfig,
    ServiceAccountConfig,
    ServiceDefinitionConfig,
)


class TestInstallState:
    """Tests for InstallState model."""

    def test_create_new_state(self):
        """Test creating a new install state."""
        from haniel.installer.state import InstallState, InstallPhase

        state = InstallState()
        assert state.phase == InstallPhase.NOT_STARTED
        assert state.completed_steps == []
        assert state.failed_steps == []
        assert state.pending_configs == {}
        assert state.config_values == {}

    def test_save_and_load_state(self):
        """Test saving and loading install state."""
        from haniel.installer.state import InstallState, InstallPhase, StepStatus

        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "install.state"

            # Create and save state
            state = InstallState(
                phase=InstallPhase.MECHANICAL,
                completed_steps=["directories", "repos"],
                failed_steps=[StepStatus(step="requirements", error="winsw not found")],
                config_values={"workspace-env": {"DEBUG": "false"}},
            )
            state.save(state_file)

            # Load state
            loaded = InstallState.load(state_file)
            assert loaded.phase == InstallPhase.MECHANICAL
            assert loaded.completed_steps == ["directories", "repos"]
            assert len(loaded.failed_steps) == 1
            assert loaded.failed_steps[0].step == "requirements"
            assert loaded.config_values == {"workspace-env": {"DEBUG": "false"}}

    def test_load_nonexistent_returns_new(self):
        """Test loading nonexistent state file returns new state."""
        from haniel.installer.state import InstallState, InstallPhase

        state = InstallState.load(Path("/nonexistent/install.state"))
        assert state.phase == InstallPhase.NOT_STARTED

    def test_mark_step_complete(self):
        """Test marking a step as complete."""
        from haniel.installer.state import InstallState

        state = InstallState()
        state.mark_complete("directories")
        assert "directories" in state.completed_steps

    def test_mark_step_failed(self):
        """Test marking a step as failed."""
        from haniel.installer.state import InstallState

        state = InstallState()
        state.mark_failed("requirements", "python not found")
        assert len(state.failed_steps) == 1
        assert state.failed_steps[0].step == "requirements"
        assert state.failed_steps[0].error == "python not found"


class TestMechanicalInstaller:
    """Tests for MechanicalInstaller."""

    @pytest.fixture
    def sample_config(self):
        """Create a sample config for testing."""
        return HanielConfig(
            install=InstallConfig(
                requirements={"python": ">=3.11", "node": ">=18"},
                directories=["./runtime", "./runtime/logs", "./workspace"],
                environments={
                    "main-venv": EnvironmentConfig(
                        type="python-venv",
                        path="./runtime/venv",
                        requirements=["./requirements.txt"],
                    ),
                },
                configs={
                    "static-config": ConfigFileConfig(
                        path="./config.json",
                        content='{"key": "value"}',
                    ),
                },
            ),
            repos={
                "test-repo": RepoConfig(
                    url="https://github.com/test/test.git",
                    branch="main",
                    path="./.projects/test",
                ),
            },
        )

    @_WINDOWS_ONLY
    def test_check_requirements_python(self, sample_config):
        """Test checking Python requirement."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Python should be available
            results = installer.check_requirements()
            python_result = next(r for r in results if r["name"] == "python")
            assert python_result["installed"] is True

    def test_create_directories(self, sample_config):
        """Test creating directories."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create directories
            installer.create_directories()

            # Check directories exist
            assert (config_dir / "runtime").exists()
            assert (config_dir / "runtime" / "logs").exists()
            assert (config_dir / "workspace").exists()

            # Check state updated
            assert "directories" in state.completed_steps

    def test_create_static_configs(self, sample_config):
        """Test creating static config files."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create static configs
            installer.create_static_configs()

            # Check config file exists
            config_file = config_dir / "config.json"
            assert config_file.exists()
            content = json.loads(config_file.read_text())
            assert content == {"key": "value"}

    @patch("subprocess.run")
    def test_clone_repos_success(self, mock_run, sample_config):
        """Test cloning repositories."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_run.return_value = MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Clone repos
            installer.clone_repos()

            # Check git clone was called
            mock_run.assert_called()
            assert "repos" in state.completed_steps

    @patch("subprocess.run")
    def test_create_venv(self, mock_run, sample_config):
        """Test creating virtual environments."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_run.return_value = MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create environments
            installer.create_environments()

            # Check venv creation was called
            assert mock_run.called

    @patch("platform.system")
    def test_env_with_tool_paths_uses_os_pathsep(self, mock_system, sample_config):
        """Test that PATH is joined with os.pathsep, not a hard-coded semicolon."""
        import os
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_system.return_value = "Linux"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            fake_tool_path = "/usr/local/bin"
            with patch(
                "haniel.installer.mechanical.detect_tool_paths",
                return_value=[fake_tool_path],
            ):
                env = installer._env_with_tool_paths(["node"])

            path_entries = env["PATH"].split(os.pathsep)
            assert fake_tool_path in path_entries
            # On Linux os.pathsep is ':'; verify no Windows-style ';' separator
            # in the injected segment
            injected_part = env["PATH"][env["PATH"].rfind(os.pathsep) + 1 :]
            assert ";" not in injected_part


class TestInteractiveInstaller:
    """Tests for InteractiveInstaller MCP tools."""

    @pytest.fixture
    def interactive_config(self):
        """Create a config with interactive configs."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "workspace-env": ConfigFileConfig(
                        path="./workspace/.env",
                        keys=[
                            ConfigKeyConfig(
                                key="SLACK_BOT_TOKEN",
                                prompt="Slack Bot Token",
                            ),
                            ConfigKeyConfig(
                                key="DEBUG",
                                default="false",
                            ),
                        ],
                    ),
                },
            ),
        )

    def test_get_install_status(self, interactive_config):
        """Test getting install status."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase, StepStatus

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(
                phase=InstallPhase.INTERACTIVE,
                completed_steps=["directories", "repos"],
                failed_steps=[StepStatus(step="requirements", error="winsw not found")],
            )
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            status = installer.get_install_status()

            assert status["phase"] == "interactive"
            assert "directories" in status["completed"]
            assert len(status["failed"]) == 1
            assert status["failed"][0]["step"] == "requirements"

    def test_set_config_value(self, interactive_config):
        """Test setting a config value."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            result = installer.set_config(
                "workspace-env", "SLACK_BOT_TOKEN", "xoxb-1234"
            )

            assert result["success"] is True
            assert (
                state.config_values["workspace-env"]["SLACK_BOT_TOKEN"] == "xoxb-1234"
            )

    def test_get_config_status(self, interactive_config):
        """Test getting config status."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            state.config_values["workspace-env"] = {"DEBUG": "false"}
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            status = installer.get_config("workspace-env")

            assert "DEBUG" in status["filled_keys"]
            assert "SLACK_BOT_TOKEN" in status["missing_keys"]

    def test_pending_configs_list(self, interactive_config):
        """Test getting pending configs list."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            status = installer.get_install_status()

            assert len(status["pending_configs"]) == 1
            assert status["pending_configs"][0]["name"] == "workspace-env"
            assert "SLACK_BOT_TOKEN" in status["pending_configs"][0]["missing_keys"]


class TestFinalizer:
    """Tests for Finalizer."""

    @pytest.fixture
    def finalizer_config(self):
        """Create a config for finalization testing."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "workspace-env": ConfigFileConfig(
                        path="./workspace/.env",
                        keys=[
                            ConfigKeyConfig(key="SLACK_TOKEN", prompt="Token"),
                            ConfigKeyConfig(key="DEBUG", default="false"),
                        ],
                    ),
                },
                service=ServiceDefinitionConfig(
                    name="haniel",
                    display="Haniel Service Runner",
                    working_directory="{root}",
                ),
            ),
        )

    def test_generate_env_file(self, finalizer_config):
        """Test generating .env file from collected values."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            (config_dir / "workspace").mkdir()

            state = InstallState(phase=InstallPhase.FINALIZE)
            state.config_values["workspace-env"] = {
                "SLACK_TOKEN": "xoxb-secret",
                "DEBUG": "true",
            }
            finalizer = Finalizer(finalizer_config, config_dir, state)

            finalizer.generate_config_files()

            env_file = config_dir / "workspace" / ".env"
            assert env_file.exists()
            content = env_file.read_text()
            assert "SLACK_TOKEN=xoxb-secret" in content
            assert "DEBUG=true" in content

    def test_check_all_configs_filled(self, finalizer_config):
        """Test checking if all required configs are filled."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)

            # Missing required value
            state = InstallState()
            state.config_values["workspace-env"] = {"DEBUG": "false"}
            finalizer = Finalizer(finalizer_config, config_dir, state)

            assert finalizer.check_all_configs_filled() is False

            # All values filled
            state.config_values["workspace-env"]["SLACK_TOKEN"] = "xoxb-1234"
            assert finalizer.check_all_configs_filled() is True

    @patch("platform.system")
    @patch("shutil.which")
    @patch("subprocess.run")
    def test_register_winsw_service_windows(
        self, mock_run, mock_which, mock_system, finalizer_config
    ):
        """Test WinSW service registration on Windows."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_system.return_value = "Windows"
        mock_which.side_effect = lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd)
        mock_run.return_value = MagicMock(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            # Simulate real layout: InstallPath/.services/servicename/
            install_root = Path(tmpdir) / "Haniel"
            config_dir = install_root / ".services" / "myservice"
            config_dir.mkdir(parents=True)

            # Create a fake winsw.exe in bin/ (at install root level)
            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            winsw_exe = bin_dir / "winsw.exe"
            winsw_exe.write_bytes(b"fake-winsw")

            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            xml_path = config_dir / "haniel.xml"
            xml_path.write_text("old", encoding="utf-8")
            xml_path.chmod(0o644)
            finalizer.register_service()

            # Verify service exe was copied
            service_exe = config_dir / "haniel.exe"
            assert service_exe.exists()

            # Verify XML was generated
            assert xml_path.exists()
            if os.name == "posix":
                assert xml_path.stat().st_mode & 0o777 == 0o600
            xml_content = xml_path.read_text(encoding="utf-8")
            assert "<id>haniel</id>" in xml_content
            assert "<executable>" in xml_content
            assert "<arguments>-m haniel.cli run haniel.yaml</arguments>" in xml_content

            # Verify WinSW commands were called (stop, uninstall, install)
            calls = mock_run.call_args_list
            assert len(calls) >= 3
            install_call = calls[-1]
            assert "install" in install_call[0][0]
            assert "--no-elevate" in install_call[0][0]

    @patch("platform.system")
    @patch("shutil.which")
    def test_register_winsw_service_not_found(
        self, mock_which, mock_system, finalizer_config
    ):
        """Test error when WinSW is not available."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_system.return_value = "Windows"
        # Python is found but WinSW is not (no bin/winsw.exe, not in PATH)
        mock_which.side_effect = lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd)

        with tempfile.TemporaryDirectory() as tmpdir:
            # Use a nested dir so config_dir.parent / "bin" doesn't leak
            config_dir = Path(tmpdir) / "services" / "test"
            config_dir.mkdir(parents=True)
            # No bin/winsw.exe created — WinSW should not be found
            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            with pytest.raises(RuntimeError, match="WinSW not found"):
                finalizer.register_service()

    @patch("platform.system")
    @patch("shutil.which")
    @patch("subprocess.run")
    def test_register_winsw_service_install_fails(
        self, mock_run, mock_which, mock_system, finalizer_config
    ):
        """Test error handling when WinSW install fails."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_system.return_value = "Windows"
        mock_which.side_effect = lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd)

        # stop and uninstall succeed, install fails
        mock_run.side_effect = [
            MagicMock(returncode=0),  # stop
            MagicMock(returncode=0),  # uninstall
            MagicMock(returncode=1, stderr="Access denied"),  # install fails
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "Haniel"
            config_dir = install_root / ".services" / "myservice"
            config_dir.mkdir(parents=True)

            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "winsw.exe").write_bytes(b"fake-winsw")

            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            with pytest.raises(RuntimeError, match="WinSW install failed"):
                finalizer.register_service()

    @patch("platform.system")
    def test_register_service_non_windows(self, mock_system, finalizer_config):
        """Test service registration logs instructions on unsupported OSes (e.g. FreeBSD)."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_system.return_value = "FreeBSD"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            # Should not raise — _log_service_instructions is called on non-Linux
            with patch.object(finalizer, "_log_service_instructions") as mock_log:
                finalizer.register_service()
                mock_log.assert_called_once()

    def test_register_service_no_service_config(self):
        """Test that register_service skips when no service is configured."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig(install=InstallConfig())  # No service config

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(config, config_dir, state)

            # Should not raise
            finalizer.register_service()

    def test_generate_systemd_unit_content(self, finalizer_config):
        """Test that generated unit file contains required sections."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            service_cfg = finalizer_config.install.service
            unit = finalizer._generate_systemd_unit(service_cfg)

            assert "WorkingDirectory=" in unit
            assert "ExecStart=" in unit
            assert "WantedBy=multi-user.target" in unit

    def test_generate_systemd_unit_keeps_running_after_oom_kill(self, finalizer_config):
        """OOMPolicy=continue keeps one OOM-killed child from stopping the unit."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            finalizer = Finalizer(finalizer_config, Path(tmpdir), InstallState())
            unit = finalizer._generate_systemd_unit(finalizer_config.install.service)

        service_section = unit.split("[Service]")[1].split("[Install]")[0]
        assert "OOMPolicy=continue" in service_section.splitlines()

    @patch("subprocess.run")
    @patch("haniel.installer.finalize.Path.write_text")
    @patch("haniel.installer.finalize.shutil.which")
    def test_register_systemd_service_calls_systemctl(
        self, mock_which, mock_write, mock_run, finalizer_config
    ):
        """Test that _register_systemd_service calls daemon-reload and enable."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_which.return_value = "/usr/local/bin/haniel"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            service_cfg = finalizer_config.install.service
            finalizer._register_systemd_service(service_cfg)

            assert any("daemon-reload" in str(c) for c in mock_run.call_args_list)
            assert any("enable" in str(c) for c in mock_run.call_args_list)

    @patch("platform.system")
    def test_register_service_linux_branch(self, mock_system, finalizer_config):
        """Test that register_service dispatches to _register_systemd_service on Linux."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_system.return_value = "Linux"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            with patch.object(finalizer, "_register_systemd_service") as mock_reg:
                finalizer.register_service()
                mock_reg.assert_called_once_with(finalizer_config.install.service)


class TestInstallOrchestrator:
    """Tests for InstallOrchestrator flow control."""

    @pytest.fixture
    def orchestrator_config(self):
        """Create a config for orchestration testing."""
        return HanielConfig(
            install=InstallConfig(
                requirements={"python": ">=3.11"},
                directories=["./runtime"],
                configs={
                    "test-config": ConfigFileConfig(
                        path="./config.json",
                        content='{"test": true}',
                    ),
                },
            ),
        )

    def test_phase_transition(self, orchestrator_config):
        """Test phase transitions."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            # Initial state
            assert state.phase == InstallPhase.NOT_STARTED

            # After running mechanical phase
            orchestrator.run_mechanical_phase()
            assert state.phase in [InstallPhase.MECHANICAL, InstallPhase.INTERACTIVE]

    def test_resume_from_state(self, orchestrator_config):
        """Test resuming from saved state."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state_file = config_dir / "install.state"

            # Create and save state at INTERACTIVE phase
            state = InstallState(
                phase=InstallPhase.INTERACTIVE,
                completed_steps=["requirements", "directories", "repos"],
            )
            state.save(state_file)

            # Load and resume
            loaded_state = InstallState.load(state_file)
            InstallOrchestrator(orchestrator_config, config_dir, loaded_state)

            assert loaded_state.phase == InstallPhase.INTERACTIVE
            assert "directories" in loaded_state.completed_steps

    @patch("shutil.which")
    def test_check_claude_code(self, mock_which, orchestrator_config):
        """Test Claude Code availability check."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            # Claude Code not installed
            mock_which.return_value = None
            assert orchestrator.check_claude_code() is False

            # Claude Code installed
            mock_which.return_value = "/usr/bin/claude"
            assert orchestrator.check_claude_code() is True


class TestInstallMcpServer:
    """Tests for InstallMcpServer."""

    @pytest.fixture
    def mcp_config(self):
        """Create a config with interactive configs for MCP testing."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "workspace-env": ConfigFileConfig(
                        path="./workspace/.env",
                        keys=[
                            ConfigKeyConfig(
                                key="API_KEY",
                                prompt="API Key",
                                guide="Get it from https://example.com",
                            ),
                            ConfigKeyConfig(
                                key="DEBUG",
                                default="false",
                            ),
                        ],
                    ),
                },
            ),
        )

    def test_install_mcp_server_tools(self, mcp_config):
        """Test InstallMcpServer returns correct tools."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.install_mcp_server import InstallMcpServer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(mcp_config, config_dir, state)
            server = InstallMcpServer(installer)

            tools = server.list_tools()

            # Check all expected tools are present
            tool_names = [t["name"] for t in tools]
            # Only read-only tools are exposed
            assert "haniel_install_status" in tool_names
            assert "haniel_get_config" in tool_names
            # Write tools are NOT exposed (haniel handles them directly)
            assert "haniel_set_config" not in tool_names
            assert "haniel_retry_step" not in tool_names
            assert "haniel_finalize_install" not in tool_names

    @pytest.mark.asyncio
    async def test_install_mcp_server_call_tool(self, mcp_config):
        """Test calling tools through InstallMcpServer."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.install_mcp_server import InstallMcpServer
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            installer = InteractiveInstaller(mcp_config, config_dir, state)
            server = InstallMcpServer(installer)

            # Test haniel_install_status
            result = await server.call_tool("haniel_install_status", {})
            result_data = json.loads(result)
            assert result_data["phase"] == "interactive"

            # Test that write tools return error (not exposed)
            result = await server.call_tool(
                "haniel_set_config",
                {
                    "config_name": "workspace-env",
                    "key": "API_KEY",
                    "value": "test-key-123",
                },
            )
            result_data = json.loads(result)
            assert "error" in result_data

            # Test haniel_get_config (read-only, via MCP)
            result = await server.call_tool(
                "haniel_get_config",
                {
                    "config_name": "workspace-env",
                },
            )
            result_data = json.loads(result)
            assert result_data["name"] == "workspace-env"

    @pytest.mark.asyncio
    async def test_install_mcp_server_finalize(self, mcp_config):
        """Test finalize flow — set_config and finalize are called directly, not via MCP."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            installer = InteractiveInstaller(mcp_config, config_dir, state)

            # Set required config directly (not via MCP)
            installer.set_config("workspace-env", "API_KEY", "test-key-123")

            # Finalize directly (not via MCP)
            result = installer.finalize_install()
            assert result["success"] is True

            # Check state transitioned
            assert state.phase == InstallPhase.FINALIZE


class TestInteractiveInstallerClaudeSession:
    """Tests for InteractiveInstaller Claude Code session integration."""

    @pytest.fixture
    def session_config(self):
        """Create a config for session testing."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "test-env": ConfigFileConfig(
                        path="./test/.env",
                        keys=[
                            ConfigKeyConfig(key="SECRET", prompt="Secret"),
                        ],
                    ),
                },
            ),
        )

    def test_get_claude_prompt(self, session_config):
        """Test Claude prompt generation."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            installer = InteractiveInstaller(session_config, config_dir, state)

            prompt = installer.get_claude_prompt()

            # Check prompt contains essential elements
            assert "haniel" in prompt.lower()
            assert "sufficient" in prompt  # structured response format
            assert "to_set" in prompt  # structured response format
            assert "message" in prompt  # structured response format
            assert "test-env" in prompt
            assert "SECRET" in prompt

    def test_get_install_mcp_port(self, session_config):
        """Test MCP port calculation."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState
        from haniel.config import McpConfig

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()

            # Without MCP config
            installer = InteractiveInstaller(session_config, config_dir, state)
            assert installer._get_install_mcp_port() == 3201

            # With MCP config
            config_with_mcp = HanielConfig(
                mcp=McpConfig(enabled=True, port=3200),
                install=session_config.install,
            )
            installer = InteractiveInstaller(config_with_mcp, config_dir, state)
            assert installer._get_install_mcp_port() == 3201  # 3200 + 1

    def test_launch_claude_code_session_no_sdk(self, session_config):
        """Test launching session when claude-agent-sdk is not installed."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            installer = InteractiveInstaller(session_config, config_dir, state)

            # Simulate SDK not available
            with patch.dict(sys.modules, {"claude_agent_sdk": None}):
                result = installer.launch_claude_code_session()
            assert result is False


class TestInstallMcpServerBackground:
    """Tests for InstallMcpServer background execution."""

    @pytest.fixture
    def mcp_config(self):
        """Create a config with interactive configs for MCP testing."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "workspace-env": ConfigFileConfig(
                        path="./workspace/.env",
                        keys=[
                            ConfigKeyConfig(
                                key="API_KEY",
                                prompt="API Key",
                            ),
                        ],
                    ),
                },
            ),
        )

    def test_install_mcp_server_is_running(self, mcp_config):
        """Test InstallMcpServer is_running method."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.install_mcp_server import InstallMcpServer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(mcp_config, config_dir, state)
            server = InstallMcpServer(installer)

            # Initially not running
            assert server.is_running() is False

    @pytest.mark.asyncio
    async def test_install_mcp_server_stop(self, mcp_config):
        """Test InstallMcpServer stop method."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.install_mcp_server import InstallMcpServer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(mcp_config, config_dir, state)
            server = InstallMcpServer(installer)

            # Call stop without starting - should not raise
            await server.stop()


class TestOrchestratorExtended:
    """Extended tests for InstallOrchestrator."""

    @pytest.fixture
    def orchestrator_config(self):
        """Create a config for orchestration testing."""
        return HanielConfig(
            install=InstallConfig(
                requirements={"python": ">=3.11"},
                directories=["./runtime"],
                configs={
                    "test-config": ConfigFileConfig(
                        path="./config.json",
                        content='{"test": true}',
                    ),
                    "test-env": ConfigFileConfig(
                        path="./.env",
                        keys=[
                            ConfigKeyConfig(key="TEST_KEY", prompt="Test Key"),
                        ],
                    ),
                },
            ),
        )

    def test_save_state(self, orchestrator_config):
        """Test saving state to file."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            orchestrator.save_state()

            state_file = config_dir / "install.state"
            assert state_file.exists()

    @patch("shutil.which")
    def test_run_bootstrap_phase_success(self, mock_which, orchestrator_config):
        """Test successful bootstrap phase."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_which.return_value = "/usr/bin/claude"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.run_bootstrap_phase()

            assert result is True
            assert state.phase == InstallPhase.MECHANICAL

    @patch("shutil.which")
    def test_run_bootstrap_phase_no_claude(self, mock_which, orchestrator_config):
        """Test bootstrap phase without Claude Code."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState

        mock_which.return_value = None

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.run_bootstrap_phase()

            assert result is False

    def test_retry_step_directories(self, orchestrator_config):
        """Test retrying directories step."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.retry_step("directories")

            assert result["success"] is True
            assert (config_dir / "runtime").exists()

    def test_retry_step_unknown(self, orchestrator_config):
        """Test retrying unknown step."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.retry_step("unknown_step")

            assert result["success"] is False
            assert "Unknown step" in result["error"]


class TestMechanicalInstallerExtended:
    """Extended tests for MechanicalInstaller."""

    @pytest.fixture
    def sample_config(self):
        """Create a sample config for testing."""
        return HanielConfig(
            install=InstallConfig(
                requirements={
                    "python": ">=3.11",
                    "node": ">=18",
                    "winsw": True,
                    "claude-code": True,
                },
                directories=["./runtime", "./runtime/logs"],
                environments={
                    "main-venv": EnvironmentConfig(
                        type="python-venv",
                        path="./runtime/venv",
                        requirements=["./requirements.txt"],
                    ),
                    "npm-env": EnvironmentConfig(
                        type="npm",
                        path="./runtime/npm-project",
                    ),
                },
                configs={
                    "static-config": ConfigFileConfig(
                        path="./config.json",
                        content='{"root": "{root}"}',
                    ),
                },
            ),
            repos={
                "test-repo": RepoConfig(
                    url="https://github.com/test/test.git",
                    branch="main",
                    path="./.projects/test",
                ),
            },
        )

    def test_resolve_path_absolute(self, sample_config):
        """Test resolving absolute path."""
        import sys
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Use platform-appropriate absolute path
            if sys.platform == "win32":
                abs_path = "C:/absolute/path"
            else:
                abs_path = "/absolute/path"

            result = installer._resolve_path(abs_path)
            assert result == Path(abs_path)

    def test_check_version_greater_equal(self, sample_config):
        """Test version checking with >=."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            passes, msg = installer._check_version("3.12.0", ">=3.11")
            assert passes is True

            passes, msg = installer._check_version("3.10.0", ">=3.11")
            assert passes is False

    def test_check_version_operators(self, sample_config):
        """Test various version operators."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Test > (use full version format for comparison)
            passes, _ = installer._check_version("3.12.0", ">3.11.0")
            assert passes is True

            # Test ==
            passes, _ = installer._check_version("3.11.0", "==3.11.0")
            assert passes is True

            # Test <=
            passes, _ = installer._check_version("3.11.0", "<=3.12.0")
            assert passes is True

            # Test <
            passes, _ = installer._check_version("3.10.0", "<3.11.0")
            assert passes is True

    def test_check_version_invalid(self, sample_config):
        """Test invalid version format."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            passes, _ = installer._check_version("invalid", ">=3.11")
            assert passes is False

    @patch("platform.system")
    def test_check_requirements_winsw_windows(self, mock_system, sample_config):
        """Test WinSW check on Windows."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_system.return_value = "Windows"

        with tempfile.TemporaryDirectory() as tmpdir:
            # Simulate real layout: InstallPath/.services/servicename/
            install_root = Path(tmpdir) / "Haniel"
            config_dir = install_root / ".services" / "myservice"
            config_dir.mkdir(parents=True)

            # Create a fake winsw.exe at install root level
            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "winsw.exe").write_bytes(b"fake-winsw")

            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            results = installer.check_requirements()
            winsw_result = next((r for r in results if r["name"] == "winsw"), None)

            assert winsw_result is not None
            assert winsw_result["installed"] is True

    @patch("platform.system")
    def test_check_requirements_winsw_non_windows(self, mock_system, sample_config):
        """Test WinSW check on non-Windows."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_system.return_value = "Linux"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            results = installer.check_requirements()
            winsw_result = next((r for r in results if r["name"] == "winsw"), None)

            assert winsw_result is not None
            assert winsw_result["installed"] is True  # Skipped on non-Windows

    @patch("shutil.which")
    def test_check_requirements_claude_code(self, mock_which, sample_config):
        """Test Claude Code check."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_which.return_value = "/usr/bin/claude"

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            results = installer.check_requirements()
            cc_result = next((r for r in results if r["name"] == "claude-code"), None)

            assert cc_result is not None
            assert cc_result["installed"] is True

    @_WINDOWS_ONLY
    @patch("subprocess.run")
    def test_check_requirements_node_not_installed(self, mock_run, sample_config):
        """Test node check when node is not installed."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        def side_effect(cmd, **kwargs):
            if cmd == ["python", "--version"]:
                mock = MagicMock()
                mock.stdout = "Python 3.13.0\n"
                return mock
            raise FileNotFoundError("node not found")

        mock_run.side_effect = side_effect

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            results = installer.check_requirements()
            node_result = next((r for r in results if r["name"] == "node"), None)

            assert node_result is not None
            assert node_result["installed"] is False
            assert "winget install OpenJS.NodeJS.LTS" in node_result["error"]
            assert "install-haniel.ps1" in node_result["error"]

    @_WINDOWS_ONLY
    @patch("subprocess.run")
    def test_check_requirements_node_version_too_old(self, mock_run, sample_config):
        """Test node check when version is below requirement."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        def side_effect(cmd, **kwargs):
            if cmd == ["node", "--version"]:
                mock = MagicMock()
                mock.stdout = "v16.20.0\n"
                return mock
            elif cmd == ["python", "--version"]:
                mock = MagicMock()
                mock.stdout = "Python 3.13.0\n"
                return mock
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = side_effect

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            results = installer.check_requirements()
            node_result = next((r for r in results if r["name"] == "node"), None)

            assert node_result is not None
            assert node_result["installed"] is False
            assert "does not meet" in node_result["message"]
            assert "winget install OpenJS.NodeJS.LTS" in node_result["message"]
            assert "install-haniel.ps1" in node_result["message"]

    @patch("subprocess.run")
    def test_check_requirements_node_passes(self, mock_run, sample_config):
        """Test node check when version meets requirement."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        def side_effect(cmd, **kwargs):
            if cmd == ["node", "--version"]:
                mock = MagicMock()
                mock.stdout = "v20.11.0\n"
                return mock
            elif cmd == ["python", "--version"]:
                mock = MagicMock()
                mock.stdout = "Python 3.13.0\n"
                return mock
            return MagicMock(stdout="", returncode=0)

        mock_run.side_effect = side_effect

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            results = installer.check_requirements()
            node_result = next((r for r in results if r["name"] == "node"), None)

            assert node_result is not None
            assert node_result["installed"] is True
            assert "meets" in node_result["message"]
            assert "winget" not in node_result["message"]

    def test_create_static_configs_with_root(self, sample_config):
        """Test static config with {root} substitution."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            installer.create_static_configs()

            config_file = config_dir / "config.json"
            assert config_file.exists()
            content = json.loads(config_file.read_text(encoding="utf-8"))
            assert content["root"] == config_dir.as_posix()

    @patch("subprocess.run")
    def test_clone_repos_already_exists(self, mock_run, sample_config):
        """Test that existing git repos get pulled instead of cloned."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create repo directory with .git
            repo_path = config_dir / ".projects" / "test"
            repo_path.mkdir(parents=True)
            (repo_path / ".git").mkdir()

            # Simulate successful pull
            mock_run.return_value = MagicMock(
                returncode=0, stdout="Already up to date.\n", stderr=""
            )

            installer.clone_repos()

            # Should call git pull --ff-only, not git clone
            mock_run.assert_called_once()
            call_args = mock_run.call_args[0][0]
            # Use resolve() to normalize Windows short paths (e.g. RUNNER~1 vs runneradmin)
            assert call_args[:2] == ["git", "-C"]
            assert Path(call_args[2]).resolve() == repo_path.resolve()
            assert call_args[3] == "pull"
            assert "--ff-only" in call_args
            assert "repos" in state.completed_steps

    @patch("subprocess.run")
    def test_clone_repos_directory_exists_not_git(self, mock_run, sample_config):
        """Test cloning when directory exists but is not a git repo."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create repo directory without .git
            repo_path = config_dir / ".projects" / "test"
            repo_path.mkdir(parents=True)

            installer.clone_repos()

            # Should not complete repos step
            assert "repos" not in state.completed_steps
            assert any(s.step == "repos:test-repo" for s in state.failed_steps)

    def test_determine_pending_configs(self, sample_config):
        """Test determining pending configs."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        config_with_keys = HanielConfig(
            install=InstallConfig(
                configs={
                    "test-env": ConfigFileConfig(
                        path="./.env",
                        keys=[
                            ConfigKeyConfig(key="REQUIRED_KEY", prompt="Required"),
                            ConfigKeyConfig(key="DEFAULT_KEY", default="default"),
                        ],
                    ),
                },
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(config_with_keys, config_dir, state)

            installer.determine_pending_configs()

            # REQUIRED_KEY should be pending, DEFAULT_KEY should be auto-filled
            assert "test-env" in state.pending_configs
            assert "REQUIRED_KEY" in state.pending_configs["test-env"]
            assert "DEFAULT_KEY" in state.config_values.get("test-env", {})

    def test_load_existing_config_env(self, sample_config):
        """Test loading existing .env file."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create .env file - name it with .env extension
            env_file = config_dir / "test.env"
            env_file.write_text("KEY1=value1\nKEY2=value2\n# comment\n")

            result = installer._load_existing_config(env_file, [])
            assert result["KEY1"] == "value1"
            assert result["KEY2"] == "value2"

    def test_load_existing_config_json(self, sample_config):
        """Test loading existing JSON config file."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(sample_config, config_dir, state)

            # Create JSON file
            json_file = config_dir / "config.json"
            json_file.write_text('{"key1": "value1", "key2": 123}')

            keys = [MagicMock(key="key1"), MagicMock(key="key2")]
            result = installer._load_existing_config(json_file, keys)
            assert result["key1"] == "value1"
            assert result["key2"] == "123"


class TestInteractiveInstallerExtended:
    """Extended tests for InteractiveInstaller."""

    @pytest.fixture
    def interactive_config(self):
        """Create a config with interactive configs."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "workspace-env": ConfigFileConfig(
                        path="./workspace/.env",
                        keys=[
                            ConfigKeyConfig(
                                key="SLACK_BOT_TOKEN",
                                prompt="Slack Bot Token",
                                guide="Get from slack.com/apps",
                            ),
                            ConfigKeyConfig(
                                key="DEBUG",
                                default="false",
                            ),
                        ],
                    ),
                },
            ),
        )

    def test_has_pending_configs_no_install(self):
        """Test has_pending_configs with no install config."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig()  # No install config

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(config, config_dir, state)

            assert installer.has_pending_configs() is False

    def test_has_pending_configs_all_defaults(self):
        """Test has_pending_configs when all have defaults."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                configs={
                    "env": ConfigFileConfig(
                        path="./.env",
                        keys=[
                            ConfigKeyConfig(key="KEY1", default="default1"),
                            ConfigKeyConfig(key="KEY2", default="default2"),
                        ],
                    ),
                },
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(config, config_dir, state)

            assert installer.has_pending_configs() is False

    def test_set_config_no_configs(self, interactive_config):
        """Test set_config with no configs defined."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig()  # No install config

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(config, config_dir, state)

            result = installer.set_config("test", "key", "value")
            assert result["success"] is False
            assert "No configs defined" in result["error"]

    def test_set_config_unknown_config(self, interactive_config):
        """Test set_config with unknown config name."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            result = installer.set_config("unknown-config", "key", "value")
            assert result["success"] is False
            assert "Unknown config" in result["error"]

    def test_set_config_unknown_key(self, interactive_config):
        """Test set_config with unknown key."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            result = installer.set_config("workspace-env", "unknown-key", "value")
            assert result["success"] is False
            assert "Unknown key" in result["error"]

    def test_get_config_no_configs(self, interactive_config):
        """Test get_config with no configs defined."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig()

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(config, config_dir, state)

            result = installer.get_config("test")
            assert "error" in result

    def test_get_config_no_keys(self, interactive_config):
        """Test get_config with config that has no keys."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                configs={
                    "static": ConfigFileConfig(
                        path="./config.json",
                        content='{"key": "value"}',
                        # No keys defined
                    ),
                },
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(config, config_dir, state)

            result = installer.get_config("static")
            assert "error" in result

    def test_finalize_install_missing_keys(self, interactive_config):
        """Test finalize_install with missing required keys."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            result = installer.finalize_install()
            assert result["success"] is False
            assert "Missing keys" in result["error"]

    def test_get_mcp_tools(self, interactive_config):
        """Test get_mcp_tools returns all tools."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            tools = installer.get_mcp_tools()
            tool_names = [t["name"] for t in tools]

            # Only read-only tools are exposed
            assert "haniel_install_status" in tool_names
            assert "haniel_get_config" in tool_names
            assert "haniel_set_config" not in tool_names
            assert "haniel_retry_step" not in tool_names
            assert "haniel_finalize_install" not in tool_names

    @pytest.mark.asyncio
    async def test_call_mcp_tool_unknown(self, interactive_config):
        """Test call_mcp_tool with unknown tool."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = InteractiveInstaller(interactive_config, config_dir, state)

            result = await installer.call_mcp_tool("unknown_tool", {})
            result_data = json.loads(result)
            assert "error" in result_data


class TestFinalizerExtended:
    """Extended tests for Finalizer."""

    @pytest.fixture
    def finalizer_config(self):
        """Create a config for finalization testing."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "workspace-env": ConfigFileConfig(
                        path="./workspace/.env",
                        keys=[
                            ConfigKeyConfig(key="SLACK_TOKEN", prompt="Token"),
                            ConfigKeyConfig(key="DEBUG", default="false"),
                        ],
                    ),
                },
                service=ServiceDefinitionConfig(
                    name="haniel",
                    display="Haniel Service Runner",
                    working_directory="{root}",
                ),
            ),
        )

    @patch("platform.system")
    @patch("shutil.which")
    @patch("subprocess.run")
    def test_register_winsw_service_xml_content(
        self, mock_run, mock_which, mock_system, finalizer_config
    ):
        """Test WinSW XML configuration content."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        mock_system.return_value = "Windows"
        mock_which.side_effect = lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd)
        mock_run.return_value = MagicMock(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "Haniel"
            config_dir = install_root / ".services" / "myservice"
            config_dir.mkdir(parents=True)

            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "winsw.exe").write_bytes(b"fake-winsw")

            state = InstallState()
            finalizer = Finalizer(finalizer_config, config_dir, state)

            finalizer.register_service()

            # Verify XML content
            xml_path = config_dir / "haniel.xml"
            xml_content = xml_path.read_text(encoding="utf-8")

            assert "<id>haniel</id>" in xml_content
            assert "<name>Haniel Service Runner</name>" in xml_content
            assert "<workingdirectory>" in xml_content
            assert '<log mode="roll">' in xml_content
            assert "<stoptimeout>15 sec</stoptimeout>" in xml_content
            assert "<startmode>Automatic</startmode>" in xml_content

    def test_generate_config_files_creates_parent(self, finalizer_config):
        """Test that generate_config_files creates parent directories."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.FINALIZE)
            state.config_values["workspace-env"] = {
                "SLACK_TOKEN": "token",
                "DEBUG": "true",
            }
            finalizer = Finalizer(finalizer_config, config_dir, state)

            # workspace dir doesn't exist yet
            assert not (config_dir / "workspace").exists()

            finalizer.generate_config_files()

            # Should create workspace dir and .env file
            assert (config_dir / "workspace").exists()
            assert (config_dir / "workspace" / ".env").exists()

    @patch("platform.system")
    @patch("shutil.which")
    @patch("subprocess.run")
    def test_winsw_environment_resolves_root_template(
        self, mock_run, mock_which, mock_system
    ):
        """Test that {root} in service environment values is resolved in WinSW XML."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                service=ServiceDefinitionConfig(
                    name="haniel-test",
                    display="Test Service",
                    working_directory="{root}",
                    environment={
                        "PYTHONUTF8": "1",
                        "PYTHONPATH": "{root}/src",
                    },
                ),
            ),
        )

        mock_system.return_value = "Windows"
        mock_which.side_effect = lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd)
        mock_run.return_value = MagicMock(returncode=0, stderr="")

        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "Haniel"
            config_dir = install_root / ".services" / "myservice"
            config_dir.mkdir(parents=True)

            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "winsw.exe").write_bytes(b"fake-winsw")

            state = InstallState()
            finalizer = Finalizer(config, config_dir, state)

            finalizer.register_service()

            # Verify XML environment variables
            xml_path = config_dir / "haniel-test.xml"
            xml_content = xml_path.read_text(encoding="utf-8")

            # {root} should be resolved to config_dir, not left as literal
            assert "{root}" not in xml_content
            assert 'name="PYTHONUTF8" value="1"' in xml_content
            assert (
                f'name="PYTHONPATH" value="{config_dir}/src"' in xml_content
                or f'name="PYTHONPATH" value="{str(config_dir)}/src"' in xml_content
            )

    def test_systemd_environment_resolves_root_template(self):
        """Test that {root} in service environment is resolved in generated unit."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                service=ServiceDefinitionConfig(
                    name="haniel-test",
                    display="Test Service",
                    working_directory="{root}",
                    environment={
                        "PYTHONPATH": "{root}/src",
                    },
                ),
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(config, config_dir, state)

            service_cfg = config.install.service
            unit = finalizer._generate_systemd_unit(service_cfg)

            assert "Environment=PYTHONPATH=" in unit
            assert "{root}" not in unit


class TestServiceAccount:
    """Tests for service_account support in WinSW XML generation."""

    @pytest.fixture
    def _make_finalizer(self):
        """Factory for creating a Finalizer with given service config."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        def _factory(service_cfg, tmpdir):
            config = HanielConfig(
                install=InstallConfig(service=service_cfg),
            )
            install_root = Path(tmpdir) / "Haniel"
            config_dir = install_root / ".services" / "test"
            config_dir.mkdir(parents=True)
            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            (bin_dir / "winsw.exe").write_bytes(b"fake-winsw")
            state = InstallState()
            finalizer = Finalizer(config, config_dir, state)
            return finalizer, config_dir

        return _factory

    def test_model_parses_service_account(self):
        """ServiceAccountConfig is parsed from YAML-like dict."""
        cfg = ServiceDefinitionConfig(
            name="test",
            service_account=ServiceAccountConfig(
                username=".\\LG",
                password="secret123",
            ),
        )
        assert cfg.service_account is not None
        assert cfg.service_account.username == ".\\LG"
        assert cfg.service_account.password == "secret123"

    def test_model_service_account_optional(self):
        """service_account defaults to None."""
        cfg = ServiceDefinitionConfig(name="test")
        assert cfg.service_account is None

    @patch("platform.system", return_value="Windows")
    @patch(
        "shutil.which",
        side_effect=lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd),
    )
    @patch("subprocess.run", return_value=MagicMock(returncode=0, stderr=""))
    def test_xml_includes_serviceaccount(
        self, mock_run, mock_which, mock_system, _make_finalizer
    ):
        """WinSW XML includes <serviceaccount> when service_account is set."""
        service_cfg = ServiceDefinitionConfig(
            name="test-svc",
            service_account=ServiceAccountConfig(
                username=".\\TestUser",
                password="pass!word",
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            finalizer, config_dir = _make_finalizer(service_cfg, tmpdir)
            finalizer.register_service()

            xml_path = config_dir / "test-svc.xml"
            xml_content = xml_path.read_text(encoding="utf-8")

            assert "<serviceaccount>" in xml_content
            assert "<domain>.</domain>" in xml_content  # ".\\TestUser" -> domain="."
            assert (
                "<user>TestUser</user>" in xml_content
            )  # ".\\TestUser" -> user="TestUser"
            assert "<password>pass!word</password>" in xml_content
            assert "<allowservicelogon>true</allowservicelogon>" in xml_content

    @patch("platform.system", return_value="Windows")
    @patch(
        "shutil.which",
        side_effect=lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd),
    )
    @patch("subprocess.run", return_value=MagicMock(returncode=0, stderr=""))
    def test_xml_no_serviceaccount_when_none(
        self, mock_run, mock_which, mock_system, _make_finalizer
    ):
        """WinSW XML omits <serviceaccount> when service_account is None."""
        service_cfg = ServiceDefinitionConfig(name="test-svc")

        with tempfile.TemporaryDirectory() as tmpdir:
            finalizer, config_dir = _make_finalizer(service_cfg, tmpdir)
            finalizer.register_service()

            xml_path = config_dir / "test-svc.xml"
            xml_content = xml_path.read_text(encoding="utf-8")

            assert "<serviceaccount>" not in xml_content

    @pytest.mark.parametrize(
        "raw_username,expected_domain,expected_user",
        [
            (".\\LG", ".", "LG"),
            ("DOMAIN\\user", "DOMAIN", "user"),
            ("plainuser", ".", "plainuser"),
            (".\\TestUser", ".", "TestUser"),
        ],
    )
    @patch("platform.system", return_value="Windows")
    @patch(
        "shutil.which",
        side_effect=lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd),
    )
    @patch("subprocess.run", return_value=MagicMock(returncode=0, stderr=""))
    def test_username_domain_parsing_in_xml(
        self,
        mock_run,
        mock_which,
        mock_system,
        raw_username,
        expected_domain,
        expected_user,
        _make_finalizer,
    ):
        """Domain and username are correctly parsed and placed in WinSW XML."""
        service_cfg = ServiceDefinitionConfig(
            name="test-svc",
            service_account=ServiceAccountConfig(
                username=raw_username,
                password="testpass",
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            finalizer, config_dir = _make_finalizer(service_cfg, tmpdir)
            finalizer.register_service()

            xml_path = config_dir / "test-svc.xml"
            xml_content = xml_path.read_text(encoding="utf-8")

            assert f"<domain>{expected_domain}</domain>" in xml_content
            assert f"<user>{expected_user}</user>" in xml_content

    @patch("platform.system", return_value="Windows")
    @patch(
        "shutil.which",
        side_effect=lambda cmd, path=None: {
            "python": r"C:\Python312\python.exe",
        }.get(cmd),
    )
    @patch("subprocess.run", return_value=MagicMock(returncode=0, stderr=""))
    def test_xml_password_with_special_chars(
        self, mock_run, mock_which, mock_system, _make_finalizer
    ):
        """Passwords with XML-special characters are properly escaped."""
        service_cfg = ServiceDefinitionConfig(
            name="test-svc",
            service_account=ServiceAccountConfig(
                username="user",
                password='p<a>ss&"word',
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            finalizer, config_dir = _make_finalizer(service_cfg, tmpdir)
            finalizer.register_service()

            xml_path = config_dir / "test-svc.xml"
            xml_content = xml_path.read_text(encoding="utf-8")

            assert "<serviceaccount>" in xml_content
            # XML-escaped special chars
            assert "&lt;" in xml_content or "p<a>" not in xml_content
            assert "&amp;" in xml_content


class TestOrchestratorPhases:
    """Tests for InstallOrchestrator phases."""

    @pytest.fixture
    def orchestrator_config(self):
        """Create a config for orchestration testing."""
        return HanielConfig(
            install=InstallConfig(
                requirements={"python": ">=3.11"},
                directories=["./runtime"],
                configs={
                    "test-env": ConfigFileConfig(
                        path="./.env",
                        keys=[
                            ConfigKeyConfig(key="TEST_KEY", prompt="Test Key"),
                        ],
                    ),
                },
            ),
        )

    @patch("shutil.which")
    @patch("subprocess.run")
    def test_run_mechanical_phase(self, mock_run, mock_which, orchestrator_config):
        """Test running mechanical phase."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_which.return_value = "/usr/bin/python"
        mock_run.return_value = MagicMock(returncode=0, stdout="Python 3.12.0")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.run_mechanical_phase()

            assert result is True
            assert state.phase == InstallPhase.INTERACTIVE

    @patch("shutil.which")
    def test_run_interactive_phase_no_pending(self, mock_which, orchestrator_config):
        """Test interactive phase with no pending configs."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        # Config without keys
        config_no_keys = HanielConfig(
            install=InstallConfig(
                configs={
                    "static": ConfigFileConfig(
                        path="./config.json",
                        content='{"key": "value"}',
                    ),
                },
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.INTERACTIVE)
            orchestrator = InstallOrchestrator(config_no_keys, config_dir, state)

            result = orchestrator.run_interactive_phase()

            assert result is True
            assert state.phase == InstallPhase.FINALIZE

    def test_run_finalize_phase_missing_configs(self, orchestrator_config):
        """Test finalize phase with missing configs."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.FINALIZE)
            # Don't set required config values
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.run_finalize_phase()

            assert result is False

    def test_run_finalize_phase_success(self, orchestrator_config):
        """Test successful finalize phase."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.FINALIZE)
            state.config_values["test-env"] = {"TEST_KEY": "value"}
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.run_finalize_phase()

            assert result is True
            assert state.phase == InstallPhase.COMPLETE

    def test_retry_repos_step(self, orchestrator_config):
        """Test retrying repos step."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        config_with_repo = HanielConfig(
            install=InstallConfig(),
            repos={
                "test-repo": RepoConfig(
                    url="https://github.com/test/test.git",
                    branch="main",
                    path="./.projects/test",
                ),
            },
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)

            # Create repo directory with .git
            repo_path = config_dir / ".projects" / "test"
            repo_path.mkdir(parents=True)
            (repo_path / ".git").mkdir()

            orchestrator = InstallOrchestrator(config_with_repo, config_dir, state)

            result = orchestrator.retry_step("repos")

            assert result["success"] is True

    @patch("subprocess.run")
    def test_retry_requirements_step(self, mock_run, orchestrator_config):
        """Test retrying requirements step."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_run.return_value = MagicMock(
            returncode=0, stdout="Python 3.12.0", stderr=""
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(orchestrator_config, config_dir, state)

            result = orchestrator.retry_step("requirements:python")

            assert result["success"] is True


class TestInstallStateExtended:
    """Extended tests for InstallState."""

    def test_state_transitions(self):
        """Test state transitions."""
        from haniel.installer.state import InstallState, InstallPhase

        state = InstallState()
        assert state.phase == InstallPhase.NOT_STARTED

        state.start_installation()
        # start_installation transitions to BOOTSTRAP

        state.transition_to(InstallPhase.MECHANICAL)
        assert state.phase == InstallPhase.MECHANICAL

        state.transition_to(InstallPhase.INTERACTIVE)
        assert state.phase == InstallPhase.INTERACTIVE

    def test_is_step_complete(self):
        """Test checking if step is complete."""
        from haniel.installer.state import InstallState

        state = InstallState()
        assert state.is_step_complete("test") is False

        state.mark_complete("test")
        assert state.is_step_complete("test") is True

    def test_is_complete(self):
        """Test checking if installation is complete."""
        from haniel.installer.state import InstallState, InstallPhase

        state = InstallState()
        assert state.is_complete() is False

        state.transition_to(InstallPhase.COMPLETE)
        assert state.is_complete() is True

    def test_set_config_value(self):
        """Test setting config value."""
        from haniel.installer.state import InstallState

        state = InstallState()
        state.set_config_value("config1", "key1", "value1")

        assert state.config_values["config1"]["key1"] == "value1"

    def test_clear_failure(self):
        """Test clearing a failure."""
        from haniel.installer.state import InstallState

        state = InstallState()
        state.mark_failed("test-step", "error message")
        assert len(state.failed_steps) == 1

        state.clear_failure("test-step")
        assert len(state.failed_steps) == 0


class TestMechanicalInstallerEnvironments:
    """Tests for MechanicalInstaller environment creation."""

    @pytest.fixture
    def env_config(self):
        """Create a config with environments."""
        return HanielConfig(
            install=InstallConfig(
                environments={
                    "main-venv": EnvironmentConfig(
                        type="python-venv",
                        path="./runtime/venv",
                        requirements=["./requirements.txt"],
                    ),
                    "npm-project": EnvironmentConfig(
                        type="npm",
                        path="./runtime/npm",
                    ),
                    "unknown-type": EnvironmentConfig(
                        type="unknown",
                        path="./runtime/unknown",
                    ),
                },
            ),
        )

    @patch("subprocess.run")
    def test_create_python_venv_success(self, mock_run, env_config):
        """Test creating Python venv successfully."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_run.return_value = MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(env_config, config_dir, state)

            # Create requirements file
            (config_dir / "requirements.txt").write_text("pytest\n")

            result = installer._create_python_venv(
                "main-venv",
                config_dir / "runtime" / "venv",
                ["./requirements.txt"],
            )

            assert result is True

    @patch("subprocess.run")
    def test_create_python_venv_failure(self, mock_run, env_config):
        """Test Python venv creation failure."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState
        import subprocess

        mock_run.side_effect = subprocess.CalledProcessError(1, "python")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(env_config, config_dir, state)

            result = installer._create_python_venv(
                "main-venv",
                config_dir / "runtime" / "venv",
                None,
            )

            assert result is False

    @patch("subprocess.run")
    def test_npm_install_success(self, mock_run, env_config):
        """Test npm install success."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_run.return_value = MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(env_config, config_dir, state)

            # Create npm project
            npm_path = config_dir / "runtime" / "npm"
            npm_path.mkdir(parents=True)
            (npm_path / "package.json").write_text('{"name": "test"}')

            result = installer._run_npm_install("npm-project", npm_path)

            assert result is True

    def test_npm_install_no_package_json(self, env_config):
        """Test npm install with no package.json."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(env_config, config_dir, state)

            # Create empty directory
            npm_path = config_dir / "runtime" / "npm"
            npm_path.mkdir(parents=True)

            result = installer._run_npm_install("npm-project", npm_path)

            # Returns True - not an error
            assert result is True

    @patch("subprocess.run")
    def test_npm_install_failure(self, mock_run, env_config):
        """Test npm install failure."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState
        import subprocess

        mock_run.side_effect = subprocess.CalledProcessError(1, "npm")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(env_config, config_dir, state)

            npm_path = config_dir / "runtime" / "npm"
            npm_path.mkdir(parents=True)
            (npm_path / "package.json").write_text('{"name": "test"}')

            result = installer._run_npm_install("npm-project", npm_path)

            assert result is False

    def test_create_environments_unknown_type(self, env_config):
        """Test creating environment with unknown type."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        # Only include the unknown type
        config_unknown = HanielConfig(
            install=InstallConfig(
                environments={
                    "unknown": EnvironmentConfig(
                        type="unknown_type",
                        path="./runtime/unknown",
                    ),
                },
            ),
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(config_unknown, config_dir, state)

            installer.create_environments()

            # Should not complete environments step
            assert "environments" not in state.completed_steps


class TestOrchestratorRetryRequirements:
    """Tests for orchestrator retry requirements."""

    @pytest.fixture
    def config_with_requirements(self):
        """Create a config with requirements."""
        return HanielConfig(
            install=InstallConfig(
                requirements={"python": ">=3.11", "node": ">=18"},
            ),
        )

    @patch("subprocess.run")
    def test_retry_requirement_not_found(self, mock_run, config_with_requirements):
        """Test retrying unknown requirement."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState

        mock_run.return_value = MagicMock(returncode=0, stdout="Python 3.12.0")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(
                config_with_requirements, config_dir, state
            )

            result = orchestrator.retry_step("requirements:unknown")

            assert result["success"] is False
            assert "Unknown requirement" in result["error"]

    @patch("subprocess.run")
    def test_retry_requirement_fails(self, mock_run, config_with_requirements):
        """Test retrying requirement that still fails."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState

        mock_run.side_effect = Exception("Python not found")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(
                config_with_requirements, config_dir, state
            )

            result = orchestrator.retry_step("requirements:python")

            assert result["success"] is False


class TestInteractiveInstallerSession:
    """Tests for InteractiveInstaller session handling."""

    @pytest.fixture
    def session_config(self):
        """Create a config for session testing."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "test-env": ConfigFileConfig(
                        path="./test/.env",
                        keys=[
                            ConfigKeyConfig(
                                key="SECRET",
                                prompt="Secret Value",
                                guide="Get from settings page",
                            ),
                        ],
                    ),
                },
            ),
        )

    def test_retry_step_delegates_to_orchestrator(self, session_config):
        """Test that retry_step delegates to orchestrator."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)

            # Config with directories for retry
            simple_config = HanielConfig(
                install=InstallConfig(
                    directories=["./runtime"],
                ),
            )
            installer = InteractiveInstaller(simple_config, config_dir, state)

            result = installer.retry_step("directories")

            # Should succeed
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_call_mcp_tool_removed_tools_return_error(self, session_config):
        """Test that removed write tools return error through MCP."""
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            installer = InteractiveInstaller(session_config, config_dir, state)

            for tool_name in [
                "haniel_retry_step",
                "haniel_set_config",
                "haniel_finalize_install",
            ]:
                result = await installer.call_mcp_tool(tool_name, {})
                result_data = json.loads(result)
                assert "error" in result_data


class TestMechanicalInstallerCloneRepos:
    """Tests for MechanicalInstaller clone repos."""

    @pytest.fixture
    def repo_config(self):
        """Create a config with repos."""
        return HanielConfig(
            repos={
                "test-repo": RepoConfig(
                    url="https://github.com/test/test.git",
                    branch="main",
                    path="./.projects/test",
                ),
            },
        )

    @patch("subprocess.run")
    def test_clone_repos_timeout(self, mock_run, repo_config):
        """Test clone repos timeout handling."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState
        import subprocess

        mock_run.side_effect = subprocess.TimeoutExpired("git", 300)

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(repo_config, config_dir, state)

            installer.clone_repos()

            # Should not complete repos step
            assert "repos" not in state.completed_steps
            assert any(s.step == "repos:test-repo" for s in state.failed_steps)

    @patch("subprocess.run")
    def test_clone_repos_error(self, mock_run, repo_config):
        """Test clone repos error handling."""
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        mock_run.return_value = MagicMock(returncode=1, stderr="Permission denied")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            installer = MechanicalInstaller(repo_config, config_dir, state)

            installer.clone_repos()

            # Should not complete repos step
            assert "repos" not in state.completed_steps


class TestFinalizerConfigGeneration:
    """Tests for Finalizer config generation."""

    @pytest.fixture
    def json_config(self):
        """Create a config with JSON output."""
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "json-config": ConfigFileConfig(
                        path="./config.json",
                        keys=[
                            ConfigKeyConfig(key="API_KEY", prompt="API Key"),
                            ConfigKeyConfig(key="DEBUG", default="false"),
                        ],
                    ),
                },
            ),
        )

    def test_generate_json_config(self, json_config):
        """Test generating JSON config file."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState, InstallPhase

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.FINALIZE)
            state.config_values["json-config"] = {
                "API_KEY": "secret-key",
                "DEBUG": "true",
            }
            finalizer = Finalizer(json_config, config_dir, state)

            finalizer.generate_config_files()

            config_file = config_dir / "config.json"
            assert config_file.exists()

            content = json.loads(config_file.read_text())
            assert content["API_KEY"] == "secret-key"
            assert content["DEBUG"] == "true"

    def test_check_all_configs_filled_no_configs(self):
        """Test check_all_configs_filled with no configs."""
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig()  # No install config

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            finalizer = Finalizer(config, config_dir, state)

            # Should return True - nothing to check
            assert finalizer.check_all_configs_filled() is True


class TestOrchestratorProperties:
    """Tests for orchestrator property accessors."""

    @pytest.fixture
    def simple_config(self):
        """Create a simple config."""
        return HanielConfig(
            install=InstallConfig(
                directories=["./runtime"],
            ),
        )

    def test_mechanical_property(self, simple_config):
        """Test mechanical property lazy initialization."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(simple_config, config_dir, state)

            mechanical = orchestrator.mechanical
            assert isinstance(mechanical, MechanicalInstaller)

            # Should return same instance
            assert orchestrator.mechanical is mechanical

    def test_interactive_property(self, simple_config):
        """Test interactive property lazy initialization."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(simple_config, config_dir, state)

            interactive = orchestrator.interactive
            assert isinstance(interactive, InteractiveInstaller)

            # Should return same instance
            assert orchestrator.interactive is interactive

    def test_finalizer_property(self, simple_config):
        """Test finalizer property lazy initialization."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState()
            orchestrator = InstallOrchestrator(simple_config, config_dir, state)

            finalizer = orchestrator.finalizer
            assert isinstance(finalizer, Finalizer)

            # Should return same instance
            assert orchestrator.finalizer is finalizer


class TestOrchestratorMechanicalPhaseErrors:
    """Tests for mechanical phase error handling."""

    @pytest.fixture
    def full_config(self):
        """Create a config with all mechanical steps."""
        return HanielConfig(
            install=InstallConfig(
                requirements={"python": ">=3.11"},
                directories=["./runtime"],
                environments={
                    "test-venv": EnvironmentConfig(
                        type="python-venv",
                        path="./runtime/venv",
                    ),
                },
                configs={
                    "static": ConfigFileConfig(
                        path="./config.json",
                        content='{"test": true}',
                    ),
                },
            ),
            repos={
                "test-repo": RepoConfig(
                    url="https://github.com/test/test.git",
                    branch="main",
                    path="./.projects/test",
                ),
            },
        )

    @patch("haniel.installer.mechanical.MechanicalInstaller.create_directories")
    @patch("subprocess.run")
    def test_mechanical_phase_directories_error(self, mock_run, mock_dirs, full_config):
        """Test mechanical phase when directories fail."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_run.return_value = MagicMock(returncode=0, stdout="Python 3.12.0")
        mock_dirs.side_effect = Exception("Permission denied")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(full_config, config_dir, state)

            # Should still complete but record failure
            result = orchestrator.run_mechanical_phase()

            # Phase continues despite error
            assert result is True
            assert any(s.step == "directories" for s in state.failed_steps)

    @patch("haniel.installer.mechanical.MechanicalInstaller.clone_repos")
    @patch("haniel.installer.mechanical.MechanicalInstaller.create_directories")
    @patch("subprocess.run")
    def test_mechanical_phase_repos_error(
        self, mock_run, mock_dirs, mock_repos, full_config
    ):
        """Test mechanical phase when repos fail."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_run.return_value = MagicMock(returncode=0, stdout="Python 3.12.0")
        mock_repos.side_effect = Exception("Clone failed")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(full_config, config_dir, state)

            result = orchestrator.run_mechanical_phase()

            assert result is True
            assert any(s.step == "repos" for s in state.failed_steps)

    @patch("haniel.installer.mechanical.MechanicalInstaller.create_environments")
    @patch("haniel.installer.mechanical.MechanicalInstaller.clone_repos")
    @patch("haniel.installer.mechanical.MechanicalInstaller.create_directories")
    @patch("subprocess.run")
    def test_mechanical_phase_environments_error(
        self, mock_run, mock_dirs, mock_repos, mock_envs, full_config
    ):
        """Test mechanical phase when environments fail."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_run.return_value = MagicMock(returncode=0, stdout="Python 3.12.0")
        mock_envs.side_effect = Exception("Venv creation failed")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(full_config, config_dir, state)

            result = orchestrator.run_mechanical_phase()

            assert result is True
            assert any(s.step == "environments" for s in state.failed_steps)

    @patch("haniel.installer.mechanical.MechanicalInstaller.create_static_configs")
    @patch("haniel.installer.mechanical.MechanicalInstaller.create_environments")
    @patch("haniel.installer.mechanical.MechanicalInstaller.clone_repos")
    @patch("haniel.installer.mechanical.MechanicalInstaller.create_directories")
    @patch("subprocess.run")
    def test_mechanical_phase_static_configs_error(
        self, mock_run, mock_dirs, mock_repos, mock_envs, mock_configs, full_config
    ):
        """Test mechanical phase when static configs fail."""
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState, InstallPhase

        mock_run.return_value = MagicMock(returncode=0, stdout="Python 3.12.0")
        mock_configs.side_effect = Exception("Write failed")

        with tempfile.TemporaryDirectory() as tmpdir:
            config_dir = Path(tmpdir)
            state = InstallState(phase=InstallPhase.MECHANICAL)
            orchestrator = InstallOrchestrator(full_config, config_dir, state)

            result = orchestrator.run_mechanical_phase()

            assert result is True
            assert any(s.step == "static-configs" for s in state.failed_steps)


class TestInstallMcpServerUnit:
    """Unit tests for InstallMcpServer."""

    def test_init(self):
        """Test InstallMcpServer initialization."""
        from haniel.installer.install_mcp_server import (
            InstallMcpServer,
            DEFAULT_INSTALL_MCP_PORT,
        )

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        assert server.installer is mock_installer
        assert server.port == DEFAULT_INSTALL_MCP_PORT
        assert server._server is None
        assert server._server_thread is None
        assert server._loop is None

    def test_init_custom_port(self):
        """Test InstallMcpServer initialization with custom port."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer, port=4000)

        assert server.port == 4000

    def test_list_tools(self):
        """Test list_tools delegates to installer."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        mock_installer.get_mcp_tools.return_value = [
            {"name": "tool1", "description": "Test tool"}
        ]

        server = InstallMcpServer(mock_installer)
        tools = server.list_tools()

        assert tools == [{"name": "tool1", "description": "Test tool"}]
        mock_installer.get_mcp_tools.assert_called_once()

    @pytest.mark.asyncio
    async def test_call_tool(self):
        """Test call_tool delegates to installer."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        mock_installer.call_mcp_tool = AsyncMock(return_value="result")

        server = InstallMcpServer(mock_installer)
        result = await server.call_tool("test_tool", {"arg": "value"})

        assert result == "result"
        mock_installer.call_mcp_tool.assert_called_once_with(
            "test_tool", {"arg": "value"}
        )

    def test_is_running_false_no_thread(self):
        """Test is_running returns False when no thread exists."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        assert server.is_running() is False

    def test_is_running_false_thread_dead(self):
        """Test is_running returns False when thread is not alive."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = False
        server._server_thread = mock_thread

        assert server.is_running() is False

    def test_is_running_true(self):
        """Test is_running returns True when thread is alive."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = True
        server._server_thread = mock_thread

        assert server.is_running() is True

    @pytest.mark.asyncio
    async def test_stop_no_server(self):
        """Test stop when no server exists."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        # Should not raise
        await server.stop()
        assert server._server is None

    @pytest.mark.asyncio
    async def test_stop_with_server(self):
        """Test stop sets should_exit on uvicorn server."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        mock_uvicorn_server = MagicMock()
        server._server = mock_uvicorn_server

        await server.stop()
        assert mock_uvicorn_server.should_exit is True

    def test_stop_background_no_event(self):
        """Test stop_background when no stop event exists."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        # Should not raise
        server.stop_background()

    def test_stop_background_thread_alive(self):
        """Test stop_background with alive thread."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        # Set up mocks
        mock_loop = MagicMock()
        mock_loop.is_closed.return_value = False
        mock_uvicorn_server = MagicMock()
        mock_thread = MagicMock()
        # First call (before join check) returns True, second call (after join) returns False
        mock_thread.is_alive.side_effect = [True, False]

        server._loop = mock_loop
        server._server = mock_uvicorn_server
        server._server_thread = mock_thread

        server.stop_background()

        mock_loop.call_soon_threadsafe.assert_called_once()
        mock_thread.join.assert_called_once_with(timeout=5.0)

    def test_stop_background_thread_timeout(self):
        """Test stop_background when thread doesn't stop cleanly."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        # Set up mocks - thread stays alive after join
        mock_loop = MagicMock()
        mock_loop.is_closed.return_value = False
        mock_uvicorn_server = MagicMock()
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = True  # Thread doesn't stop

        server._loop = mock_loop
        server._server = mock_uvicorn_server
        server._server_thread = mock_thread

        # Should log warning but not raise
        server.stop_background()

        mock_thread.join.assert_called_once_with(timeout=5.0)

    @pytest.mark.asyncio
    async def test_start_import_error(self):
        """Test start handles import error."""
        from haniel.installer.install_mcp_server import InstallMcpServer

        mock_installer = MagicMock()
        server = InstallMcpServer(mock_installer)

        with patch.dict("sys.modules", {"mcp.server": None}):
            with patch(
                "haniel.installer.install_mcp_server.asyncio.Event"
            ) as mock_event_class:
                mock_event = MagicMock()
                mock_event_class.return_value = mock_event

                # Import will fail when trying to use the module
                with pytest.raises(Exception):
                    await server.start()


class TestRepoHookTimeout:
    """Installer repo hooks follow the configured HooksConfig timeout."""

    def _installer(self, config, config_dir):
        from haniel.installer.mechanical import MechanicalInstaller
        from haniel.installer.state import InstallState

        return MechanicalInstaller(config, config_dir, InstallState())

    def test_repo_hook_defaults_to_model_timeout(self, tmp_path):
        from haniel.config import HooksConfig

        installer = self._installer(HanielConfig(), tmp_path)
        with patch(
            "haniel.installer.mechanical.subprocess.run",
            return_value=MagicMock(returncode=0),
        ) as run:
            installer._run_repo_hook("app", "post_pull", "echo ok", tmp_path)
        assert run.call_args.kwargs["timeout"] == HooksConfig().timeout

    @pytest.mark.parametrize("existing", [True, False])
    def test_repo_hook_uses_configured_timeout(self, tmp_path, existing):
        from haniel.config import HooksConfig

        repo_path = tmp_path / ".projects" / "app"
        if existing:
            repo_path.mkdir(parents=True)
            (repo_path / ".git").mkdir()
        config = HanielConfig(
            repos={
                "app": RepoConfig(
                    url="https://example.invalid/app.git",
                    path="./.projects/app",
                    hooks=HooksConfig(post_pull="echo hook", timeout=42),
                )
            }
        )
        installer = self._installer(config, tmp_path)
        with (
            patch(
                "haniel.installer.mechanical.subprocess.run",
                return_value=MagicMock(returncode=0, stdout="", stderr=""),
            ) as run,
            patch("haniel.installer.mechanical.detect_tool_paths", return_value=[]),
        ):
            installer.clone_repos()
        hook_calls = [
            call for call in run.call_args_list if call.args[0] == "echo hook"
        ]
        assert len(hook_calls) == 1
        assert hook_calls[0].kwargs["timeout"] == 42


@pytest.mark.asyncio
async def test_install_mcp_server_binds_loopback():
    from haniel.installer.install_mcp_server import InstallMcpServer

    server = InstallMcpServer(MagicMock())
    with patch("uvicorn.Config") as config, patch("uvicorn.Server") as uvicorn_server:
        uvicorn_server.return_value.serve = AsyncMock()
        await server.start()
    assert config.call_args.kwargs["host"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_interactive_session_uses_streamable_mcp_url(tmp_path: Path):
    from haniel.installer.interactive import InteractiveInstaller
    from haniel.installer.state import InstallState

    installer = InteractiveInstaller(HanielConfig(), tmp_path, InstallState())
    client = MagicMock()
    client.connect = AsyncMock()
    client.query = AsyncMock()
    client.disconnect = AsyncMock()
    installer._receive_structured_response = AsyncMock(
        return_value={"sufficient": True}
    )
    installer.finalize_install = MagicMock()
    with patch("claude_agent_sdk.ClaudeSDKClient", return_value=client) as factory:
        await installer._run_sdk_session()
    assert factory.call_args.kwargs["options"].mcp_servers["haniel"] == {
        "type": "http",
        "url": "http://localhost:3201/mcp/",
    }


def _self_update_config(config_dir: Path, **install_payload) -> HanielConfig:
    """Config with a self-update repo whose wrapper script exists on disk."""
    repo_dir = config_dir / ".projects" / "haniel"
    (repo_dir / "scripts").mkdir(parents=True)
    (repo_dir / "haniel-runner.sh").write_text("#!/usr/bin/env bash\n")
    (repo_dir / "scripts" / "haniel_atomic_release.py").write_text("")
    return HanielConfig.model_validate(
        {
            "repos": {
                "haniel": {
                    "url": "https://example.test/haniel.git",
                    "branch": "main",
                    "path": "./.projects/haniel",
                }
            },
            "services": {},
            "self": {"repo": "haniel"},
            "install": {
                "service": {"name": "haniel", "working_directory": "{root}"},
                **install_payload,
            },
        }
    )


@pytest.mark.skipif(sys.platform == "win32", reason="systemd units are Linux only")
class TestSystemdUnitSelfUpdate:
    """The Linux unit hands the process to the wrapper when self: is set."""

    @pytest.fixture(autouse=True)
    def _plain_user(self, monkeypatch):
        monkeypatch.delenv("SUDO_USER", raising=False)
        monkeypatch.setattr("haniel.installer.finalize.getpass.getuser", lambda: "dana")

    def test_unit_runs_wrapper_with_runner_conf_when_self_is_set(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = _self_update_config(tmp_path)
        unit = Finalizer(config, tmp_path, InstallState())._generate_systemd_unit(
            config.install.service
        )

        runner = tmp_path / ".projects" / "haniel" / "haniel-runner.sh"
        exec_start = [
            line for line in unit.splitlines() if line.startswith("ExecStart=")
        ]
        assert exec_start == [
            f"ExecStart=/bin/bash {runner} {tmp_path / 'haniel-runner.conf'}"
        ]
        assert "haniel run" not in unit

    def test_unit_runs_haniel_directly_without_self(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                service=ServiceDefinitionConfig(
                    name="haniel", working_directory="{root}"
                )
            )
        )
        with patch(
            "haniel.installer.finalize.shutil.which", return_value="/opt/bin/haniel"
        ):
            unit = Finalizer(config, tmp_path, InstallState())._generate_systemd_unit(
                config.install.service
            )

        assert "ExecStart=/opt/bin/haniel run haniel.yaml\n" in unit
        assert "haniel-runner.sh" not in unit

    def test_unit_names_the_user_who_ran_the_installer(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = _self_update_config(tmp_path)
        unit = Finalizer(config, tmp_path, InstallState())._generate_systemd_unit(
            config.install.service
        )

        assert "[Service]\nType=simple\nUser=dana\n" in unit

    def test_unit_names_the_sudo_invoker_when_run_as_root(self, tmp_path, monkeypatch):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        monkeypatch.setenv("SUDO_USER", "erin")
        monkeypatch.setattr("haniel.installer.finalize.os.geteuid", lambda: 0)
        config = _self_update_config(tmp_path)
        unit = Finalizer(config, tmp_path, InstallState())._generate_systemd_unit(
            config.install.service
        )

        assert "User=erin\n" in unit

    def test_linux_registration_writes_runner_conf_and_prints_systemctl_steps(
        self, tmp_path, caplog
    ):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = _self_update_config(tmp_path)
        finalizer = Finalizer(config, tmp_path, InstallState(), "haniel.yaml")
        written: dict[str, str] = {}

        def fake_write(self, content, *args, **kwargs):
            written[str(self)] = content

        with (
            caplog.at_level("INFO", logger="haniel.installer.finalize"),
            patch("haniel.installer.finalize.platform.system", return_value="Linux"),
            patch.object(Path, "write_text", autospec=True, side_effect=fake_write),
            patch("haniel.installer.finalize.subprocess.run") as run,
        ):
            finalizer.register_service()

        conf = (tmp_path / "haniel-runner.conf").read_text(encoding="utf-8")
        assert "HANIEL_REPO=./.projects/haniel" in conf
        assert "CONFIG=haniel.yaml" in conf
        unit = written["/etc/systemd/system/haniel.service"]
        assert "haniel-runner.sh" in unit and "User=dana" in unit
        assert [call.args[0] for call in run.call_args_list] == [
            ["systemctl", "daemon-reload"],
            ["systemctl", "enable", "haniel"],
        ]
        assert "systemctl daemon-reload" in caplog.text
        assert "systemctl enable" in caplog.text
        assert "systemctl start haniel" in caplog.text

    def test_linux_registration_without_self_writes_no_runner_conf(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                service=ServiceDefinitionConfig(
                    name="haniel", working_directory="{root}"
                )
            )
        )
        finalizer = Finalizer(config, tmp_path, InstallState())

        with (
            patch("haniel.installer.finalize.platform.system", return_value="Linux"),
            patch("haniel.installer.finalize.shutil.which", return_value="/bin/haniel"),
            patch.object(Path, "write_text", autospec=True),
            patch("haniel.installer.finalize.subprocess.run"),
        ):
            finalizer.register_service()

        assert not (tmp_path / "haniel-runner.conf").exists()

    def test_registration_refuses_when_wrapper_is_missing(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = _self_update_config(tmp_path)
        (tmp_path / ".projects" / "haniel" / "haniel-runner.sh").unlink()
        finalizer = Finalizer(config, tmp_path, InstallState())

        with (
            patch("haniel.installer.finalize.subprocess.run") as run,
            patch.object(Path, "write_text", autospec=True) as write,
            pytest.raises(FileNotFoundError, match="haniel-runner.sh"),
        ):
            finalizer._register_systemd_service(config.install.service)

        run.assert_not_called()
        write.assert_not_called()

    def test_missing_haniel_cli_message_recommends_the_git_install(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                service=ServiceDefinitionConfig(
                    name="haniel", working_directory="{root}"
                )
            )
        )
        finalizer = Finalizer(config, tmp_path, InstallState())

        with (
            patch("haniel.installer.finalize.shutil.which", return_value=None),
            pytest.raises(RuntimeError) as error,
        ):
            finalizer._register_systemd_service(config.install.service)

        assert "pip install git+https://github.com/eiaserinnys/haniel.git" in str(
            error.value
        )
        assert "pip install haniel)" not in str(error.value)


class TestBootstrapClaudeCode:
    """Claude Code is checked only when the interactive phase will run."""

    @patch("haniel.installer.orchestrator.find_tool", return_value=None)
    def test_bootstrap_without_claude_check_proceeds_without_claude(
        self, _find_tool, tmp_path
    ):
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallPhase, InstallState

        state = InstallState()
        orchestrator = InstallOrchestrator(HanielConfig(), tmp_path, state)

        assert orchestrator.run_bootstrap_phase(require_claude_code=False) is True
        assert state.phase == InstallPhase.MECHANICAL
        assert not state.is_step_complete("claude-code-check")

    @patch("haniel.installer.orchestrator.find_tool", return_value=None)
    def test_bootstrap_still_requires_claude_by_default(self, _find_tool, tmp_path):
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallState

        orchestrator = InstallOrchestrator(HanielConfig(), tmp_path, InstallState())

        assert orchestrator.run_bootstrap_phase() is False


_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32", reason="validate commands run through sh"
)


def _validated_key(command: str, **kwargs) -> ConfigKeyConfig:
    return ConfigKeyConfig.model_validate(
        {"key": "TOKEN", "validate": command, **kwargs}
    )


@_POSIX_ONLY
class TestValidateCmd:
    """The ``validate`` command of a config key runs against the chosen value."""

    def test_value_replaces_placeholder_and_exit_zero_passes(self, tmp_path):
        from haniel.installer.validation import run_validate_cmd

        key = _validated_key('test "{value}" = "good-token"')

        run_validate_cmd("app-env", key, "good-token", tmp_path)

    def test_key_without_validate_command_is_not_run(self, tmp_path):
        from haniel.installer.validation import run_validate_cmd

        run_validate_cmd("app-env", ConfigKeyConfig(key="TOKEN"), "anything", tmp_path)

    def test_nonzero_exit_names_key_command_and_last_output_lines(self, tmp_path):
        from haniel.installer.validation import (
            ConfigValueValidationError,
            run_validate_cmd,
        )

        key = _validated_key(
            "for i in 1 2 3 4 5 6 7 8; do echo line$i; done; echo oops >&2; exit 3"
        )

        with pytest.raises(ConfigValueValidationError) as error:
            run_validate_cmd("app-env", key, "secret-value", tmp_path)

        message = str(error.value)
        assert "app-env.TOKEN" in message
        assert "exit code 3" in message
        assert "for i in 1 2 3" in message  # command template
        assert "secret-value" not in message
        assert "oops" in message and "line8" in message
        assert "line1\n" not in message and "line3" not in message

    def test_timeout_is_a_failure_and_kills_the_children_it_started(
        self, tmp_path, monkeypatch
    ):
        from haniel.installer import validation

        monkeypatch.setattr(validation, "VALIDATE_TIMEOUT_SECONDS", 0.5)
        survivor_mark = tmp_path / "survivor"

        with pytest.raises(validation.ConfigValueValidationError, match="timed out"):
            validation.run_validate_cmd(
                "app-env",
                _validated_key(f"(sleep 1.5; touch {survivor_mark}) & wait"),
                "v",
                tmp_path,
            )

        time.sleep(2.5)
        assert not survivor_mark.exists()

    def test_command_runs_in_config_dir(self, tmp_path):
        from haniel.installer.validation import run_validate_cmd

        (tmp_path / "marker").write_text("x")
        run_validate_cmd("app-env", _validated_key("test -f marker"), "v", tmp_path)

    def test_interactive_set_config_rejects_value_and_keeps_state_clean(self, tmp_path):
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                configs={
                    "app-env": ConfigFileConfig(
                        path="./.env",
                        keys=[_validated_key('test "{value}" = ok')],
                    )
                }
            )
        )
        state = InstallState()
        installer = InteractiveInstaller(config, tmp_path, state)

        rejected = installer.set_config("app-env", "TOKEN", "bad")
        accepted = installer.set_config("app-env", "TOKEN", "ok")

        assert rejected["success"] is False
        assert rejected["validation_failed"] is True
        assert "app-env.TOKEN" in rejected["error"]
        assert accepted == {"success": True, "config": "app-env", "key": "TOKEN"}
        assert state.config_values == {"app-env": {"TOKEN": "ok"}}

    def test_apply_to_set_reports_rejected_values_for_reasking(self, tmp_path):
        from haniel.installer.interactive import InteractiveInstaller
        from haniel.installer.state import InstallState

        config = HanielConfig(
            install=InstallConfig(
                configs={
                    "app-env": ConfigFileConfig(
                        path="./.env",
                        keys=[_validated_key("exit 1"), ConfigKeyConfig(key="PLAIN")],
                    )
                }
            )
        )
        state = InstallState()
        installer = InteractiveInstaller(config, tmp_path, state)

        rejected = installer._apply_to_set(
            [
                {"config": "app-env", "key": "TOKEN", "value": "x"},
                {"config": "app-env", "key": "PLAIN", "value": "y"},
            ]
        )

        assert len(rejected) == 1 and "app-env.TOKEN" in rejected[0]
        assert state.config_values == {"app-env": {"PLAIN": "y"}}

    def _default_config(self, validate: str) -> HanielConfig:
        return HanielConfig(
            install=InstallConfig(
                configs={
                    "app-env": ConfigFileConfig(
                        path="./out/.env",
                        keys=[_validated_key(validate, default="from-default")],
                    )
                }
            )
        )

    def test_finalize_validates_default_values_and_writes_nothing_on_failure(
        self, tmp_path
    ):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState
        from haniel.installer.validation import ConfigValueValidationError

        finalizer = Finalizer(self._default_config("exit 1"), tmp_path, InstallState())

        with pytest.raises(ConfigValueValidationError, match="app-env.TOKEN"):
            finalizer.generate_config_files()

        assert not (tmp_path / "out").exists()

    def test_finalize_writes_default_that_passes_validation(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState

        config = self._default_config('test "{value}" = from-default')
        Finalizer(config, tmp_path, InstallState()).generate_config_files()

        assert (tmp_path / "out" / ".env").read_text() == "TOKEN=from-default\n"

    def test_finalize_validates_values_that_are_already_in_state(self, tmp_path):
        from haniel.installer.finalize import Finalizer
        from haniel.installer.state import InstallState
        from haniel.installer.validation import ConfigValueValidationError

        state = InstallState()
        state.set_config_value("app-env", "TOKEN", "chosen")
        finalizer = Finalizer(
            self._default_config('test "{value}" = chosen'), tmp_path, state
        )
        finalizer.generate_config_files()
        assert (tmp_path / "out" / ".env").read_text() == "TOKEN=chosen\n"

        state.set_config_value("app-env", "TOKEN", "other")
        with pytest.raises(ConfigValueValidationError, match="app-env.TOKEN"):
            finalizer.generate_config_files()

    def test_orchestrator_stops_finalization_and_records_the_failure(self, tmp_path):
        from haniel.installer.orchestrator import InstallOrchestrator
        from haniel.installer.state import InstallPhase, InstallState
        from haniel.installer.validation import ConfigValueValidationError

        state = InstallState(phase=InstallPhase.FINALIZE)
        orchestrator = InstallOrchestrator(
            self._default_config("echo rejected; exit 1"), tmp_path, state
        )

        with pytest.raises(ConfigValueValidationError, match="rejected"):
            orchestrator.run_finalize_phase()

        assert state.phase == InstallPhase.FINALIZE
        assert [step.step for step in state.failed_steps] == ["config-generation"]
