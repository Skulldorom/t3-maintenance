"""Private state, atomic reports, locking and warning cooldowns."""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from pathlib import Path

from . import config
from .util import (
    MaintenanceError,
    assert_no_symlink_ancestors,
    atomic_write_json,
    ensure_private_dir,
    iso,
    load_json,
    utcnow,
)


def report_path(kind: str) -> Path:
    if kind not in {"audit", "cleanup"}:
        raise MaintenanceError(f"unknown report kind: {kind}")
    return config.state_dir() / "reports" / f"{kind}.json"


def write_report(kind: str, payload: dict) -> Path:
    target = report_path(kind)
    ensure_private_dir(target.parent)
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
    assert_no_symlink_ancestors(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise MaintenanceError(f"refusing symlinked lock file: {target}")
    handle = None
    try:
        handle = open(target, "a+", encoding="utf-8")
        os.chmod(target, 0o600)
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if not timeout else 0)
        fcntl.flock(handle, flags)
    except BlockingIOError:
        close_lock(handle)
        raise MaintenanceError("another maintenance run holds the lock")
    except OSError as exc:
        raise MaintenanceError(f"could not acquire maintenance lock: {exc}")
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    os.fsync(handle.fileno())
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
        except MaintenanceError:
            pass
        return True
    return False


def record_warning_state(payload: dict) -> None:
    path = config.state_dir() / "warnings.json"
    ensure_private_dir(path.parent)
    atomic_write_json(path, payload, mode=0o600)
