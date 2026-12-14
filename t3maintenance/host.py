"""Dedicated-host inventory and lifecycle for caches, logs, runtimes and browsers."""

from __future__ import annotations

import gzip
import os
import re
import shutil
import stat
from pathlib import Path

from . import caches, config
from .inventory import exclusion_match, path_excluded
from .util import (
    MaintenanceError,
    assert_no_symlink_ancestors,
    failure,
    human_kib,
    is_within,
    iso,
    load_json,
    utcnow,
)

KIB = 1024
MIB = 1024 * 1024
ROTATED_LOG = re.compile(r"\.(\d+|gz)$")
ACTIVE_LOG_NAMES = {
    "server.trace.ndjson",
    "server.log",
    "event-loop-stalls.ndjson",
}
SAFE_CACHE_KEYS = {
    "npm",
    "npx",
    "pnpm",
    "uv",
    "pip",
    "corepack",
    "apt",
    "t3_compile",
    "opencode",
}
# uv has a concurrency-safe native cache lock. Other package caches are
# reclaimed entry-by-entry using age/budget policy so a concurrent install is
# never forced through an unsafe whole-cache purge.
NATIVE_CACHE_COMMANDS = {
    "uv": ["uv", "cache", "prune"],
}
# APT keeps live lock files and in-progress downloads beside .deb archives.
# Those are not cache entries and are never deleted entry-by-entry.
CACHE_PROTECTED_CHILDREN = {
    "apt": {"lock", "partial"},
}


def _cache_path_roots() -> tuple[Path, ...]:
    return (Path.home(), Path("/var/cache/apt"))


CACHE_LABEL_TO_KEY = {
    "npm download cache": "npm",
    "npx cache": "npx",
    "uv cache": "uv",
    "pip cache": "pip",
    "pnpm store": "pnpm",
    "Corepack cache": "corepack",
    "APT download cache": "apt",
}


def _du_kib(path: Path, runner=None, *, allow_missing: bool = True) -> int:
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise MaintenanceError(f"could not stat {path}: {exc}")
    if stat.S_ISLNK(info.st_mode):
        raise MaintenanceError(f"refusing symlinked path: {path}")
    if not path.exists():
        return 0
    from .util import run

    proc = (runner or run)(["du", "-sk", "--", str(path)], timeout=120)
    if proc.returncode != 0:
        if allow_missing and not path.exists():
            return 0
        raise MaintenanceError(f"du failed for {path}: {failure(proc)}")
    parts = proc.stdout.split()
    if not parts or not parts[0].isdigit():
        raise MaintenanceError(f"du returned malformed data for {path}")
    return int(parts[0])


def _assert_safe_target(path: Path, root: Path, cfg: dict) -> None:
    path = Path(path).absolute()
    root = Path(root).absolute()
    if str(path) == str(root):
        raise MaintenanceError(f"refusing to remove managed root itself: {root}")
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise MaintenanceError(f"could not inspect managed root {root}: {exc}")
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise MaintenanceError(
            f"refusing symlinked or non-directory managed root: {root}"
        )
    try:
        assert_no_symlink_ancestors(path)
    except MaintenanceError:
        raise
    try:
        root_resolved = root.resolve()
        parent_resolved = path.parent.resolve()
        path_resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise MaintenanceError(f"could not resolve path safely: {exc}")
    if not is_within(path_resolved, root_resolved):
        raise MaintenanceError(f"refusing path outside expected root: {path}")
    if not is_within(parent_resolved, root_resolved):
        raise MaintenanceError(f"refusing symlinked ancestor for {path}")
    try:
        info = path.lstat()
    except OSError as exc:
        raise MaintenanceError(f"could not inspect target {path}: {exc}")
    if stat.S_ISLNK(info.st_mode):
        raise MaintenanceError(f"refusing symlink target: {path}")
    if path in {
        Path("/"),
        Path.home(),
        Path("/var"),
        Path("/var/cache"),
        Path("/var/cache/apt"),
        config.project_root(),
        config.scratch_root(),
    }:
        raise MaintenanceError(f"refusing broad path target: {path}")
    for protected in cfg.get("protected_paths", []):
        if is_within(path, Path(protected)):
            raise MaintenanceError(f"refusing configured protected path: {path}")
    conversation = config.protected_conversation()
    if conversation and is_within(path, conversation):
        raise MaintenanceError(f"refusing protected conversation path: {path}")
    excluded = path_excluded(path, cfg)
    if excluded:
        raise MaintenanceError(excluded)
    # Do not allow removal of the workspace root/t3 base unless the caller
    # explicitly passed a narrower cache/log/browser/runtime root.
    for broad in (config.project_root(), config.scratch_root()):
        if path == broad:
            raise MaintenanceError(f"refusing broad protected root: {path}")


def _remove_target(path: Path, root: Path, cfg: dict) -> tuple[bool, str]:
    try:
        _assert_safe_target(path, root, cfg)
        path = Path(path)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        return True, ""
    except (MaintenanceError, OSError) as exc:
        return False, str(exc)


def _compress_log(path: Path, root: Path, cfg: dict) -> tuple[bool, str, int, int]:
    target = Path(str(path) + ".gz")
    created = False
    try:
        _assert_safe_target(path, root, cfg)
        if target.exists() or target.is_symlink():
            return False, f"compressed target already exists: {target}", 0, 0
        before = path.stat().st_size
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(target, flags, 0o600)
        created = True
        with open(path, "rb") as source, os.fdopen(fd, "wb") as raw_dest:
            with gzip.GzipFile(
                filename="", mode="wb", fileobj=raw_dest, compresslevel=6
            ) as dest:
                shutil.copyfileobj(source, dest, length=1024 * 1024)
            raw_dest.flush()
            os.fsync(raw_dest.fileno())
            os.fchmod(raw_dest.fileno(), 0o600)
        after = target.stat().st_size
        path.unlink()
        created = False
        return True, "", before, after
    except (MaintenanceError, OSError) as exc:
        if created:
            try:
                target.unlink()
            except OSError:
                pass
        return False, str(exc), 0, 0


# ---------------------------------------------------------------------------
# Caches


def cache_inventory(cfg: dict, runner=None) -> dict:
    base = caches.cache_inventory(runner, cfg)
    entries = []
    for entry in base.get("entries", []):
        key = CACHE_LABEL_TO_KEY.get(entry.get("resource"))
        path = entry.get("path")
        if path:
            excluded = path_excluded(path, cfg)
            if excluded:
                entry = dict(entry)
                # Exclusion is an intentional protection rule, not a failed
                # scan. Keep the scan complete so unrelated caches remain
                # manageable while this entry is reported protected.
                entry["ok"] = True
                entry["excluded"] = True
                entry["protected"] = True
                entry["protected_reasons"] = [excluded]
                entry["error"] = excluded
        budget_mib = (
            int(cfg.get("dedicated", {}).get("cache_budgets_mib", {}).get(key, 0))
            if key
            else None
        )
        item = dict(entry)
        item["key"] = key
        item["budget_mib"] = budget_mib
        item["persistent"] = False
        allowed_root = (
            any(is_within(Path(path), Path(root)) for root in _cache_path_roots())
            if path
            else False
        )
        if path and not allowed_root and item.get("ok") and not item.get("excluded"):
            item = dict(item)
            item["ok"] = False
            item["error"] = f"cache path is outside allowed cache roots: {path}"
        if item.get("ok") and path and not item.get("excluded"):
            try:
                info = Path(path).lstat()
                item["instance_token"] = f"path:{path}:{info.st_dev}:{info.st_ino}"
            except OSError:
                item["instance_token"] = f"path:{path}"
        if item.get("ok") and path:
            try:
                path_info = Path(path).lstat()
                item["source_mtime_ns"] = path_info.st_mtime_ns
                item["source_size_bytes"] = path_info.st_size
            except OSError:
                pass
        item["cleanup_strategy"] = (
            "report-only"
            if item.get("excluded")
            else (
                "native"
                if key in NATIVE_CACHE_COMMANDS
                else ("entries" if key in SAFE_CACHE_KEYS else "report-only")
            )
        )
        item["automatic"] = bool(
            item.get("ok")
            and not item.get("excluded")
            and key in SAFE_CACHE_KEYS
            and not item.get("persistent")
        )
        entries.append(item)
    home = Path.home()
    extra = [
        (
            "t3_compile",
            "T3 compile cache",
            home / ".cache" / "t3code" / "compile-cache",
            True,
            False,
        ),
        ("opencode", "OpenCode cache", home / ".cache" / "opencode", True, False),
    ]
    for key, label, path, cache_cleanable, persistent in extra:
        excluded = path_excluded(path, cfg)
        if excluded:
            entries.append(
                {
                    "ok": True,
                    "resource": label,
                    "key": key,
                    "path": str(path),
                    "error": excluded,
                    "excluded": True,
                    "protected": True,
                    "protected_reasons": [excluded],
                    "manual_command": None,
                    "automatic": False,
                    "budget_mib": int(
                        cfg.get("dedicated", {})
                        .get("cache_budgets_mib", {})
                        .get(key, 0)
                    ),
                    "persistent": False,
                    "cleanup_strategy": "report-only",
                }
            )
            continue
        try:
            kib = _du_kib(path, runner)
            err = None
        except MaintenanceError as exc:
            kib = 0
            err = str(exc)
        allowed_root = any(is_within(path, Path(root)) for root in _cache_path_roots())
        if allowed_root and err is None:
            try:
                info = path.lstat()
                token = f"path:{path}:{info.st_dev}:{info.st_ino}"
            except OSError:
                token = f"path:{path}"
        else:
            token = f"path:{path}"
            if err is None:
                err = f"cache path is outside allowed cache roots: {path}"
        item = {
            "ok": err is None,
            "resource": label,
            "key": key,
            "path": str(path),
            "instance_token": token,
            "size_kib": kib,
            "size_human": human_kib(kib),
            "manual_command": caches.MANUAL_CACHE_COMMANDS.get(label),
            "automatic": bool(cache_cleanable and err is None),
            "budget_mib": int(
                cfg.get("dedicated", {}).get("cache_budgets_mib", {}).get(key, 0)
            ),
            "persistent": False,
            "cleanup_strategy": "entries" if cache_cleanable else "report-only",
        }
        if err:
            item["error"] = err
        entries.append(item)
    # Persistent data/installations are inventoried and explicitly protected.
    persistent_entries = [
        (
            "opencode_data",
            "OpenCode persistent data",
            home / ".local" / "share" / "opencode",
        ),
        (
            "uv_python",
            "UV Python installations",
            home / ".local" / "share" / "uv" / "python",
        ),
        (
            "uv_tools",
            "UV tool installations",
            home / ".local" / "share" / "uv" / "tools",
        ),
    ]
    for key, label, path in persistent_entries:
        try:
            kib = _du_kib(path, runner)
            err = None
        except MaintenanceError as exc:
            kib = 0
            err = str(exc)
        item = {
            "ok": err is None,
            "resource": label,
            "key": key,
            "path": str(path),
            "size_kib": kib,
            "size_human": human_kib(kib),
            "budget_mib": None,
            "persistent": True,
            "cleanup_strategy": "report-only",
            "protection": "persistent data/installations are never deleted",
        }
        if err:
            item["error"] = err
        entries.append(item)
    for entry in entries:
        budget_mib = entry.get("budget_mib")
        size_kib = entry.get("size_kib")
        entry["over_budget"] = bool(
            type(budget_mib) is int
            and budget_mib >= 0
            and type(size_kib) is int
            and size_kib > budget_mib * 1024
        )
        entry["cleanup_eligible"] = bool(
            entry.get("automatic")
            and not entry.get("excluded")
            and not entry.get("persistent")
            and entry.get("ok")
            and (entry.get("over_budget") or _cache_age_stale(entry, cfg, runner))
        )
    return {
        "ok": all(entry.get("ok") for entry in entries),
        "entries": entries,
        "command_errors": base.get("command_errors", []),
        "budgets_mib": dict(cfg.get("dedicated", {}).get("cache_budgets_mib", {})),
        "destructive_policy": dict(base.get("destructive_policy", {})),
        "dedicated_policy": (
            "native cache prune commands, or exact-entry age/budget cleanup of "
            "recreatable cache entries; persistent data/installations are protected"
        ),
    }


def _cache_age_stale(entry: dict, cfg: dict, runner=None) -> bool:
    path = Path(entry.get("path") or "")
    if not entry.get("automatic") or not str(path) or not path.exists():
        return False
    retention_hours = int(cfg.get("dedicated", {}).get("cache_retention_hours", 168))
    try:
        age = utcnow().timestamp() - path.lstat().st_mtime
    except OSError:
        return False
    return age >= retention_hours * 3600


def _entry_children(path: Path) -> list[Path]:
    if not path.exists() or path.is_symlink() or not path.is_dir():
        return []
    result = []
    try:
        for child in path.iterdir():
            try:
                info = child.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            result.append(child)
    except OSError as exc:
        raise MaintenanceError(f"could not list cache entries in {path}: {exc}")
    return sorted(result, key=lambda item: item.name)


def _entries_cleanup_plan(
    entry: dict, cfg: dict, runner, *, critical: bool, now_ts: float
) -> list[dict]:
    path = Path(entry["path"])
    budget_bytes = int(entry.get("budget_mib") or 0) * MIB
    retention_hours = int(cfg.get("dedicated", {}).get("cache_retention_hours", 168))
    if critical:
        # Shorter retention is allowed only under critical pressure for already
        # recreatable cache entries. Recent entries remain protected.
        retention_hours = min(retention_hours, 24)
    try:
        children = _entry_children(path)
    except MaintenanceError:
        return []
    measured = []
    protected_children = CACHE_PROTECTED_CHILDREN.get(entry.get("key"), set())
    for child in children:
        if child.name in protected_children or path_excluded(child, cfg):
            continue
        try:
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            size_kib = _du_kib(child, runner)
        except (OSError, MaintenanceError):
            continue
        measured.append(
            {
                "child": child,
                "mtime": info.st_mtime,
                "size": size_kib * KIB,
                "mtime_ns": info.st_mtime_ns,
                "source_size": info.st_size,
                "token": f"entry:{child}:{info.st_dev}:{info.st_ino}",
                "reason": "",
            }
        )
    selected_keys = set()
    selected = []
    # Old entries are removed after retention regardless of budget.
    keep = []
    for item in measured:
        if now_ts - item["mtime"] >= retention_hours * 3600:
            item["reason"] = (
                f"{entry.get('resource')} entry older than {retention_hours}h retention"
            )
            selected.append(item)
            selected_keys.add(item["child"])
        else:
            keep.append(item)
    remaining = sum(item["size"] for item in keep)
    # Under budget enforcement remove oldest entries until the budget is met.
    # Never remove entries inside retention unless over budget (these are
    # recreatable cache entries, and entries modified very recently are still
    # retained when under budget).
    if budget_bytes and remaining > budget_bytes:
        for item in sorted(keep, key=lambda row: (row["mtime"], row["child"].name)):
            if item["child"] in selected_keys:
                continue
            item["reason"] = (
                f"{entry.get('resource')} over budget {entry.get('budget_mib')} MiB"
            )
            selected.append(item)
            selected_keys.add(item["child"])
            remaining -= item["size"]
            if remaining <= budget_bytes:
                break
    return [
        {
            "kind": "cache",
            "id": f"{entry.get('key')}:{item['child'].name}",
            "name": str(item["child"]),
            "path": str(item["child"]),
            "root": str(path),
            "stage": "package-caches",
            "command": f"remove cache entry {item['child']}",
            "size_bytes": item["size"],
            "reclaimable_estimate_bytes": item["size"],
            "instance_token": item["token"],
            "source_mtime_ns": item["mtime_ns"],
            "source_size_bytes": item["source_size"],
            "record_kind": "cache",
            "record_id": entry.get("key") or entry.get("id"),
            "cache_root_token": entry.get("instance_token"),
            "action": "delete",
            "reason": item["reason"],
        }
        for item in selected
    ]


def plan_cache_actions(
    cache_data: dict, cfg: dict, runner=None, *, critical: bool = False, now=None
) -> list[dict]:
    now_ts = (now or utcnow()).timestamp()
    actions = []
    for entry in cache_data.get("entries", []):
        if not entry.get("ok") or entry.get("persistent"):
            continue
        key = entry.get("key")
        if key not in SAFE_CACHE_KEYS or not entry.get("automatic"):
            continue
        size_kib = entry.get("size_kib") or 0
        budget_kib = (entry.get("budget_mib") or 0) * 1024
        over = bool(budget_kib and size_kib > budget_kib)
        stale = _cache_age_stale(entry, cfg, runner)
        if not (over or stale or critical):
            continue
        if entry.get("cleanup_strategy") == "native":
            command = list(NATIVE_CACHE_COMMANDS[key])
            actions.append(
                {
                    "kind": "cache",
                    "key": key,
                    "id": key,
                    "resource": entry.get("resource"),
                    "name": entry.get("path"),
                    "path": str(entry.get("path") or ""),
                    "stage": "package-caches",
                    "action": "command",
                    "command": command,
                    "command_text": " ".join(command),
                    "instance_token": entry.get("instance_token"),
                    "source_mtime_ns": entry.get("source_mtime_ns"),
                    "source_size_bytes": entry.get("source_size_bytes"),
                    "cache_path": str(entry.get("path") or ""),
                    "record_kind": "cache",
                    "record_id": key,
                    "size_bytes": size_kib * KIB,
                    "reclaimable_estimate_bytes": max(0, (size_kib - budget_kib) * KIB)
                    if over
                    else size_kib * KIB,
                    "reason": (
                        f"{entry.get('resource')} size {entry.get('size_human')} exceeds budget {entry.get('budget_mib')} MiB"
                        if over
                        else f"{entry.get('resource')} is past retention or critical escalation"
                    ),
                    "critical": critical,
                }
            )
        elif entry.get("cleanup_strategy") == "entries":
            entry_actions = _entries_cleanup_plan(
                entry, cfg, runner, critical=critical, now_ts=now_ts
            )
            if not entry_actions and (over or critical or stale):
                # Some caches are a single file/directory with no entry removal
                # possible safely; report remaining over-budget reason.
                pass
            actions.extend(entry_actions)
        # report-only entries are never planned
    return actions


def execute_cache_action(action: dict, cfg: dict, runner) -> tuple[bool, str, dict]:
    if action.get("action") == "command":
        proc = runner(action.get("command"), timeout=600)
        ok = proc.returncode == 0
        return (
            ok,
            failure(proc) if not ok else "",
            {"command": " ".join(action.get("command", []))},
        )
    if action.get("action") == "delete":
        path = Path(action["path"])
        root = Path(action["root"])
        ok, error = _remove_target(path, root, cfg)
        return ok, error, {"path": str(path)}
    return False, "unknown cache action", {}


# ---------------------------------------------------------------------------
# Logs


def log_roots() -> list[Path]:
    roots = [
        config.t3_base_dir() / "userdata" / "logs",
        Path.home() / ".local" / "share" / "opencode" / "log",
    ]
    result = []
    seen = set()
    for root in roots:
        try:
            key = str(root.absolute())
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            result.append(root)
    return result


def _walk_logs(root: Path) -> list[Path]:
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return []
    result = []
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = [name for name in dirs if not (current_path / name).is_symlink()]
        for name in files:
            candidate = current_path / name
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                result.append(candidate)
    return result


def log_inventory(cfg: dict, runner=None, *, now=None) -> dict:
    now_ts = (now or utcnow()).timestamp()
    roots = log_roots()
    files = []
    total = 0
    protected_total = 0
    errors = []
    for root in roots:
        try:
            paths = _walk_logs(root)
        except OSError as exc:
            errors.append(f"{root}: {exc}")
            continue
        for path in paths:
            try:
                info = path.lstat()
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                continue
            excluded = path_excluded(path, cfg)
            total += info.st_size
            if excluded:
                protected_total += info.st_size
                files.append(
                    {
                        "path": str(path),
                        "name": path.name,
                        "root": str(root),
                        "relative": str(path.relative_to(root)),
                        "size_bytes": info.st_size,
                        "mtime": iso(parse_timestamp_or_mtime(info.st_mtime)),
                        "mtime_ns": info.st_mtime_ns,
                        "instance_token": f"file:{path}:{info.st_dev}:{info.st_ino}",
                        "age_hours": (now_ts - info.st_mtime) / 3600.0,
                        "protected": True,
                        "protected_reasons": [excluded],
                    }
                )
                continue
            rotated = bool(ROTATED_LOG.search(path.name)) or path.name.endswith(".gz")
            active = path.name in ACTIVE_LOG_NAMES and not rotated
            if active:
                protected_total += info.st_size
            files.append(
                {
                    "path": str(path),
                    "name": path.name,
                    "root": str(root),
                    "relative": str(path.relative_to(root)),
                    "size_bytes": info.st_size,
                    "mtime": iso(parse_timestamp_or_mtime(info.st_mtime)),
                    "mtime_ns": info.st_mtime_ns,
                    "instance_token": f"file:{path}:{info.st_dev}:{info.st_ino}",
                    "age_hours": (now_ts - info.st_mtime) / 3600.0,
                    "rotated": rotated,
                    "compressed": path.name.endswith(".gz"),
                    "active": active,
                    "protected": bool(active),
                    "protected_reasons": (
                        ["active log file is never compressed or removed"]
                        if active
                        else []
                    ),
                }
            )
    return {
        "ok": not errors,
        "roots": [str(root) for root in roots],
        "files": sorted(files, key=lambda item: item["size_bytes"], reverse=True),
        "total_bytes": total,
        "total_kib": total // KIB,
        "total_human": human_kib(total / KIB),
        "protected_bytes": protected_total,
        "managed_bytes": total - protected_total,
        "managed_kib": (total - protected_total) // KIB,
        "managed_human": human_kib((total - protected_total) / KIB),
        "max_total_mib": cfg.get("dedicated", {}).get("log_max_total_mib", 256),
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": False,
    }


def parse_timestamp_or_mtime(mtime: float):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(mtime, timezone.utc)


def plan_log_actions(
    log_data: dict, cfg: dict, *, critical: bool = False, now=None
) -> list[dict]:
    compress_hours = int(cfg.get("dedicated", {}).get("log_compress_after_hours", 24))
    retention_hours = (
        int(cfg.get("dedicated", {}).get("retention_minutes", {}).get("logs", 10080))
        / 60.0
    )
    if critical:
        critical_hours = (
            cfg.get("dedicated", {})
            .get("critical_retention_minutes", {})
            .get("logs", 1440)
            / 60.0
        )
        retention_hours = min(retention_hours, critical_hours)
    max_bytes = int(cfg.get("dedicated", {}).get("log_max_total_mib", 256)) * MIB
    actions = []
    files = log_data.get("files", [])

    def action_for(item, action_type, reason, estimate=None):
        path = str(item["path"])
        item_action = {
            "kind": "log",
            "id": path,
            "name": item.get("name"),
            "path": path,
            "root": str(item["root"]),
            "stage": "logs",
            "command": (
                f"remove log {path}"
                if action_type == "delete"
                else f"compress log {path}"
            ),
            "instance_token": item.get("instance_token"),
            "source_mtime": item.get("mtime"),
            "source_mtime_ns": item.get("mtime_ns"),
            "source_size_bytes": item.get("size_bytes"),
            "record_kind": "log",
            "record_id": path,
            "action": action_type,
            "size_bytes": item.get("size_bytes", 0),
            "reclaimable_estimate_bytes": (
                item.get("size_bytes", 0) if estimate is None else estimate
            ),
            "reason": reason,
        }
        return item_action

    # Delete expired rotated/compressed logs first.
    for item in files:
        if item.get("protected") or not item.get("rotated"):
            continue
        age_hours = item.get("age_hours", 0)
        if age_hours < retention_hours:
            continue
        if item.get("compressed"):
            reason = (
                f"compressed rotated log older than {retention_hours:.1f}h retention"
            )
        else:
            reason = f"rotated log older than {retention_hours:.1f}h retention"
        actions.append(action_for(item, "delete", reason))
    # Compress old rotated logs that are not yet scheduled for deletion.
    planned_paths = {str(action["path"]) for action in actions}
    if cfg.get("host_mode") == "dedicated":
        for item in files:
            if item.get("protected") or not item.get("rotated"):
                continue
            if item.get("compressed") or str(item["path"]) in planned_paths:
                continue
            if item.get("age_hours", 0) >= compress_hours:
                actions.append(
                    action_for(
                        item,
                        "compress",
                        f"rotate/compress rotated log older than {compress_hours}h",
                        estimate=max(0, item.get("size_bytes", 0) // 2),
                    )
                )
                planned_paths.add(str(item["path"]))
    # Budget: remove oldest remaining rotated/compressed files when total
    # exceeds max total. Never remove active files.
    # Count only bytes expected to remain after already-planned deletions so
    # budget enforcement does not delete unrelated logs unnecessarily.
    planned_deletions = {
        str(action["path"]) for action in actions if action.get("action") == "delete"
    }
    # Excluded and active (protected) files are outside cleanup policy; their
    # bytes are reported separately and must not force deletion of unrelated
    # logs in a futile attempt to meet a budget they cannot affect.
    remaining = sum(
        item.get("size_bytes", 0)
        for item in files
        if not item.get("protected") and str(item.get("path")) not in planned_deletions
    )
    if remaining > max_bytes:
        candidates = [
            item
            for item in files
            if item.get("rotated")
            and not item.get("protected")
            and str(item["path"]) not in planned_paths
        ]
        for item in sorted(
            candidates, key=lambda row: row.get("age_hours", 0), reverse=True
        ):
            path = str(item["path"])
            planned_paths.add(path)
            actions.append(
                action_for(
                    item,
                    "delete",
                    f"log total exceeds {max_bytes // MIB} MiB budget",
                )
            )
            remaining -= item.get("size_bytes", 0)
            if remaining <= max_bytes:
                break
    return actions


def log_budget_remaining(
    log_data: dict, actions: list[dict], cfg: dict
) -> tuple[int, int]:
    """Return projected remaining managed bytes and the configured budget.

    Protected/excluded logs are outside policy and do not count against the
    managed budget; they remain visible in ``protected_bytes``.
    """
    max_bytes = int(cfg.get("dedicated", {}).get("log_max_total_mib", 256)) * MIB
    deletions = {
        str(action.get("path"))
        for action in actions
        if action.get("action") == "delete"
    }
    compression = {
        str(action.get("path")): int(action.get("reclaimable_estimate_bytes", 0))
        for action in actions
        if action.get("action") == "compress"
    }
    remaining = 0
    for item in log_data.get("files", []):
        if item.get("protected"):
            continue
        path = str(item.get("path"))
        if path in deletions:
            continue
        size = int(item.get("size_bytes", 0))
        if path in compression:
            size = max(0, size - compression[path])
        remaining += size
    return remaining, max_bytes


def execute_log_action(action: dict, cfg: dict) -> tuple[bool, str, dict]:
    path = Path(action["path"])
    root = Path(action["root"])
    action_type = action.get("action")
    if action_type == "delete":
        ok, error = _remove_target(path, root, cfg)
        return ok, error, {"path": str(path)}
    if action_type == "compress":
        ok, error, before, after = _compress_log(path, root, cfg)
        return (
            ok,
            error,
            {
                "path": str(path),
                "bytes_before": before,
                "bytes_after": after,
            },
        )
    return False, "unknown log action", {}


# ---------------------------------------------------------------------------
# T3 runtime versions


def _semver_key(name: str):
    parts = []
    for piece in re.split(r"[^0-9]+", name):
        if piece.isdigit():
            parts.append((0, int(piece)))
        elif piece:
            parts.append((1, piece))
    return tuple(parts)


def _proc_runtime_versions(root: Path, proc_root: Path = Path("/proc")) -> set[str]:
    versions = set()
    root_resolved = root.resolve()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return versions
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            exe = os.readlink(entry / "exe")
        except OSError:
            exe = ""
        candidates = [exe]
        try:
            cmdline = (entry / "cmdline").read_bytes().split(b"\0")
            candidates.extend(
                part.decode("utf-8", "ignore") for part in cmdline if part
            )
        except OSError:
            pass
        for candidate in candidates:
            if not candidate:
                continue
            try:
                path = Path(candidate)
                resolved = path.resolve() if path.is_absolute() else path
                if is_within(resolved, root_resolved):
                    rel = resolved.relative_to(root_resolved)
                    if rel.parts:
                        versions.add(rel.parts[0])
            except (OSError, RuntimeError, ValueError):
                continue
    return versions


def runtime_inventory(
    cfg: dict,
    runner=None,
    *,
    proc_root: Path = Path("/proc"),
    now=None,
    runtime_root: Path | None = None,
) -> dict:
    root = Path(runtime_root) if runtime_root else config.t3_runtime_dir()
    now_ts = (now or utcnow()).timestamp()
    errors = []
    entries = []
    if not root.exists():
        return {
            "ok": True,
            "root": str(root),
            "entries": [],
            "current_versions": [],
            "kept_versions": [],
            "total_bytes": 0,
            "total_human": "0 KiB",
            "protected_versions": [],
            "candidate_versions": [],
        }
    if root.is_symlink() or not root.is_dir():
        return {
            "ok": False,
            "root": str(root),
            "entries": [],
            "current_versions": [],
            "kept_versions": [],
            "error": f"runtime root is not a real directory: {root}",
        }
    current = _proc_runtime_versions(root, proc_root)
    runtime_state = config.t3_base_dir() / "userdata" / "server-runtime.json"
    try:
        raw_state = load_json(runtime_state, missing_ok=True)
        if isinstance(raw_state, dict):
            version = raw_state.get("serverVersion")
            if isinstance(version, str) and version and (root / version).is_dir():
                current.add(version)
    except MaintenanceError as exc:
        errors.append(f"could not read server runtime metadata: {exc}")
    try:
        version_dirs = sorted(
            (
                child
                for child in root.iterdir()
                if child.is_dir() and not child.is_symlink()
            ),
            key=lambda child: child.name,
        )
    except OSError as exc:
        return {
            "ok": False,
            "root": str(root),
            "entries": [],
            "current_versions": sorted(current),
            "kept_versions": [],
            "error": f"could not list runtime versions: {exc}",
        }
    keep = max(2, int(cfg.get("dedicated", {}).get("runtime_versions_keep", 2)))
    names = [child.name for child in version_dirs]
    kept = set(current)
    for name in sorted(names, key=_semver_key, reverse=True):
        if len(kept) >= keep and name not in kept:
            continue
        if name not in kept:
            kept.add(name)
        if len(kept) >= keep:
            break
    if len(names) <= keep:
        kept.update(names)
    if not current:
        # Fail closed: without evidence of the current runtime, retain every
        # version instead of guessing which one is safe to delete.
        kept.update(names)
        errors.append(
            "current T3 runtime version could not be determined; all versions protected"
        )
    retention_minutes = int(
        cfg.get("dedicated", {})
        .get("retention_minutes", {})
        .get("runtime_versions", 20160)
    )
    total = 0
    for child in version_dirs:
        try:
            kib = _du_kib(child, runner)
            info = child.lstat()
        except (OSError, MaintenanceError) as exc:
            errors.append(str(exc))
            continue
        size_bytes = kib * KIB
        total += size_bytes
        age_minutes = (now_ts - info.st_mtime) / 60.0
        reasons = []
        excluded = path_excluded(child, cfg)
        if excluded:
            reasons.append(excluded)
        if not current:
            reasons.append("current runtime version is not verified")
        elif child.name in current:
            reasons.append("current running T3 runtime version")
        elif child.name in kept:
            reasons.append("retained rollback runtime version")
        if age_minutes < retention_minutes:
            reasons.append(
                f"runtime version age {age_minutes:.1f}m is below {retention_minutes}m retention"
            )
        eligible = not reasons
        try:
            child_info = child.lstat()
            runtime_token = f"dir:{child}:{child_info.st_dev}:{child_info.st_ino}"
        except OSError:
            runtime_token = f"dir:{child}"
        entries.append(
            {
                "version": child.name,
                "path": str(child),
                "instance_token": runtime_token,
                "size_bytes": size_bytes,
                "size_kib": kib,
                "age_minutes": age_minutes,
                "current": child.name in current,
                "kept_rollback": child.name in kept and child.name not in current,
                "protected_reasons": reasons,
                "cleanup_eligible": eligible,
                "protection_status": "managed" if eligible else "protected",
            }
        )
    return {
        "ok": not errors,
        "root": str(root),
        "entries": entries,
        "current_versions": sorted(current),
        "kept_versions": sorted(kept),
        "total_bytes": total,
        "total_kib": total // KIB,
        "total_human": human_kib(total / KIB),
        "protected_versions": [
            e["version"] for e in entries if not e["cleanup_eligible"]
        ],
        "candidate_versions": [e["version"] for e in entries if e["cleanup_eligible"]],
        "retention_minutes": retention_minutes,
        "error": "; ".join(errors[:3]) if errors else None,
    }


def plan_runtime_actions(
    runtime_data: dict, cfg: dict, *, critical: bool = False
) -> list[dict]:
    if critical:
        critical_minutes = (
            cfg.get("dedicated", {})
            .get("critical_retention_minutes", {})
            .get("runtime_versions", 1440)
        )
        # eligibility was computed with normal retention; re-evaluate age only
        # for versions already unprotected except for retention.
        actions = []
        for entry in runtime_data.get("entries", []):
            reasons = entry.get("protected_reasons", [])
            hard = [
                reason
                for reason in reasons
                if not reason.startswith("runtime version age ")
            ]
            if hard:
                continue
            if entry.get("age_minutes", 0) < critical_minutes:
                continue
            actions.append(_runtime_action(entry, critical=True))
        return actions
    return [
        _runtime_action(entry)
        for entry in runtime_data.get("entries", [])
        if entry.get("cleanup_eligible")
    ]


def _runtime_action(entry: dict, *, critical: bool = False) -> dict:
    return {
        "kind": "runtime",
        "id": entry["version"],
        "name": entry["version"],
        "path": str(entry["path"]),
        "root": str(Path(entry["path"]).parent),
        "stage": "runtime-versions",
        "command": f"remove runtime version {entry['version']}",
        "instance_token": entry.get("instance_token"),
        "record_kind": "runtime",
        "record_id": entry["version"],
        "action": "delete",
        "size_bytes": entry.get("size_bytes", 0),
        "reclaimable_estimate_bytes": entry.get("size_bytes", 0),
        "reason": (
            "critical-pressure runtime version reclamation"
            if critical
            else "old T3 runtime version beyond current + rollback retention"
        ),
    }


def execute_runtime_action(action: dict, cfg: dict) -> tuple[bool, str, dict]:
    path = Path(action["path"])
    root = Path(action["root"])
    ok, error = _remove_target(path, root, cfg)
    return ok, error, {"path": str(path)}


# ---------------------------------------------------------------------------
# Playwright browsers


def _normalize_browser_name(name: str) -> str:
    return name.replace("_", "-")


def _manifest_revisions(path: Path) -> set[str]:
    raw = load_json(path, missing_ok=True)
    if not isinstance(raw, dict):
        raise MaintenanceError(f"Playwright manifest is not an object: {path}")
    revisions = set()
    browsers = raw.get("browsers")
    if not isinstance(browsers, list):
        raise MaintenanceError(
            f"Playwright manifest browsers list is malformed: {path}"
        )
    for item in browsers:
        if not isinstance(item, dict):
            raise MaintenanceError(f"Playwright manifest entry is malformed: {path}")
        name = item.get("name")
        revision = item.get("revision")
        if not isinstance(name, str) or not name.strip():
            raise MaintenanceError(f"Playwright manifest entry lacks a name: {path}")
        if (
            not isinstance(revision, (str, int))
            or isinstance(revision, bool)
            or not str(revision).strip()
        ):
            raise MaintenanceError(
                f"Playwright manifest entry lacks a revision: {path}"
            )
        revisions.add(f"{_normalize_browser_name(name)}:{revision}")
    return revisions


def browser_references(
    cfg: dict,
    *,
    runtime_root: Path | None = None,
    worktree_paths: list[str] | None = None,
) -> dict:
    manifests = []
    revisions = set()
    unresolved_links = []
    runtime_root = Path(runtime_root) if runtime_root else config.t3_runtime_dir()

    def collect_manifest(manifest: Path) -> None:
        if manifest.is_symlink():
            unresolved_links.append(
                {
                    "path": str(manifest),
                    "reason": "symlinked Playwright manifest is unverified",
                }
            )
            return
        if not manifest.is_file():
            return
        try:
            found = _manifest_revisions(manifest)
        except MaintenanceError as exc:
            unresolved_links.append({"path": str(manifest), "reason": str(exc)})
            return
        if not found:
            unresolved_links.append(
                {
                    "path": str(manifest),
                    "reason": "manifest has no readable browser revisions",
                }
            )
            return
        revisions.update(found)
        manifests.append({"path": str(manifest), "revisions": sorted(found)})

    if runtime_root.exists() and runtime_root.is_dir():
        for version_dir in sorted(runtime_root.iterdir()):
            if not version_dir.is_dir() or version_dir.is_symlink():
                continue
            manifest = (
                version_dir / "node_modules" / "playwright-core" / "browsers.json"
            )
            collect_manifest(manifest)
    for root in [
        config.project_root(),
        *(
            Path(path)
            for path in (worktree_paths or [])
            if isinstance(path, str) and path.startswith("/")
        ),
    ]:
        if not root.exists():
            continue
        if root.is_symlink():
            unresolved_links.append(
                {
                    "path": str(root),
                    "reason": "symlinked project root for Playwright references is unverified",
                }
            )
            continue
        manifest = root / "node_modules" / "playwright-core" / "browsers.json"
        collect_manifest(manifest)
    browser_root = Path(
        os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")
        )
    )
    links_dir = browser_root / ".links"
    link_entries = []
    if links_dir.exists() or links_dir.is_symlink():
        if links_dir.is_symlink() or not links_dir.is_dir():
            unresolved_links.append(
                {
                    "link": str(links_dir),
                    "reason": "Playwright .links metadata path is not a real directory",
                }
            )
        else:
            try:
                link_entries = sorted(links_dir.iterdir())
            except OSError as exc:
                unresolved_links.append(
                    {
                        "link": str(links_dir),
                        "reason": f"could not read Playwright .links metadata: {exc}",
                    }
                )
                link_entries = []
    if link_entries:
        for entry in link_entries:
            if entry.is_symlink():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "symlinked Playwright link metadata is unverified",
                    }
                )
                continue
            if not entry.is_file():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "non-regular Playwright link metadata is unverified",
                    }
                )
                continue
            try:
                target_text = entry.read_text(encoding="utf-8").strip()
            except OSError:
                unresolved_links.append(
                    {"link": str(entry), "reason": "unreadable link metadata"}
                )
                continue
            target = Path(target_text) if target_text.startswith("/") else None
            if target is None:
                unresolved_links.append(
                    {"link": str(entry), "reason": "malformed link target"}
                )
                continue
            if target.is_symlink():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "symlinked Playwright link target is unverified",
                    }
                )
                continue
            manifest = target / "browsers.json"
            nested = target / "node_modules" / "playwright-core" / "browsers.json"
            if not (manifest.is_file() and not manifest.is_symlink()) and (
                nested.is_file() and not nested.is_symlink()
            ):
                manifest = nested
            if manifest.is_symlink():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "symlinked Playwright manifest is unverified",
                    }
                )
            elif manifest.is_file():
                try:
                    found = _manifest_revisions(manifest)
                except MaintenanceError as exc:
                    unresolved_links.append({"link": str(entry), "reason": str(exc)})
                else:
                    if found:
                        revisions.update(found)
                        manifests.append(
                            {"path": str(manifest), "revisions": sorted(found)}
                        )
                    else:
                        unresolved_links.append(
                            {
                                "link": str(entry),
                                "reason": "manifest has no readable revisions",
                            }
                        )
            else:
                # Try resolving through the project's node_modules or mark the
                # reference unresolved so deletion fails closed.
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "target": target_text,
                        "reason": "referenced playwright-core browsers.json is missing",
                    }
                )
    return {
        "manifests": manifests,
        "revisions": sorted(revisions),
        "unresolved_links": unresolved_links,
    }


def playwright_inventory(
    cfg: dict,
    runner=None,
    *,
    runtime_root: Path | None = None,
    worktree_paths: list[str] | None = None,
    now=None,
) -> dict:
    root = Path(
        os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")
        )
    )
    refs = browser_references(
        cfg, runtime_root=runtime_root, worktree_paths=worktree_paths
    )
    if not root.exists():
        return {
            "ok": True,
            "root": str(root),
            "browsers": [],
            "references": refs,
            "custom_installations": _custom_browser_installations(cfg, runner),
            "report_only": False,
        }
    if root.is_symlink() or not root.is_dir():
        return {
            "ok": False,
            "root": str(root),
            "error": f"browser root is not a real directory: {root}",
            "browsers": [],
            "references": refs,
        }
    now_ts = (now or utcnow()).timestamp()
    retention_minutes = int(
        cfg.get("dedicated", {}).get("retention_minutes", {}).get("browsers", 43200)
    )
    try:
        children = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError as exc:
        return {
            "ok": False,
            "root": str(root),
            "error": f"could not list browser root: {exc}",
            "browsers": [],
            "references": refs,
        }
    browsers = []
    errors = []
    revision_set = set(refs["revisions"])
    unresolved = bool(refs["unresolved_links"])
    for child in children:
        if child.name == ".links" or child.is_symlink() or not child.is_dir():
            continue
        try:
            kib = _du_kib(child, runner)
            info = child.lstat()
        except (OSError, MaintenanceError) as exc:
            errors.append(str(exc))
            continue
        parts = child.name.rsplit("-", 1)
        revision = parts[-1] if len(parts) == 2 and parts[-1].isdigit() else None
        browser_name = _normalize_browser_name(parts[0]) if revision else child.name
        key = f"{browser_name}:{revision}" if revision else None
        age_minutes = (now_ts - info.st_mtime) / 60.0
        reasons = []
        if key and key in revision_set:
            reasons.append(
                f"browser revision {key} is referenced by a Playwright manifest"
            )
        if unresolved:
            reasons.append(
                "unresolved Playwright .links reference protects all browsers"
            )
        if key is None:
            reasons.append("browser directory does not have a readable revision")
        if age_minutes < retention_minutes:
            reasons.append(
                f"browser age {age_minutes:.1f}m is below {retention_minutes}m retention"
            )
        excluded = path_excluded(child, cfg) or exclusion_match(
            "browser", child.name, child.name, cfg
        )
        if excluded:
            reasons.append(excluded)
        eligible = not reasons
        try:
            browser_info = child.lstat()
            browser_token = f"dir:{child}:{browser_info.st_dev}:{browser_info.st_ino}"
        except OSError:
            browser_token = f"dir:{child}"
        browsers.append(
            {
                "name": child.name,
                "browser": browser_name,
                "version": revision,
                "path": str(child),
                "instance_token": browser_token,
                "size_kib": kib,
                "size_bytes": kib * KIB,
                "size_human": human_kib(kib),
                "age_minutes": age_minutes,
                "referenced": bool(key and key in revision_set),
                "duplicate": False,
                "obsolete_candidate": eligible,
                "protected_reasons": reasons,
                "cleanup_eligible": eligible,
                "protection_status": "managed" if eligible else "protected",
                "reference_analysis": (
                    "verified required by Playwright manifest"
                    if key and key in revision_set
                    else (
                        "unresolved reference fails closed"
                        if unresolved
                        else (
                            "no manifest reference; retained by age/retention"
                            if not eligible
                            else "no trusted manifest reference"
                        )
                    )
                ),
            }
        )
    # Mark duplicate installs of the same browser+revision (if multiple roots
    # are ever discovered by future extensions, exact names here are unique).
    names = {}
    for item in browsers:
        names.setdefault((item["browser"], item["version"]), []).append(item)
    for group in names.values():
        if len(group) > 1:
            for item in group:
                item["duplicate"] = True
    return {
        "ok": not errors,
        "root": str(root),
        "browsers": sorted(browsers, key=lambda item: item["size_kib"], reverse=True),
        "total_kib": sum(item["size_kib"] for item in browsers),
        "references": refs,
        "unresolved_references": unresolved,
        "custom_installations": _custom_browser_installations(cfg, runner),
        "retention_minutes": retention_minutes,
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": False,
        "deletion": "dedicated mode removes only unreferenced obsolete Playwright browser directories past retention",
    }


def _custom_browser_installations(cfg: dict, runner=None) -> list[dict]:
    results = []
    project = config.project_root()
    candidates = [
        project / "tools" / "chrome-headless-shell",
        project / "tools" / "chromium",
        Path.home() / ".cache" / "t3code" / "browser",
    ]
    for path in candidates:
        if not path.exists() or path.is_symlink():
            continue
        try:
            kib = _du_kib(path, runner)
        except MaintenanceError as exc:
            results.append({"path": str(path), "error": str(exc)})
            continue
        results.append(
            {
                "path": str(path),
                "size_kib": kib,
                "size_human": human_kib(kib),
                "report_only": True,
                "protection": "T3/custom browser installations are never deleted automatically",
            }
        )
    return results


def plan_browser_actions(
    browser_data: dict, cfg: dict, *, critical: bool = False
) -> list[dict]:
    actions = []
    critical_minutes = int(
        cfg.get("dedicated", {})
        .get("critical_retention_minutes", {})
        .get("browsers", 1440)
    )
    for entry in browser_data.get("browsers", []):
        if entry.get("cleanup_eligible"):
            actions.append(_browser_action(entry))
        elif critical:
            hard = [
                reason
                for reason in entry.get("protected_reasons", [])
                if not reason.startswith("browser age ")
            ]
            if not hard and entry.get("age_minutes", 0) >= critical_minutes:
                actions.append(_browser_action(entry, critical=True))
    return actions


def _browser_action(entry: dict, *, critical: bool = False) -> dict:
    root = Path(entry["path"]).parent
    return {
        "kind": "browser",
        "id": entry["name"],
        "name": entry["name"],
        "path": str(entry["path"]),
        "root": str(root),
        "stage": "browser-caches",
        "command": f"remove browser {entry['name']}",
        "instance_token": entry.get("instance_token"),
        "record_kind": "browser",
        "record_id": entry["name"],
        "action": "delete",
        "size_bytes": entry.get("size_bytes", 0),
        "reclaimable_estimate_bytes": entry.get("size_bytes", 0),
        "reason": (
            "critical-pressure unreferenced browser reclamation"
            if critical
            else "unreferenced obsolete Playwright browser past retention"
        ),
    }


def execute_browser_action(action: dict, cfg: dict) -> tuple[bool, str, dict]:
    path = Path(action["path"])
    root = Path(action["root"])
    ok, error = _remove_target(path, root, cfg)
    return ok, error, {"path": str(path)}


# ---------------------------------------------------------------------------
# Inventory observations for non-Docker resources


def host_observations(cache_data, log_data, runtime_data, browser_data) -> list[dict]:
    observations = []
    for entry in cache_data.get("entries", []):
        path = entry.get("path") or ""
        if not entry.get("key") or not path:
            continue
        size_kib = entry.get("size_kib")
        observations.append(
            {
                "kind": "cache",
                "id": entry["key"],
                "name": entry.get("resource") or entry["key"],
                "category": "package-caches",
                "instance_token": entry.get("instance_token") or f"path:{path}",
                "last_activity_at": None,
                "size_bytes": size_kib * KIB if type(size_kib) is int else None,
                "reclaimable_estimate_bytes": (
                    max(0, size_kib - int(entry.get("budget_mib") or 0) * 1024) * KIB
                    if type(size_kib) is int and entry.get("budget_mib")
                    else (size_kib * KIB if type(size_kib) is int else None)
                ),
                "recreatable": True,
                "references": [path],
                "protection_status": "managed"
                if entry.get("cleanup_eligible")
                else "protected",
                "protected_reasons": (
                    entry.get("protected_reasons")
                    or (
                        ["persistent data/installations are protected"]
                        if entry.get("persistent")
                        else []
                    )
                    or (
                        ["within configured cache budget and retention"]
                        if entry.get("ok")
                        else [entry.get("error") or "cache unavailable"]
                    )
                ),
                "cleanup_eligible": bool(entry.get("cleanup_eligible")),
                "cleanup_reason": (
                    "cache over budget or past retention"
                    if entry.get("cleanup_eligible")
                    else (
                        entry.get("error")
                        or "cache is within budget/retention or report-only"
                    )
                ),
                "details": {
                    "key": entry.get("key"),
                    "path": path,
                    "budget_mib": entry.get("budget_mib"),
                    "persistent": entry.get("persistent"),
                    "cleanup_strategy": entry.get("cleanup_strategy"),
                },
            }
        )
    for root in log_data.get("roots", []):
        for item in log_data.get("files", []):
            if item.get("root") != root:
                continue
            observations.append(
                {
                    "kind": "log",
                    "id": item["path"],
                    "name": item.get("name"),
                    "category": "logs",
                    "instance_token": item.get("instance_token")
                    or f"file:{item['path']}",
                    "last_activity_at": item.get("mtime"),
                    "size_bytes": item.get("size_bytes"),
                    "reclaimable_estimate_bytes": item.get("size_bytes"),
                    "recreatable": True,
                    "references": [item["path"]],
                    "protection_status": "protected"
                    if item.get("protected")
                    else "managed",
                    "protected_reasons": item.get("protected_reasons", []),
                    "cleanup_eligible": False,
                    "cleanup_reason": (
                        "active log file is protected"
                        if item.get("protected")
                        else "rotated log eligible when past compression/retention policy"
                    ),
                    "details": {
                        "rotated": item.get("rotated"),
                        "compressed": item.get("compressed"),
                        "root": item.get("root"),
                    },
                }
            )
    for entry in runtime_data.get("entries", []):
        observations.append(
            {
                "kind": "runtime",
                "id": entry["version"],
                "name": entry["version"],
                "category": "t3-runtime",
                "instance_token": entry.get("instance_token") or f"dir:{entry['path']}",
                "created_at": None,
                "last_activity_at": None,
                "size_bytes": entry.get("size_bytes"),
                "reclaimable_estimate_bytes": entry.get("size_bytes"),
                "recreatable": True,
                "references": [entry["path"]],
                "protection_status": entry.get("protection_status"),
                "protected_reasons": entry.get("protected_reasons", []),
                "cleanup_eligible": entry.get("cleanup_eligible"),
                "cleanup_reason": (
                    "old runtime version beyond current + rollback retention"
                    if entry.get("cleanup_eligible")
                    else "; ".join(entry.get("protected_reasons", []))
                ),
                "details": {
                    "path": entry["path"],
                    "current": entry.get("current"),
                    "kept_rollback": entry.get("kept_rollback"),
                },
            }
        )
    for entry in browser_data.get("browsers", []):
        key = entry["name"]
        observations.append(
            {
                "kind": "browser",
                "id": key,
                "name": entry.get("browser"),
                "category": "playwright-browsers",
                "instance_token": entry.get("instance_token")
                or f"dir:{entry.get('path')}",
                "size_bytes": entry.get("size_bytes"),
                "reclaimable_estimate_bytes": entry.get("size_bytes"),
                "recreatable": True,
                "references": [entry.get("path")],
                "protection_status": entry.get("protection_status"),
                "protected_reasons": entry.get("protected_reasons", []),
                "cleanup_eligible": entry.get("cleanup_eligible"),
                "cleanup_reason": (
                    "unreferenced obsolete browser past retention"
                    if entry.get("cleanup_eligible")
                    else "; ".join(entry.get("protected_reasons", []))
                ),
                "details": {
                    "path": entry.get("path"),
                    "version": entry.get("version"),
                    "browser": entry.get("browser"),
                },
            }
        )
    return observations
