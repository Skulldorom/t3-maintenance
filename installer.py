#!/usr/bin/env python3
"""Idempotent installer, upgrader, rollback and uninstaller."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))

from t3maintenance import (  # noqa: E402
    __version__,  # noqa: E402
    config,
    provenance,
    reporting,
    resources,
)
from t3maintenance.util import (  # noqa: E402
    MaintenanceError,
    assert_no_symlink_ancestors,
    atomic_write_json,
    atomic_write_text,
    ensure_private_dir,
    iso,
    load_json,
    utcnow,
)

EVENTS_UNIT = "t3-maintenance-events.service"
MANAGED_UNITS = ("t3-maintenance.service", "t3-maintenance.timer", EVENTS_UNIT)

MANAGED_FILES = (
    "t3-maintenance.py",
    "installer.py",
    "install.sh",
    "uninstall.sh",
    "rollback.sh",
    "README.md",
    "LICENSE",
    "config.example.json",
)
MANAGED_DIRS = ("t3maintenance",)
MAX_BACKUPS = 5


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def install_base() -> Path:
    return _env_path("T3_MAINT_BASE", Path("/opt/t3-maintenance"))


def install_bin() -> Path:
    return _env_path("T3_MAINT_BIN", Path("/usr/local/bin"))


def install_systemd() -> Path:
    return _env_path("T3_MAINT_SYSTEMD_DIR", Path("/etc/systemd/system"))


def systemctl() -> str:
    return os.environ.get("T3_MAINT_SYSTEMCTL", "systemctl")


def python_binary() -> str:
    return os.environ.get("T3_MAINT_PYTHON", sys.executable or "/usr/bin/python3")


def interval(cfg: dict | None = None) -> str:
    override = os.environ.get("T3_MAINT_INTERVAL")
    if override is not None:
        value = override
    elif cfg is not None:
        minutes = int(cfg.get("maintenance_interval_minutes", 5))
        if not 1 <= minutes <= 1440:
            raise MaintenanceError(
                "maintenance_interval_minutes must be an integer from 1 to 1440"
            )
        value = f"{minutes}min"
    else:
        value = "5min"
    if not re.fullmatch(r"[1-9][0-9]*(s|min|h)", value):
        raise MaintenanceError("T3_MAINT_INTERVAL must look like 5min, 300s or 1h")
    return value


def require_root() -> None:
    if os.geteuid() == 0:
        return
    if os.environ.get("T3_MAINT_ALLOW_NONROOT") == "1":
        return
    raise MaintenanceError("installation must run as root")


def _safe_rmtree(path: Path) -> None:
    path = Path(path)
    if not path.exists():
        return
    if path.is_symlink():
        raise MaintenanceError(f"refusing to remove symlinked path: {path}")
    resolved = path.resolve()
    forbidden = {
        Path("/"),
        Path("/opt"),
        Path("/usr"),
        Path("/etc"),
        Path("/var"),
        Path("/root"),
        Path.home(),
    }
    protected_roots = {
        config.project_root().resolve(),
        config.scratch_root().resolve(),
        Path("/var/lib/docker"),
        Path("/var/lib/containerd"),
    }
    if resolved in forbidden or any(
        resolved == root or root in resolved.parents for root in protected_roots
    ):
        raise MaintenanceError(f"refusing to remove protected path: {resolved}")
    shutil.rmtree(resolved)


def validate_destination(base: Path) -> Path:
    base = Path(base)
    assert_no_symlink_ancestors(base)
    resolved = base.resolve()
    protected = {
        Path("/"),
        Path("/opt"),
        Path("/usr"),
        Path("/etc"),
        Path("/var"),
        Path("/root"),
        Path.home(),
    }
    protected_roots = {
        config.project_root().resolve(),
        config.scratch_root().resolve(),
        Path("/var/lib/docker"),
        Path("/var/lib/containerd"),
    }
    if resolved in protected or any(
        resolved == root or root in resolved.parents for root in protected_roots
    ):
        raise MaintenanceError(f"refusing protected installation base: {resolved}")
    if len(resolved.parts) < 3:
        raise MaintenanceError(f"installation base is too shallow: {resolved}")
    return resolved


def _run_systemctl(*args, check=False):
    command = [systemctl(), *args]
    try:
        proc = subprocess.run(command, text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        if check:
            raise MaintenanceError(f"{' '.join(command)} failed: {exc}")
        return None
    if check and proc.returncode != 0:
        raise MaintenanceError(
            f"{' '.join(command)} failed: {(proc.stderr or proc.stdout).strip()}"
        )
    return proc


def _unit_state(name: str) -> tuple[bool, bool]:
    active_proc = _run_systemctl("is-active", name)
    enabled_proc = _run_systemctl("is-enabled", name)
    active = bool(active_proc and active_proc.stdout.strip() == "active")
    enabled = bool(enabled_proc and enabled_proc.stdout.strip() == "enabled")
    return active, enabled


def _stop_units() -> None:
    _run_systemctl("stop", "t3-maintenance.timer")
    _run_systemctl("stop", "t3-maintenance.service")
    _run_systemctl("stop", EVENTS_UNIT)
    timer_active, _ = _unit_state("t3-maintenance.timer")
    service_active, _ = _unit_state("t3-maintenance.service")
    collector_active, _ = _unit_state(EVENTS_UNIT)
    if timer_active or service_active or collector_active:
        raise MaintenanceError(
            "could not verify that the maintenance timer and service stopped"
        )


def _start_units() -> None:
    _run_systemctl("daemon-reload", check=True)
    _run_systemctl("enable", "--now", "t3-maintenance.timer", check=True)
    timer_active, timer_enabled = _unit_state("t3-maintenance.timer")
    if not timer_active or not timer_enabled:
        raise MaintenanceError(
            "maintenance timer did not become active and enabled after install"
        )


def _restore_service_state(active: bool, enabled: bool) -> None:
    """Best-effort restore of the pre-install unit activation state."""
    _run_systemctl("stop", "t3-maintenance.timer")
    _run_systemctl("stop", "t3-maintenance.service")
    _run_systemctl("stop", EVENTS_UNIT)
    _run_systemctl("daemon-reload")
    if enabled:
        _run_systemctl("enable", "t3-maintenance.timer", check=True)
    else:
        _run_systemctl("disable", "t3-maintenance.timer", check=True)
    if active:
        _run_systemctl("start", "t3-maintenance.timer", check=True)
    now_active, now_enabled = _unit_state("t3-maintenance.timer")
    if now_active != active or now_enabled != enabled:
        raise MaintenanceError(
            "could not restore the previous maintenance timer state "
            f"(wanted active={active} enabled={enabled}, "
            f"got active={now_active} enabled={now_enabled})"
        )


def _health_check(base: Path, bin_dir: Path, expected: str | None = None) -> None:
    command = [python_binary(), str(base / "t3-maintenance.py"), "version"]
    try:
        proc = subprocess.run(command, text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MaintenanceError(f"installed maintenance entrypoint failed: {exc}")
    if proc.returncode != 0:
        raise MaintenanceError(
            "installed maintenance entrypoint is not healthy: "
            + (proc.stderr or proc.stdout).strip()
        )
    if expected is not None and proc.stdout.strip() != expected:
        raise MaintenanceError(
            f"installed version {proc.stdout.strip()!r} does not match {expected!r}"
        )
    launcher = bin_dir / "t3-maintenance"
    if expected is not None and (not launcher.exists() or launcher.is_symlink()):
        raise MaintenanceError(f"installed launcher is missing or unsafe: {launcher}")


def _check_safe_removal(target: Path) -> None:
    target = Path(target)
    if not target.exists() and not target.is_symlink():
        return
    assert_no_symlink_ancestors(target)
    if target.is_symlink():
        raise MaintenanceError(f"refusing to remove symlinked path: {target}")


def _safe_unlink(target: Path) -> None:
    """Remove a managed file without following a symlinked leaf or ancestor."""
    target = Path(target)
    _check_safe_removal(target)
    if not target.exists():
        return
    target.unlink()


def _verify_launcher_removal(base: Path) -> Path | None:
    launcher = install_bin() / "t3-maintenance"
    if not launcher.exists():
        return None
    if launcher.is_symlink():
        raise MaintenanceError(f"refusing to remove symlinked launcher: {launcher}")
    assert_no_symlink_ancestors(launcher)
    try:
        launcher_text = launcher.read_text(encoding="utf-8")
    except OSError as exc:
        raise MaintenanceError(f"could not verify launcher {launcher}: {exc}")
    if str(base / "t3-maintenance.py") not in launcher_text:
        raise MaintenanceError(
            f"refusing to remove launcher that does not reference {base}"
        )
    return launcher


def _copy_file(source: Path, target: Path, mode: int) -> None:
    data = source.read_bytes()
    assert_no_symlink_ancestors(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _copy_tree(source: Path, target: Path) -> None:
    if target.exists():
        if target.is_symlink():
            raise MaintenanceError(f"refusing symlinked managed directory: {target}")
        shutil.rmtree(target)
    shutil.copytree(source, target, symlinks=True)


def _backup(base: Path, preserve: Path | None = None) -> Path | None:
    if not base.exists():
        return None
    meaningful = [
        child
        for child in base.iterdir()
        if child.name not in {"backups", "maintenance.lock"}
    ]
    if not meaningful:
        return None
    backups = base / "backups"
    backups = ensure_private_dir(backups)
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    destination = backups / f"{stamp}-preinstall"
    suffix = 1
    while destination.exists():
        destination = backups / f"{stamp}-preinstall-{suffix}"
        suffix += 1
    staging = Path(tempfile.mkdtemp(prefix=".backup-", dir=backups))
    try:
        os.chmod(staging, 0o700)
        files = staging / "files"
        files.mkdir(mode=0o700)
        for child in base.iterdir():
            if child.name in {"backups", "maintenance.lock"}:
                continue
            target = files / child.name
            if child.is_symlink():
                target.symlink_to(os.readlink(child))
            elif child.is_dir():
                shutil.copytree(child, target, symlinks=True)
            else:
                shutil.copy2(child, target)
        systemd_dir = install_systemd()
        units = staging / "systemd"
        units.mkdir(mode=0o700)
        for name in MANAGED_UNITS:
            unit = systemd_dir / name
            if unit.exists():
                shutil.copy2(unit, units / name)
        launcher = install_bin() / "t3-maintenance"
        bin_dir = staging / "bin"
        bin_dir.mkdir(mode=0o700)
        if launcher.exists():
            shutil.copy2(launcher, bin_dir / "t3-maintenance", follow_symlinks=False)
        manifest = {
            "schema": 1,
            "created_at": iso(),
            "version": _installed_version(files),
            "source": str(SOURCE),
            "base": str(base),
            "systemd_dir": str(systemd_dir),
            "bin": str(install_bin()),
            "service_state": dict(
                zip(("active", "enabled"), _unit_state("t3-maintenance.timer"))
            ),
        }
        atomic_write_json(staging / "manifest.json", manifest, mode=0o600)
        staging.rename(destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    _prune_backups(backups, destination, preserve)
    return destination


def _prune_backups(backups: Path, keep: Path, preserve: Path | None = None) -> None:
    entries = sorted(
        (
            entry
            for entry in backups.iterdir()
            if entry.is_dir()
            and not entry.name.startswith(".")
            and entry != keep
            and entry != preserve
        ),
        key=lambda entry: entry.name,
    )
    protected = 1 + (1 if preserve is not None and preserve.exists() else 0)
    while len(entries) + protected > MAX_BACKUPS:
        _safe_rmtree(entries.pop(0))


def _installed_version(files: Path) -> str:
    package = files / "t3maintenance" / "__init__.py"
    try:
        text = package.read_text(encoding="utf-8")
    except OSError:
        return "unknown"
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else "unknown"


def _default_config() -> dict:
    raw = load_json(SOURCE / "config.example.json")
    cfg, _notes = config.validate_config(raw)
    return cfg


def _prepare_config(base: Path) -> tuple[dict, list[str], bool]:
    target = base / "config.json"
    if not target.exists():
        cfg = _default_config()
        atomic_write_json(target, cfg, mode=0o600)
        return cfg, ["created config.json from conservative example"], True
    raw = load_json(target)
    cfg, notes = config.validate_config(raw)
    atomic_write_json(target, cfg, mode=0o600)
    return cfg, notes, False


def _launcher() -> str:
    return f'#!/bin/sh\nexec "{python_binary()}" "{install_base() / "t3-maintenance.py"}" "$@"\n'


def _service_units(cfg: dict | None = None) -> tuple[str, str]:
    timer_interval = interval(cfg)
    limits = "".join(
        f"{name}={value}\n"
        for name, value in resources.unit_limits(cfg or _default_config())
    )
    service = f"""[Unit]
Description=T3 Code resource lifecycle maintenance

[Service]
Type=oneshot
RuntimeDirectory=t3-maintenance
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
ExecStart={install_bin() / "t3-maintenance"} monitor
Nice=10
IOSchedulingClass=idle
{limits}TimeoutStartSec=45min
TimeoutStopSec=2min
StandardOutput=journal
StandardError=journal
"""
    timer = f"""[Unit]
Description=Run T3 Code resource lifecycle maintenance every {timer_interval}
Wants={EVENTS_UNIT}

[Timer]
OnBootSec=5min
OnUnitActiveSec={timer_interval}
Unit=t3-maintenance.service

[Install]
WantedBy=timers.target
"""
    return service, timer


def _is_managed_wrapper(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return provenance.WRAPPER_MARKER.encode() in head


def _install_agent_wrappers(base: Path, cfg: dict | None) -> None:
    agent_bin = base / "agent-bin"
    assert_no_symlink_ancestors(agent_bin.parent)
    if agent_bin.exists() or agent_bin.is_symlink():
        if agent_bin.is_symlink() or not agent_bin.is_dir():
            raise MaintenanceError(
                f"refusing symlinked or non-directory wrapper path: {agent_bin}"
            )
    else:
        agent_bin.mkdir(mode=0o755)
    prefix = (cfg or {}).get("ownership", {}).get("label_prefix") or "io.t3code"
    for name, text in provenance.wrapper_scripts(prefix, base).items():
        target = agent_bin / name
        if target.is_symlink():
            raise MaintenanceError(f"refusing symlinked wrapper target: {target}")
        if target.exists() and not _is_managed_wrapper(target):
            raise MaintenanceError(
                f"refusing to overwrite unrecognized file in agent-bin: {target}"
            )
        atomic_write_text(target, text, mode=0o755)


def _remove_agent_wrappers(agent_bin: Path, *, remove_empty_dir: bool = True) -> None:
    """Remove only maintenance-owned wrapper files from agent-bin."""
    if agent_bin.is_symlink() or not agent_bin.is_dir():
        return
    for name in provenance.wrapper_scripts().keys():
        target = agent_bin / name
        if _is_managed_wrapper(target):
            target.unlink()
    if remove_empty_dir:
        try:
            agent_bin.rmdir()
        except OSError:
            pass


def _restore_agent_bin(destination: Path, backup_source: Path) -> None:
    """Restore agent-bin without deleting unrelated or post-backup user files."""
    if destination.exists() and (destination.is_symlink() or not destination.is_dir()):
        raise MaintenanceError(
            f"refusing to overwrite unrecognized path during rollback: {destination}"
        )
    if destination.is_dir():
        _remove_agent_wrappers(destination, remove_empty_dir=False)
    if backup_source.is_symlink() or not backup_source.is_dir():
        if destination.exists():
            try:
                destination.rmdir()
            except OSError as exc:
                raise MaintenanceError(
                    f"refusing to overwrite non-empty agent-bin during rollback: {destination}"
                ) from exc
        if backup_source.is_symlink():
            destination.symlink_to(os.readlink(backup_source))
        elif backup_source.is_dir():
            shutil.copytree(backup_source, destination, symlinks=True)
        else:
            shutil.copy2(backup_source, destination)
        return
    destination.mkdir(mode=0o755, parents=True, exist_ok=True)

    def merge(source_dir: Path, target_dir: Path) -> None:
        for child in source_dir.iterdir():
            target = target_dir / child.name
            if child.is_symlink():
                if target.is_symlink() and os.readlink(target) == os.readlink(child):
                    continue
                if target.exists() or target.is_symlink():
                    raise MaintenanceError(
                        f"refusing to overwrite unrecognized path during rollback: {target}"
                    )
                target.symlink_to(os.readlink(child))
            elif child.is_dir():
                if target.exists():
                    if target.is_symlink() or not target.is_dir():
                        raise MaintenanceError(
                            f"refusing to overwrite unrecognized path during rollback: {target}"
                        )
                else:
                    target.mkdir(mode=0o755)
                merge(child, target)
            else:
                if target.exists() or target.is_symlink():
                    if (
                        target.is_file()
                        and not target.is_symlink()
                        and target.read_bytes() == child.read_bytes()
                    ):
                        continue
                    raise MaintenanceError(
                        f"refusing to overwrite unrecognized path during rollback: {target}"
                    )
                shutil.copy2(child, target)

    merge(backup_source, destination)


def _install_files(
    base: Path, systemd_dir: Path, bin_dir: Path, cfg: dict | None = None
) -> None:
    mode_map = {
        "t3-maintenance.py": 0o755,
        "installer.py": 0o755,
        "install.sh": 0o755,
        "uninstall.sh": 0o755,
        "rollback.sh": 0o755,
        "README.md": 0o644,
        "LICENSE": 0o644,
        "config.example.json": 0o644,
    }
    for name in MANAGED_FILES:
        _copy_file(SOURCE / name, base / name, mode_map[name])
    for name in MANAGED_DIRS:
        staging = base / f".{name}.new"
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(SOURCE / name, staging, symlinks=True)
        target = base / name
        if target.exists():
            if target.is_symlink():
                raise MaintenanceError(
                    f"refusing symlinked package directory: {target}"
                )
            shutil.rmtree(target)
        staging.rename(target)
    _install_agent_wrappers(base, cfg)
    service, timer = _service_units(cfg)
    atomic_write_text(systemd_dir / "t3-maintenance.service", service, mode=0o644)
    atomic_write_text(systemd_dir / "t3-maintenance.timer", timer, mode=0o644)
    collector = f"""[Unit]
Description=Collect Docker event history for T3 Maintenance
PartOf=t3-maintenance.timer

[Service]
ExecStart={install_bin() / "t3-maintenance"} collect-docker-events
Restart=on-failure
RestartSec=5s
"""
    atomic_write_text(systemd_dir / EVENTS_UNIT, collector, mode=0o644)
    atomic_write_text(bin_dir / "t3-maintenance", _launcher(), mode=0o755)
    reporting.ensure_state_ready()


def _source_git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(SOURCE), "rev-parse", "HEAD"],
            text=True,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _remove_fresh_service_artifacts(base: Path) -> None:
    _run_systemctl("disable", "--now", "t3-maintenance.timer")
    _run_systemctl("stop", "t3-maintenance.service")
    _run_systemctl("stop", EVENTS_UNIT)
    for unit in MANAGED_UNITS:
        _safe_unlink(install_systemd() / unit)
    launcher = install_bin() / "t3-maintenance"
    if launcher.exists() and not launcher.is_symlink():
        try:
            text = launcher.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if str(base / "t3-maintenance.py") in text:
            _safe_unlink(launcher)
    _run_systemctl("daemon-reload")


def install() -> dict:
    require_root()
    interval()
    base = validate_destination(install_base())
    systemd_dir = install_systemd()
    bin_dir = install_bin()
    if SOURCE == base:
        raise MaintenanceError(
            "run installation from a trusted checkout, not from the installed directory"
        )
    for name in MANAGED_FILES:
        if not (SOURCE / name).is_file():
            raise MaintenanceError(f"trusted checkout is missing {name}")
    handle = None
    backup = None
    cfg = None
    notes = []
    created = False
    failed_fresh = False
    base.mkdir(parents=True, exist_ok=True, mode=0o755)
    was_empty = not any(base.iterdir())
    previous_active, previous_enabled = _unit_state("t3-maintenance.timer")
    handle = reporting.acquire_lock(base / "maintenance.lock")
    try:
        backup = _backup(base)
        try:
            _stop_units()
            cfg, notes, created = _prepare_config(base)
            _install_files(base, systemd_dir, bin_dir, cfg)
            manifest = {
                "schema": 1,
                "version": __version__,
                "installed_at": iso(),
                "source": str(SOURCE),
                "source_commit": _source_git_commit(),
                "interval": interval(cfg),
                "host_mode": cfg["host_mode"],
                "config_created": created,
                "migration_notes": notes,
                "previous_service_state": {
                    "active": previous_active,
                    "enabled": previous_enabled,
                },
            }
            atomic_write_json(base / "installed.json", manifest, mode=0o600)
            _start_units()
            _health_check(base, bin_dir)
        except Exception as exc:
            restore_error = None
            service_error = None
            try:
                if backup is not None:
                    _restore_backup(base, backup)
                elif was_empty:
                    failed_fresh = True
                    _remove_fresh_service_artifacts(base)
                    _remove_managed_artifacts(base)
            except Exception as restore_exc:  # noqa: BLE001 - report every failure
                restore_error = restore_exc
            try:
                _restore_service_state(previous_active, previous_enabled)
            except MaintenanceError as service_exc:
                service_error = service_exc
            details = f"installation failed: {exc}"
            if restore_error is not None:
                details += f"; automatic file restore failed: {restore_error}"
            if service_error is not None:
                details += f"; automatic service restore failed: {service_error}"
            if backup is not None:
                details += (
                    f"; prior files are preserved at {backup}; after resolving "
                    f"the failure run {base / 'rollback.sh'} --backup {backup.name}"
                )
            if restore_error is not None or service_error is not None:
                raise MaintenanceError(details)
            raise
        return {
            "result": "installed",
            "version": __version__,
            "base": str(base),
            "backup": str(backup) if backup else None,
            "config_created": created,
            "migration_notes": notes,
            "interval": interval(cfg),
            "host_mode": cfg["host_mode"],
            "automatic_cleanup": cfg["automatic_cleanup"],
            "lifecycle_dry_run": cfg["lifecycle_dry_run"],
            "automatic_stages": cfg["automatic_stages"],
            "attribution_wrappers": provenance.wrapper_paths(
                cfg["ownership"]["label_prefix"], base
            ),
            "previous_service_state": {
                "active": previous_active,
                "enabled": previous_enabled,
            },
        }
    finally:
        if handle is not None:
            reporting.close_lock(handle)
        if failed_fresh:
            try:
                (base / "maintenance.lock").unlink()
            except OSError:
                pass
            try:
                base.rmdir()
            except OSError:
                pass


def _remove_managed_artifacts(base: Path) -> None:
    _remove_agent_wrappers(base / "agent-bin")
    for name in (
        *MANAGED_FILES,
        *MANAGED_DIRS,
        "installed.json",
        "config.json",
    ):
        target = base / name
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
    state = base / "state"
    if state.exists() and not state.is_symlink():
        shutil.rmtree(state)


def _restore_backup(base: Path, backup: Path) -> None:
    files = backup / "files"
    if not files.is_dir():
        raise MaintenanceError(f"backup is incomplete: {backup}")
    backup_names = {child.name for child in files.iterdir()}
    managed_names = (
        set(MANAGED_FILES)
        | set(MANAGED_DIRS)
        | {
            "installed.json",
            "config.json",
            "state",
            f".{MANAGED_DIRS[0]}.new",
        }
    )
    for child in list(base.iterdir()):
        if child.name in {"backups", "maintenance.lock"}:
            continue
        if child.name == "agent-bin" and not child.is_symlink() and child.is_dir():
            # Merge/remove maintenance wrappers later; never delete unrelated
            # user files that may have been added to agent-bin after backup.
            continue
        if child.name not in backup_names and child.name not in managed_names:
            continue
        if child.is_symlink():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    if "agent-bin" not in backup_names:
        _remove_agent_wrappers(base / "agent-bin")
    for child in files.iterdir():
        target = base / child.name
        if child.name == "agent-bin":
            _restore_agent_bin(target, child)
            continue
        if target.exists() or target.is_symlink():
            raise MaintenanceError(
                f"refusing to overwrite unrecognized path during rollback: {target}"
            )
        if child.is_symlink():
            target.symlink_to(os.readlink(child))
        elif child.is_dir():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target)
    units = backup / "systemd"
    backup_units = (
        {entry.name for entry in units.iterdir()} if units.is_dir() else set()
    )
    if units.is_dir():
        for unit in units.iterdir():
            _copy_file(unit, install_systemd() / unit.name, 0o644)
    for name in MANAGED_UNITS:
        if name in backup_units:
            continue
        _safe_unlink(install_systemd() / name)
    launcher = backup / "bin" / "t3-maintenance"
    restored_launcher = False
    if launcher.exists():
        _copy_file(launcher, install_bin() / "t3-maintenance", 0o755)
        restored_launcher = True
    if not restored_launcher:
        target = install_bin() / "t3-maintenance"
        if target.exists() and not target.is_symlink():
            try:
                text = target.read_text(encoding="utf-8")
            except OSError:
                text = ""
            if str(base / "t3-maintenance.py") in text:
                _safe_unlink(target)
    _run_systemctl("daemon-reload")


def _latest_backup(base: Path) -> Path:
    backups = base / "backups"
    if not backups.is_dir():
        raise MaintenanceError(f"no backups found under {backups}")
    entries = sorted(
        (
            entry
            for entry in backups.iterdir()
            if entry.is_dir() and not entry.name.startswith(".")
        ),
        key=lambda entry: entry.name,
    )
    if not entries:
        raise MaintenanceError(f"no backups found under {backups}")
    return entries[-1]


def _remove_installation(base: Path) -> list[str]:
    """Remove known maintenance artifacts but leave unrecognized files."""
    _remove_agent_wrappers(base / "agent-bin")
    for name in (
        *MANAGED_FILES,
        *MANAGED_DIRS,
        "installed.json",
        "config.json",
        "state",
        "backups",
        "maintenance.lock",
        f".{MANAGED_DIRS[0]}.new",
        "__pycache__",
    ):
        target = base / name
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            _safe_rmtree(target)
        elif target.exists():
            target.unlink()
    try:
        base.rmdir()
    except OSError:
        return sorted(child.name for child in base.iterdir())
    return []


def rollback(backup_id: str | None = None) -> dict:
    require_root()
    base = validate_destination(install_base())
    if backup_id:
        if (
            not backup_id
            or backup_id.startswith(".")
            or "/" in backup_id
            or "\\" in backup_id
            or backup_id != Path(backup_id).name
        ):
            raise MaintenanceError("backup id must be a single directory name")
        backup = base / "backups" / backup_id
        if backup.parent.resolve() != (base / "backups").resolve():
            raise MaintenanceError("backup id escapes the backup directory")
    else:
        backup = _latest_backup(base)
    if backup.is_symlink() or not backup.is_dir():
        raise MaintenanceError(f"invalid backup: {backup}")
    handle = reporting.acquire_lock(base / "maintenance.lock")
    try:
        previous_active, previous_enabled = _unit_state("t3-maintenance.timer")
        safety_backup = _backup(base, preserve=backup)
        manifest = load_json(backup / "manifest.json", missing_ok=True) or {}
        files_dir = backup / "files"
        prior_installed = files_dir.is_dir() and any(files_dir.iterdir())
        recorded = manifest.get("service_state") if isinstance(manifest, dict) else None
        if prior_installed:
            target_active = bool(
                recorded.get("active", previous_active)
                if isinstance(recorded, dict)
                else previous_active
            )
            target_enabled = bool(
                recorded.get("enabled", previous_enabled)
                if isinstance(recorded, dict)
                else previous_enabled
            )
        else:
            target_active = False
            target_enabled = False
        try:
            _stop_units()
            _restore_backup(base, backup)
            _restore_service_state(target_active, target_enabled)
            if prior_installed and (base / "t3-maintenance.py").exists():
                _health_check(base, install_bin())
        except Exception as exc:
            service_error = None
            try:
                _restore_service_state(previous_active, previous_enabled)
            except MaintenanceError as service_exc:
                service_error = service_exc
            details = f"rollback failed: {exc}"
            if service_error is not None:
                details += f"; service restore also failed: {service_error}"
            details += (
                f"; the requested backup is still at {backup} and the safety "
                f"backup is at {safety_backup}; retry with "
                f"{base / 'rollback.sh'} --backup {backup.name}"
            )
            raise MaintenanceError(details)
        return {
            "result": "rolled-back",
            "backup": str(backup),
            "safety_backup": str(safety_backup) if safety_backup else None,
            "version": _installed_version(base) if prior_installed else "not-installed",
            "service_state": {
                "active": target_active,
                "enabled": target_enabled,
            },
        }
    finally:
        reporting.close_lock(handle)


def uninstall() -> dict:
    require_root()
    base = validate_destination(install_base())
    if not base.exists():
        return {"result": "not-installed", "base": str(base)}
    if base.is_symlink():
        raise MaintenanceError(f"refusing symlinked installation base: {base}")
    handle = reporting.acquire_lock(base / "maintenance.lock")
    try:
        units = [install_systemd() / unit for unit in MANAGED_UNITS]
        for target in units:
            _check_safe_removal(target)
        launcher = _verify_launcher_removal(base)
        _run_systemctl("disable", "--now", "t3-maintenance.timer")
        _run_systemctl("stop", "t3-maintenance.service")
        _run_systemctl("stop", EVENTS_UNIT)
        for target in units:
            _safe_unlink(target)
        if launcher is not None:
            _safe_unlink(launcher)
        _run_systemctl("daemon-reload")
        _run_systemctl("reset-failed", "t3-maintenance.service")
    finally:
        reporting.close_lock(handle)
    leftover = _remove_installation(base)
    result = {"result": "uninstalled", "base": str(base)}
    if leftover:
        result["leftover"] = leftover
        result["note"] = "unrecognized files were left untouched"
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="t3-maintenance-installer")
    parser.add_argument(
        "action", choices=["install", "rollback", "uninstall", "validate"]
    )
    parser.add_argument("--backup", help="backup id for rollback")
    args = parser.parse_args(argv)
    try:
        if args.action == "install":
            result = install()
        elif args.action == "rollback":
            result = rollback(args.backup)
        elif args.action == "uninstall":
            result = uninstall()
        else:
            cfg, notes = config.load_config_with_notes()
            result = {"result": "valid", "config": cfg, "migration_notes": notes}
    except MaintenanceError as exc:
        print(f"t3-maintenance-installer: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
