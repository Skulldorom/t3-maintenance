"""Reporting for package caches, browser caches and global installations."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from . import config
from .util import MaintenanceError, failure, human_kib, is_within, run

APT_CACHE_PATH = Path("/var/cache/apt/archives")

MANUAL_CACHE_COMMANDS = {
    "npm download cache": "npm cache clean --force",
    "npx cache": "npm cache npx rm --force",
    "pip cache": "pip cache purge",
    "pnpm store": "pnpm store prune",
    "APT download cache": "apt-get clean",
}


def protected_paths(cfg: dict | None = None) -> list[Path]:
    paths = [
        config.scratch_root(),
        config.project_root(),
        Path("/var/lib/docker"),
        Path("/var/lib/containerd"),
        Path.home() / ".cache" / "ms-playwright",
    ]
    conversation = config.protected_conversation()
    if conversation:
        paths.append(conversation)
    if cfg:
        paths.extend(Path(item) for item in cfg.get("protected_paths", []))
    return paths


def is_protected(path, cfg: dict | None = None) -> bool:
    for protected in protected_paths(cfg):
        if is_within(Path(path), protected):
            return True
    return False


def _tool_fallback_dirs() -> list[Path]:
    """Common per-user install locations that systemd leaves off PATH."""
    home = Path.home()
    return [
        Path("/usr/local/bin"),
        home / ".local" / "bin",
        home / ".cargo" / "bin",
        home / ".local" / "share" / "pnpm",
    ]


def trusted_executable(path: Path) -> bool:
    """A regular executable that only root or this user could have written."""
    try:
        info = Path(path).resolve().stat()
    except (OSError, RuntimeError):
        return False
    return bool(
        stat.S_ISREG(info.st_mode)
        and info.st_uid in {0, os.geteuid()}
        and not info.st_mode & 0o022
        and os.access(path, os.X_OK)
    )


def locate_cache(runner, names, args) -> tuple[str | None, Path | None, str | None]:
    """Ask a package manager for its cache path.

    Returns ``(tool, path, error)``. ``tool`` is the exact command that
    answered, and is ``None`` only when the tool is not installed.
    """
    for name in names:
        candidates = [name] + [
            str(directory / name)
            for directory in _tool_fallback_dirs()
            if trusted_executable(directory / name)
        ]
        for tool in candidates:
            proc = runner([tool, *args], timeout=30)
            if proc.returncode == 127:
                continue
            path, error = _parse_path(proc, [tool, *args])
            return tool, path, error
    return None, None, None


def _command_path(runner, args) -> tuple[Path | None, str | None]:
    return _parse_path(runner(args, timeout=30), args)


def _parse_path(proc, args) -> tuple[Path | None, str | None]:
    if proc.returncode != 0:
        return None, failure(proc)
    value = (proc.stdout.strip().splitlines() or [""])[-1].strip()
    path = Path(value)
    if not value or not path.is_absolute():
        return None, f"{' '.join(args)} returned an invalid path"
    return path, None


def _du_kib(
    path: Path, runner=None, cfg: dict | None = None, allow_protected: bool = False
) -> int:
    if not path.exists():
        return 0
    if path.is_symlink():
        raise MaintenanceError(f"refusing to measure symlinked path: {path}")
    if is_protected(path, cfg) and not allow_protected:
        # Measuring protected data is allowed only by its owner inventory. All
        # cache paths are checked before reaching this point.
        raise MaintenanceError(f"refusing to measure protected path: {path}")
    proc = (runner or run)(["du", "-sk", "--", str(path)], timeout=120)
    if proc.returncode != 0:
        raise MaintenanceError(f"du failed for {path}: {failure(proc)}")
    parts = proc.stdout.split()
    if not parts or not parts[0].isdigit():
        raise MaintenanceError(f"du returned malformed data for {path}")
    return int(parts[0])


def _directory_entries(path: Path) -> list[Path]:
    try:
        return sorted(
            (entry for entry in path.iterdir() if not entry.is_symlink()),
            key=lambda entry: entry.name,
        )
    except OSError as exc:
        raise MaintenanceError(f"could not list {path}: {exc}")


def _cache_entry(
    label: str, path: Path | None, runner, cfg, tool=None, error=None
) -> dict:
    if path is None:
        return {
            "ok": False,
            "resource": label,
            "tool": tool,
            "error": error or "path unavailable",
        }
    if is_protected(path, cfg):
        return {
            "ok": False,
            "resource": label,
            "path": str(path),
            "error": "refusing protected cache path",
        }
    try:
        kib = _du_kib(path, runner, cfg)
    except MaintenanceError as exc:
        return {"ok": False, "resource": label, "path": str(path), "error": str(exc)}
    return {
        "ok": True,
        "resource": label,
        "tool": tool,
        "path": str(path),
        "size_kib": kib,
        "size_human": human_kib(kib),
        "manual_command": MANUAL_CACHE_COMMANDS.get(label),
        "automatic": False,
    }


def cache_inventory(runner=None, cfg: dict | None = None) -> dict:
    runner = runner or run
    cfg = cfg or {}
    home = Path.home()
    xdg_cache = Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache")
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    located = {
        "npm": locate_cache(runner, ["npm"], ["config", "get", "cache"]),
        "uv": locate_cache(runner, ["uv"], ["cache", "dir"]),
        "pip": locate_cache(runner, ["pip", "pip3"], ["cache", "dir"]),
        "pnpm": locate_cache(runner, ["pnpm"], ["store", "path"]),
    }
    # A tool that is not installed is not an inventory failure. Leftovers at
    # its default location are still measured and reported.
    defaults = {
        "npm": home / ".npm",
        "uv": xdg_cache / "uv",
        "pip": xdg_cache / "pip",
        "pnpm": xdg_data / "pnpm" / "store",
    }
    for key, (tool, path, error) in located.items():
        if tool is None:
            located[key] = (None, defaults[key], None)

    def entry(label, key, child=None):
        tool, path, error = located[key]
        target = path / child if path is not None and child else path
        return _cache_entry(label, target, runner, cfg, tool=tool, error=error)

    corepack_path = Path(
        os.environ.get("COREPACK_HOME", str(home / ".cache" / "node" / "corepack"))
    )
    entries = [
        entry("npm download cache", "npm", "_cacache"),
        entry("npx cache", "npm", "_npx"),
        entry("uv cache", "uv"),
        entry("pip cache", "pip"),
        entry("pnpm store", "pnpm"),
        _cache_entry("Corepack cache", corepack_path, runner, cfg),
        _cache_entry("APT download cache", APT_CACHE_PATH, runner, cfg),
    ]
    labels = {
        "npm": "npm download cache",
        "uv": "uv cache",
        "pip": "pip cache",
        "pnpm": "pnpm store",
    }
    errors = [
        {"resource": labels[key], "error": error}
        for key, (_tool, _path, error) in located.items()
        if error
    ]
    return {
        "ok": all(entry["ok"] for entry in entries),
        "entries": entries,
        "command_errors": errors,
        "destructive_policy": {
            "npm": "manual only",
            "npx": "manual only",
            "pip": "manual only",
            "pnpm": "manual only",
            "corepack": "manual only",
            "apt": "manual only",
            "uv": "native concurrency-safe uv cache prune only",
        },
    }


def uv_cache_inventory(runner=None, cfg=None) -> dict:
    for entry in cache_inventory(runner, cfg)["entries"]:
        if entry["resource"] == "uv cache":
            return entry
    return {"ok": False, "error": "uv cache entry missing"}


def playwright_inventory(runner=None, cfg: dict | None = None) -> dict:
    root = Path(
        os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")
        )
    )
    if not root.exists():
        return {"ok": True, "root": str(root), "browsers": [], "report_only": True}
    browsers = []
    errors = []
    try:
        entries = _directory_entries(root)
    except MaintenanceError as exc:
        return {"ok": False, "root": str(root), "error": str(exc), "report_only": True}
    for entry in entries:
        if not entry.is_dir():
            continue
        try:
            kib = _du_kib(entry, runner, cfg, allow_protected=True)
        except MaintenanceError as exc:
            errors.append(str(exc))
            continue
        parts = entry.name.split("-")
        revision = parts[-1] if parts and parts[-1].isdigit() else None
        browsers.append(
            {
                "name": entry.name,
                "version": revision,
                "size_kib": kib,
                "size_human": human_kib(kib),
                "obsolete_candidate": False,
                "reference_analysis": "not attempted: browser revisions can be referenced by unseen projects",
            }
        )
    return {
        "ok": not errors,
        "root": str(root),
        "browsers": browsers,
        "total_kib": sum(item["size_kib"] for item in browsers),
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": True,
        "deletion": "never automatic",
    }


def _scan_executables(path: Path, max_depth: int = 4) -> list[dict]:
    result = []
    base_depth = len(path.parts)
    for current, dirs, files in os.walk(path, followlinks=False):
        current_path = Path(current)
        if len(current_path.parts) - base_depth > max_depth:
            dirs[:] = []
            continue
        dirs[:] = [name for name in dirs if not (current_path / name).is_symlink()]
        for name in files:
            candidate = current_path / name
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if not info.st_mode & 0o111:
                continue
            result.append(
                {
                    "path": str(candidate),
                    "name": name,
                    "size_bytes": info.st_size,
                    "inode": info.st_ino,
                    "nlink": info.st_nlink,
                }
            )
    return result


def global_software_inventory(
    runner=None, cfg: dict | None = None, size_threshold_kib: int = 512 * 1024
) -> dict:
    runner = runner or run
    root, error = _command_path(runner, ["npm", "root", "-g"])
    if root is None:
        return {"ok": False, "error": error, "packages": [], "report_only": True}
    packages = []
    errors = []
    try:
        entries = _directory_entries(root)
    except MaintenanceError as exc:
        return {"ok": False, "error": str(exc), "packages": [], "report_only": True}
    for entry in entries:
        if not entry.is_dir():
            continue
        try:
            kib = _du_kib(entry, runner, cfg)
        except MaintenanceError as exc:
            errors.append(str(exc))
            continue
        record = {
            "name": entry.name,
            "path": str(entry),
            "size_kib": kib,
            "size_human": human_kib(kib),
            "unusually_large": kib >= size_threshold_kib,
        }
        if "opencode" in entry.name.lower():
            executables = _scan_executables(entry)
            groups: dict[int, list] = {}
            for item in executables:
                groups.setdefault(item["inode"], []).append(item)
            record["opencode_platform_binaries"] = [
                {
                    "inode": inode,
                    "paths": [item["path"] for item in items],
                    "nlink": items[0]["nlink"],
                    "hard_linked": len(items) > 1 or items[0]["nlink"] > 1,
                    "independent_files": items[0]["nlink"] <= 1 and len(items) == 1,
                }
                for inode, items in sorted(groups.items())
                if any(item["name"].startswith("opencode-") for item in items)
            ]
        packages.append(record)
    return {
        "ok": not errors,
        "root": str(root),
        "packages": sorted(packages, key=lambda item: item["size_kib"], reverse=True),
        "errors": errors[:3],
        "report_only": True,
        "deletion": "never automatic; optional dependencies and agent installations are untouched",
    }
