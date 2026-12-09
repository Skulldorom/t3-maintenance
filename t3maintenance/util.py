"""Shared filesystem, JSON and process helpers."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TERMINAL_RUN_STATES = {
    "cancelled",
    "canceled",
    "completed",
    "failed",
    "interrupted",
    "stopped",
}


class MaintenanceError(RuntimeError):
    """An operation cannot safely continue."""


def run(args, timeout: int = 60, env=None):
    """Run a command without a shell, converting failures into results."""
    try:
        return subprocess.run(
            list(args),
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "command timed out")
    except (OSError, ValueError) as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def failure(proc, limit: int = 600) -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    return text[-limit:] if text else f"exit {proc.returncode}"


def human_kib(kib: float) -> str:
    value = float(kib)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "KiB" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return (
        (value or utcnow()).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    )


def parse_timestamp(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.startswith("0001-01-01"):
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Docker emits nanosecond precision; datetime accepts at most microseconds.
    if "." in text:
        head, tail = text.split(".", 1)
        zone = ""
        for marker in ("+", "-"):
            index = tail.find(marker)
            if index > 0:
                zone = tail[index:]
                tail = tail[:index]
                break
        text = head + "." + (tail[:6].ljust(6, "0")) + zone
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def age_hours(created, now: datetime | None = None) -> float | None:
    parsed = parse_timestamp(created)
    if parsed is None:
        return None
    return max(0.0, ((now or utcnow()) - parsed).total_seconds() / 3600.0)


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def load_json(path: Path, *, missing_ok: bool = False):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if missing_ok:
            return None
        raise MaintenanceError(f"file not found: {path}")
    except (OSError, UnicodeDecodeError) as exc:
        raise MaintenanceError(f"could not read {path}: {exc}")
    try:
        return json.loads(text, object_pairs_hook=_unique_json_object)
    except ValueError as exc:
        raise MaintenanceError(f"invalid JSON in {path}: {exc}")


def ensure_private_dir(path: Path) -> Path:
    path = Path(path)
    if path.is_symlink():
        raise MaintenanceError(f"refusing symlinked state directory: {path}")
    try:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise MaintenanceError(f"could not create state directory {path}: {exc}")
    if not path.is_dir() or path.is_symlink():
        raise MaintenanceError(f"state directory is not a directory: {path}")
    try:
        os.chmod(path, 0o700)
    except OSError as exc:
        raise MaintenanceError(f"could not secure state directory {path}: {exc}")
    return path


def atomic_write_json(path: Path, payload, mode: int = 0o600) -> None:
    """Atomically replace a JSON file without following an existing symlink."""
    path = Path(path)
    if path.is_symlink():
        raise MaintenanceError(f"refusing symlinked output file: {path}")
    if path.parent.is_symlink():
        raise MaintenanceError(f"refusing symlinked output directory: {path.parent}")
    ensure_private_dir(
        path.parent
    ) if path.parent.name == "state" else path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    path = Path(path)
    if path.is_symlink():
        raise MaintenanceError(f"refusing symlinked output file: {path}")
    if path.parent.is_symlink():
        raise MaintenanceError(f"refusing symlinked output directory: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def is_within(path: Path, root: Path) -> bool:
    try:
        candidate = Path(path).resolve()
        base = Path(root).resolve()
    except (OSError, RuntimeError):
        return False
    return candidate == base or base in candidate.parents
