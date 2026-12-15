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
    "npx cache": 'rm -rf "$HOME/.npm/_npx"',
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


def _command_path(runner, args) -> tuple[Path | None, str | None]:
    proc = runner(args, timeout=30)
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


def _cache_entry(label: str, path: Path | None, runner, cfg) -> dict:
    if path is None:
        return {"ok": False, "resource": label, "error": "path unavailable"}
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
        "path": str(path),
        "size_kib": kib,
        "size_human": human_kib(kib),
        "manual_command": MANUAL_CACHE_COMMANDS.get(label),
        "automatic": False,
    }


def cache_inventory(runner=None, cfg: dict | None = None) -> dict:
    runner = runner or run
    cfg = cfg or {}
    npm_path, npm_error = _command_path(runner, ["npm", "config", "get", "cache"])
    uv_path, uv_error = _command_path(runner, ["uv", "cache", "dir"])
    pip_path, pip_error = _command_path(runner, ["pip", "cache", "dir"])
    pnpm_path, pnpm_error = _command_path(runner, ["pnpm", "store", "path"])
    corepack_path = Path(
        os.environ.get(
            "COREPACK_HOME", str(Path.home() / ".cache" / "node" / "corepack")
        )
    )
    apt_path = APT_CACHE_PATH
    entries = [
        _cache_entry(
            "npm download cache",
            (npm_path / "_cacache") if npm_path else None,
            runner,
            cfg,
        ),
        _cache_entry(
            "npx cache", (npm_path / "_npx") if npm_path else None, runner, cfg
        ),
        _cache_entry("uv cache", uv_path, runner, cfg),
        _cache_entry("pip cache", pip_path, runner, cfg),
        _cache_entry("pnpm store", pnpm_path, runner, cfg),
        _cache_entry("Corepack cache", corepack_path, runner, cfg),
        _cache_entry("APT download cache", apt_path, runner, cfg),
    ]
    errors = [
        {"resource": "npm download cache", "error": npm_error} if npm_error else None,
        {"resource": "uv cache", "error": uv_error} if uv_error else None,
        {"resource": "pip cache", "error": pip_error} if pip_error else None,
        {"resource": "pnpm store", "error": pnpm_error} if pnpm_error else None,
    ]
    return {
        "ok": all(entry["ok"] for entry in entries),
        "entries": entries,
        "command_errors": [error for error in errors if error],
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
