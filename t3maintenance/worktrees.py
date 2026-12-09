"""Report-only worktree, scratch and build-output inventory."""

from __future__ import annotations

from pathlib import Path

from . import config
from .util import MaintenanceError, failure, human_kib, is_within, run


def _du(path: Path, runner, allow_protected: bool = True) -> int:
    if not path.exists() or path.is_symlink():
        return 0
    if not allow_protected and is_within(path, config.project_root()):
        raise MaintenanceError(f"refusing to measure protected path: {path}")
    proc = runner(["du", "-sk", "--", str(path)], timeout=300)
    if proc.returncode != 0:
        raise MaintenanceError(f"du failed for {path}: {failure(proc)}")
    parts = proc.stdout.split()
    if not parts or not parts[0].isdigit():
        raise MaintenanceError(f"du returned malformed data for {path}")
    return int(parts[0])


def _safe_entries(root: Path) -> list[Path]:
    try:
        return sorted(
            (
                entry
                for entry in root.iterdir()
                if entry.is_dir() and not entry.is_symlink()
            ),
            key=lambda entry: entry.name,
        )
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise MaintenanceError(f"could not list {root}: {exc}")


def _repo_worktrees(project: Path, runner) -> tuple[list[str], list[str], list[str]]:
    errors = []
    proc = runner(
        ["find", str(project), "-maxdepth", "5", "-name", ".git", "-print"], timeout=120
    )
    if proc.returncode != 0:
        return [], [f"worktree scan failed: {failure(proc)}"], []
    repos = sorted(
        {
            str(Path(line).parent)
            for line in proc.stdout.splitlines()
            if line.strip() and not Path(line).parent.is_symlink()
        }
    )
    paths = []
    for repo in repos:
        listing = runner(
            ["git", "-C", repo, "worktree", "list", "--porcelain"], timeout=60
        )
        if listing.returncode != 0:
            errors.append(f"{repo}: {failure(listing)}")
            continue
        seen_main = False
        for line in listing.stdout.splitlines():
            if not line.startswith("worktree "):
                continue
            path = line[len("worktree ") :]
            if not seen_main:
                seen_main = True
                continue
            if path and not Path(path).is_symlink():
                paths.append(path)
    return sorted(set(paths)), errors, repos


def _top_sizes(base: Path, names: list[str], runner) -> dict:
    result = {}
    for name in names:
        candidate = base / name
        if candidate.exists() and candidate.is_dir() and not candidate.is_symlink():
            try:
                result[name] = _du(candidate, runner)
            except MaintenanceError:
                result[name] = 0
        else:
            result[name] = 0
    return result


def worktree_inventory(snapshot, runner=None) -> dict:
    runner = runner or run
    project = config.project_root()
    paths, errors, repos = _repo_worktrees(project, runner)
    referenced = snapshot.worktree_paths() if snapshot and snapshot.verified else set()
    records = []
    total = 0
    for path in paths:
        try:
            kib = _du(Path(path), runner)
        except MaintenanceError as exc:
            errors.append(str(exc))
            continue
        total += kib
        base = Path(path)
        sizes = _top_sizes(
            base,
            ["node_modules", ".venv", "venv", "dist", "build", ".next", "out"],
            runner,
        )
        records.append(
            {
                "path": path,
                "size_kib": kib,
                "size_human": human_kib(kib),
                "node_modules_kib": sizes["node_modules"],
                "node_modules_human": human_kib(sizes["node_modules"]),
                "venv_kib": max(sizes[".venv"], sizes["venv"]),
                "build_output_kib": max(
                    sizes["dist"], sizes["build"], sizes[".next"], sizes["out"]
                ),
                "orphan_candidate": bool(
                    snapshot and snapshot.verified and path not in referenced
                ),
                "protection": "report-only; T3 Code owns worktree removal",
            }
        )
    return {
        "ok": not errors,
        "root": str(project),
        "repositories": repos,
        "count": len(records),
        "total_kib": total,
        "total_human": human_kib(total),
        "paths": sorted(records, key=lambda item: item["size_kib"], reverse=True),
        "t3_reference_state": "verified"
        if snapshot and snapshot.verified
        else "unavailable",
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": True,
        "deletion": "never automatic; node_modules and source repositories are untouched",
    }


def scratch_inventory(snapshot, runner=None) -> dict:
    runner = runner or run
    root = config.scratch_root()
    errors = []
    try:
        entries = _safe_entries(root)
    except MaintenanceError as exc:
        return {
            "ok": False,
            "root": str(root),
            "entries": [],
            "error": str(exc),
            "report_only": True,
        }
    records = []
    total = 0
    known_ids = set(snapshot.threads) if snapshot and snapshot.verified else set()
    for entry in entries:
        try:
            kib = _du(entry, runner)
        except MaintenanceError as exc:
            errors.append(str(exc))
            continue
        total += kib
        candidate = bool(known_ids) and not any(
            thread_id in entry.name for thread_id in known_ids
        )
        records.append(
            {
                "name": entry.name,
                "path": str(entry),
                "size_kib": kib,
                "size_human": human_kib(kib),
                "orphan_candidate": candidate,
                "protection": "report-only; active and resumable scratch folders are never removed",
            }
        )
    return {
        "ok": not errors,
        "root": str(root),
        "count": len(records),
        "total_kib": total,
        "total_human": human_kib(total),
        "entries": sorted(records, key=lambda item: item["size_kib"], reverse=True),
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": True,
        "deletion": "never automatic",
    }
