"""Shared service lifecycle operations for MCP and REST adapters."""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, TYPE_CHECKING

from .child_env import sanitized_child_env
from .deployment_command_runner import CommandSpec, _command_timeout_message
from .safety_redaction import sensitive_values

from ..config.io import backup_config, read_config, restore_config, write_config
from ..config.model import HanielConfig, HooksConfig, RepoConfig, ServiceConfig
from ..config.input_checks import entry_input_errors
from ..config.validators import validate_config
from .git import clone_repo

if TYPE_CHECKING:
    from .runner import ServiceRunner

logger = logging.getLogger(__name__)

CONFIG_WRITE_LOCK = threading.RLock()

SELF_RESTART_NOTICE = (
    "This restarts the Haniel process itself, so every service on this node "
    "stops for a moment (services declared overlap or adopt are excluded)."
)


class PullOutcome(str, Enum):
    """What ``ServiceRunner.trigger_pull`` actually did."""

    PULLED = "pulled"
    NO_CHANGES = "no changes"
    ALREADY_PULLING = "already pulling"
    SELF_UPDATE_REQUESTED = "self-update requested"


@contextmanager
def config_write_transaction(runner: "ServiceRunner"):
    """Serialize disk config bytes and the resident snapshot in one order."""

    with CONFIG_WRITE_LOCK:
        yield


def _require_config_path(runner: "ServiceRunner") -> Path:
    config_path = getattr(runner, "config_path", None)
    if not config_path:
        raise RuntimeError("config_path is not set")
    return Path(config_path)


WriteErrorWrapper = Callable[[Exception], Exception]


class RepoInUseError(ValueError):
    def __init__(self, repo: str, services: list[str]):
        super().__init__(f"Cannot delete repo '{repo}': used by services {services}")
        self.services = services


def _commit_config(
    config_path: Path,
    config: HanielConfig,
    runner: "ServiceRunner",
    *,
    wrap_write_error: WriteErrorWrapper | None = None,
) -> None:
    backup_config(config_path)
    try:
        write_config(config_path, config)
    except Exception as write_error:
        restore_config(config_path)
        if wrap_write_error is not None:
            raise wrap_write_error(write_error) from write_error
        raise
    runner.reload_config()


def _validate_or_raise(config: HanielConfig) -> None:
    errors = validate_config(config)
    if errors:
        raise ValueError(str(errors[0]))


def _checked_entry(model: type[Any], section: str, name: str, raw: Any) -> Any:
    """Validate one service or repo entry and refuse unknown keys and bad values.

    Only the entry being written is checked; old problems elsewhere in the
    file do not block the save.
    """
    entry = model.model_validate(raw)
    errors = entry_input_errors(f"{section}.{name}", raw, model, entry)
    if errors:
        raise ValueError("; ".join(error.message for error in errors))
    return entry


def _repo_path(config_dir: Path, repo_config: RepoConfig) -> Path:
    return config_dir / repo_config.path


def _with_default_repo_path(repo_name: str, repo_config: RepoConfig) -> RepoConfig:
    if repo_config.path.strip():
        return repo_config
    return repo_config.model_copy(update={"path": f"./{repo_name}"})


def _remove_created_clone(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _ensure_repo_clone(repo_name: str, repo_config: RepoConfig, path: Path) -> str:
    if path.exists():
        if (path / ".git").is_dir():
            logger.info("Repository %s already exists at %s", repo_name, path)
            return "existing"
        raise ValueError(f"Repository path exists but is not a git repo: {path}")

    logger.info("Cloning repository %s from %s to %s", repo_name, repo_config.url, path)
    clone_repo(
        url=repo_config.url,
        branch=repo_config.branch,
        path=path,
    )
    return "created"


def _run_shell_hook(
    name: str,
    hook_name: str,
    command: str,
    cwd: Path,
    root: Path,
    *,
    timeout: int | None = None,
) -> None:
    command = command.replace("{root}", str(root))
    limit = HooksConfig().timeout if timeout is None else timeout
    if os.name == "nt":
        config_prefix = str(root).replace("\\", "/") + "/"
        command = re.sub(r"(?<![.\w])\./", config_prefix, command)

    shell_operators = re.search(r"&&|\|\||[;|]", command)
    if os.name == "nt" or shell_operators:
        run_cmd: str | list[str] = command
        shell = True
    else:
        run_cmd = shlex.split(command)
        shell = False

    try:
        subprocess.run(
            run_cmd,
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=limit,
            shell=shell,
            env=sanitized_child_env(),
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"{hook_name} hook failed for {name}: {e.stderr.strip()}"
        ) from e
    except subprocess.TimeoutExpired as e:
        detail = _command_timeout_message(
            CommandSpec(name="lifecycle-hook", command=command),
            e,
            sensitive_values(os.environ),
            timeout_seconds=limit,
        )
        logger.error("%s hook for %s timed out: %s", hook_name, name, detail)
        raise RuntimeError(
            f"{hook_name} hook timed out for {name} after {limit}s: {detail}"
        ) from e


def _maybe_run_repo_post_pull(
    repo_name: str,
    repo_config: RepoConfig,
    repo_path: Path,
    config_dir: Path,
) -> bool:
    if not repo_config.hooks or not repo_config.hooks.post_pull:
        return False
    _run_shell_hook(
        repo_name,
        "post_pull",
        repo_config.hooks.post_pull,
        repo_path,
        config_dir,
        timeout=repo_config.hooks.timeout,
    )
    return True


def _stop_if_running(runner: "ServiceRunner", service: str) -> bool:
    if not runner.process_manager.is_running(service):
        return False
    if not runner.process_manager.stop_service(service):
        raise RuntimeError(f"Failed to stop service: {service}")
    runner._cancel_pending_restart(service)
    return True


def _start_enabled_service(runner: "ServiceRunner", service: str) -> bool:
    if service not in runner._snapshot_config_state().enabled_services:
        return False
    if not runner._start_service(service):
        raise RuntimeError(f"Failed to start service: {service}")
    return True


def _resolve_repo_for_registration(
    config: HanielConfig,
    service: ServiceConfig,
    repo: str | None,
    repo_config: dict[str, Any] | None,
) -> tuple[ServiceConfig, str | None, RepoConfig | None]:
    repo_name = repo or service.repo
    if not repo_name:
        return service, None, None

    if service.repo and service.repo != repo_name:
        raise ValueError(
            f"service_config.repo ({service.repo}) does not match repo ({repo_name})"
        )
    if not service.repo:
        service = service.model_copy(update={"repo": repo_name})

    supplied_repo = (
        _checked_entry(RepoConfig, "repos", repo_name, repo_config)
        if repo_config
        else None
    )
    if repo_name in config.repos:
        existing = config.repos[repo_name]
        if not existing.path.strip():
            replacement_path = (
                supplied_repo.path
                if supplied_repo is not None and supplied_repo.path.strip()
                else f"./{repo_name}"
            )
            existing = existing.model_copy(update={"path": replacement_path})
            config.repos[repo_name] = existing
        return service, repo_name, config.repos[repo_name]

    if supplied_repo is None:
        raise ValueError(f"Repo not found: {repo_name}")

    supplied_repo = _with_default_repo_path(repo_name, supplied_repo)
    config.repos[repo_name] = supplied_repo
    return service, repo_name, supplied_repo


def register_service(
    runner: "ServiceRunner",
    *,
    name: str,
    service_config: dict[str, Any],
    repo: str | None = None,
    repo_config: dict[str, Any] | None = None,
    start: bool = True,
) -> dict[str, Any]:
    """Add config, ensure source checkout, run initial hooks, and start service."""
    if not name:
        raise ValueError("Service name is required")

    config_path = _require_config_path(runner)
    created_clone_path: Path | None = None
    repo_post_pull = False

    with config_write_transaction(runner):
        config = read_config(config_path)
        if name in config.services:
            raise ValueError(f"Service already exists: {name}")

        service = _checked_entry(ServiceConfig, "services", name, service_config)
        service, repo_name, resolved_repo = _resolve_repo_for_registration(
            config,
            service,
            repo,
            repo_config,
        )
        config.services[name] = service
        _validate_or_raise(config)

        clone_status = "skipped"
        repo_path_value = None
        if resolved_repo is not None:
            repo_path = _repo_path(runner.config_dir, resolved_repo)
            repo_path_value = resolved_repo.path
            repo_path_preexisted = repo_path.exists()
            try:
                clone_status = _ensure_repo_clone(
                    repo_name or "",
                    resolved_repo,
                    repo_path,
                )
                if clone_status == "created":
                    created_clone_path = repo_path
                repo_post_pull = _maybe_run_repo_post_pull(
                    repo_name or "",
                    resolved_repo,
                    repo_path,
                    runner.config_dir,
                )
            except Exception:
                if not repo_path_preexisted and repo_path.exists():
                    _remove_created_clone(repo_path)
                raise

        try:
            _commit_config(config_path, config, runner)
        except Exception:
            if created_clone_path is not None:
                _remove_created_clone(created_clone_path)
            raise

    service_post_pull = False
    if service.hooks and service.hooks.post_pull:
        if not runner.execute_hook(name, "post_pull"):
            raise RuntimeError(f"post_pull hook failed for service: {name}")
        service_post_pull = True

    started = False
    if start and service.enabled:
        started = _start_enabled_service(runner, name)

    return {
        "ok": True,
        "service": name,
        "repo": repo_name,
        "repo_path": repo_path_value,
        "clone": clone_status,
        "repo_post_pull": "executed" if repo_post_pull else "skipped",
        "post_pull": "executed" if service_post_pull else "skipped",
        "started": started,
    }


def register_repo(
    runner: "ServiceRunner",
    *,
    name: str,
    repo_config: dict[str, Any],
) -> dict[str, Any]:
    """Add a repo definition to config and reload runner state."""
    if not name:
        raise ValueError("Repo name is required")

    config_path = _require_config_path(runner)
    with config_write_transaction(runner):
        config = read_config(config_path)
        if name in config.repos:
            raise ValueError(f"Repo already exists: {name}")

        config.repos[name] = _checked_entry(RepoConfig, "repos", name, repo_config)
        _validate_or_raise(config)
        _commit_config(config_path, config, runner)

    return {"ok": True, "repo": name}


def _apply_config_change(
    runner: "ServiceRunner",
    change: Callable[[HanielConfig], None],
    wrap_write_error: WriteErrorWrapper | None,
) -> None:
    config_path = runner.config_path
    with config_write_transaction(runner):
        config = read_config(config_path)
        change(config)
        _validate_or_raise(config)
        _commit_config(config_path, config, runner, wrap_write_error=wrap_write_error)


def _put_config_entry(
    runner: "ServiceRunner",
    entries: Callable[[HanielConfig], dict[str, Any]],
    label: str,
    name: str,
    value: ServiceConfig | RepoConfig,
    *,
    must_exist: bool,
    wrap_write_error: WriteErrorWrapper | None,
) -> None:
    def change(config: HanielConfig) -> None:
        section = entries(config)
        if must_exist and name not in section:
            raise KeyError(f"{label} not found: {name}")
        if not must_exist and name in section:
            raise ValueError(f"{label} already exists: {name}")
        section[name] = value

    _apply_config_change(runner, change, wrap_write_error)


def update_service_config(
    runner: "ServiceRunner",
    name: str,
    service_config: Any,
    *,
    wrap_write_error: WriteErrorWrapper | None = None,
) -> None:
    """Replace an existing service definition and reload runner state."""
    _put_config_entry(
        runner,
        lambda config: config.services,
        "Service",
        name,
        _checked_entry(ServiceConfig, "services", name, service_config),
        must_exist=True,
        wrap_write_error=wrap_write_error,
    )


def create_service_config(
    runner: "ServiceRunner",
    name: str,
    service_config: Any,
    *,
    wrap_write_error: WriteErrorWrapper | None = None,
) -> None:
    """Add a service definition without cloning or starting anything."""
    _put_config_entry(
        runner,
        lambda config: config.services,
        "Service",
        name,
        _checked_entry(ServiceConfig, "services", name, service_config),
        must_exist=False,
        wrap_write_error=wrap_write_error,
    )


def update_repo_config(
    runner: "ServiceRunner",
    name: str,
    repo_config: Any,
    *,
    wrap_write_error: WriteErrorWrapper | None = None,
) -> None:
    """Replace an existing repo definition and reload runner state."""
    _put_config_entry(
        runner,
        lambda config: config.repos,
        "Repo",
        name,
        _checked_entry(RepoConfig, "repos", name, repo_config),
        must_exist=True,
        wrap_write_error=wrap_write_error,
    )


def create_repo_config(
    runner: "ServiceRunner",
    name: str,
    repo_config: Any,
    *,
    wrap_write_error: WriteErrorWrapper | None = None,
) -> None:
    """Add a repo definition, validating its shape before the name check."""
    _put_config_entry(
        runner,
        lambda config: config.repos,
        "Repo",
        name,
        _checked_entry(RepoConfig, "repos", name, repo_config),
        must_exist=False,
        wrap_write_error=wrap_write_error,
    )


def delete_repo_config(
    runner: "ServiceRunner",
    name: str,
    *,
    wrap_write_error: WriteErrorWrapper | None = None,
) -> None:
    """Delete a repo definition that no service references."""

    def change(config: HanielConfig) -> None:
        if name not in config.repos:
            raise KeyError(f"Repo not found: {name}")
        using = [svc for svc, cfg in config.services.items() if cfg.repo == name]
        if using:
            raise RepoInUseError(name, using)
        del config.repos[name]

    _apply_config_change(runner, change, wrap_write_error)


def reload_service_definition(runner: "ServiceRunner", service: str) -> dict[str, Any]:
    """Reload one service definition from disk and restart only that service."""
    if not service:
        raise ValueError("Service name is required")

    config_path = _require_config_path(runner)
    # The service lock must come before CONFIG_WRITE_LOCK: a deployment takes
    # its service locks first and may bind config inside the execution section.
    # The writer lock serializes file identity. The resident lock is acquired
    # only by snapshot/CAS helpers and is never retained across restart I/O.
    with runner.service_locks.hold(service), config_write_transaction(runner):
        resident = runner._snapshot_config_state()
        disk_config = read_config(config_path)
        if service not in disk_config.services:
            raise KeyError(f"Service not found: {service}")
        _validate_or_raise(disk_config)

        new_service = disk_config.services[service]
        if new_service.repo and new_service.repo not in resident.repo_identity:
            raise ValueError(
                f"Service '{service}' references repo '{new_service.repo}', "
                "but that repo is not loaded; run full reload or register_service"
            )

        candidate = resident.config.model_copy(deep=True)
        candidate.services[service] = new_service
        runner._replace_config_snapshot(candidate, resident.generation)

        stopped = _stop_if_running(runner, service)
        restarted = False
        if new_service.enabled:
            restarted = _start_enabled_service(runner, service)

    return {
        "ok": True,
        "service": service,
        "enabled": new_service.enabled,
        "stopped": stopped,
        "restarted": restarted,
        "dependents_policy": "dependents_not_restarted",
    }


def disable_service(runner: "ServiceRunner", service: str) -> dict[str, Any]:
    """Persistently disable a service and stop it if it is running."""
    if not service:
        raise ValueError("Service name is required")

    config_path = _require_config_path(runner)
    with runner.service_locks.hold(service), config_write_transaction(runner):
        config = read_config(config_path)
        if service not in config.services:
            raise KeyError(f"Service not found: {service}")

        config.services[service] = config.services[service].model_copy(
            update={"enabled": False}
        )
        _validate_or_raise(config)
        stopped = _stop_if_running(runner, service)
        _commit_config(config_path, config, runner)

    return {
        "ok": True,
        "service": service,
        "enabled": False,
        "stopped": stopped,
    }


def _reset_circuit_unless_running(runner: "ServiceRunner", service: str) -> bool:
    """A running service has no open circuit; resetting would mark it stopped."""
    if runner.process_manager.is_running(service):
        return False
    runner.health_manager.reset_circuit(service)
    return True


def enable_service(runner: "ServiceRunner", service: str) -> dict[str, Any]:
    """Undo ``disable_service``: persist enabled, reset the circuit, start it."""
    if not service:
        raise ValueError("Service name is required")

    config_path = _require_config_path(runner)
    with runner.service_locks.hold(service), config_write_transaction(runner):
        config = read_config(config_path)
        if service not in config.services:
            raise KeyError(f"Service not found: {service}")

        was_enabled = config.services[service].enabled
        if not was_enabled:
            config.services[service] = config.services[service].model_copy(
                update={"enabled": True}
            )
            _validate_or_raise(config)
            _commit_config(config_path, config, runner)

        circuit_reset = _reset_circuit_unless_running(runner, service)
        started = False
        if not runner.process_manager.is_running(service):
            started = _start_enabled_service(runner, service)

    return {
        "ok": True,
        "service": service,
        "enabled": True,
        "was_enabled": was_enabled,
        "circuit_reset": circuit_reset,
        "started": started,
    }


def reset_service_circuit(runner: "ServiceRunner", service: str) -> dict[str, Any]:
    """Reset only the circuit breaker of a configured service."""
    if not service:
        raise ValueError("Service name is required")
    if service not in runner._snapshot_config_state().config.services:
        raise KeyError(f"Service not found: {service}")
    with runner.service_locks.hold(service):
        circuit_reset = _reset_circuit_unless_running(runner, service)
    return {"ok": True, "service": service, "circuit_reset": circuit_reset}


def pull_outcome_message(label: str, outcome: PullOutcome) -> str:
    """One line saying what a pull request actually did."""
    if outcome == PullOutcome.PULLED:
        return f"{label}: pulled; affected services restarted"
    if outcome == PullOutcome.NO_CHANGES:
        return f"{label}: no changes to pull"
    if outcome == PullOutcome.ALREADY_PULLING:
        return f"{label}: already pulling; this request was ignored"
    if outcome == PullOutcome.SELF_UPDATE_REQUESTED:
        return f"{label}: self-update requested. {SELF_RESTART_NOTICE}"
    raise ValueError(f"Unexpected pull outcome for {label!r}: {outcome!r}")


def _purge_allowed(config_dir: Path, path: Path) -> None:
    resolved = path.resolve()
    root = config_dir.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise ValueError(f"Refusing to purge path outside config_dir: {path}")


def delete_service_config(
    runner: "ServiceRunner",
    service: str,
    *,
    purge: bool = False,
) -> dict[str, Any]:
    """Delete a service config after graceful stop, optionally purging its repo dir."""
    if not service:
        raise ValueError("Service name is required")

    config_path = _require_config_path(runner)
    purge_path: Path | None = None

    with runner.service_locks.hold(service), config_write_transaction(runner):
        config = read_config(config_path)
        if service not in config.services:
            raise KeyError(f"Service not found: {service}")

        dependents = [
            name
            for name, svc in config.services.items()
            if name != service and service in svc.after
        ]
        if dependents:
            raise ValueError(
                f"Cannot delete service '{service}': referenced by {dependents}"
            )

        target = config.services[service]

        if purge and target.repo:
            shared = [
                name
                for name, svc in config.services.items()
                if name != service and svc.repo == target.repo
            ]
            if shared:
                raise ValueError(
                    f"Cannot purge repo '{target.repo}': still used by services {shared}"
                )
            repo_config = config.repos.get(target.repo)
            if repo_config is not None:
                purge_path = _repo_path(runner.config_dir, repo_config)
                _purge_allowed(runner.config_dir, purge_path)

        stopped = _stop_if_running(runner, service)
        del config.services[service]
        _validate_or_raise(config)
        _commit_config(config_path, config, runner)

    purged = False
    if purge_path is not None and purge_path.exists():
        shutil.rmtree(purge_path)
        purged = True

    return {
        "ok": True,
        "service": service,
        "stopped": stopped,
        "purged": purged,
        "purge_path": str(purge_path) if purge_path is not None else None,
    }
