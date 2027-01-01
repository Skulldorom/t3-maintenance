"""Private state, atomic reports, locking and warning cooldowns."""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path

from . import config, telemetry
from .util import (
    MaintenanceError,
    assert_no_symlink_ancestors,
    atomic_write_json,
    ensure_private_dir,
    is_within,
    iso,
    load_json,
    utcnow,
)


def report_path(kind: str) -> Path:
    if kind not in {"audit", "cleanup", "lifecycle"}:
        raise MaintenanceError(f"unknown report kind: {kind}")
    return config.state_dir() / "reports" / f"{kind}.json"


def write_report(kind: str, payload: dict) -> Path:
    target = report_path(kind)
    ensure_private_dir(target.parent)
    # Two fixed files, at most 4 MiB each. Keep the outcome and counters even
    # when individual resource details exceed the on-disk budget.
    if len(json.dumps(payload, indent=2, sort_keys=True).encode()) >= 4 * 1024**2:
        essentials = (
            "generated_at",
            "result",
            "command_result",
            "recovery_result",
            "disk_before",
            "disk_after",
            "reclaimed_kib",
            "target_reached",
            "available_delta_by_filesystem_kib",
        )
        payload = {
            **{key: payload[key] for key in essentials if key in payload},
            "details_truncated": True,
            "counts": {
                key: len(payload.get(key) or [])
                for key in (
                    "actions",
                    "planned",
                    "executed",
                    "failed",
                    "skipped",
                    "failures",
                )
            },
            "failures": [
                str(error)[:512] for error in payload.get("failures", [])[:16]
            ],
        }
    atomic_write_json(target, payload, mode=0o600)
    return target


def read_report(kind: str) -> dict | None:
    return load_json(report_path(kind), missing_ok=True)


def registry_path() -> Path:
    return config.state_dir() / "ownership.json"


def ensure_state_ready() -> None:
    ensure_private_dir(config.state_dir())
    report_dir = config.state_dir() / "reports"
    ensure_private_dir(report_dir)


def acquire_lock(path: Path | None = None, timeout: bool = False):
    target = Path(path) if path else config.lock_path()
    if not (
        is_within(target, config.base_dir()) or is_within(target, config.state_dir())
    ):
        raise MaintenanceError(
            f"refusing maintenance lock outside the private installation root: {target}"
        )
    assert_no_symlink_ancestors(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise MaintenanceError(f"refusing symlinked lock file: {target}")
    handle = None
    try:
        fd = os.open(target, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        handle = os.fdopen(fd, "r+", encoding="utf-8")
        os.fchmod(fd, 0o600)
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if not timeout else 0)
        fcntl.flock(handle, flags)
    except BlockingIOError:
        close_lock(handle)
        raise MaintenanceError("another maintenance run holds the lock")
    except OSError as exc:
        close_lock(handle)
        raise MaintenanceError(f"could not acquire maintenance lock: {exc}")
    # The open file description owns the lock. Do not allocate a data block
    # just to write a PID before the recovery sweep can run.
    return handle


def close_lock(handle) -> None:
    if handle is not None:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


@contextmanager
def maintenance_lock():
    handle = acquire_lock()
    try:
        yield
    finally:
        close_lock(handle)


def critical_warning_due(cfg: dict) -> bool:
    path = config.state_dir() / "alerts.json"
    now = utcnow()
    try:
        state = load_json(path, missing_ok=True) or {}
    except MaintenanceError:
        state = {}
    last = state.get("last_critical_at") if isinstance(state, dict) else None
    from .util import parse_timestamp

    parsed = parse_timestamp(last)
    cooldown = int(cfg["critical_cooldown_minutes"]) * 60
    if parsed is None or (now - parsed).total_seconds() >= cooldown:
        try:
            ensure_private_dir(path.parent)
            atomic_write_json(path, {"last_critical_at": iso(now)}, mode=0o600)
        except (MaintenanceError, OSError) as exc:
            print(
                f"t3-maintenance: could not persist critical cooldown: {exc}",
                file=__import__("sys").stderr,
            )
        return True
    return False


def record_warning_state(payload: dict) -> None:
    path = config.state_dir() / "warnings.json"
    ensure_private_dir(path.parent)
    atomic_write_json(path, payload, mode=0o600)


def maintenance_state_path() -> Path:
    return config.state_dir() / "maintenance.json"


def read_maintenance_state() -> dict:
    try:
        state = load_json(maintenance_state_path(), missing_ok=True)
    except MaintenanceError as exc:
        return {"ok": False, "error": str(exc)}
    if state is None:
        return {"ok": True, "last_attempt": None, "last_success": None}
    if not isinstance(state, dict) or any(
        state.get(key) is not None and not isinstance(state[key], dict)
        for key in ("last_attempt", "last_success")
    ):
        return {"ok": False, "error": "maintenance state is malformed"}
    return state


def record_maintenance_result(payload: dict, *, successful: bool | None = None) -> None:
    """Persist last-attempt and last-successful maintenance timestamps."""
    try:
        ensure_private_dir(config.state_dir())
        existing = read_maintenance_state()
        now = iso(utcnow())
        if not existing.get("ok", True):
            raise MaintenanceError(existing["error"])
        record = {
            "schema": 1,
            "last_attempt": {
                "at": now,
                "result": payload.get("result"),
                "command_result": payload.get("command_result"),
                "recovery_result": payload.get("recovery_result"),
                "reclaimed_kib": payload.get("reclaimed_kib", 0),
                "host_mode": payload.get("host_mode"),
                "invocation": payload.get("invocation"),
            },
        }
        if existing.get("last_success"):
            record["last_success"] = existing["last_success"]
        is_success = successful
        if is_success is None:
            is_success = (
                payload.get("recovery_result") == "target-met"
                and payload.get("result") == "ok"
                and not payload.get("failures")
            )
        if is_success:
            record["last_success"] = {
                "at": now,
                "result": payload.get("result"),
                "recovery_result": payload.get("recovery_result"),
                "reclaimed_kib": payload.get("reclaimed_kib", 0),
                "host_mode": payload.get("host_mode"),
            }
        atomic_write_json(maintenance_state_path(), record, mode=0o600)
    except (MaintenanceError, OSError) as exc:
        payload.setdefault("reporting_errors", []).append(
            f"could not persist maintenance result: {exc}"
        )


def service_health() -> dict:
    """Read systemd timer/service health without mutating unit state."""
    import os
    import shutil

    systemctl = os.environ.get("T3_MAINT_SYSTEMCTL") or shutil.which("systemctl")
    result = {
        "available": bool(systemctl),
        "systemctl": systemctl,
        "timer_unit": "t3-maintenance.timer",
        "service_unit": "t3-maintenance.service",
        "timer_active": None,
        "timer_enabled": None,
        "service_active": None,
        "errors": [],
    }
    if not systemctl:
        result["errors"].append("systemctl not available")
        return result
    from .util import failure, run

    for key, args in (
        ("timer_active", ["is-active", "t3-maintenance.timer"]),
        ("timer_enabled", ["is-enabled", "t3-maintenance.timer"]),
        ("service_active", ["is-active", "t3-maintenance.service"]),
    ):
        try:
            proc = run([systemctl, *args], timeout=15)
        except Exception as exc:  # noqa: BLE001 - health reporting never fails status
            result["errors"].append(f"{key}: {exc}")
            continue
        value = (proc.stdout or proc.stderr or "").strip().splitlines()
        result[key] = value[-1].strip() if value else None
        if proc.returncode not in (0, 3):  # systemd is-active returns 3 when inactive
            result["errors"].append(f"{key}: {failure(proc)}")
    result["scheduler_healthy"] = result.get("timer_active") == "active" and result.get(
        "timer_enabled"
    ) in {"enabled", "static"}
    try:
        monitor = telemetry.load_state()
        heartbeat = monitor.get("heartbeat_at")
        state = read_maintenance_state()
        recovery = state.get("last_success") or {}
        result.update(
            heartbeat_at=heartbeat,
            execution=monitor.get("execution"),
            last_sweep_execution=(monitor.get("attempt") or {}).get("execution"),
            recovery=monitor.get("recovery"),
            pressure_unresolved=monitor.get("recovery_pending"),
            automatic_policy=monitor.get("policy"),
            allocation=monitor.get("allocation"),
            aggregate_budgets=monitor.get("budgets"),
            last_recovery=recovery
            if recovery.get("recovery_result") == "target-met"
            else None,
            stalled=(
                int(utcnow().timestamp()) - heartbeat > 15 * 60
                if type(heartbeat) is int
                else None
            ),
        )
        if not state.get("ok", True):
            result["errors"].append(state["error"])
    except (MaintenanceError, OSError, ValueError) as exc:
        result["errors"].append(f"monitor health unavailable: {exc}")
    result["healthy"] = (
        result["scheduler_healthy"]
        and result["service_active"] != "failed"
        and result.get("execution") not in {"failed", "blocked", "measurement-failed"}
        and result.get("last_sweep_execution") not in {"failed", "in-progress"}
        and result.get("stalled") is False
        and not result["errors"]
    )
    return result
