#!/usr/bin/env python3
"""Small, temporary T3 Code disk maintenance utility.

Only native cache/GC commands are used. Scratch directories, worktrees,
Docker volumes/containers and project data are never deleted.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG = {
    "cleanup_threshold": 75,
    "critical_threshold": 85,
    "target_threshold": 60,
    "automatic_cleanup": False,
    "automatic_stages": {
        "docker-build-cache": False,
        "docker-images": False,
        "uv-cache": False,
    },
}
AUTOMATIC_STAGE_KEYS = tuple(DEFAULT_CONFIG["automatic_stages"])


class MaintenanceError(RuntimeError):
    pass


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def base_dir() -> Path:
    return _env_path("T3_MAINT_BASE", Path("/opt/t3-maintenance"))


def config_path() -> Path:
    return _env_path("T3_MAINT_CONFIG", base_dir() / "config.json")


def project_root() -> Path:
    return _env_path("T3_MAINT_PROJECT_ROOT", Path("/opt/t3code"))


def scratch_root() -> Path:
    return _env_path("T3_MAINT_SCRATCH_ROOT", Path("/opt/t3code/scratch"))


def protected_conversation() -> Path:
    return _env_path("T3_MAINT_PROTECTED_CONVERSATION", scratch_root())


def lock_path() -> Path:
    return base_dir() / "maintenance.lock"


def validate_config(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise MaintenanceError("config must be a JSON object")
    unknown = set(raw) - set(DEFAULT_CONFIG)
    if unknown:
        raise MaintenanceError("unknown config keys: " + ", ".join(sorted(unknown)))

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(raw)

    for key in ("cleanup_threshold", "critical_threshold", "target_threshold"):
        value = cfg.get(key)
        if type(value) is not int or not 0 <= value <= 100:
            raise MaintenanceError(f"{key} must be an integer from 0 to 100")

    if not (
        cfg["target_threshold"]
        < cfg["cleanup_threshold"]
        < cfg["critical_threshold"]
    ):
        raise MaintenanceError(
            "thresholds must satisfy target_threshold < cleanup_threshold < critical_threshold"
        )

    if type(cfg.get("automatic_cleanup")) is not bool:
        raise MaintenanceError("automatic_cleanup must be true or false")

    stages = cfg.get("automatic_stages")
    if not isinstance(stages, dict):
        raise MaintenanceError("automatic_stages must be an object")
    for key, value in stages.items():
        if key not in AUTOMATIC_STAGE_KEYS:
            raise MaintenanceError(f"stage is not automatic-safe: {key}")
        if type(value) is not bool:
            raise MaintenanceError(f"automatic_stages.{key} must be true or false")
    merged = {key: False for key in AUTOMATIC_STAGE_KEYS}
    merged.update(stages)
    cfg["automatic_stages"] = merged
    return cfg


def load_config() -> dict:
    path = config_path()
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        raise MaintenanceError(f"config not found: {path}")
    except (OSError, ValueError) as exc:
        raise MaintenanceError(f"config unreadable: {path}: {exc}")
    return validate_config(raw)


def human_kib(kib: int) -> str:
    value = float(kib)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "KiB" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def run(args, timeout: int = 60):
    try:
        return subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "command timed out")
    except Exception as exc:  # command missing, permissions, etc.
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def _failure(proc) -> str:
    text = (proc.stderr or proc.stdout or "").strip()
    return text[-600:] if text else f"exit {proc.returncode}"


def disk_usage(path=None, runner=None) -> dict:
    runner = runner or run
    target = str(path or Path("/"))
    proc = runner(["df", "-Pk", target])
    if proc.returncode != 0:
        raise MaintenanceError(f"df failed for {target}: {_failure(proc)}")
    rows = [row for row in proc.stdout.splitlines() if row.strip()]
    if len(rows) < 2:
        raise MaintenanceError("df returned no data row")
    fields = rows[-1].split()
    if len(fields) < 6:
        raise MaintenanceError("df returned malformed data")
    try:
        total = int(fields[1])
        used = int(fields[2])
        available = int(fields[3])
        percent = int(fields[4].rstrip("%"))
    except (ValueError, IndexError) as exc:
        raise MaintenanceError(f"df returned malformed data: {exc}")
    if total <= 0 or not 0 <= percent <= 100:
        raise MaintenanceError("df returned invalid usage values")
    return {
        "path": target,
        "filesystem": fields[0],
        "total_kib": total,
        "used_kib": used,
        "available_kib": available,
        "percent": percent,
        "total_human": human_kib(total),
        "used_human": human_kib(used),
        "available_human": human_kib(available),
    }


def disk_state(runner=None) -> dict:
    """Worst usage across the root filesystem and the T3 Code project filesystem."""
    runner = runner or run
    paths = [Path("/"), project_root(), Path.home()]
    docker_root = runner(["docker", "info", "--format", "{{.DockerRootDir}}"])
    if docker_root.returncode == 0:
        candidate = Path((docker_root.stdout.strip().splitlines() or [""])[-1])
        if str(candidate) and candidate.is_absolute():
            paths.append(candidate)
    states = []
    errors = []
    seen = set()
    for path in paths:
        try:
            state = disk_usage(path, runner)
        except MaintenanceError as exc:
            if str(path) == "/":
                raise
            errors.append(f"{path}: {exc}")
            continue
        if state["filesystem"] in seen:
            continue
        seen.add(state["filesystem"])
        states.append(state)
    if not states:
        raise MaintenanceError("no filesystem could be measured")
    worst = max(states, key=lambda item: item["percent"])
    result = dict(worst)
    result["filesystems"] = states
    result["measurement_errors"] = errors
    return result


def _filesystem_available(state: dict) -> dict:
    items = state.get("filesystems") or [state]
    return {
        item["filesystem"]: item["available_kib"]
        for item in items
        if "filesystem" in item and "available_kib" in item
    }


def _reclaimed_kib(before: dict, after: dict) -> int:
    before_fs = _filesystem_available(before)
    after_fs = _filesystem_available(after)
    return sum(
        max(0, after_fs[filesystem] - before_fs[filesystem])
        for filesystem in set(before_fs) & set(after_fs)
    )


def _du_kib(path: Path, runner) -> int:
    if not path.exists():
        return 0
    proc = runner(["du", "-sk", str(path)])
    if proc.returncode != 0:
        raise MaintenanceError(f"du failed for {path}: {_failure(proc)}")
    parts = proc.stdout.split()
    if not parts or not parts[0].isdigit():
        raise MaintenanceError(f"du returned malformed data for {path}")
    return int(parts[0])


def docker_inventory(runner=None) -> dict:
    runner = runner or run
    proc = runner(["docker", "system", "df", "--format", "{{json .}}"])
    if proc.returncode != 0:
        return {"ok": False, "error": _failure(proc)}
    rows = []
    try:
        for line in proc.stdout.splitlines():
            if line.strip():
                rows.append(json.loads(line))
    except ValueError as exc:
        return {"ok": False, "error": f"malformed docker system df output: {exc}"}
    by_type = {row.get("Type"): row for row in rows if isinstance(row, dict)}
    if "Images" not in by_type or "Build Cache" not in by_type:
        return {"ok": False, "error": "docker system df did not report images and build cache"}
    images = by_type["Images"]
    cache = by_type["Build Cache"]
    return {
        "ok": True,
        "images": {
            "count": images.get("TotalCount"),
            "size": images.get("Size"),
            "reclaimable": images.get("Reclaimable"),
        },
        "build_cache": {
            "count": cache.get("TotalCount"),
            "size": cache.get("Size"),
            "reclaimable": cache.get("Reclaimable"),
        },
        "containers": by_type.get("Containers", {}).get("TotalCount"),
        "volumes": by_type.get("Local Volumes", {}).get("TotalCount"),
    }


def npm_inventory(runner=None) -> dict:
    runner = runner or run
    proc = runner(["npm", "config", "get", "cache"])
    if proc.returncode != 0:
        return {"ok": False, "error": _failure(proc)}
    cache = Path((proc.stdout.strip().splitlines() or [""])[-1])
    if not str(cache) or not cache.is_absolute():
        return {"ok": False, "error": "npm config get cache returned an invalid path"}
    if is_protected(cache):
        return {"ok": False, "error": f"refusing protected npm cache path: {cache}", "cache_dir": str(cache)}
    try:
        downloads = _du_kib(cache / "_cacache", runner)
        npx = _du_kib(cache / "_npx", runner)
    except MaintenanceError as exc:
        return {"ok": False, "error": str(exc), "cache_dir": str(cache)}
    return {
        "ok": True,
        "cache_dir": str(cache),
        "download_kib": downloads,
        "download_human": human_kib(downloads),
        "npx_kib": npx,
        "npx_human": human_kib(npx),
    }


def uv_inventory(runner=None) -> dict:
    runner = runner or run
    proc = runner(["uv", "cache", "dir"])
    if proc.returncode != 0:
        return {"ok": False, "error": _failure(proc)}
    cache = Path((proc.stdout.strip().splitlines() or [""])[-1])
    if not str(cache) or not cache.is_absolute():
        return {"ok": False, "error": "uv cache dir returned an invalid path"}
    if is_protected(cache):
        return {"ok": False, "error": f"refusing protected uv cache path: {cache}", "cache_dir": str(cache)}
    try:
        size = _du_kib(cache, runner)
    except MaintenanceError as exc:
        return {"ok": False, "error": str(exc), "cache_dir": str(cache)}
    return {
        "ok": True,
        "cache_dir": str(cache),
        "size_kib": size,
        "size_human": human_kib(size),
    }


def scratch_inventory(runner=None) -> dict:
    runner = runner or run
    root = scratch_root()
    try:
        entries = [entry for entry in root.iterdir() if entry.is_dir()]
    except OSError as exc:
        return {"ok": False, "error": f"scratch inventory failed: {exc}", "root": str(root)}
    top = []
    total = 0
    errors = []
    for entry in entries:
        try:
            kib = _du_kib(entry, runner)
        except MaintenanceError as exc:
            errors.append(str(exc))
            continue
        total += kib
        top.append({"name": entry.name, "path": str(entry), "kib": kib, "human": human_kib(kib)})
    top.sort(key=lambda item: item["kib"], reverse=True)
    return {
        "ok": not errors,
        "root": str(root),
        "count": len(entries),
        "total_kib": total,
        "total_human": human_kib(total),
        "top": top[:5],
        "error": "; ".join(errors[:3]) if errors else None,
    }


def worktree_inventory(runner=None) -> dict:
    runner = runner or run
    root = project_root()
    proc = runner(["find", str(root), "-maxdepth", "5", "-name", ".git", "-print"])
    if proc.returncode != 0:
        return {"ok": False, "error": f"worktree inventory failed: {_failure(proc)}", "root": str(root)}
    repos = sorted({Path(line).parent for line in proc.stdout.splitlines() if line.strip()})
    paths = []
    errors = []
    for repo in repos:
        proc = runner(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
        if proc.returncode != 0:
            errors.append(f"{repo}: {_failure(proc)}")
            continue
        current = None
        seen_main = False
        for line in proc.stdout.splitlines():
            if line.startswith("worktree "):
                current = line[len("worktree "):]
                if not seen_main:
                    seen_main = True  # main worktree is project data, not a linked worktree
                elif current:
                    paths.append(current)
    total = 0
    worktrees = []
    for path in sorted(set(paths)):
        try:
            kib = _du_kib(Path(path), runner)
        except MaintenanceError as exc:
            errors.append(str(exc))
            continue
        total += kib
        worktrees.append({"path": path, "kib": kib, "human": human_kib(kib)})
    return {
        "ok": not errors,
        "root": str(root),
        "count": len(worktrees),
        "total_kib": total,
        "total_human": human_kib(total),
        "paths": worktrees,
        "error": "; ".join(errors[:3]) if errors else None,
    }


def inventory(runner=None) -> dict:
    runner = runner or run
    return {
        "docker": docker_inventory(runner),
        "npm": npm_inventory(runner),
        "uv": uv_inventory(runner),
        "scratch": scratch_inventory(runner),
        "worktrees": worktree_inventory(runner),
    }


def mode_label(cfg: dict) -> str:
    enabled = [key for key, value in cfg["automatic_stages"].items() if value]
    if cfg["automatic_cleanup"] and enabled:
        return "automatic: " + ", ".join(enabled)
    return "monitoring-only"


def warnings_for(disk: dict, cfg: dict, inv: dict | None = None) -> list:
    warnings = []
    percent = disk["percent"]
    if percent >= cfg["critical_threshold"]:
        warnings.append(
            f"CRITICAL: disk usage {percent}% is at or above the {cfg['critical_threshold']}% critical threshold"
        )
    elif percent >= cfg["cleanup_threshold"]:
        warnings.append(
            f"WARNING: disk usage {percent}% is at or above the {cfg['cleanup_threshold']}% cleanup threshold"
        )
    if percent >= cfg["cleanup_threshold"]:
        enabled = [key for key, value in cfg["automatic_stages"].items() if value]
        if not cfg["automatic_cleanup"]:
            warnings.append("monitoring-only: automatic cleanup is disabled")
        elif not enabled:
            warnings.append("automatic_cleanup is true but no automatic stages are enabled")
        else:
            warnings.append("automatic cleanup enabled for: " + ", ".join(enabled))
    for error in disk.get("measurement_errors", []):
        warnings.append(f"disk measurement failed: {error}")
    if inv:
        labels = {
            "docker": "Docker",
            "npm": "npm",
            "uv": "uv",
            "scratch": "scratch",
            "worktrees": "worktrees",
        }
        for key, label in labels.items():
            item = inv.get(key, {})
            if not item.get("ok"):
                warnings.append(f"inventory failed for {label}: {item.get('error', 'unknown error')}")
    return warnings


def _summary(disk: dict, inv: dict) -> dict:
    docker = inv["docker"]
    npm = inv["npm"]
    uv = inv["uv"]
    scratch = inv["scratch"]
    worktrees = inv["worktrees"]
    return {
        "disk": {
            "percent": disk["percent"],
            "available": disk["available_human"],
            "available_kib": disk["available_kib"],
            "used": disk["used_human"],
            "total": disk["total_human"],
            "filesystem": disk["filesystem"],
            "filesystems": disk.get("filesystems", []),
            "measurement_errors": disk.get("measurement_errors", []),
        },
        "docker": {
            "ok": docker.get("ok"),
            "images": docker.get("images"),
            "build_cache": docker.get("build_cache"),
            "error": docker.get("error"),
        },
        "caches": {
            "npm": npm.get("download_human") if npm.get("ok") else None,
            "npm_kib": npm.get("download_kib") if npm.get("ok") else None,
            "npx": npm.get("npx_human") if npm.get("ok") else None,
            "npx_kib": npm.get("npx_kib") if npm.get("ok") else None,
            "uv": uv.get("size_human") if uv.get("ok") else None,
            "uv_kib": uv.get("size_kib") if uv.get("ok") else None,
            "npm_error": npm.get("error") if not npm.get("ok") else None,
            "uv_error": uv.get("error") if not uv.get("ok") else None,
        },
        "scratch": {
            "total": scratch.get("total_human"),
            "total_kib": scratch.get("total_kib"),
            "count": scratch.get("count"),
            "top_five": scratch.get("top", []),
            "error": scratch.get("error"),
        },
        "worktrees": {
            "total": worktrees.get("total_human"),
            "total_kib": worktrees.get("total_kib"),
            "count": worktrees.get("count"),
            "paths": worktrees.get("paths", []),
            "error": worktrees.get("error"),
        },
    }


def status_report(cfg=None, runner=None) -> dict:
    cfg = cfg or load_config()
    runner = runner or run
    disk = disk_state(runner=runner)
    inv = inventory(runner)
    report = {
        "mode": mode_label(cfg),
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
        },
        "warnings": warnings_for(disk, cfg, inv),
    }
    report.update(_summary(disk, inv))
    return report


def audit_report(cfg=None, runner=None) -> dict:
    cfg = cfg or load_config()
    runner = runner or run
    disk = disk_state(runner=runner)
    inv = inventory(runner)
    report = {
        "mode": mode_label(cfg),
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
        },
        "disk": {
            "percent": disk["percent"],
            "available": disk["available_human"],
            "available_kib": disk["available_kib"],
            "used": disk["used_human"],
            "total": disk["total_human"],
            "filesystem": disk["filesystem"],
            "filesystems": disk.get("filesystems", []),
            "measurement_errors": disk.get("measurement_errors", []),
        },
        "inventory": inv,
        "protected_paths": [str(path) for path in protected_paths()],
        "manual_only": [dict(item) for item in MANUAL_ONLY],
        "warnings": warnings_for(disk, cfg, inv),
    }
    report.update(_summary(disk, inv))
    return report


def protected_paths() -> list:
    return [
        scratch_root(),
        project_root(),
        protected_conversation(),
        Path("/var/lib/docker"),
        Path("/var/lib/containerd"),
        Path.home() / ".cache" / "ms-playwright",
    ]


def is_protected(path) -> bool:
    candidate = Path(path).resolve()
    for protected in protected_paths():
        protected = protected.resolve()
        if candidate == protected or protected in candidate.parents:
            return True
    return False


def acquire_lock():
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise MaintenanceError("another maintenance run holds the lock")
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def release_lock(handle) -> None:
    if handle is not None:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


@dataclass(frozen=True)
class Stage:
    key: str
    label: str
    command: tuple
    inventory_key: str
    automatic: bool
    manual: bool
    concurrency_safety: str


STAGES = (
    Stage(
        "docker-build-cache",
        "Docker build cache",
        ("docker", "builder", "prune", "--force"),
        "docker",
        True,
        True,
        "native Docker daemon GC; in-use cache is kept even during builds",
    ),
    Stage(
        "docker-images",
        "Unused Docker images",
        ("docker", "image", "prune", "--all", "--force"),
        "docker",
        True,
        True,
        "native Docker daemon GC; images referenced by containers are kept",
    ),
    Stage(
        "uv-cache",
        "uv cache",
        ("uv", "cache", "prune"),
        "uv",
        True,
        True,
        "native uv cache lock",
    ),
)

MANUAL_ONLY = (
    {
        "resource": "npx cache",
        "reason": "no concurrency-safe native npx cache command",
        "command": 'rm -rf "$HOME/.npm/_npx"',
    },
    {
        "resource": "npm download cache",
        "reason": "manual-only; no proof that an npm install is inactive",
        "command": "npm cache clean --force",
    },
)


def cleanup(
    cfg: dict,
    dry_run: bool = False,
    automatic: bool = False,
    force: bool = False,
    runner=None,
    disk_fn=None,
    use_lock: bool = True,
) -> dict:
    runner = runner or run
    disk_fn = disk_fn or (lambda: disk_state(runner=runner))
    handle = acquire_lock() if use_lock else None
    try:
        before = disk_fn()
        report = {
            "mode": mode_label(cfg),
            "invocation": "automatic" if automatic else "manual",
            "dry_run": dry_run,
            "automatic": automatic,
            "thresholds": {
                "cleanup": cfg["cleanup_threshold"],
                "critical": cfg["critical_threshold"],
                "target": cfg["target_threshold"],
            },
            "disk_before": before,
            "actions": [],
            "manual_only": [dict(item) for item in MANUAL_ONLY],
            "failures": [],
            "reclaimed_kib": 0,
            "reclaimed_human": "0 KiB",
            "reclaimed_measurement": "df available-space delta on monitored filesystems; may include concurrent activity",
        }

        if before["percent"] < cfg["cleanup_threshold"] and not force:
            report["result"] = "skipped"
            report["reason"] = (
                f"disk usage {before['percent']}% is below the "
                f"{cfg['cleanup_threshold']}% cleanup threshold"
            )
            report["disk_after"] = before
            return report

        inv = inventory(runner)
        report["inventory"] = {
            key: {"ok": value.get("ok"), "error": value.get("error")}
            for key, value in inv.items()
        }

        if automatic:
            if not cfg["automatic_cleanup"]:
                report["result"] = "disabled"
                report["reason"] = "automatic_cleanup is false"
                report["disk_after"] = before
                return report
            selected = [
                stage
                for stage in STAGES
                if stage.automatic and cfg["automatic_stages"].get(stage.key)
            ]
            if not selected:
                report["result"] = "disabled"
                report["reason"] = "no automatic stages are enabled"
                report["disk_after"] = before
                return report
        else:
            selected = [stage for stage in STAGES if stage.manual]

        current = before
        total_reclaimed = 0
        target_reached = current["percent"] <= cfg["target_threshold"]

        for stage in selected:
            if current["percent"] <= cfg["target_threshold"]:
                target_reached = True
                break

            detail = inv.get(stage.inventory_key, {})
            if not detail.get("ok"):
                message = f"{stage.key}: inventory failed; manual cleanup required"
                report["actions"].append(
                    {
                        "stage": stage.key,
                        "label": stage.label,
                        "status": "skipped",
                        "reason": detail.get("error", "inventory failed"),
                        "manual": True,
                    }
                )
                report["failures"].append(message)
                continue

            if dry_run:
                report["actions"].append(
                    {
                        "stage": stage.key,
                        "label": stage.label,
                        "status": "planned",
                        "command": " ".join(stage.command),
                        "concurrency_safety": stage.concurrency_safety,
                    }
                )
                continue

            proc = runner(list(stage.command), timeout=600)
            try:
                after = disk_fn()
            except Exception as exc:
                report["actions"].append(
                    {
                        "stage": stage.key,
                        "label": stage.label,
                        "status": "failed",
                        "command": " ".join(stage.command),
                        "error": f"disk recheck failed: {exc}",
                    }
                )
                report["failures"].append(f"{stage.key}: disk recheck failed: {exc}")
                break
            reclaimed = _reclaimed_kib(current, after) if proc.returncode == 0 else 0
            total_reclaimed += reclaimed
            action = {
                "stage": stage.key,
                "label": stage.label,
                "status": "ok" if proc.returncode == 0 else "failed",
                "command": " ".join(stage.command),
                "reclaimed_kib": reclaimed,
                "reclaimed_human": human_kib(reclaimed),
                "disk_after": {
                    "percent": after["percent"],
                    "available": after["available_human"],
                },
            }
            if proc.returncode != 0:
                action["error"] = _failure(proc)
                report["failures"].append(f"{stage.key}: {_failure(proc)}")
            report["actions"].append(action)
            current = after

        report["disk_after"] = current
        report["reclaimed_kib"] = total_reclaimed
        report["reclaimed_human"] = human_kib(total_reclaimed)
        report["target_reached"] = current["percent"] <= cfg["target_threshold"]
        report["result"] = "partial" if report["failures"] else "ok"
        return report
    finally:
        release_lock(handle)


def monitor(cfg=None, runner=None) -> int:
    cfg = cfg or load_config()
    runner = runner or run
    disk = disk_state(runner=runner)
    inv = inventory(runner)
    warnings = warnings_for(disk, cfg, inv)
    output = {
        "disk": {
            "percent": disk["percent"],
            "available": disk["available_human"],
            "filesystems": disk.get("filesystems", []),
            "measurement_errors": disk.get("measurement_errors", []),
        },
        "mode": mode_label(cfg),
        "warnings": warnings,
    }
    cleanup_failed = False
    post_disk = disk
    if disk["percent"] >= cfg["cleanup_threshold"] and cfg["automatic_cleanup"]:
        try:
            result = cleanup(cfg, automatic=True, runner=runner)
        except MaintenanceError as exc:
            output["cleanup"] = {"result": "skipped", "reason": str(exc), "failures": []}
        else:
            output["cleanup"] = {
                "result": result.get("result"),
                "reclaimed": result.get("reclaimed_human"),
                "target_reached": result.get("target_reached"),
                "failures": result.get("failures", []),
            }
            cleanup_failed = bool(result.get("failures"))
            post_disk = result.get("disk_after", disk)
            if result.get("failures"):
                output["cleanup"]["actions"] = result.get("actions", [])
    if warnings or output.get("cleanup"):
        print(json.dumps(output, indent=2))
    inventory_failed = any(not item.get("ok") for item in inv.values())
    critical = post_disk["percent"] >= cfg["critical_threshold"]
    return 1 if critical or inventory_failed or cleanup_failed else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="t3-maintenance")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sub.add_parser("audit")
    sub.add_parser("monitor")
    cleanup_parser = sub.add_parser("cleanup")
    cleanup_parser.add_argument("--dry-run", action="store_true")
    cleanup_parser.add_argument("--force", action="store_true", help="run even below the cleanup threshold")
    cleanup_parser.add_argument("--automatic", action="store_true", help="run only reviewed automatic stages")
    args = parser.parse_args(argv)

    try:
        cfg = load_config()
        if args.command == "status":
            print(json.dumps(status_report(cfg), indent=2))
            return 0
        if args.command == "audit":
            report = audit_report(cfg)
            print(json.dumps(report, indent=2))
            failed = any(not item.get("ok") for item in report["inventory"].values())
            return 1 if failed else 0
        if args.command == "monitor":
            return monitor(cfg)
        if args.command == "cleanup":
            report = cleanup(
                cfg,
                dry_run=args.dry_run,
                automatic=args.automatic,
                force=args.force,
            )
            print(json.dumps(report, indent=2))
            return 1 if report.get("failures") else 0
    except MaintenanceError as exc:
        print(f"t3-maintenance: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
