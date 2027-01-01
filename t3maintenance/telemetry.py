"""Bounded monitor state, allocation sampling and optional off-host events."""

from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config
from .util import (
    MaintenanceError,
    assert_no_symlink_ancestors,
    atomic_write_json,
    ensure_private_dir,
    load_json,
)
from .workspaces import ARTIFACT_NAMES

MIB = 1024**2


def state_path() -> Path:
    # systemd supplies this directory on tmpfs. Standalone invocations and
    # tests use the configured private state directory.
    installed = Path("/run/t3-maintenance")
    if config.base_dir() == Path("/opt/t3-maintenance") and installed.is_dir():
        return installed / "storage-monitor.json"
    return config.state_dir() / "storage-monitor.json"


def load_state() -> dict:
    data = load_json(state_path(), missing_ok=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise MaintenanceError("storage monitor state is malformed")
    for name in ("attempt", "allocation", "alert"):
        if name in data and not isinstance(data[name], dict):
            raise MaintenanceError(f"storage monitor {name} state is malformed")
    for source, keys in (
        (data, ("heartbeat_at", "last_inventory", "last_lifecycle")),
        (data.get("attempt", {}), ("at", "retry_at", "no_progress")),
        (data.get("alert", {}), ("at",)),
        (data.get("allocation", {}), ("at", "scan_errors", "workspace_artifact_bytes")),
    ):
        if any(
            key in source and (type(source[key]) is not int or source[key] < 0)
            for key in keys
        ):
            raise MaintenanceError("storage monitor state contains an invalid counter")
    categories = data.get("allocation", {}).get("category_bytes", {})
    if not isinstance(categories, dict) or any(
        type(value) is not int or value < 0 for value in categories.values()
    ):
        raise MaintenanceError("storage monitor state contains invalid allocations")
    if "recovery_pending" in data and type(data["recovery_pending"]) is not bool:
        raise MaintenanceError("storage monitor recovery state is malformed")
    history = data.get("history", [])
    if not isinstance(history, list) or any(
        not isinstance(row, list)
        or len(row) != 3
        or type(row[0]) is not int
        or not isinstance(row[1], str)
        or type(row[2]) is not int
        for row in history
    ):
        raise MaintenanceError("storage monitor history is malformed")
    return data


def save_state(data: dict) -> None:
    path = state_path()
    ensure_private_dir(path.parent)
    atomic_write_json(path, data)


def roots(projects=()) -> dict[str, tuple[Path, ...]]:
    home = Path.home()
    base = config.t3_base_dir()
    return {
        "worktrees": (base / "worktrees",),
        "scratch": (config.scratch_root(),),
        "t3-state": (base / "userdata",),
        "t3-tools": (base / "tools", config.t3_runtime_dir(), home / ".cache/t3code"),
        "claude": (home / ".claude",),
        "codex": (home / ".codex",),
        "opencode": (
            home / ".local/share/opencode",
            home / ".local/state/opencode",
            home / ".cache/opencode",
        ),
        "other-agents": (home / ".grok", home / ".cursor", home / ".gemini"),
        "download-caches": (
            home / ".npm/_cacache",
            home / ".npm/_npx",
            home / ".cache/uv",
            home / ".cache/pip",
            home / ".local/share/pnpm/store",
            Path("/var/cache/apt/archives"),
        ),
        "browser-cache": (home / ".cache/ms-playwright",),
        "docker": (Path("/var/lib/docker"), Path("/var/lib/containerd")),
        "journal": (Path("/var/log/journal"),),
        "databases": (Path("/var/lib/postgresql"),),
        "projects": tuple(Path(project) for project in projects),
        "system": (Path("/usr"), Path("/var/lib/apt"), Path("/var/lib/dpkg")),
    }


def allocation_sample(paths: dict[str, tuple[Path, ...]], device: int) -> dict:
    """Charge an inode once to its first category. Never cross a mount or symlink."""
    categories = dict.fromkeys(paths, 0)
    artifact_bytes: dict[str, int] = {}
    visited = set()
    errors = 0
    for category, starts in paths.items():
        pending = [(path, None, True) for path in reversed(starts)]
        while pending:
            path, artifact, starting = pending.pop()
            try:
                if starting:
                    assert_no_symlink_ancestors(path.parent)
                info = path.lstat()
                token = (info.st_dev, info.st_ino)
                if (
                    info.st_dev != device
                    or stat.S_ISLNK(info.st_mode)
                    or token in visited
                ):
                    continue
                visited.add(token)
                size = info.st_blocks * 512
                categories[category] += size
                if (
                    artifact is None
                    and category in {"worktrees", "scratch"}
                    and stat.S_ISDIR(info.st_mode)
                    and path.name in ARTIFACT_NAMES
                ):
                    artifact = str(path)
                if artifact is not None:
                    artifact_bytes[artifact] = artifact_bytes.get(artifact, 0) + size
                if stat.S_ISDIR(info.st_mode):
                    with os.scandir(path) as children:
                        pending.extend(
                            (Path(child.path), artifact, False) for child in children
                        )
            except FileNotFoundError:
                continue
            except (OSError, MaintenanceError):
                errors += 1
    return {
        "category_bytes": categories,
        "total_bytes": sum(categories.values()),
        "workspace_artifact_bytes": sum(artifact_bytes.values()),
        "artifact_bytes": artifact_bytes,
        "scan_errors": errors,
    }


def storage_classes(sample: dict, rows: list[dict], used_bytes: int) -> dict:
    """Split used space by what may happen to it.

    Blocks outside every category, such as unpackaged software, are reported
    as unattributed. Growth there is what no policy explains.
    """
    sizes = sample["artifact_bytes"]
    states = {row["path"]: row["state"] for row in rows}
    split = {"active": 0, "eligible": 0, "protected": 0}
    for path, size in sizes.items():
        split[states.get(path, "protected")] += size
    categories = sample["category_bytes"]
    shared = categories.get("download-caches", 0) + categories.get("browser-cache", 0)
    attributed = sum(categories.values())
    history = sum(
        categories.get(name, 0)
        for name in ("t3-state", "claude", "codex", "opencode", "other-agents")
    )
    return {
        "essential_persistent": attributed - shared - history - sum(sizes.values()),
        # Conversations and agent logs. Kept in full; growth is expected.
        "conversation_history": history,
        "active_workload": split["active"],
        "reclaimable": split["eligible"],
        "protected_inactive": split["protected"],
        "shared_caches": shared,
        "unattributed": used_bytes - attributed,
    }


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def deliver(event: dict) -> bool:
    """Send a small JSON event to an operator-configured HTTPS collector."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return False
    try:
        endpoint = (Path(directory) / "storage-alert-url").read_text().strip()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError):
        raise MaintenanceError("storage alert credential could not be read") from None
    try:
        url = urllib.parse.urlsplit(endpoint)
        if url.scheme != "https" or not url.hostname or url.username or url.fragment:
            raise ValueError("an HTTPS collector URL is required")
        request = urllib.request.Request(
            endpoint,
            data=json.dumps(
                {key: value for key, value in event.items() if key != "errors"},
                separators=(",", ":"),
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        with opener.open(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                raise ValueError("collector returned a non-success status")
    except urllib.error.HTTPError as exc:
        raise MaintenanceError(f"storage alert HTTP status {exc.code}") from None
    except (OSError, ValueError):
        # Do not log a credential-bearing URL or response body.
        raise MaintenanceError("storage alert delivery failed") from None
    return True
