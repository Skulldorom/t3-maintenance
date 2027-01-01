"""Status, audit, monitoring and ownership-aware cleanup engine."""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from . import (
    caches,
    duplicates,
    host,
    lifecycle,
    provenance,
    reporting,
    resources,
    retirement,
    storage,
    taskdocker,
    telemetry,
    workspaces,
    worktrees,
)
from . import inventory as inventory_mod
from .docker import (
    DockerSession,
    build_prune_command,
    disk_usage,
    protected_reasons,
    prune_build_cache,
    recheck_container,
    recheck_image,
    recheck_network,
    recheck_unreferenced_volume,
    remove_container,
    remove_image,
    remove_network,
    remove_volume,
    resolve_ownership,
    stop_container,
    verify_buildx_builder,
)
from .docker import (
    inventory as docker_inventory,
)
from .event_history import read_events
from .registry import Registry
from .t3state import T3Snapshot, load_t3_snapshot
from .util import (
    MaintenanceError,
    human_kib,
    iso,
    parse_timestamp,
    run,
    utcnow,
)

SHARED_STAGE_ORDER = (
    "owned-containers",
    "owned-networks",
    "owned-images",
    "docker-build-cache",
    "uv-cache",
)
ANONYMOUS_STAGE = lifecycle.ANONYMOUS_STAGE
DEDICATED_STAGE_ORDER = (
    # First, because it needs no task evidence: a task that resumes during a
    # later stage must not hold it up.
    ANONYMOUS_STAGE,
    "abandoned-containers",
    "unused-networks",
    "disposable-volumes",
    "unused-images",
    "docker-build-cache",
    "package-caches",
    "logs",
    "browser-caches",
    "runtime-versions",
)
STAGE_ORDER = SHARED_STAGE_ORDER + tuple(
    stage for stage in DEDICATED_STAGE_ORDER if stage not in SHARED_STAGE_ORDER
)
DOCKER_STAGES = {
    "owned-containers",
    "owned-networks",
    "owned-images",
    "docker-build-cache",
    ANONYMOUS_STAGE,
    "abandoned-containers",
    "unused-networks",
    "disposable-volumes",
    "unused-images",
}
STAGE_CAPABILITY = {
    ANONYMOUS_STAGE: "docker",
    "abandoned-containers": "docker",
    "unused-networks": "docker",
    "disposable-volumes": "docker",
    "unused-images": "docker",
    "owned-containers": "docker",
    "owned-networks": "docker",
    "owned-images": "docker",
    "docker-build-cache": "buildkit",
    "uv-cache": "package_caches",
    "package-caches": "package_caches",
    "logs": "logs",
    "browser-caches": "browser_caches",
    "runtime-versions": "runtime_versions",
}
DEDICATED_DOCKER_STAGES = {
    ANONYMOUS_STAGE,
    "abandoned-containers",
    "unused-networks",
    "disposable-volumes",
    "unused-images",
}
DEDICATED_HOST_STAGES = {
    "package-caches",
    "logs",
    "browser-caches",
    "runtime-versions",
}
LEGACY_SHARED_ONLY_STAGES = {
    "owned-containers",
    "owned-networks",
    "owned-images",
    "uv-cache",
}
DEDICATED_DOCKER_STAGE_MAP = {
    ANONYMOUS_STAGE: ("volume", "volumes"),
    "abandoned-containers": ("container", "containers"),
    "unused-networks": ("network", "networks"),
    "disposable-volumes": ("volume", "volumes"),
    "unused-images": ("image", "images"),
}
# uv-cache is the only destructive stage inherited from the validated v1
# implementation. Every other destructive stage must be explicitly validated by
# turning lifecycle_dry_run off.
DRY_RUN_BLOCKED_STAGES = set(STAGE_ORDER) - {"uv-cache"}
SHARED_MANUAL_ONLY = (
    {
        "resource": "npx cache",
        "reason": "no concurrency-safe native npx cache command",
        "command": 'rm -rf "$HOME/.npm/_npx"',
    },
    {
        "resource": "npm download cache",
        "reason": "manual-only; no supported command proves an npm install is inactive",
        "command": "npm cache clean --force",
    },
    {
        "resource": "Docker volumes",
        "reason": "report-only; anonymous and named volumes are never removed",
        "command": None,
    },
    {
        "resource": "Worktrees and scratch folders",
        "reason": "report-only; T3 Code owns their lifecycle",
        "command": None,
    },
    {
        "resource": "Playwright browsers",
        "reason": "report-only; revisions may be referenced by unseen projects",
        "command": None,
    },
)
CONCURRENCY_MODEL = {
    "maintenance_lock": "local maintenance flock serializes maintenance processes only",
    "t3_coordination": (
        "T3 Code does not expose a lock or lifecycle hook that maintenance can "
        "hold while mutating Docker resources"
    ),
    "bounded_guarantees": [
        "T3 state, ownership registry and Docker inventory are re-read before planning and immediately before every destructive action",
        "running containers are protected by default; explicitly enabled stops are followed by re-assessment",
        "task completion/idle-host proof is re-verified immediately before stop and removal",
        "dependent volume cleanup re-reads T3 state and Docker references after container removal",
        "a post-mutation T3 re-check blocks all remaining destructive Docker actions if a task resumed or the host became active during the sweep",
    ],
    "limitations": [
        "no atomic synchronization exists between the final T3/registry read and the Docker mutation subprocess; a resume in that narrow window cannot be prevented",
        "for a running container a resume in the final read-to-stop window can still receive a graceful stop signal; post-stop revalidation prevents its removal",
        "untracked Docker commands that bypass the wrappers and are not explicitly labelled/adopted cannot be attributed automatically",
        "wrapper provenance never authorizes disposal; named volumes require explicit labels or adoption",
        "an unreferenced anonymous volume can be removed between a person noting its ID and attaching it again; Docker itself refuses removal once any container references it",
        "a mount shorter than one sweep is found through Docker's event buffer, which a busy daemon or a daemon restart can empty",
        "npm, npx, pip and pnpm take no shared lock: an install that starts between the last activity check and the native command can fail and need a retry",
        "T3 has no lock for workspaces: artifacts are renamed away, T3 and processes are checked again, and a task that resumed gets them back; a task that resumes later must reinstall them",
        "other filesystem operations without a native command are report-only because activity scans do not exclude late writers",
    ],
}
DEDICATED_MANUAL_ONLY = (
    {
        "resource": "Worktrees and scratch folders",
        "reason": "T3 Code removes worktrees; the workspace-artifacts stage removes only reproducible files of finished tasks",
        "command": None,
    },
    {
        "resource": "Persistent package data and installations",
        "reason": "report-only; OpenCode data and UV Python/tool installations are never removed",
        "command": None,
    },
    {
        "resource": "Named or persistent Docker volumes",
        "reason": "report-only; only verified disposable test volumes and, when enabled, unreferenced Docker-anonymous volumes are removed",
        "command": None,
    },
    {
        "resource": "Logs",
        "reason": host.HOST_REPORT_ONLY,
        "command": None,
    },
)


def _manual_only(cfg: dict) -> list[dict]:
    source = (
        DEDICATED_MANUAL_ONLY
        if cfg.get("host_mode") == "dedicated"
        else SHARED_MANUAL_ONLY
    )
    return [dict(item) for item in source]


def _stage_order(cfg: dict) -> tuple[str, ...]:
    if cfg.get("host_mode") == "dedicated":
        # Dedicated lifecycle stages run in safety/reclamation order first.
        # Legacy shared-only stages remain at the end so any explicitly
        # enabled legacy stage is reported as skipped instead of silently
        # disappearing from the report.
        return DEDICATED_STAGE_ORDER + tuple(
            stage for stage in SHARED_STAGE_ORDER if stage in LEGACY_SHARED_ONLY_STAGES
        )
    return SHARED_STAGE_ORDER


@dataclass
class Context:
    cfg: dict
    runner: object
    session: DockerSession
    registry: Registry
    snapshot: T3Snapshot
    registry_loader: object = None
    snapshot_loader: object = None

    @classmethod
    def build(cls, cfg: dict, runner=None, session=None, registry=None, snapshot=None):
        runner = runner or run
        session = session or DockerSession(cfg, runner)
        session.verify()
        registry = registry or Registry.load()
        snapshot = snapshot or load_t3_snapshot(cfg=cfg)
        return cls(
            cfg=cfg,
            runner=runner,
            session=session,
            registry=registry,
            snapshot=snapshot,
        )

    def refresh_snapshot(self) -> T3Snapshot:
        """Re-read T3 lifecycle state from the authoritative database."""
        snapshot_loader = self.snapshot_loader or (
            lambda: load_t3_snapshot(cfg=self.cfg)
        )
        try:
            snapshot = snapshot_loader()
        except (MaintenanceError, OSError, ValueError) as exc:
            raise MaintenanceError(f"could not re-verify T3 state: {exc}")
        if snapshot is None or not snapshot.verified:
            raise MaintenanceError("T3 state could not be re-verified before mutation")
        self.snapshot = snapshot
        return snapshot

    def refresh_registry(self) -> Registry:
        """Re-read ownership and release authorization from disk."""
        registry_loader = self.registry_loader or (
            lambda: Registry.load(self.registry.path)
        )
        try:
            registry = registry_loader()
        except (MaintenanceError, OSError, ValueError) as exc:
            raise MaintenanceError(f"could not re-verify ownership state: {exc}")
        if registry is None or getattr(registry, "load_failed", True):
            raise MaintenanceError(
                "ownership registry could not be re-verified before mutation"
            )
        self.registry = registry
        return registry

    def refresh_state(self) -> tuple[Registry, T3Snapshot]:
        """Re-read both sources, used by planning and non-mutating readers."""
        registry = self.refresh_registry()
        snapshot = self.refresh_snapshot()
        return registry, snapshot

    def revalidate_docker(self) -> None:
        if not self.session.verified:
            raise MaintenanceError(
                "Docker daemon is not verified; destructive operation refused"
            )
        self.session.assert_daemon_identity()

    def measure(self) -> dict:
        extra = (
            [self.session.root_dir]
            if self.session.readable and self.session.root_dir
            else []
        )
        return storage.disk_state(runner=self.runner, extra_paths=extra)


def _summary(disk: dict) -> dict:
    return storage.summary(disk)


def _mode_label(cfg: dict) -> str:
    enabled = [key for key, value in cfg["automatic_stages"].items() if value]
    if cfg["automatic_cleanup"] and enabled:
        return "automatic: " + ", ".join(enabled)
    return "monitoring-only"


def lifecycle_blocks(cfg: dict, stage: str) -> bool:
    return bool(cfg["lifecycle_dry_run"] and stage in DRY_RUN_BLOCKED_STAGES)


def _budgets(cfg: dict) -> dict:
    dedicated = cfg.get("dedicated", {})
    return {
        "buildkit_budget_mib": dedicated.get("buildkit_budget_mib"),
        "cache_budgets_mib": copy.deepcopy(dedicated.get("cache_budgets_mib", {})),
        "cache_retention_hours": dedicated.get("cache_retention_hours"),
        "log_max_total_mib": dedicated.get("log_max_total_mib"),
        "log_compress_after_hours": dedicated.get("log_compress_after_hours"),
        "runtime_versions_keep": dedicated.get("runtime_versions_keep"),
        "retention_minutes": copy.deepcopy(dedicated.get("retention_minutes", {})),
        "critical_retention_minutes": copy.deepcopy(
            dedicated.get("critical_retention_minutes", {})
        ),
        "storage_thresholds": {
            "cleanup_percent": cfg.get("cleanup_threshold"),
            "critical_percent": cfg.get("critical_threshold"),
            "target_percent": cfg.get("target_threshold"),
            "min_free_gib": cfg.get("min_free_gib"),
        },
        "maintenance_interval_minutes": cfg.get("maintenance_interval_minutes"),
    }


def _capability_reason(cfg: dict, stage: str) -> str | None:
    capability = STAGE_CAPABILITY.get(stage)
    if capability and not cfg.get("capabilities", {}).get(capability, True):
        return f"capability {capability!r} is disabled in configuration"
    return None


def _worktree_observations(snapshot, tree: dict, scratch: dict) -> list[dict]:
    observations = []
    threads_by_path = {}
    if snapshot is not None and snapshot.verified:
        threads_by_path = snapshot.worktree_threads or {}
    for item in tree.get("paths", []):
        path = item.get("path")
        if not path:
            continue
        owners = sorted(threads_by_path.get(path, []))
        shared = len(owners) > 1
        task_id = owners[0] if len(owners) == 1 else None
        reasons = ["T3 Code owns worktree lifecycle; worktrees are never deleted"]
        if shared:
            reasons.append("worktree is shared by multiple tasks")
        observations.append(
            {
                "kind": "worktree",
                "id": path,
                "name": Path(path).name,
                "category": "worktrees",
                "instance_token": f"path:{path}",
                "size_bytes": item.get("size_kib", 0) * 1024,
                "reclaimable_estimate_bytes": None,
                "task_id": task_id,
                "association_source": "T3 worktree_path" if owners else None,
                "association_evidence": (
                    f"worktree path matches T3 task(s) {', '.join(owners)}"
                    if owners
                    else "worktree path is not referenced by verified T3 state"
                ),
                "shared": shared,
                "recreatable": False,
                "references": [path],
                "protection_status": "protected",
                "protected_reasons": reasons,
                "cleanup_eligible": False,
                "cleanup_reason": "; ".join(reasons),
                "details": {
                    "orphan_candidate": item.get("orphan_candidate"),
                    "node_modules_kib": item.get("node_modules_kib"),
                },
            }
        )
    for item in scratch.get("entries", []):
        path = item.get("path")
        if not path:
            continue
        reasons = [
            "active and resumable scratch folders are never deleted by maintenance"
        ]
        observations.append(
            {
                "kind": "scratch",
                "id": path,
                "name": item.get("name") or path,
                "category": "scratch",
                "instance_token": f"path:{path}",
                "size_bytes": item.get("size_kib", 0) * 1024,
                "reclaimable_estimate_bytes": None,
                "recreatable": False,
                "references": [path],
                "protection_status": "protected",
                "protected_reasons": reasons,
                "cleanup_eligible": False,
                "cleanup_reason": "; ".join(reasons),
                "details": {"orphan_candidate": item.get("orphan_candidate")},
            }
        )
    return observations


def _scan_host_state(
    ctx: Context,
    cfg: dict,
    *,
    critical: bool = False,
    store=None,
) -> dict:
    """Read every managed category once without mutating any resource.

    Every command uses this scan, so status, audit, dry runs and cleanup share
    one set of eligibility decisions.
    """
    started_at = utcnow()
    usable = store is not None and not store.load_failed
    previous_records = store.resources if usable else {}
    generation = ctx.session.event_generation() if ctx.session.verified else None
    since = parse_timestamp(store.scan_started_at) if usable else None
    continuous = bool(
        generation
        and usable
        and generation == store.event_generation
        and since is not None
        and since <= started_at
    )
    events = (
        read_events(ctx.session, since if continuous else None)
        if ctx.session.verified
        else {"ok": False, "error": "Docker is unverified", "volume_activity": {}}
    )
    events["continuity_reset"] = not continuous
    usage = {"ok": False, "error": "not measured", "volumes": {}}
    docker_inv = (
        docker_inventory(ctx.session, ctx.registry, cfg)
        if ctx.session.readable
        else None
    )
    assessments = None
    observations = []
    if docker_inv is not None and docker_inv.ok:
        if cfg.get("host_mode") == "dedicated" or cfg["capabilities"].get("buildkit"):
            usage = disk_usage(ctx.session)
            for volume in docker_inv.volumes:
                volume.size_bytes = usage["volumes"].get(volume.name)
        assessments = lifecycle.assess_all_docker(
            docker_inv,
            cfg,
            ctx.snapshot,
            critical=critical,
            previous_records=previous_records,
            daemon_id=ctx.session.daemon_id if ctx.session.verified else None,
            activity=events,
        )
        for image in assessments["images"].values():
            estimate = usage.get("image_unique_bytes", {}).get(
                image["id"].removeprefix("sha256:")
            )
            image["size_bytes"] = estimate
            image["reclaimable_estimate_bytes"] = (
                estimate if image["cleanup_eligible"] else None
            )
        _protect_volumes_in_host_use(assessments["volumes"], docker_inv.volumes)
        observations.extend(
            lifecycle.docker_observations(
                assessments,
                docker_inv,
                daemon_id=ctx.session.daemon_id if ctx.session.verified else None,
            )
        )
    cache_data = host.cache_inventory(
        cfg, ctx.runner, critical=critical, previous=previous_records
    )
    log_data = host.log_inventory(cfg, ctx.runner)
    runtime_data = host.runtime_inventory(cfg, ctx.runner)
    worktree_paths = (
        sorted(ctx.snapshot.worktree_paths()) if ctx.snapshot.verified else []
    )
    browser_data = host.playwright_inventory(
        cfg, ctx.runner, worktree_paths=worktree_paths
    )
    host_rows = host.host_observations(cache_data, log_data, runtime_data, browser_data)
    for row in host_rows:
        if row.get("kind") == "cache":
            # Caches already carry their own decision and reasons.
            continue
        row["cleanup_eligible"] = False
        row["protection_status"] = "protected"
        row["protected_reasons"] = list(row.get("protected_reasons") or []) + [
            host.HOST_REPORT_ONLY
        ]
        row["reclaimable_estimate_bytes"] = None
    observations.extend(host_rows)
    quarantine = host.quarantine_inventory(
        [
            *host.log_roots(),
            *host._cache_path_roots(),
            *[entry.get("path") for entry in cache_data.get("entries", [])],
            host.config.t3_runtime_dir(),
            browser_data.get("path"),
            browser_data.get("root"),
        ]
    )
    tree = worktrees.worktree_inventory(ctx.snapshot, ctx.runner)
    scratch = worktrees.scratch_inventory(ctx.snapshot, ctx.runner)
    observations.extend(_worktree_observations(ctx.snapshot, tree, scratch))
    complete = set()
    if docker_inv is not None and docker_inv.ok:
        complete.update(
            {
                "docker-containers",
                "docker-volumes",
                "docker-networks",
                "docker-images",
            }
        )
    cache_entries = [
        entry for entry in cache_data.get("entries", []) if entry.get("key")
    ]
    if cache_entries and all(entry.get("ok") for entry in cache_entries):
        complete.add("package-caches")
    if log_data.get("ok"):
        complete.add("logs")
    if runtime_data.get("ok"):
        complete.add("t3-runtime")
    if browser_data.get("ok"):
        complete.add("playwright-browsers")
    if tree.get("ok"):
        complete.add("worktrees")
    if scratch.get("ok"):
        complete.add("scratch")
    return {
        "started_at": iso(started_at),
        "event_generation": generation,
        "critical": critical,
        "events": events,
        "docker_usage": usage,
        "docker_inv": docker_inv,
        "assessments": assessments,
        "cache_data": cache_data,
        "log_data": log_data,
        "quarantine": quarantine,
        "runtime_data": runtime_data,
        "browser_data": browser_data,
        "worktrees": tree,
        "scratch": scratch,
        "observations": observations,
        "complete_categories": complete,
    }


def _protect_volumes_in_host_use(assessments: dict, volumes: list) -> None:
    """Keep an otherwise eligible anonymous volume that a host process has open."""
    paths = {
        item.name: item.mountpoint
        for item in volumes
        if assessments[item.name].get("cleanup_eligible")
        and assessments[item.name].get("cleanup_stage") == ANONYMOUS_STAGE
    }
    if not paths:
        return
    scan = host.path_activity(paths.values())
    for name, path in paths.items():
        reasons = host._activity_protection(scan, path)
        if reasons:
            assessments[name].update(
                cleanup_eligible=False,
                protection_status="protected",
                protected_reasons=reasons,
                protected_reason_categories=lifecycle.reason_categories(reasons),
                cleanup_reason="; ".join(reasons),
            )


def _record_provenance_events(cfg: dict, scan: dict, warnings: list) -> None:
    """Keep the attribution ledger current. It never authorizes deletion."""
    lines = scan["events"].get("lines")
    if not lines:
        return
    try:
        provenance.ingest_docker_events(lines, prefix=cfg["ownership"]["label_prefix"])
    except (MaintenanceError, OSError) as exc:
        warnings.append(f"could not update the provenance event ledger: {exc}")


def _observe_scan(store, scan: dict, *, persist: bool = False) -> None:
    if store.load_failed:
        return
    if scan["assessments"] is not None and scan["events"]["ok"]:
        # Advance the cursor only after both sources were read successfully.
        store.scan_started_at = scan["started_at"]
        store.event_generation = scan["event_generation"]
    else:
        # The next complete scan starts a fresh unused observation.
        store.event_generation = None
    store.observe(
        scan["observations"],
        complete_categories=scan["complete_categories"],
        started_at=scan["started_at"],
    )
    if persist:
        try:
            store.save()
        except (MaintenanceError, OSError) as exc:
            store.warnings.append(f"could not persist inventory state: {exc}")


def _scan_and_observe(
    ctx: Context,
    cfg: dict,
    *,
    critical: bool = False,
    persist: bool = False,
):
    store = inventory_mod.ResourceInventory.load()
    scan = _scan_host_state(ctx, cfg, critical=critical, store=store)
    _observe_scan(store, scan, persist=persist)
    if persist:
        _record_provenance_events(cfg, scan, store.warnings)
    return store, scan


def _inventory_payload(store, scan: dict) -> dict:
    summary = store.summary()
    summary["observed_resources"] = len(scan.get("observations", []))
    summary["scan_complete_categories"] = sorted(scan.get("complete_categories", []))
    return summary


def _active_task_protections(store, snapshot) -> list[dict]:
    active_ids = (
        set(snapshot.active_thread_ids) if snapshot and snapshot.verified else set()
    )
    groups: dict[str, dict] = {}
    for record in store.present_records():
        task_id = record.get("task_id")
        if not task_id:
            continue
        reasons = list(record.get("protected_reasons") or [])
        if task_id not in active_ids and not reasons:
            continue
        bucket = groups.setdefault(
            task_id,
            {
                "task_id": task_id,
                "active": task_id in active_ids,
                "resource_count": 0,
                "protected_reasons": set(),
            },
        )
        bucket["resource_count"] += 1
        bucket["protected_reasons"].update(reasons)
    result = []
    for task_id in sorted(groups):
        bucket = groups[task_id]
        result.append(
            {
                "task_id": task_id,
                "active": bucket["active"],
                "resource_count": bucket["resource_count"],
                "protected_reasons": sorted(bucket["protected_reasons"]),
            }
        )
    return result


def _reclaimable_by_category(store) -> dict:
    summary = store.summary()
    return {
        category: {
            "reclaimable_estimate_bytes": bucket.get("reclaimable_estimate_bytes", 0),
            "reclaimable_estimate_human": human_kib(
                bucket.get("reclaimable_estimate_bytes", 0) / 1024
            ),
            "cleanup_eligible": bucket.get("cleanup_eligible", 0),
        }
        for category, bucket in summary.get("by_category", {}).items()
    }


def _snapshot_summary(snapshot: T3Snapshot) -> dict:
    classification = snapshot.classification() if snapshot.verified else {}
    return {
        "verified": snapshot.verified,
        "database": snapshot.database,
        "threads": len(snapshot.threads),
        "active_threads": len(snapshot.active_thread_ids),
        "classification": classification,
        "warnings": list(snapshot.warnings),
    }


def warnings_for(ctx: Context, disk: dict) -> list[str]:
    cfg = ctx.cfg
    warnings = []
    pressure = storage.pressure_status(disk, cfg)
    if pressure["critical"]:
        warnings.append(
            f"CRITICAL: disk usage {disk.get('percent')}% is at or above the "
            f"{cfg['critical_threshold']}% critical threshold"
        )
    elif pressure["percent_pressure"]:
        warnings.append(
            f"WARNING: disk usage {disk.get('percent')}% is at or above the "
            f"{cfg['cleanup_threshold']}% cleanup threshold"
        )
    if pressure["min_free_pressure"]:
        warnings.append(
            f"WARNING: available space is below the {cfg['min_free_gib']} GiB minimum"
        )
    for reason in pressure["reasons"]:
        if reason not in warnings:
            warnings.append(reason)
    for error in disk.get("measurement_errors", []):
        warnings.append(f"disk measurement failed: {error}")
    if not disk.get("complete", False):
        warnings.append(
            "disk measurements are incomplete; destructive cleanup is blocked"
        )
    if not ctx.session.readable:
        warnings.append(
            "Docker endpoint is not verified or readable: "
            + "; ".join(ctx.session.errors)
        )
    elif ctx.session.metadata_only:
        warnings.append(
            "Docker daemon locality is unverified; metadata-only mode means "
            "owned Docker and BuildKit stages are disabled"
        )
    elif not ctx.session.verified:
        warnings.append(
            "Docker daemon is not verified: " + "; ".join(ctx.session.errors)
        )
    if ctx.registry.load_failed:
        warnings.extend(ctx.registry.warnings)
    if not ctx.snapshot.verified:
        warnings.extend(ctx.snapshot.warnings)
        warnings.append("T3 state unavailable; ownership-sensitive deletion is blocked")
    if pressure["active"]:
        enabled = [key for key, value in cfg["automatic_stages"].items() if value]
        if not cfg["automatic_cleanup"]:
            warnings.append("monitoring-only: automatic cleanup is disabled")
        elif not enabled:
            warnings.append(
                "automatic_cleanup is true but no automatic stages are enabled"
            )
        else:
            warnings.append("automatic cleanup enabled for: " + ", ".join(enabled))
    return warnings


def _ownership_summary(ctx: Context) -> dict:
    if not ctx.session.readable:
        return {"available": False, "error": "; ".join(ctx.session.errors)}
    inv = docker_inventory(ctx.session, ctx.registry, ctx.cfg)
    return {
        "available": inv.ok,
        "error": inv.error,
        "containers": [
            {
                "id": item.id,
                "name": item.name,
                "running": item.running,
                "ownership": item.ownership.to_dict() if item.ownership else None,
            }
            for item in inv.containers
        ],
        "networks": [
            {
                "id": item.id,
                "name": item.name,
                "attached": item.attached,
                "ownership": item.ownership.to_dict() if item.ownership else None,
            }
            for item in inv.networks
        ],
        "images": [
            {
                "id": item.id,
                "tags": item.tags,
                "container_references": item.container_references,
                "ownership": item.ownership.to_dict() if item.ownership else None,
            }
            for item in inv.images
        ],
        "volumes": [item.to_dict() for item in inv.volumes],
    }


def _last_run_payload() -> tuple[dict, dict | None]:
    state = reporting.read_maintenance_state()
    last_success = state.get("last_success") if state.get("ok", True) else None
    return {
        "last_successful_maintenance": last_success,
        "last_attempt": state.get("last_attempt") if state.get("ok", True) else None,
        "state_error": state.get("error") if not state.get("ok", True) else None,
    }, state


def _last_cleanup_summary() -> dict | None:
    try:
        report = reporting.read_report("cleanup")
    except MaintenanceError:
        return None
    if not isinstance(report, dict):
        return None
    return {
        "generated_at": report.get("generated_at"),
        "result": report.get("result"),
        "command_result": report.get("command_result"),
        "recovery_result": report.get("recovery_result"),
        "dry_run": report.get("dry_run"),
        "reclaimed_kib": report.get("reclaimed_kib"),
        "reclaimed_human": report.get("reclaimed_human"),
        "target_reached": report.get("target_reached"),
        "planned_count": len(report.get("planned", [])),
        "executed_count": len(report.get("executed", [])),
        "skipped_count": len(report.get("skipped", [])),
        "failed_count": len(report.get("failed", [])),
        "planned": report.get("planned", [])[:50],
        "executed": report.get("executed", [])[:50],
        "unreachable_reasons": report.get("unreachable_reasons", []),
        "report_path": report.get("report_path"),
    }


def _lifecycle_summary(store, scan: dict) -> dict:
    assessments = scan.get("assessments")
    result = {}
    if assessments:
        for kind, items in assessments.items():
            values = list(items.values())
            result[kind] = {
                "total": len(values),
                "eligible": sum(1 for item in values if item.get("cleanup_eligible")),
                "pending_after_dependency": sum(
                    1 for item in values if item.get("pending_after_container_removal")
                ),
                "protected": sum(
                    1 for item in values if not item.get("cleanup_eligible")
                ),
                "protected_reasons": _reason_counts(values),
                "resources": values,
            }
    result["inventory"] = {
        "total": store.summary().get("total"),
        "managed": store.summary().get("managed"),
        "unmanaged": store.summary().get("unmanaged"),
        "protected": store.summary().get("protected"),
        "cleanup_eligible": store.summary().get("cleanup_eligible"),
    }
    return result


def _reason_counts(items: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        for reason in item.get("protected_reasons") or []:
            counts[reason] = counts.get(reason, 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


REMEDIES = {
    "docker-containers": (
        "remove finished test containers with `docker rm -v`, or adopt them with "
        "`t3-maintenance adopt`"
    ),
    "docker-volumes": (
        "named volumes are kept; remove the ones you no longer need with "
        "`docker volume rm NAME`"
    ),
    "docker-images": (
        "an unattributed image may be the only copy; review `docker image ls` and "
        "remove with `docker image rm`"
    ),
    "docker-networks": "networks use no disk space",
    "package-caches": "see cache_budgets for the reason and a manual command",
    "logs": "report-only; rotate or remove old logs while T3 Code is stopped",
    "t3-runtime": "running, launcher and rollback versions are kept; `lifecycle` shows the rest",
    "playwright-browsers": "kept while an installed Playwright package uses them; `lifecycle` shows the reason",
    "worktrees": "owned by T3 Code; delete finished conversations there",
    "scratch": "owned by T3 Code; delete finished conversations there",
}


def _remaining_protected(store) -> list[dict]:
    """What is being kept, grouped by category, largest first."""
    groups: dict[str, dict] = {}
    for record in store.present_records():
        if record.get("cleanup_eligible"):
            continue
        category = record.get("category") or "other"
        group = groups.setdefault(
            category, {"count": 0, "size_bytes": 0, "unsized": 0, "reasons": {}}
        )
        group["count"] += 1
        size = record.get("size_bytes")
        if type(size) is int and category not in {
            "worktrees",
            "scratch",
            "package-caches",
            "playwright-browsers",
            "t3-runtime",
            "logs",
        }:
            group["size_bytes"] += size
        else:
            group["unsized"] += 1
        for reason in record.get("protected_reasons") or []:
            # Merge reasons that differ only in an age, size or ID.
            text = re.sub(r"\b[0-9a-f]{12,}\b|\d+(\.\d+)?", "N", reason)
            group["reasons"][text] = group["reasons"].get(text, 0) + 1
    rows = []
    for category, group in groups.items():
        reasons = sorted(group["reasons"].items(), key=lambda row: (-row[1], row[0]))
        remedy = REMEDIES.get(category)
        if any("cleanup is disabled; enable" in text for text in group["reasons"]):
            remedy = (
                "run `t3-maintenance stages --enable anonymous-volumes --apply` to "
                f"clean up unused anonymous volumes; {remedy}"
            )
        rows.append(
            {
                "category": category,
                "count": group["count"],
                "size_bytes": group["size_bytes"],
                "size_human": human_kib(group["size_bytes"] / 1024),
                "unsized": group["unsized"],
                "reasons": [
                    {"reason": text, "count": count} for text, count in reasons[:5]
                ],
                "action": remedy,
            }
        )
    return sorted(rows, key=lambda row: (-row["size_bytes"], row["category"]))


def _size_summary(sizes: list) -> dict:
    known = [size for size in sizes if type(size) is int]
    return {
        "count": len(sizes),
        "size_bytes": sum(known),
        "size_human": human_kib(sum(known) / 1024),
        "unsized": len(sizes) - len(known),
    }


def _anonymous_volume_report(cfg: dict, scan: dict) -> dict:
    volumes = [
        item
        for item in ((scan.get("assessments") or {}).get("volumes") or {}).values()
        if item.get("anonymous")
    ]
    eligible = [
        item
        for item in volumes
        if item.get("cleanup_eligible") and item.get("cleanup_stage") == ANONYMOUS_STAGE
    ]
    waiting = [
        item for item in volumes if (item.get("anonymous_policy") or {}).get("waiting")
    ]
    kept = [item for item in volumes if item not in eligible and item not in waiting]
    return {
        "stage": ANONYMOUS_STAGE,
        "enabled": bool(cfg["automatic_stages"].get(ANONYMOUS_STAGE)),
        "known": scan.get("assessments") is not None,
        "retention_minutes": lifecycle.retention_minutes(
            cfg, "anonymous_volumes", critical=bool(scan.get("critical"))
        ),
        "total": len(volumes),
        "eligible": _size_summary([item.get("size_bytes") for item in eligible]),
        "waiting_for_retention": _size_summary(
            [item.get("size_bytes") for item in waiting]
        ),
        "protected": {
            **_size_summary([item.get("size_bytes") for item in kept]),
            "reasons": _reason_counts(kept),
        },
        "removed": _size_summary([]),
        "size_source": (
            "docker system df"
            if scan["docker_usage"]["ok"]
            else f"unavailable: {scan['docker_usage']['error']}"
        ),
    }


def _recovery_sections(cfg: dict, store, scan: dict) -> dict:
    """Sections that every command reports in the same form."""
    build_cache = scan["docker_usage"].get("build_cache_bytes")
    events = scan["events"]
    return {
        "anonymous_volumes": _anonymous_volume_report(cfg, scan),
        "cache_budgets": host.cache_budget_report(scan["cache_data"]),
        "build_cache": {
            "size_bytes": build_cache,
            "size_human": human_kib(build_cache / 1024)
            if build_cache is not None
            else None,
            "budget_mib": cfg["dedicated"]["buildkit_budget_mib"]
            if cfg.get("host_mode") == "dedicated"
            else cfg["build_cache_keep_mib"],
        },
        "docker_events": {
            "ok": events["ok"],
            "error": events.get("error"),
            "count": len(events.get("lines") or []),
            "possibly_truncated": bool(events.get("possibly_truncated")),
            "collector_coverage": bool(events.get("collector_coverage")),
            "continuity_reset": bool(events.get("continuity_reset")),
        },
        "remaining_protected": _remaining_protected(store),
    }


def _planned_inventory_actions(store) -> list[dict]:
    planned = []
    for record in store.present_records():
        if not record.get("cleanup_eligible"):
            continue
        planned.append(
            {
                "kind": record.get("kind"),
                "resource": record.get("id"),
                "name": record.get("name"),
                "category": record.get("category"),
                "task_id": record.get("task_id"),
                "reclaimable_estimate_bytes": record.get("reclaimable_estimate_bytes"),
                "reason": record.get("cleanup_reason"),
            }
        )
    return sorted(
        planned,
        key=lambda item: (
            -(item.get("reclaimable_estimate_bytes") or 0),
            str(item.get("category")),
            str(item.get("resource")),
        ),
    )[:100]


def _add_blocker(report: dict, key: str, reason: str | None) -> None:
    if not reason:
        return
    bucket = report.setdefault("blockers", {}).setdefault(str(key), [])
    if reason not in bucket:
        bucket.append(reason)


def _decorate_inventory_report(
    report: dict, ctx: Context, cfg: dict, store, scan: dict
) -> None:
    report["inventory"] = _inventory_payload(store, scan)
    report["quarantine"] = scan["quarantine"]
    report["lifecycle"] = _lifecycle_summary(store, scan)
    removed = [
        action.get("size_bytes")
        for action in report["executed"]
        if action.get("stage") == ANONYMOUS_STAGE
    ]
    report.update(_recovery_sections(cfg, store, scan))
    report["anonymous_volumes"]["removed"] = _size_summary(removed)
    report["reclaimable_by_category"] = _reclaimable_by_category(store)
    report["active_task_protections"] = _active_task_protections(store, ctx.snapshot)
    report["planned_actions"] = _planned_inventory_actions(store)
    for warning in getattr(store, "warnings", []):
        if warning not in report["warnings"]:
            report["warnings"].append(warning)
    if not report.get("service_health"):
        report["service_health"] = reporting.service_health()


def _finish_early_cleanup(
    report: dict,
    ctx: Context,
    cfg: dict,
    before: dict,
    *,
    persist: bool,
    store=None,
    scan: dict | None = None,
    critical: bool | None = None,
) -> dict:
    pressure = storage.pressure_status(before, cfg)
    if store is None or scan is None:
        store, scan = _scan_and_observe(
            ctx,
            cfg,
            critical=bool(pressure["critical"]) if critical is None else critical,
            persist=persist,
        )
    else:
        if persist:
            _observe_scan(store, scan, persist=True)
    if store.load_failed:
        for warning in store.warnings:
            _add_blocker(report, "inventory", warning)
    _decorate_inventory_report(report, ctx, cfg, store, scan)
    report["disk_before"] = _summary(before)
    report["disk_after"] = _summary(before)
    report["disk"] = _summary(before)
    target = storage.target_status(before, cfg)
    report["target"] = target
    report["target_reached"] = target["reached"]
    if report.get("dry_run") and not target["reached"]:
        reasons = []
        if not target["percent_ok"]:
            reasons.append("percentage recovery target not met")
        if not target["min_free_ok"]:
            reasons.append("minimum free-space target not met")
        reasons.append(f"cleanup result is {report.get('result')}")
        report["unreachable_reasons"] = reasons
    report["warnings"] = list(dict.fromkeys(report["warnings"]))
    if not report.get("dry_run"):
        reporting.record_maintenance_result(report)
    state = reporting.read_maintenance_state()
    report["last_successful_maintenance"] = (
        state.get("last_success") if state.get("ok", True) else None
    )
    _persist_cleanup_report(report)
    return report


def _current_planned_keys(report: dict) -> set:
    return {
        (action.get("kind"), action.get("resource"))
        for action in report.get("actions", [])
        if action.get("status") == "planned"
        and action.get("kind")
        and action.get("resource")
    }


def _dedicated_docker_action(
    stage: str, kind: str, item: dict, cfg: dict, *, pending: bool = False
) -> dict:
    identity = item["id"]
    if kind == "container":
        if item.get("requires_stop") or item.get("running"):
            command = (
                f"docker stop --time {cfg['dedicated']['stop_timeout_seconds']} "
                f"{identity} && docker rm {identity}"
            )
        else:
            command = f"docker rm {identity}"
    elif kind == "network":
        command = f"docker network rm {identity}"
    elif kind == "volume":
        command = f"docker volume rm {identity}"
    else:
        command = f"docker image rm --no-prune {identity}"
    reason = item.get("cleanup_reason") or ""
    if pending:
        reason = "will be verified for cleanup after referenced disposable containers are removed"
    return {
        "stage": stage,
        "kind": kind,
        "resource": identity,
        "name": item.get("name"),
        "status": "planned",
        "reasons": [],
        "reason": reason,
        "task_id": item.get("task_id"),
        "association_source": item.get("association_source"),
        "association_evidence": item.get("association_evidence"),
        "instance_token": item.get("instance_token"),
        "size_bytes": item.get("size_bytes"),
        "reclaimable_estimate_bytes": item.get("reclaimable_estimate_bytes"),
        "requires_stop": bool(item.get("requires_stop") or item.get("running")),
        "pending_after_container_removal": bool(pending),
        "record_kind": kind,
        "record_id": identity,
        "command": command,
    }


def _plan_dedicated_stage(
    stage: str,
    ctx: Context,
    cfg: dict,
    report: dict,
    scan: dict,
    store,
    selected: list[str],
    critical: bool,
) -> None:
    capability = _capability_reason(cfg, stage)
    if capability:
        _add_blocker(report, stage, capability)
        _append_action(
            report, {"stage": stage, "status": "skipped", "reasons": [capability]}
        )
        return
    if store.load_failed:
        reason = "persisted inventory could not be loaded; lifecycle cleanup blocked"
        _add_blocker(report, stage, reason)
        _append_action(
            report, {"stage": stage, "status": "skipped", "reasons": [reason]}
        )
        return
    critical_host = bool(
        critical and cfg.get("dedicated", {}).get("critical_escalate_safe_caches", True)
    )

    if stage in DEDICATED_DOCKER_STAGE_MAP:
        inv = scan.get("docker_inv")
        assessments = scan.get("assessments")
        if not ctx.session.verified:
            reason = "Docker daemon locality is unverified; destructive Docker stages are blocked"
            _add_blocker(report, stage, reason)
            _append_action(
                report, {"stage": stage, "status": "skipped", "reasons": [reason]}
            )
            return
        if inv is None or not inv.ok or not assessments:
            error = (
                inv.error
                if inv is not None and inv.error
                else "Docker endpoint not readable"
            )
            reason = f"Docker inventory failed: {error}"
            report["failures"].append(f"{stage}: {reason}")
            _add_blocker(report, stage, reason)
            _append_action(
                report, {"stage": stage, "status": "skipped", "reasons": [reason]}
            )
            return
        kind, assessment_key = DEDICATED_DOCKER_STAGE_MAP[stage]
        items = assessments.get(assessment_key, {})
        planned_keys = _current_planned_keys(report)
        existing_keys = {
            (action.get("kind"), action.get("resource"))
            for action in report["actions"]
            if action.get("kind") and action.get("resource")
        }
        planned_container_ids = {
            action.get("resource")
            for action in report["actions"]
            if action.get("status") == "planned" and action.get("kind") == "container"
        }
        planned_items = []
        protected_items = []
        for item in items.values():
            eligible = bool(item.get("cleanup_eligible"))
            if stage == ANONYMOUS_STAGE and (
                not item.get("anonymous") or item.get("pending_after_container_removal")
            ):
                continue
            if kind == "volume" and eligible and item.get("cleanup_stage") != stage:
                continue
            if eligible and not item.get("instance_token"):
                eligible = False
                item = dict(item)
                item["cleanup_eligible"] = False
                reasons = list(item.get("protected_reasons") or [])
                reasons.append("resource instance identity could not be verified")
                item["protected_reasons"] = reasons
                item["cleanup_reason"] = "; ".join(reasons)
                items[item["id"]] = item
            pending = kind == "volume" and bool(
                item.get("pending_after_container_removal")
            )
            if pending and not eligible:
                references = set(item.get("references") or [])
                if not references or not references <= planned_container_ids:
                    # Never plan a volume whose referrers are not scheduled
                    # for removal in this sweep; report it as protected below.
                    pending = False
            if eligible or pending:
                key = (kind, item["id"])
                if key in planned_keys:
                    continue
                planned_keys.add(key)
                planned_items.append(
                    _dedicated_docker_action(
                        stage, kind, item, cfg, pending=bool(pending and not eligible)
                    )
                )
            else:
                protected_items.append(item)
        planned_items.sort(
            key=lambda action: (
                -(action.get("reclaimable_estimate_bytes") or 0),
                str(action.get("name") or action.get("resource")),
            )
        )
        for action in planned_items:
            _append_action(report, action)
        if stage == "abandoned-containers":
            for action in planned_items:
                if action.get("requires_stop"):
                    report["warnings"].append(
                        f"abandoned running container {action.get('name')} ({action.get('resource')}) "
                        "will be stopped gracefully before removal after task completion proof"
                    )
        for item in sorted(protected_items, key=lambda entry: str(entry.get("id"))):
            key = (kind, item["id"])
            if key in existing_keys:
                continue
            reasons = list(item.get("protected_reasons") or [])
            if not reasons:
                reasons = [item.get("cleanup_reason") or "resource is protected"]
            _append_action(
                report,
                {
                    "stage": stage,
                    "kind": kind,
                    "resource": item["id"],
                    "name": item.get("name"),
                    "status": "protected",
                    "reasons": reasons,
                    "task_id": item.get("task_id"),
                    "record_kind": kind,
                    "record_id": item["id"],
                },
            )
            existing_keys.add(key)
        for reason, count in _reason_counts(protected_items).items():
            _add_blocker(report, stage, f"{count} protected: {reason}")
        return

    if stage == "package-caches":
        cache_data = scan.get("cache_data") or {}
        native = [
            entry
            for entry in cache_data.get("entries", [])
            if entry.get("cleanup_strategy") == "native"
            and (not report["automatic"] or entry.get("key") == "apt")
        ]
        if report["automatic"]:
            for entry in cache_data.get("entries", []):
                if entry.get("cleanup_eligible") and entry not in native:
                    _add_blocker(
                        report,
                        stage,
                        f"{entry.get('resource')}: no install/cleanup interlock",
                    )
        # Each cache stands alone: one unreadable cache or missing tool never
        # blocks another.
        for entry in cache_data.get("entries", []):
            label = entry.get("resource")
            if entry.get("persistent") or entry.get("cleanup_eligible"):
                continue
            if entry.get("excluded"):
                _add_blocker(
                    report, stage, f"{label}: excluded/protected ({entry.get('error')})"
                )
            elif not entry.get("ok"):
                _add_blocker(report, stage, f"{label}: {entry.get('error')}")
            elif entry.get("over_budget"):
                _add_blocker(
                    report,
                    stage,
                    f"{label}: {entry.get('size_human')} exceeds the "
                    f"{entry.get('budget_mib')} MiB {entry['budget_enforcement']} "
                    "budget: " + "; ".join(entry["cleanup_reasons"]),
                )
        planning_errors = []
        actions = host.plan_cache_actions(
            {"entries": native},
            cfg,
            ctx.runner,
            critical=critical_host,
            errors=planning_errors,
        )
        for error in planning_errors:
            _add_blocker(report, stage, error)
            report["failures"].append(error)
        actions = [action for action in actions if action.get("action") == "command"]
        actions.sort(
            key=lambda action: (
                -(action.get("reclaimable_estimate_bytes") or 0),
                str(action.get("id")),
            )
        )
        for action in actions:
            _append_action(report, action)
        return

    if stage in DEDICATED_HOST_STAGES:
        reason = LIFECYCLE_NOTE if stage in LIFECYCLE_STAGES else host.HOST_REPORT_ONLY
        _add_blocker(report, stage, reason)
        if stage == "browser-caches" and scan["browser_data"].get(
            "unresolved_references"
        ):
            _add_blocker(report, stage, "unresolved Playwright references")
        if stage == "logs":
            log_data = scan["log_data"]
            for item in log_data.get("files", []):
                for reason in item.get("protected_reasons", []):
                    _add_blocker(report, stage, reason)
            remaining, budget = host.log_budget_remaining(log_data, [], cfg)
            if remaining > budget:
                _add_blocker(
                    report,
                    stage,
                    "managed log bytes still exceed the configured budget",
                )
        _append_action(
            report,
            {"stage": stage, "status": "protected", "reasons": [reason]},
        )


def _lstat_token(prefix: str, path) -> str:
    target = Path(path)
    info = target.lstat()
    return f"{prefix}:{target}:{info.st_dev}:{info.st_ino}"


def _revalidate_host_action(ctx: Context, cfg: dict, action: dict, critical: bool):
    """Re-validate a filesystem action immediately before mutating it.

    Returns ("ok", []) to proceed, ("missing", reasons) if the resource no
    longer exists, or ("protected", reasons) when fresh evidence forbids the
    operation. Raises MaintenanceError when fresh safety evidence cannot be
    obtained or inspected.
    """
    kind = action.get("kind")
    if kind == "cache":
        if action.get("action") == "command":
            path = Path(action.get("cache_path") or action.get("path") or "")
            if not path.exists() and not path.is_symlink():
                return "missing", ["cache path no longer exists"]
            if path.is_symlink() or not path.is_dir():
                return "protected", ["cache path changed or is not a real directory"]
            try:
                if action.get("instance_token") and _lstat_token(
                    "path", path
                ) != action.get("instance_token"):
                    return "protected", [
                        "cache directory instance changed since planning"
                    ]
                host._assert_safe_target(path, path.parent, cfg)
            except OSError as exc:
                return "missing", [str(exc)]
            except MaintenanceError as exc:
                return "protected", [str(exc)]
            try:
                expected = host.expected_cache_command(action, cfg)
            except MaintenanceError as exc:
                return "protected", [str(exc)]
            command = action.get("command")
            if (
                not expected
                or not isinstance(command, list)
                or list(command) != expected
            ):
                return "protected", ["native cache command is not verified"]
            # The executor repeats this check directly before the command.
            blocked = host.cache_action_blockers(action, ctx.runner)
            return ("protected", blocked) if blocked else ("ok", [])
        path = Path(action.get("path") or "")
        root = Path(action.get("root") or "")
        if not path.exists() and not path.is_symlink():
            return "missing", ["cache entry no longer exists"]
        if path.is_symlink():
            return "protected", ["refusing symlinked cache entry"]
        try:
            if action.get("instance_token") and _lstat_token(
                "entry", path
            ) != action.get("instance_token"):
                return "protected", ["cache entry instance changed since planning"]
            info = path.lstat()
            if action.get(
                "source_mtime_ns"
            ) is not None and info.st_mtime_ns != action.get("source_mtime_ns"):
                return "protected", ["cache entry changed since planning"]
            if action.get(
                "source_size_bytes"
            ) is not None and info.st_size != action.get("source_size_bytes"):
                return "protected", ["cache entry changed since planning"]
            if not root.exists() or root.is_symlink() or not root.is_dir():
                return "protected", ["cache root changed or is unavailable"]
            if action.get("cache_root_token") and _lstat_token(
                "path", root
            ) != action.get("cache_root_token"):
                return "protected", ["cache root instance changed since planning"]
            if action.get("size_bytes") is not None:
                try:
                    current_size = host._du_kib(path, ctx.runner) * 1024
                except MaintenanceError as exc:
                    return "protected", [f"cache entry could not be re-measured: {exc}"]
                if current_size != action.get("size_bytes"):
                    return "protected", ["cache entry size changed since planning"]
            host._assert_safe_target(path, root, cfg)
        except OSError as exc:
            return "missing", [str(exc)]
        except MaintenanceError as exc:
            return "protected", [str(exc)]
        activity_reasons = host.action_activity_reasons(action)
        if activity_reasons:
            return "protected", activity_reasons
        return "ok", []

    if kind == "log":
        path = Path(action.get("path") or "")
        root = Path(action.get("root") or "")
        if not path.exists() and not path.is_symlink():
            return "missing", ["log file no longer exists"]
        if path.is_symlink() or not path.is_file():
            return "protected", ["log file changed or is not a regular file"]
        if path.name in host.ACTIVE_LOG_NAMES and not host.ROTATED_LOG.search(
            path.name
        ):
            return "protected", ["active log file is never compressed or removed"]
        try:
            info = path.lstat()
            if action.get("instance_token") and _lstat_token(
                "file", path
            ) != action.get("instance_token"):
                return "protected", ["log instance changed since planning"]
            if action.get(
                "source_mtime_ns"
            ) is not None and info.st_mtime_ns != action.get("source_mtime_ns"):
                return "protected", ["log file changed since planning"]
            if action.get(
                "source_size_bytes"
            ) is not None and info.st_size != action.get("source_size_bytes"):
                return "protected", ["log file changed since planning"]
            if not root.exists() or root.is_symlink() or not root.is_dir():
                return "protected", ["log root changed or is unavailable"]
            host._assert_safe_target(path, root, cfg)
        except OSError as exc:
            return "missing", [str(exc)]
        except MaintenanceError as exc:
            return "protected", [str(exc)]
        activity_reasons = host.action_activity_reasons(action)
        if activity_reasons:
            return "protected", activity_reasons
        return "ok", []

    if kind == "runtime":
        fresh = host.runtime_inventory(cfg, ctx.runner)
        if not fresh.get("ok"):
            raise MaintenanceError(
                "runtime inventory failed: " + (fresh.get("error") or "incomplete scan")
            )
        entry = next(
            (
                item
                for item in fresh.get("entries", [])
                if item.get("version") == action.get("id")
            ),
            None,
        )
        if entry is None:
            return "missing", ["runtime version no longer exists"]
        if str(entry.get("path")) != str(action.get("path")):
            return "protected", ["runtime version path changed since planning"]
        if action.get("instance_token") and entry.get("instance_token") != action.get(
            "instance_token"
        ):
            return "protected", ["runtime version instance changed since planning"]
        if action.get("size_bytes") is not None and entry.get(
            "size_bytes"
        ) != action.get("size_bytes"):
            return "protected", ["runtime version size changed since planning"]
        planned = host.plan_runtime_actions(fresh, cfg, critical=critical)
        if action.get("id") not in {item.get("id") for item in planned}:
            return "protected", list(
                entry.get("protected_reasons") or ["runtime version no longer eligible"]
            )
        path = Path(entry["path"])
        try:
            host._assert_safe_target(path, path.parent, cfg)
        except MaintenanceError as exc:
            return "protected", [str(exc)]
        activity_reasons = host.action_activity_reasons(action)
        if activity_reasons:
            return "protected", activity_reasons
        return "ok", []

    if kind == "browser":
        try:
            ctx.refresh_snapshot()
        except MaintenanceError as exc:
            raise MaintenanceError(
                f"could not re-verify T3 state for browser cleanup: {exc}"
            )
        worktree_paths = (
            sorted(ctx.snapshot.worktree_paths()) if ctx.snapshot.verified else []
        )
        fresh = host.playwright_inventory(
            cfg, ctx.runner, worktree_paths=worktree_paths
        )
        if not fresh.get("ok"):
            raise MaintenanceError(
                "browser inventory failed: " + (fresh.get("error") or "incomplete scan")
            )
        entry = next(
            (
                item
                for item in fresh.get("browsers", [])
                if item.get("name") == action.get("id")
            ),
            None,
        )
        if entry is None:
            return "missing", ["browser installation no longer exists"]
        if str(entry.get("path")) != str(action.get("path")):
            return "protected", ["browser installation path changed since planning"]
        if action.get("instance_token") and entry.get("instance_token") != action.get(
            "instance_token"
        ):
            return "protected", ["browser installation instance changed since planning"]
        if action.get("size_bytes") is not None and entry.get(
            "size_bytes"
        ) != action.get("size_bytes"):
            return "protected", ["browser installation size changed since planning"]
        planned = host.plan_browser_actions(fresh, cfg, critical=critical)
        if action.get("id") not in {item.get("id") for item in planned}:
            return "protected", list(
                entry.get("protected_reasons")
                or ["browser installation no longer eligible"]
            )
        path = Path(entry["path"])
        try:
            host._assert_safe_target(path, path.parent, cfg)
        except MaintenanceError as exc:
            return "protected", [str(exc)]
        activity_reasons = host.action_activity_reasons(action)
        if activity_reasons:
            return "protected", activity_reasons
        return "ok", []

    raise MaintenanceError(f"unknown host action kind {kind!r}")


def _prepare_dedicated_docker(
    ctx: Context, cfg: dict, action: dict, store, critical: bool
):
    ctx.refresh_snapshot()
    ctx.refresh_registry()
    fresh_inv = docker_inventory(ctx.session, ctx.registry, cfg)
    if not fresh_inv.ok:
        raise MaintenanceError(f"Docker inventory failed: {fresh_inv.error}")
    previous = store.resources if store is not None and not store.load_failed else {}
    assessments = lifecycle.assess_all_docker(
        fresh_inv,
        cfg,
        ctx.snapshot,
        critical=critical,
        previous_records=previous,
        daemon_id=ctx.session.daemon_id,
    )
    kind = action.get("kind")
    key_map = {
        "container": "containers",
        "volume": "volumes",
        "network": "networks",
        "image": "images",
    }
    fresh = assessments.get(key_map.get(kind, ""), {}).get(action.get("resource"))
    if fresh is None:
        return None, fresh_inv
    planned_token = action.get("instance_token")
    fresh_token = fresh.get("instance_token")
    if not planned_token or not fresh_token:
        raise MaintenanceError("resource instance identity is unavailable")
    if planned_token != fresh_token:
        raise MaintenanceError("resource instance identity changed since planning")
    if action.get("task_id") != fresh.get("task_id"):
        raise MaintenanceError("resource task association changed since planning")
    return fresh, fresh_inv


def _remove_anonymous_volume(
    ctx: Context, cfg: dict, action: dict, store, critical: bool, since
) -> tuple[str, str, bool]:
    """Re-prove and remove one anonymous volume by its exact name.

    Returns ``(status, detail, docker_unsafe)``. A problem with this volume
    skips only this volume; a problem with Docker itself sets
    ``docker_unsafe`` and ends all Docker work in the sweep.
    """
    name = action["resource"]
    try:
        ctx.revalidate_docker()
        ctx.refresh_registry()
    except MaintenanceError as exc:
        return "failed", f"Docker revalidation failed: {exc}", True
    try:
        snapshot = ctx.refresh_snapshot()
    except MaintenanceError:
        # Only a volume that itself names a task needs T3 state, and the
        # assessment protects such a volume when there is none.
        snapshot = None
    fresh_events = {}
    in_use = []

    def slow_checks(volume):
        fresh_events.clear()
        fresh_events.update(read_events(ctx.session, since))
        if ctx.session.event_generation() != store.event_generation:
            fresh_events.update(
                ok=False, error="Docker daemon generation changed since observation"
            )
        in_use[:] = host.target_activity(volume.mountpoint or "/")[1]
        ctx.revalidate_docker()

    try:
        volume, containers = recheck_unreferenced_volume(
            ctx.session, ctx.registry, cfg, name, before_references=slow_checks
        )
    except MaintenanceError as exc:
        return "failed", f"Docker revalidation failed: {exc}", True
    if volume is None:
        return "skipped", "volume no longer exists", False
    if not action.get("instance_token") or (
        volume.instance_token != action["instance_token"]
    ):
        return "protected", "volume identity changed since planning", False
    policy = lifecycle.assess_anonymous_volume(
        volume,
        cfg,
        snapshot,
        containers=containers,
        previous=store.resources.get(f"volume:{name}"),
        daemon_id=ctx.session.daemon_id,
        activity=fresh_events,
        critical=critical,
    )
    reasons = policy["reasons"] + in_use
    if reasons:
        return "protected", "; ".join(reasons), False
    if ctx.session.event_generation() != store.event_generation:
        return "failed", "Docker daemon generation changed before removal", True
    ok, error = remove_volume(ctx.session, name)
    if ok:
        return "executed", "", False
    if "in use" in error.lower():
        return "protected", "a container began using the volume", False
    if "no such volume" in error.lower():
        return "skipped", "volume no longer exists", False
    return "failed", error or "docker volume rm failed", False


# Under critical pressure the normal budget may hold back exactly the space
# that is needed. Step down, measuring in between, and stop at the target.
BUILD_CACHE_ESCALATION = (0.5, 0.25, 0.0)


def _escalates_build_cache(cfg: dict, critical: bool) -> bool:
    return bool(
        critical
        and cfg.get("host_mode") == "dedicated"
        and cfg["dedicated"].get("critical_escalate_safe_caches", True)
    )


def _build_cache_passes(cfg: dict, critical: bool) -> list[dict]:
    """The prune passes in order. Later ones run only if targets are unmet."""
    if cfg.get("host_mode") != "dedicated":
        return [
            {
                "until_hours": cfg["retention_hours"]["build_cache"],
                "budget_mib": cfg["build_cache_keep_mib"],
                "escalate": False,
            }
        ]
    escalates = _escalates_build_cache(cfg, critical)
    budget = cfg["dedicated"]["buildkit_budget_mib"]
    if cfg.get("_automatic_image_guard"):
        return [
            {
                "until_hours": max(
                    6,
                    lifecycle.retention_minutes(cfg, "build_cache", critical=escalates)
                    / 60,
                ),
                "budget_mib": max(256, budget // 2) if escalates else budget,
                "escalate": False,
            }
        ]
    passes = [
        {
            "until_hours": lifecycle.retention_minutes(
                cfg, "build_cache", critical=escalates
            )
            / 60.0,
            "budget_mib": budget,
            "escalate": False,
        }
    ]
    if escalates:
        for budget_mib in dict.fromkeys(
            int(budget * share) for share in BUILD_CACHE_ESCALATION
        ):
            passes.append(
                {"until_hours": 0, "budget_mib": budget_mib, "escalate": True}
            )
    return passes


def _prune_build_cache_passes(
    ctx: Context, cfg: dict, action: dict, critical: bool, measure, before: dict
) -> tuple[bool, str, str]:
    """Run passes until the recovery targets are met. Judge by df, not Docker."""
    ran = action["passes"] = []
    commands = []
    current = before
    for step in _build_cache_passes(cfg, critical):
        if step["escalate"]:
            gate, reasons, _details = _buildkit_gate(
                ctx, docker_inventory(ctx.session, ctx.registry, cfg)
            )
            if not gate:
                return False, "; ".join(reasons), "; ".join(commands)
        live_usage = disk_usage(ctx.session)
        if not live_usage["ok"]:
            return False, live_usage["error"], "; ".join(commands)
        if not live_usage["build_cache_reclaimable"]:
            action["no_eligible_cache_remaining"] = True
            break
        ok, error, command = prune_build_cache(ctx.session, cfg, **step)
        commands.append(" ".join(command))
        after = measure()
        ran.append(
            {
                "command": commands[-1],
                "budget_mib": step["budget_mib"],
                "ok": ok,
                "docker_reported": ctx.session.last_prune_reported,
                "recovered_kib": storage.reclaimed_kib(current, after),
            }
        )
        if not ok:
            return False, error, "; ".join(commands)
        current = after
        if not after.get("complete") or storage.target_status(after, cfg)["reached"]:
            break
    return True, "", "; ".join(commands)


def _reassess_stopped_container(
    ctx: Context,
    cfg: dict,
    store,
    identity: str,
    expected_token: str | None,
    critical: bool,
):
    ctx.refresh_snapshot()
    ctx.refresh_registry()
    fresh_inv = docker_inventory(ctx.session, ctx.registry, cfg)
    if not fresh_inv.ok:
        raise MaintenanceError(f"Docker inventory failed: {fresh_inv.error}")
    container = next(
        (item for item in fresh_inv.containers if item.id == identity), None
    )
    if container is None:
        return None
    volumes_by_name = {item.name: item for item in fresh_inv.volumes}
    fresh = lifecycle.assess_container(
        container,
        cfg,
        ctx.snapshot,
        volumes_by_name=volumes_by_name,
        critical=critical,
        just_stopped=True,
    )
    if expected_token is not None or fresh.get("instance_token") is not None:
        if fresh.get("instance_token") != expected_token:
            raise MaintenanceError(
                "container instance identity changed after graceful stop"
            )
    if container.running:
        fresh = dict(fresh)
        reasons = list(fresh.get("protected_reasons") or [])
        reasons.append("container is still running after graceful stop")
        fresh["protected_reasons"] = reasons
        fresh["cleanup_eligible"] = False
        fresh["running"] = True
        fresh["cleanup_reason"] = "; ".join(reasons)
    return fresh


def _final_docker_authorization(ctx: Context, cfg: dict, fresh: dict, critical: bool):
    """Refresh T3 state immediately before a Docker mutation.

    This narrows the resume race to the interval between this read and the
    Docker subprocess itself. It cannot eliminate that interval because T3
    Code provides no atomic lock shared with maintenance.
    """
    ctx.refresh_snapshot()
    snapshot = ctx.snapshot
    reasons = []
    task_id = fresh.get("task_id")
    source = fresh.get("association_source")
    if source == "idle_host" and not snapshot.is_idle():
        reasons.append("host is no longer idle; idle reconciliation cancelled")
    if not snapshot.verified:
        reasons.append("T3 state unavailable; resource is protected")
    if task_id:
        if task_id not in snapshot.threads:
            reasons.append("associated task is no longer present in verified T3 state")
        else:
            ok, reason, _grace = lifecycle.task_proof(
                snapshot, cfg, task_id, critical=critical
            )
            if not ok:
                reasons.append(reason)
    return not reasons, reasons


def _post_docker_mutation_recheck(
    ctx: Context, cfg: dict, fresh: dict, critical: bool
) -> list[str]:
    try:
        ctx.refresh_snapshot()
    except MaintenanceError as exc:
        return [f"post-mutation T3 recheck failed: {exc}"]
    snapshot = ctx.snapshot
    reasons = []
    task_id = fresh.get("task_id")
    if task_id:
        if task_id not in snapshot.threads:
            reasons.append(
                "task resumed or disappeared during cleanup: associated task is no longer present"
            )
        else:
            ok, reason, _grace = lifecycle.task_proof(
                snapshot, cfg, task_id, critical=critical
            )
            if not ok:
                reasons.append(
                    f"task resumed or became ineligible during cleanup: {reason}"
                )
    elif fresh.get("association_source") == "idle_host" and not snapshot.is_idle():
        reasons.append("host became active during idle-host reconciliation")
    return reasons


def _record_action_outcome(store, action: dict, result: str, reason: str = "") -> None:
    if store is None or store.load_failed:
        return
    kind = action.get("record_kind") or action.get("kind")
    identity = action.get("record_id") or action.get("resource") or action.get("id")
    if not kind or not identity:
        return
    store.record_outcome(
        kind,
        identity,
        action=str(action.get("action") or action.get("stage") or "cleanup"),
        result=result,
        reason=reason,
    )


def _note_cache_result(action: dict, details: dict) -> None:
    after = details.get("size_after_kib")
    if type(after) is not int:
        return
    action["size_after_bytes"] = after * 1024
    action["budget_met"] = after <= (action.get("budget_mib") or 0) * 1024
    if not action["budget_met"] and action.get("method") == "prune":
        action["note"] = host.ADVISORY_CACHE_REASONS[action["key"]]


def _mark_record_absent(store, action: dict) -> None:
    if store is None or store.load_failed:
        return
    kind = action.get("record_kind") or action.get("kind")
    if kind == "cache":
        return
    if kind == "log" and action.get("action") != "delete":
        return
    identity = action.get("record_id") or action.get("resource") or action.get("id")
    if not identity:
        return
    record = store.resources.get(f"{kind}:{identity}")
    if record is None:
        return
    record["present"] = False
    record["last_missing_at"] = iso()


def status_report(cfg: dict, runner=None) -> dict:
    ctx = Context.build(cfg, runner)
    disk = ctx.measure()
    store, scan = _scan_and_observe(
        ctx, cfg, critical=storage.pressure_status(disk, cfg)["critical"]
    )
    inv = scan["docker_inv"]
    cache_data = scan["cache_data"]
    cache_map = {entry["resource"]: entry for entry in cache_data["entries"]}
    scratch = scan["scratch"]
    tree = scan["worktrees"]
    last_state, _raw_state = _last_run_payload()
    report = {
        "version": __import__("t3maintenance").__version__,
        "generated_at": iso(),
        "mode": _mode_label(cfg),
        "host_mode": cfg.get("host_mode", "shared"),
        "lifecycle_dry_run": cfg["lifecycle_dry_run"],
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
            "min_free_gib": cfg["min_free_gib"],
        },
        "disk": _summary(disk),
        "resources": resources.report(cfg),
        "pressure": storage.pressure_status(disk, cfg),
        "target": storage.target_status(disk, cfg),
        "docker": {
            "ok": inv.ok if inv else False,
            "error": inv.error if inv else "; ".join(ctx.session.errors),
            "endpoint": ctx.session.status(),
            "containers": len(inv.containers) if inv else None,
            "networks": len(inv.networks) if inv else None,
            "images": len(inv.images) if inv else None,
            "volumes": len(inv.volumes) if inv else None,
        },
        "caches": {
            "npm": cache_map.get("npm download cache", {}).get("size_human"),
            "npm_kib": cache_map.get("npm download cache", {}).get("size_kib"),
            "npx": cache_map.get("npx cache", {}).get("size_human"),
            "npx_kib": cache_map.get("npx cache", {}).get("size_kib"),
            "uv": cache_map.get("uv cache", {}).get("size_human"),
            "uv_kib": cache_map.get("uv cache", {}).get("size_kib"),
            "pip": cache_map.get("pip cache", {}).get("size_human"),
            "pnpm": cache_map.get("pnpm store", {}).get("size_human"),
            "corepack": cache_map.get("Corepack cache", {}).get("size_human"),
            "apt": cache_map.get("APT download cache", {}).get("size_human"),
            "t3_compile": cache_map.get("T3 compile cache", {}).get("size_human"),
            "opencode": cache_map.get("OpenCode cache", {}).get("size_human"),
        },
        "t3": _snapshot_summary(ctx.snapshot),
        "scratch": {
            "total": scratch.get("total_human"),
            "total_kib": scratch.get("total_kib"),
            "count": scratch.get("count"),
            "top_five": scratch.get("entries", [])[:5],
            "error": scratch.get("error"),
        },
        "worktrees": {
            "total": tree.get("total_human"),
            "total_kib": tree.get("total_kib"),
            "count": tree.get("count"),
            "paths": tree.get("paths", []),
            "error": tree.get("error"),
        },
        "inventory": _inventory_payload(store, scan),
        "lifecycle": _lifecycle_summary(store, scan),
        **_recovery_sections(cfg, store, scan),
        "reclaimable_by_category": _reclaimable_by_category(store),
        "active_task_protections": _active_task_protections(store, ctx.snapshot),
        "budgets": _budgets(cfg),
        "planned_actions": _planned_inventory_actions(store),
        "last_cleanup": _last_cleanup_summary(),
        "exclusions": copy.deepcopy(cfg.get("exclusions", {})),
        "capabilities": copy.deepcopy(cfg.get("capabilities", {})),
        "service_health": reporting.service_health(),
        "attribution": provenance.provenance_summary(cfg["ownership"]["label_prefix"]),
        "concurrency": copy.deepcopy(CONCURRENCY_MODEL),
        "warnings": warnings_for(ctx, disk),
    }
    report.update(last_state)
    return report


def audit_report(cfg: dict, runner=None) -> dict:
    ctx = Context.build(cfg, runner)
    disk = ctx.measure()
    store, scan = _scan_and_observe(
        ctx, cfg, critical=storage.pressure_status(disk, cfg)["critical"]
    )
    inv = scan["docker_inv"]
    cache_data = (
        scan["cache_data"]
        if cfg.get("host_mode") == "dedicated"
        else caches.cache_inventory(ctx.runner, cfg)
    )
    playwright = (
        scan["browser_data"]
        if cfg.get("host_mode") == "dedicated"
        else caches.playwright_inventory(ctx.runner, cfg)
    )
    globals_data = caches.global_software_inventory(ctx.runner, cfg)
    tree = scan["worktrees"]
    scratch = scan["scratch"]
    last_state, _raw_state = _last_run_payload()
    report = {
        "version": __import__("t3maintenance").__version__,
        "generated_at": iso(),
        "mode": _mode_label(cfg),
        "host_mode": cfg.get("host_mode", "shared"),
        "lifecycle_dry_run": cfg["lifecycle_dry_run"],
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
            "min_free_gib": cfg["min_free_gib"],
        },
        "retention_hours": copy.deepcopy(cfg["retention_hours"]),
        "budgets": _budgets(cfg),
        "disk": _summary(disk),
        "pressure": storage.pressure_status(disk, cfg),
        "target": storage.target_status(disk, cfg),
        "docker": {
            "endpoint": ctx.session.status(),
            "inventory": inv.to_dict() if inv else None,
            "summary": {
                "ok": inv.ok if inv else False,
                "error": inv.error if inv else "; ".join(ctx.session.errors),
            },
        },
        "ownership": _ownership_summary(ctx),
        "t3": _snapshot_summary(ctx.snapshot),
        "caches": cache_data,
        "host_caches": scan["cache_data"],
        "logs": scan["log_data"],
        "quarantine": scan["quarantine"],
        "runtime_versions": scan["runtime_data"],
        "playwright": playwright,
        "global_software": globals_data,
        "worktrees": tree,
        "scratch": scratch,
        "inventory": _inventory_payload(store, scan),
        "lifecycle": _lifecycle_summary(store, scan),
        **_recovery_sections(cfg, store, scan),
        "reclaimable_by_category": _reclaimable_by_category(store),
        "active_task_protections": _active_task_protections(store, ctx.snapshot),
        "planned_actions": _planned_inventory_actions(store),
        "last_cleanup": _last_cleanup_summary(),
        "exclusions": copy.deepcopy(cfg.get("exclusions", {})),
        "capabilities": copy.deepcopy(cfg.get("capabilities", {})),
        "service_health": reporting.service_health(),
        "protected_paths": [str(path) for path in caches.protected_paths(cfg)],
        "manual_only": _manual_only(cfg),
        "attribution": provenance.provenance_summary(cfg["ownership"]["label_prefix"]),
        "concurrency": copy.deepcopy(CONCURRENCY_MODEL),
        "warnings": warnings_for(ctx, disk),
    }
    report.update(last_state)
    reporting.write_report("audit", report)
    return report


def resources_report(cfg: dict, runner=None, use_lock: bool = False) -> dict:
    handle = reporting.acquire_lock() if use_lock else None
    try:
        ctx = Context.build(cfg, runner)
        registry = ctx.registry
        registry_data = registry.to_dict()
        stale = []
        disk = ctx.measure()
        store, scan = _scan_and_observe(
            ctx, cfg, critical=storage.pressure_status(disk, cfg)["critical"]
        )
        available = ctx.session.readable
        if available:
            inv = scan["docker_inv"]
            if inv is not None and inv.ok:
                existing = {
                    "container": {item.id for item in inv.containers},
                    "network": {item.id for item in inv.networks},
                    "image": {item.id for item in inv.images},
                    "volume": {item.name for item in inv.volumes},
                }
            else:
                existing = {}
            for record in registry.resources.values():
                if record.id not in existing.get(record.kind, set()):
                    stale.append(
                        {
                            "kind": record.kind,
                            "id": record.id,
                            "name": record.name,
                            "task_id": record.task_id,
                            "reason": "registry record has no matching live resource",
                            "action": "report-only; stale records are never deleted automatically",
                        }
                    )
            registry_error = (
                inv.error if inv is not None else "; ".join(ctx.session.errors)
            )
        else:
            registry_error = "; ".join(ctx.session.errors)
        last_state, _raw_state = _last_run_payload()
        payload = {
            "generated_at": iso(),
            "host_mode": cfg.get("host_mode", "shared"),
            "registry": {
                "path": str(registry.path),
                "ok": not registry.load_failed,
                "warnings": list(registry.warnings),
                "resources": registry_data["resources"],
                "releases": registry_data["releases"],
                "stale_resources": stale,
            },
            "docker": _ownership_summary(ctx),
            "docker_error": registry_error,
            "quarantine": scan["quarantine"],
            "t3": _snapshot_summary(ctx.snapshot),
            "inventory": _inventory_payload(store, scan),
            "lifecycle": _lifecycle_summary(store, scan),
            **_recovery_sections(cfg, store, scan),
            "reclaimable_by_category": _reclaimable_by_category(store),
            "active_task_protections": _active_task_protections(store, ctx.snapshot),
            "budgets": _budgets(cfg),
            "planned_actions": _planned_inventory_actions(store),
            "last_cleanup": _last_cleanup_summary(),
            "service_health": reporting.service_health(),
            "attribution": provenance.provenance_summary(
                cfg["ownership"]["label_prefix"]
            ),
            "concurrency": copy.deepcopy(CONCURRENCY_MODEL),
        }
        payload.update(last_state)
        return payload
    finally:
        if handle is not None:
            reporting.close_lock(handle)


def _new_report(cfg: dict, dry_run: bool, automatic: bool) -> dict:
    return {
        "version": __import__("t3maintenance").__version__,
        "generated_at": iso(),
        "mode": _mode_label(cfg),
        "host_mode": cfg.get("host_mode", "shared"),
        "invocation": "automatic" if automatic else "manual",
        "dry_run": dry_run,
        "automatic": automatic,
        "lifecycle_dry_run": cfg["lifecycle_dry_run"],
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
            "min_free_gib": cfg["min_free_gib"],
        },
        "retention_hours": copy.deepcopy(cfg["retention_hours"]),
        "budgets": _budgets(cfg),
        "actions": [],
        "ownership_decisions": [],
        "blockers": {},
        "active_task_protections": [],
        "reclaimable_by_category": {},
        "unreachable_reasons": [],
        "inventory": None,
        "lifecycle": None,
        "disk": None,
        "planned_actions": [],
        "last_successful_maintenance": None,
        "service_health": None,
        "trigger_pressure": None,
        "recovery_target": None,
        "warnings": [],
        "failures": [],
        "planned": [],
        "executed": [],
        "skipped": [],
        "failed": [],
        "reclaimed_kib": 0,
        "reclaimed_human": "0 KiB",
        "reclaimed_complete": False,
        "reclaimed_measurement": "df available-space delta on monitored filesystems; may include concurrent activity",
        "manual_only": _manual_only(cfg),
        "attribution": provenance.provenance_summary(cfg["ownership"]["label_prefix"]),
        "concurrency": copy.deepcopy(CONCURRENCY_MODEL),
    }


def _append_action(report: dict, action: dict) -> None:
    status = action.setdefault("status", "planned")
    report["actions"].append(action)
    if status == "planned":
        report["planned"].append(action)
    elif status == "executed":
        report["executed"].append(action)
    elif status in {"skipped", "protected"}:
        report["skipped"].append(action)
    elif status == "failed":
        report["failed"].append(action)


def _finish(
    report: dict,
    before: dict,
    after: dict,
    cfg: dict,
    dry_run: bool,
    recovery_blocked: bool = False,
) -> dict:
    before_ids = storage.filesystem_available(before).keys()
    after_ids = storage.filesystem_available(after).keys()
    if before.get("complete") and after.get("complete") and before_ids != after_ids:
        report["failures"].append("monitored filesystem set changed during cleanup")
        after = {**after, "complete": False}
    target = storage.target_status(after, cfg)
    report["disk_before"] = _summary(before)
    report["disk_after"] = _summary(after)
    report["disk"] = _summary(after)
    report["target"] = target
    report["target_reached"] = target["reached"]
    measurement_complete = bool(before.get("complete", False)) and bool(
        after.get("complete", False)
    )
    report["reclaimed_complete"] = measurement_complete
    if measurement_complete:
        reclaimed = storage.reclaimed_kib(before, after)
        report["reclaimed_kib"] = reclaimed
        report["available_delta_by_filesystem_kib"] = storage.available_deltas(
            before, after
        )
        report["reclaimed_human"] = human_kib(reclaimed)
    else:
        # A partial post-measurement can silently drop filesystems from the
        # delta. Never report invented recovery from an incomplete measurement.
        report["reclaimed_kib"] = 0
        report["reclaimed_human"] = "not measured (incomplete disk measurement)"
    deficit = storage.recovery_deficit(after, cfg)
    still = storage.pressure_status(after, cfg)
    report["recovery"] = {
        "recovered_kib": report["reclaimed_kib"],
        "recovered_human": report["reclaimed_human"],
        "measurement": report["reclaimed_measurement"],
        "complete": measurement_complete,
        "needed_before_kib": storage.recovery_deficit(before, cfg)["needed_kib"],
        "still_needed_kib": deficit["needed_kib"],
        "still_needed_human": deficit["needed_human"],
        "filesystems": deficit["filesystems"],
        "percent_target_met": target["percent_ok"],
        "min_free_target_met": target["min_free_ok"],
        "targets_met": target["reached"],
    }
    maintenance_only = bool(report.get("maintenance_only"))
    if (
        not dry_run
        and not maintenance_only
        and not target["reached"]
        and (still["critical"] or still["min_free_pressure"])
    ):
        kept = [
            f"{row['category']} ({row['size_human']})"
            for row in report.get("remaining_protected") or []
            if row["size_bytes"]
        ][:3]
        report["unresolved_pressure"] = (
            f"CRITICAL: cleanup could not resolve disk pressure; {after.get('path')} "
            f"is at {after.get('percent')}% with {after.get('available_human')} free "
            f"and {deficit['needed_human']} more must be freed to reach "
            f"{cfg['target_threshold']}% and {cfg['min_free_gib']} GiB free"
            + (f"; largest kept: {', '.join(kept)}" if kept else "")
        )
        report["warnings"].append(report["unresolved_pressure"])
    if dry_run:
        report["command_result"] = "dry-run"
        report["recovery_result"] = "not-attempted"
        report["result"] = "dry-run"
        if not target["reached"] and not maintenance_only:
            reasons = []
            if not target["percent_ok"]:
                reasons.append("percentage recovery target not met")
            if not target["min_free_ok"]:
                reasons.append("minimum free-space target not met")
            if not report["planned"] and not report["skipped"]:
                reasons.append("no eligible resource could be removed")
            if report["skipped"]:
                reasons.append("one or more resources were protected or skipped")
            if report["failed"] or report["failures"]:
                reasons.append("one or more cleanup operations failed")
            if not measurement_complete:
                reasons.append("disk measurements are incomplete")
            if report.get("blockers"):
                reasons.append("configured or lifecycle blockers remain")
            report["unreachable_reasons"] = reasons
    else:
        failures = bool(report["failed"]) or bool(report["failures"])
        report["command_result"] = "partial" if failures else "success"
        if recovery_blocked or not after.get("complete", False):
            report["recovery_result"] = "measurement-error"
            report["result"] = "blocked"
        elif maintenance_only:
            report["recovery_result"] = "not-required"
            report["result"] = "partial" if failures else "ok"
            report["unreachable_reasons"] = []
        elif target["reached"]:
            report["recovery_result"] = "target-met"
            report["result"] = "partial" if failures else "ok"
        else:
            report["recovery_result"] = "insufficient"
            report["result"] = (
                "partial" if (report["executed"] or failures) else "blocked"
            )
            reasons = []
            if not target["percent_ok"]:
                reasons.append("percentage recovery target not met")
            if not target["min_free_ok"]:
                reasons.append("minimum free-space target not met")
            if not report["executed"]:
                if cfg.get("host_mode") == "dedicated":
                    reasons.append("no eligible resource could be removed")
                else:
                    reasons.append("no eligible owned resource could be removed")
            if report["skipped"]:
                reasons.append("one or more resources were protected or skipped")
            if failures:
                reasons.append("one or more cleanup operations failed")
            if not after.get("complete", False):
                reasons.append("disk measurements are incomplete")
            report["recovery_reasons"] = reasons
            report["unreachable_reasons"] = reasons
    if "unreachable_reasons" not in report:
        report["unreachable_reasons"] = []
    report["warnings"] = list(dict.fromkeys(report["warnings"]))
    if not report.get("service_health"):
        report["service_health"] = reporting.service_health()
    if not dry_run:
        reporting.record_maintenance_result(report)

    state = reporting.read_maintenance_state()
    report["last_successful_maintenance"] = (
        state.get("last_success") if state.get("ok", True) else None
    )
    _persist_cleanup_report(report)
    return report


def _persist_cleanup_report(report: dict) -> None:
    try:
        report["report_path"] = str(reporting.report_path("cleanup"))
        reporting.write_report("cleanup", report)
    except (MaintenanceError, OSError) as exc:
        warning = f"could not persist cleanup report: {exc}"
        report.setdefault("reporting_errors", []).append(warning)
        if warning not in report["warnings"]:
            report["warnings"].append(warning)


def _decorate_blocked_cleanup(report: dict, ctx: Context, cfg: dict) -> None:
    try:
        store, scan = _scan_and_observe(ctx, cfg, persist=False)
        _decorate_inventory_report(report, ctx, cfg, store, scan)
    except (MaintenanceError, OSError, ValueError) as exc:
        report["warnings"].append(f"inventory scan unavailable: {exc}")
    if not report.get("service_health"):
        report["service_health"] = reporting.service_health()
    reporting.record_maintenance_result(report)
    state = reporting.read_maintenance_state()
    report["last_successful_maintenance"] = (
        state.get("last_success") if state.get("ok", True) else None
    )
    _persist_cleanup_report(report)


def _measure_or_stop(ctx: Context, report: dict, disk_fn):
    try:
        measured = disk_fn()
    except (MaintenanceError, OSError, ValueError) as exc:
        report["failures"].append(f"disk measurement failed: {exc}")
        return None, True
    if not measured.get("complete", False):
        report["failures"].append("disk measurement is incomplete")
        return measured, True
    return measured, False


def _eligible_owned_actions(ctx: Context, report: dict, inv, stage: str) -> None:
    if not inv.ok:
        report["failures"].append(f"{stage}: Docker inventory failed: {inv.error}")
        report["warnings"].append(
            f"{stage}: inventory unavailable; no mutation attempted"
        )
        return
    items = []
    kind = ""
    if stage == "owned-containers":
        kind, items = "container", inv.containers
    elif stage == "owned-networks":
        kind, items = "network", inv.networks
    elif stage == "owned-images":
        kind, items = "image", inv.images
    for item in items:
        ownership = item.ownership
        if ownership and ownership.owned:
            protected, reasons = protected_reasons(kind, item, ctx.cfg, ctx.snapshot)
            report["ownership_decisions"].append(
                {
                    "kind": kind,
                    "id": item.id,
                    "name": getattr(item, "name", item.id),
                    "ownership": ownership.to_dict(),
                    "protected": protected,
                    "reasons": reasons,
                }
            )
            if protected:
                if kind == "container" and item.running:
                    report["warnings"].append(
                        f"stale running container {item.name} ({item.id}) is protected: "
                        + "; ".join(reasons)
                    )
                _append_action(
                    report,
                    {
                        "stage": stage,
                        "kind": kind,
                        "resource": item.id,
                        "name": getattr(item, "name", item.id),
                        "status": "protected",
                        "reasons": reasons,
                    },
                )
                continue
            action = {
                "stage": stage,
                "kind": kind,
                "resource": item.id,
                "name": getattr(item, "name", item.id),
                "status": "planned",
                "reasons": [],
                "command": f"docker {kind} rm {item.id}"
                if kind != "image"
                else f"docker image rm --no-prune {item.id}",
            }
            _append_action(report, action)
        elif ownership and (ownership.malformed or ownership.conflict):
            report["ownership_decisions"].append(
                {
                    "kind": kind,
                    "id": item.id,
                    "name": getattr(item, "name", item.id),
                    "ownership": ownership.to_dict(),
                    "protected": True,
                    "reasons": [ownership.reason],
                }
            )
            report["warnings"].append(
                f"{kind} {getattr(item, 'name', item.id)} is protected: {ownership.reason}"
            )
            _append_action(
                report,
                {
                    "stage": stage,
                    "kind": kind,
                    "resource": item.id,
                    "name": getattr(item, "name", item.id),
                    "status": "protected",
                    "reasons": [ownership.reason],
                },
            )


def _buildkit_gate(ctx: Context, inv) -> tuple[bool, list[str], dict]:
    reasons = []
    if not ctx.session.verified:
        reasons.append("Docker daemon locality is unverified; BuildKit pruning blocked")
    if inv is None or not inv.ok:
        reasons.append("Docker inventory failed; host BuildKit pruning blocked")
    if not ctx.snapshot.verified:
        reasons.append("T3 state is unavailable; BuildKit pruning blocked")
    if ctx.registry.load_failed:
        reasons.append("ownership registry is unavailable; BuildKit pruning blocked")
    if (
        not ctx.cfg["allow_host_buildkit_prune"]
        and ctx.cfg.get("host_mode") != "dedicated"
    ):
        reasons.append("host-wide BuildKit pruning is not explicitly enabled")
    if ctx.cfg.get("host_mode") == "dedicated" and not ctx.cfg.get(
        "capabilities", {}
    ).get("buildkit", True):
        reasons.append("capability 'buildkit' is disabled in configuration")
    details = {}
    if not reasons:
        ok, reason, details = verify_buildx_builder(ctx.session)
        if not ok:
            reasons.append(reason)
    return not reasons, reasons, details


def cleanup(
    cfg: dict,
    dry_run: bool = False,
    automatic: bool = False,
    force: bool = False,
    runner=None,
    disk_fn=None,
    use_lock: bool = True,
    ctx: Context | None = None,
) -> dict:
    # What people marked persistent holds for the other Docker stages too.
    cfg = taskdocker.with_kept(cfg)
    if ctx is not None:
        ctx.cfg = taskdocker.with_kept(ctx.cfg)
    if automatic:
        cfg = {
            **cfg,
            "_automatic_image_guard": True,
            "dedicated": {
                **cfg["dedicated"],
                "allow_unsynchronized_container_stop": False,
            },
        }
    handle = None
    if use_lock:
        handle = reporting.acquire_lock()
    try:
        ctx = ctx or Context.build(cfg, runner)
        ctx.runner = runner or ctx.runner
        measure = disk_fn or ctx.measure
        report = _new_report(cfg, dry_run, automatic)
        try:
            reporting.ensure_state_ready()
        except MaintenanceError as exc:
            report["failures"].append(f"state directory unavailable: {exc}")
            report["command_result"] = "blocked"
            report["recovery_result"] = "not-attempted"
            report["result"] = "blocked"
            report["unreachable_reasons"] = [
                "maintenance state directory is unavailable"
            ]
            report["blockers"] = {"state": [str(exc)]}
            report["inventory"] = {
                "loaded": False,
                "warnings": [str(exc)],
                "total": 0,
                "managed": 0,
                "unmanaged": 0,
                "protected": 0,
                "cleanup_eligible": 0,
                "by_category": {},
            }
            report["service_health"] = reporting.service_health()
            report["last_successful_maintenance"] = None
            report["report_path"] = None
            return report
        report["service_health"] = reporting.service_health()
        try:
            before = measure()
        except (MaintenanceError, OSError, ValueError) as exc:
            report["disk_before"] = {
                "complete": False,
                "measurement_errors": [str(exc)],
            }
            report["disk_after"] = report["disk_before"]
            report["disk"] = report["disk_before"]
            report["failures"].append(f"initial disk measurement failed: {exc}")
            report["command_result"] = "blocked"
            report["recovery_result"] = "measurement-error"
            report["result"] = "blocked"
            report["warnings"] = warnings_for(ctx, report["disk_before"])
            _decorate_blocked_cleanup(report, ctx, cfg)
            return report
        report["warnings"] = warnings_for(ctx, before)
        report["pressure"] = storage.pressure_status(before, cfg)
        report["trigger_pressure"] = storage.pressure_status(before, cfg)
        report["recovery_target"] = storage.target_status(before, cfg)
        if not before.get("complete", False):
            report["disk_before"] = _summary(before)
            report["disk_after"] = _summary(before)
            report["disk"] = _summary(before)
            report["failures"].append(
                "disk measurements are incomplete; cleanup blocked"
            )
            report["command_result"] = "blocked"
            report["recovery_result"] = "measurement-error"
            report["result"] = "blocked"
            _decorate_blocked_cleanup(report, ctx, cfg)
            return report

        dedicated_mode = cfg.get("host_mode") == "dedicated"
        if automatic:
            if not cfg["automatic_cleanup"]:
                report.update(
                    result="disabled",
                    command_result="disabled",
                    recovery_result="not-attempted",
                    reason="automatic_cleanup is false",
                )
                return _finish_early_cleanup(
                    report, ctx, cfg, before, persist=not dry_run
                )
            order = _stage_order(cfg)
            selected = [stage for stage in order if cfg["automatic_stages"].get(stage)]
            if not selected:
                report.update(
                    result="disabled",
                    command_result="disabled",
                    recovery_result="not-attempted",
                    reason="no automatic stages are enabled",
                )
                return _finish_early_cleanup(
                    report, ctx, cfg, before, persist=not dry_run
                )
        else:
            selected = list(_stage_order(cfg))

        pressure = storage.pressure_status(before, cfg)
        needs_recovery = pressure["active"] or cfg.get("_recovery_pending")
        maintenance_only = bool(dedicated_mode and not needs_recovery and not force)
        if not needs_recovery and not force and not maintenance_only:
            report.update(
                result="skipped",
                command_result="success",
                recovery_result="target-met"
                if storage.target_status(before, cfg)["reached"]
                else "not-attempted",
                reason=(
                    f"disk is below the {cfg['cleanup_threshold']}% cleanup threshold "
                    f"and has at least {cfg['min_free_gib']} GiB free"
                ),
            )
            return _finish_early_cleanup(report, ctx, cfg, before, persist=not dry_run)

        critical = bool(pressure["critical"])
        store = inventory_mod.ResourceInventory.load()
        scan = _scan_host_state(ctx, cfg, critical=critical, store=store)
        _observe_scan(store, scan, persist=False)
        if store.load_failed:
            for warning in store.warnings:
                _add_blocker(report, "inventory", warning)
        report["maintenance_only"] = maintenance_only
        report["critical_pressure"] = critical
        inv = scan["docker_inv"] if ctx.session.readable else None
        if inv is not None and not inv.ok:
            report["failures"].append(f"Docker inventory failed: {inv.error}")
        if not ctx.snapshot.verified:
            report["warnings"].append(
                "T3 state unavailable; ownership-sensitive deletion remains blocked"
            )
        if ctx.registry.load_failed:
            report["warnings"].extend(ctx.registry.warnings)
        _decorate_inventory_report(report, ctx, cfg, store, scan)

        current = before
        recovery_blocked = False
        target = storage.target_status(current, cfg)
        pressure_mode = not maintenance_only

        def recheck_after_nonmutation() -> bool:
            nonlocal current, target, recovery_blocked
            try:
                current = measure()
            except (MaintenanceError, OSError, ValueError) as exc:
                report["failures"].append(f"disk recheck failed: {exc}")
                recovery_blocked = True
                return False
            target = storage.target_status(current, cfg)
            return True

        for stage in selected:
            if pressure_mode and target["reached"]:
                report["warnings"].append(
                    f"{stage}: skipped because the recovery target is met"
                )
                break
            if not dedicated_mode and (reason := _capability_reason(cfg, stage)):
                _add_blocker(report, stage, reason)
                _append_action(
                    report, {"stage": stage, "status": "skipped", "reasons": [reason]}
                )
                continue
            if dedicated_mode and stage in LEGACY_SHARED_ONLY_STAGES:
                reason = (
                    "legacy shared-mode stage is not used in dedicated mode; "
                    "enable the dedicated lifecycle stages instead"
                )
                _add_blocker(report, stage, reason)
                _append_action(
                    report,
                    {"stage": stage, "status": "skipped", "reasons": [reason]},
                )
                continue
            if stage == "owned-images" and automatic:
                _add_blocker(
                    report,
                    stage,
                    "automatic images require dedicated disposal and registry verification",
                )
                continue
            if stage in DEDICATED_DOCKER_STAGES or stage in DEDICATED_HOST_STAGES:
                if not dedicated_mode:
                    continue
                _plan_dedicated_stage(
                    stage, ctx, cfg, report, scan, store, selected, critical
                )
                continue
            if stage.startswith("owned-"):
                if not ctx.session.verified:
                    _append_action(
                        report,
                        {
                            "stage": stage,
                            "status": "skipped",
                            "reasons": [
                                "Docker daemon locality is unverified; "
                                "destructive Docker stages are blocked"
                            ],
                        },
                    )
                    continue
                if inv is None:
                    report["failures"].append(f"{stage}: Docker endpoint not verified")
                    continue
                _eligible_owned_actions(ctx, report, inv, stage)
            elif stage == "docker-build-cache":
                allowed, reasons, details = _buildkit_gate(ctx, inv)
                if not allowed:
                    _append_action(
                        report,
                        {
                            "stage": stage,
                            "status": "skipped",
                            "reasons": reasons,
                            "builder": details,
                        },
                    )
                    continue
                usage = scan["docker_usage"]
                if not usage.get("ok") or not usage.get("build_cache_reclaimable"):
                    detail = usage.get("error") or "no reclaimable BuildKit cache"
                    _add_blocker(report, stage, detail)
                    _append_action(
                        report,
                        {"stage": stage, "status": "skipped", "reasons": [detail]},
                    )
                    if not usage.get("ok"):
                        report["failures"].append(f"{stage}: {detail}")
                    continue
                first, *escalation = [
                    " ".join(
                        build_prune_command(
                            step["until_hours"],
                            step["budget_mib"],
                            escalate=step["escalate"],
                        )
                    )
                    for step in _build_cache_passes(cfg, critical)
                ]
                _append_action(
                    report,
                    {
                        "stage": stage,
                        "status": "planned",
                        "command": first,
                        "if_targets_still_unmet": escalation,
                        "host_wide": True,
                        "ownership_scoped": False,
                        "builder": details,
                        "record_kind": "buildkit",
                        "record_id": "buildkit",
                    },
                )
            elif stage == "uv-cache":
                if automatic:
                    _add_blocker(
                        report, stage, "UV cache readers may use symlinked environments"
                    )
                    continue
                uv = caches.uv_cache_inventory(ctx.runner, cfg)
                if not uv.get("ok") or not uv.get("tool"):
                    _append_action(
                        report,
                        {
                            "stage": stage,
                            "status": "skipped",
                            "reasons": [uv.get("error") or "uv is not installed"],
                        },
                    )
                    continue
                path = Path(uv["path"])
                try:
                    uv_command = host.native_cache_command(
                        "uv", path, cfg, tool=uv["tool"]
                    )
                    if not path.is_dir():
                        raise MaintenanceError("uv cache directory does not exist")
                    token = _lstat_token("path", path)
                except (MaintenanceError, OSError) as exc:
                    _append_action(
                        report,
                        {"stage": stage, "status": "protected", "reasons": [str(exc)]},
                    )
                    continue
                _append_action(
                    report,
                    {
                        "stage": stage,
                        "status": "planned",
                        "kind": "cache",
                        "key": "uv",
                        "tool": uv_command[0],
                        "tool_identity": caches.executable_identity(
                            Path(uv_command[0])
                        ),
                        "action": "command",
                        "path": str(path),
                        "instance_token": token,
                        "command": uv_command,
                        "concurrency_safety": "native uv cache lock",
                    },
                )

        # Execute only after the complete plan exists. This keeps dry-run
        # strictly non-mutating and gives the report a stable plan.
        docker_blocked = False
        scan_started = parse_timestamp(scan["started_at"])
        for action in list(report["planned"]):
            if action.get("status") != "planned":
                continue
            if resources.stopping():
                action["status"] = "skipped"
                action["reasons"] = ["stopped on request; the next run continues"]
                continue
            stage = action["stage"]
            if pressure_mode and target["reached"]:
                action["status"] = "skipped"
                action["reasons"] = ["recovery target already met"]
                report["planned"].remove(action)
                report["skipped"].append(action)
                _record_action_outcome(store, action, "skipped", "recovery target met")
                continue
            if dry_run or lifecycle_blocks(cfg, stage):
                if not dry_run:
                    action["reasons"] = [
                        "lifecycle_dry_run blocks this destructive stage"
                    ]
                continue
            if dedicated_mode and store.load_failed:
                action["status"] = "skipped"
                action["reasons"] = [
                    "persisted inventory could not be loaded; destructive "
                    "actions are blocked in dedicated mode"
                ]
                report["planned"].remove(action)
                report["skipped"].append(action)
                _record_action_outcome(
                    store, action, "skipped", "persisted inventory load failed"
                )
                continue
            if docker_blocked and stage in DOCKER_STAGES:
                action["status"] = "skipped"
                action["reasons"] = [
                    "an earlier Docker revalidation failure blocked destructive "
                    "Docker actions for this sweep"
                ]
                report["planned"].remove(action)
                report["skipped"].append(action)
                _record_action_outcome(
                    store, action, "skipped", "earlier Docker revalidation failure"
                )
                continue

            if stage == ANONYMOUS_STAGE:
                current, stop = _measure_or_stop(ctx, report, measure)
                if stop:
                    recovery_blocked = True
                    status, detail = "failed", "disk recheck failed before operation"
                else:
                    target = storage.target_status(current, cfg)
                    if pressure_mode and target["reached"]:
                        status, detail = (
                            "skipped",
                            "recovery target met before operation",
                        )
                    else:
                        status, detail, docker_blocked = _remove_anonymous_volume(
                            ctx, cfg, action, store, critical, scan_started
                        )
                action["status"] = status
                report["planned"].remove(action)
                _record_action_outcome(store, action, status, detail)
                if status == "executed":
                    report["executed"].append(action)
                    _mark_record_absent(store, action)
                elif status == "failed":
                    action["error"] = detail
                    report["failed"].append(action)
                    report["failures"].append(f"{stage}: {detail}")
                else:
                    action["reasons"] = [detail]
                    report["skipped"].append(action)
                if recovery_blocked:
                    break
                before_action = current
                if not recheck_after_nonmutation():
                    break
                if status == "executed":
                    action["recovered_kib"] = storage.reclaimed_kib(
                        before_action, current
                    )
                if not current.get("complete", False):
                    report["failures"].append(
                        f"disk recheck after {stage} is incomplete"
                    )
                    recovery_blocked = True
                    break
                continue

            fresh = None
            fresh_inventory = None
            protected = False
            reasons = []

            if stage in DEDICATED_DOCKER_STAGES:
                # Measure immediately before the mutation, then re-inspect and
                # re-assess the exact resource against fresh T3 and ownership
                # evidence. Running containers are gracefully stopped first and
                # re-assessed again before any removal.
                current, stop = _measure_or_stop(ctx, report, measure)
                if stop:
                    recovery_blocked = True
                    action["status"] = "failed"
                    action["reasons"] = ["disk recheck failed before operation"]
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    break
                target = storage.target_status(current, cfg)
                if pressure_mode and target["reached"]:
                    action["status"] = "skipped"
                    action["reasons"] = ["recovery target met before operation"]
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, "skipped", "recovery target met"
                    )
                    continue
                try:
                    ctx.revalidate_docker()
                    fresh, fresh_inventory = _prepare_dedicated_docker(
                        ctx, cfg, action, store, critical
                    )
                except MaintenanceError as exc:
                    docker_blocked = True
                    action["status"] = "failed"
                    action["error"] = f"Docker revalidation failed: {exc}"
                    report["failures"].append(
                        f"{stage}: Docker revalidation failed: {exc}"
                    )
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    _record_action_outcome(
                        store, action, "failed", f"Docker revalidation failed: {exc}"
                    )
                    continue
                if fresh is None:
                    action["status"] = "skipped"
                    action["reasons"] = [
                        "resource no longer exists in Docker inventory"
                    ]
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, "skipped", "resource no longer exists"
                    )
                    if not recheck_after_nonmutation():
                        break
                    continue
                if not fresh.get("cleanup_eligible"):
                    if _post_docker_mutation_recheck(ctx, cfg, fresh, critical):
                        docker_blocked = True
                    action["status"] = "protected"
                    action["reasons"] = list(
                        fresh.get("protected_reasons")
                        or [fresh.get("cleanup_reason") or "resource is protected"]
                    )
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store,
                        action,
                        "protected",
                        "; ".join(action["reasons"]),
                    )
                    if not recheck_after_nonmutation():
                        break
                    continue
                if action.get("kind") == "container" and fresh.get("requires_stop"):
                    try:
                        ctx.revalidate_docker()
                        allowed, auth_reasons = _final_docker_authorization(
                            ctx, cfg, fresh, critical
                        )
                    except MaintenanceError as exc:
                        allowed, auth_reasons = (
                            False,
                            [f"T3 state could not be re-verified before stop: {exc}"],
                        )
                    if not allowed:
                        docker_blocked = True
                        action["status"] = "protected"
                        action["reasons"] = auth_reasons
                        report["planned"].remove(action)
                        report["skipped"].append(action)
                        _record_action_outcome(
                            store, action, "protected", "; ".join(auth_reasons)
                        )
                        if not recheck_after_nonmutation():
                            break
                        continue
                    try:
                        ok, error = stop_container(
                            ctx.session,
                            fresh["id"],
                            int(cfg["dedicated"]["stop_timeout_seconds"]),
                        )
                    except MaintenanceError as exc:
                        docker_blocked = True
                        action["status"] = "failed"
                        action["error"] = f"graceful stop failed: {exc}"
                        report["failures"].append(
                            f"{stage}: graceful stop failed: {exc}"
                        )
                        report["planned"].remove(action)
                        report["failed"].append(action)
                        _record_action_outcome(
                            store, action, "failed", f"graceful stop failed: {exc}"
                        )
                        continue
                    if not ok:
                        docker_blocked = True
                        action["status"] = "failed"
                        action["error"] = f"graceful stop failed: {error}"
                        report["failures"].append(
                            f"{stage}: graceful stop failed: {error or 'unknown error'}"
                        )
                        report["planned"].remove(action)
                        report["failed"].append(action)
                        _record_action_outcome(
                            store,
                            action,
                            "failed",
                            f"graceful stop failed: {error or 'unknown error'}",
                        )
                        continue
                    action["graceful_stop"] = True
                    try:
                        post_stop = _reassess_stopped_container(
                            ctx,
                            cfg,
                            store,
                            fresh["id"],
                            action.get("instance_token"),
                            critical,
                        )
                    except MaintenanceError as exc:
                        docker_blocked = True
                        action["status"] = "failed"
                        action["error"] = f"post-stop revalidation failed: {exc}"
                        report["failures"].append(
                            f"{stage}: post-stop revalidation failed: {exc}"
                        )
                        report["planned"].remove(action)
                        report["failed"].append(action)
                        _record_action_outcome(
                            store,
                            action,
                            "failed",
                            f"post-stop revalidation failed: {exc}",
                        )
                        continue
                    if post_stop is None:
                        action["status"] = "skipped"
                        action["reasons"] = [
                            "container no longer exists after graceful stop"
                        ]
                        report["planned"].remove(action)
                        report["skipped"].append(action)
                        _record_action_outcome(
                            store, action, "skipped", "container disappeared after stop"
                        )
                        if not recheck_after_nonmutation():
                            break
                        continue
                    if not post_stop.get("cleanup_eligible"):
                        docker_blocked = True
                        action["status"] = "protected"
                        action["reasons"] = list(
                            post_stop.get("protected_reasons")
                            or ["container is protected after graceful stop"]
                        )
                        report["planned"].remove(action)
                        report["skipped"].append(action)
                        _record_action_outcome(
                            store,
                            action,
                            "protected",
                            "; ".join(action["reasons"]),
                        )
                        if not recheck_after_nonmutation():
                            break
                        continue
                    fresh = post_stop
                if stage == "unused-images" and automatic:
                    refs = fresh.get("recovery_refs", [])
                    verified = any(
                        ctx.session.call(
                            ["docker", "buildx", "imagetools", "inspect", "--raw", ref],
                            timeout=15,
                        ).returncode
                        == 0
                        for ref in refs
                    )
                    if not verified:
                        action["status"] = "protected"
                        action["reasons"] = [
                            "immutable image could not be retrieved from an approved registry"
                        ]
                        report["planned"].remove(action)
                        report["skipped"].append(action)
                        _add_blocker(report, stage, action["reasons"][0])
                        continue
                try:
                    ctx.revalidate_docker()
                except MaintenanceError as exc:
                    docker_blocked = True
                    action["status"] = "failed"
                    action["error"] = f"Docker revalidation failed: {exc}"
                    report["failures"].append(
                        f"{stage}: Docker revalidation failed: {exc}"
                    )
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    _record_action_outcome(
                        store, action, "failed", f"Docker revalidation failed: {exc}"
                    )
                    continue
                try:
                    allowed, auth_reasons = _final_docker_authorization(
                        ctx, cfg, fresh, critical
                    )
                except MaintenanceError as exc:
                    allowed, auth_reasons = (
                        False,
                        [f"T3 state could not be re-verified before removal: {exc}"],
                    )
                if not allowed:
                    docker_blocked = True
                    action["status"] = "protected"
                    action["reasons"] = auth_reasons
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, "protected", "; ".join(auth_reasons)
                    )
                    if not recheck_after_nonmutation():
                        break
                    continue
            elif stage in DEDICATED_HOST_STAGES:
                current, stop = _measure_or_stop(ctx, report, measure)
                if stop:
                    recovery_blocked = True
                    action["status"] = "failed"
                    action["reasons"] = ["disk recheck failed before operation"]
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    break
                target = storage.target_status(current, cfg)
                if pressure_mode and target["reached"]:
                    action["status"] = "skipped"
                    action["reasons"] = ["recovery target met before operation"]
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, "skipped", "recovery target met"
                    )
                    continue
                try:
                    host_status, host_reasons = _revalidate_host_action(
                        ctx, cfg, action, critical
                    )
                except MaintenanceError as exc:
                    action["status"] = "failed"
                    action["error"] = f"revalidation failed: {exc}"
                    report["failures"].append(f"{stage}: revalidation failed: {exc}")
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    _record_action_outcome(
                        store, action, "failed", f"revalidation failed: {exc}"
                    )
                    continue
                if host_status in {"missing", "protected"}:
                    action["status"] = (
                        "skipped" if host_status == "missing" else "protected"
                    )
                    action["reasons"] = host_reasons or [
                        "resource is no longer eligible"
                    ]
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, host_status, "; ".join(action["reasons"])
                    )
                    if not recheck_after_nonmutation():
                        break
                    continue
            elif stage in {
                "owned-containers",
                "owned-networks",
                "owned-images",
                "docker-build-cache",
            }:
                try:
                    # 1. Inspect the exact instance/state before refreshing any
                    # authorization. A replaced or recreated instance fails
                    # here rather than inheriting stale permission.
                    if stage == "owned-containers":
                        fresh = recheck_container(
                            ctx.session, ctx.registry, cfg, action["resource"]
                        )
                    elif stage == "owned-networks":
                        fresh = recheck_network(
                            ctx.session, ctx.registry, cfg, action["resource"]
                        )
                    elif stage == "owned-images":
                        fresh, fresh_containers = recheck_image(
                            ctx.session, ctx.registry, cfg, action["resource"]
                        )
                        fresh.container_references = [
                            container.id
                            for container in fresh_containers
                            if container.image_id == fresh.id
                        ]
                    elif stage == "docker-build-cache":
                        fresh_inventory = docker_inventory(
                            ctx.session, ctx.registry, cfg
                        )
                    # 2. Refresh T3 lifecycle evidence.
                    ctx.refresh_snapshot()
                    # 3. Refresh ownership records and release authorization.
                    ctx.refresh_registry()
                    if stage != "docker-build-cache":
                        kind = {
                            "owned-containers": "container",
                            "owned-networks": "network",
                            "owned-images": "image",
                        }[stage]
                        fresh.ownership = resolve_ownership(
                            kind,
                            fresh.id,
                            fresh.labels,
                            cfg,
                            ctx.registry,
                            ctx.session.daemon_id,
                            live_instance_token=fresh.instance_token,
                        )
                    if stage == "docker-build-cache":
                        allowed, gate_reasons, _details = _buildkit_gate(
                            ctx, fresh_inventory
                        )
                        if not allowed:
                            raise MaintenanceError(
                                "BuildKit safeguards failed: " + "; ".join(gate_reasons)
                            )
                except MaintenanceError as exc:
                    docker_blocked = True
                    action["status"] = "failed"
                    action["error"] = f"Docker revalidation failed: {exc}"
                    report["failures"].append(
                        f"{stage}: Docker revalidation failed: {exc}"
                    )
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    _record_action_outcome(
                        store, action, "failed", f"Docker revalidation failed: {exc}"
                    )
                    continue

                # 4. Re-evaluate protection against the fresh resource, fresh
                # ownership and fresh T3 snapshot.
                if stage != "docker-build-cache":
                    protected, reasons = protected_reasons(
                        {
                            "owned-containers": "container",
                            "owned-networks": "network",
                            "owned-images": "image",
                        }[stage],
                        fresh,
                        cfg,
                        ctx.snapshot,
                    )
                    if protected:
                        action["status"] = "protected"
                        action["reasons"] = reasons

                # 5. Re-prove daemon identity/peer adjacency only when a
                # mutation is still possible.
                if not protected:
                    try:
                        ctx.revalidate_docker()
                    except MaintenanceError as exc:
                        docker_blocked = True
                        action["status"] = "failed"
                        action["error"] = f"Docker revalidation failed: {exc}"
                        report["failures"].append(
                            f"{stage}: Docker revalidation failed: {exc}"
                        )
                        report["planned"].remove(action)
                        report["failed"].append(action)
                        _record_action_outcome(
                            store,
                            action,
                            "failed",
                            f"Docker revalidation failed: {exc}",
                        )
                        continue

                if protected:
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, "protected", "; ".join(action.get("reasons", []))
                    )
                    if not recheck_after_nonmutation():
                        break
                    continue

            if (
                stage not in DEDICATED_DOCKER_STAGES
                and stage not in DEDICATED_HOST_STAGES
            ):
                current, stop = _measure_or_stop(ctx, report, measure)
                if stop:
                    recovery_blocked = True
                    action["status"] = "failed"
                    action["reasons"] = ["disk recheck failed before operation"]
                    report["planned"].remove(action)
                    report["failed"].append(action)
                    break
                # Hysteresis: once a sweep has started, the trigger threshold no
                # longer stops it. Only the recovery target (percent AND minimum
                # free space) or the absence of eligible actions ends the sweep.
                target = storage.target_status(current, cfg)
                if pressure_mode and target["reached"]:
                    action["status"] = "skipped"
                    action["reasons"] = ["recovery target met before operation"]
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    _record_action_outcome(
                        store, action, "skipped", "recovery target met"
                    )
                    continue

            ok = False
            busy = False
            error = ""
            command = action.get("command")
            try:
                if stage in DEDICATED_DOCKER_STAGES:
                    kind = action.get("kind")
                    if kind == "container":
                        ok, error = remove_container(ctx.session, fresh["id"])
                    elif kind == "network":
                        ok, error = remove_network(ctx.session, fresh["id"])
                    elif kind == "volume":
                        ok, error = remove_volume(ctx.session, fresh["id"])
                    elif kind == "image":
                        ok, error = remove_image(ctx.session, fresh["id"])
                    else:
                        error = f"unknown dedicated Docker kind {kind!r}"
                elif stage in DEDICATED_HOST_STAGES:
                    kind = action.get("kind")
                    if kind == "cache" and action.get("action") == "command":
                        ok, error, details = host.execute_cache_action(
                            action, cfg, ctx.runner
                        )
                        _note_cache_result(action, details)
                        busy = bool(details.get("busy"))
                    else:
                        error = host.HOST_REPORT_ONLY
                elif stage == "owned-containers":
                    ok, error = remove_container(ctx.session, fresh.id)
                elif stage == "owned-networks":
                    ok, error = remove_network(ctx.session, fresh.id)
                elif stage == "owned-images":
                    ok, error = remove_image(ctx.session, fresh.id)
                elif stage == "docker-build-cache":
                    ok, error, command = _prune_build_cache_passes(
                        ctx, cfg, action, critical, measure, current
                    )
                    action["command"] = command or action["command"]
                    if action.get("no_eligible_cache_remaining") and not action.get(
                        "passes"
                    ):
                        action["status"] = "skipped"
                        action["reasons"] = [
                            "no reclaimable BuildKit cache at execution"
                        ]
                        report["planned"].remove(action)
                        report["skipped"].append(action)
                        continue
                elif stage == "uv-cache":
                    ok, error, details = host.execute_cache_action(
                        action, cfg, ctx.runner
                    )
                    command = details.get("command", command)
                    busy = bool(details.get("busy"))
                else:
                    error = f"unknown stage {stage}"
            except MaintenanceError as exc:
                action["status"] = "failed"
                action["error"] = f"resource operation failed: {exc}"
                report["failures"].append(f"{stage}: resource operation failed: {exc}")
                if stage in DOCKER_STAGES:
                    docker_blocked = True
                    action["error"] = (
                        "resource operation failed; remaining Docker actions "
                        f"blocked: {exc}"
                    )
                report["planned"].remove(action)
                report["failed"].append(action)
                _record_action_outcome(
                    store, action, "failed", f"resource operation failed: {exc}"
                )
                continue

            if ok:
                action["status"] = "executed"
                if stage in DEDICATED_DOCKER_STAGES:
                    race_reasons = _post_docker_mutation_recheck(
                        ctx, cfg, fresh or {}, critical
                    )
                    if race_reasons:
                        action["post_mutation_warning"] = "; ".join(race_reasons)
                        report["warnings"].append(
                            f"{stage}: {action.get('kind')} {action.get('resource')}: "
                            + "; ".join(race_reasons)
                            + "; remaining destructive Docker actions blocked"
                        )
                        docker_blocked = True
                _record_action_outcome(
                    store, action, "executed", action.get("reason", "")
                )
                if action.get("kind") in {
                    "container",
                    "network",
                    "volume",
                    "image",
                    "log",
                    "browser",
                    "runtime",
                }:
                    _mark_record_absent(store, action)
            elif busy:
                # Someone is using the cache. That is expected; try next sweep.
                action["status"] = "protected"
                action["reasons"] = [error or "cache is in use"]
                _record_action_outcome(store, action, "protected", error)
            else:
                action["status"] = "failed"
                action["error"] = error
                report["failures"].append(f"{stage}: {error or 'operation failed'}")
                _record_action_outcome(
                    store, action, "failed", error or "operation failed"
                )
            report["planned"].remove(action)
            (
                report["executed"]
                if ok
                else report["skipped"]
                if busy
                else report["failed"]
            ).append(action)
            try:
                after = measure()
            except (MaintenanceError, OSError, ValueError) as exc:
                report["failures"].append(f"disk recheck after {stage} failed: {exc}")
                recovery_blocked = True
                break
            if not after.get("complete", False):
                report["failures"].append(f"disk recheck after {stage} is incomplete")
                recovery_blocked = True
                break
            action["disk_after"] = {
                "percent": after.get("percent"),
                "available": after.get("available_human"),
            }
            action["recovered_kib"] = storage.reclaimed_kib(current, after)
            current = after
            target = storage.target_status(current, cfg)
            if pressure_mode and target["reached"]:
                break

        if recovery_blocked:
            report["warnings"].append(
                "cleanup stopped after an incomplete disk measurement"
            )
        if docker_blocked:
            report["warnings"].append(
                "Docker revalidation failed during this sweep or a concurrent "
                "task resume was detected; all remaining destructive Docker and "
                "BuildKit actions were blocked"
            )
        if not dry_run:
            for action in list(report["planned"]):
                action["status"] = "skipped"
                if lifecycle_blocks(cfg, action["stage"]):
                    action["reasons"] = [
                        "lifecycle_dry_run blocks this destructive stage"
                    ]
                elif pressure_mode and target["reached"]:
                    action["reasons"] = ["recovery target met"]
                else:
                    action["reasons"] = ["cleanup stopped before this action"]
                report["planned"].remove(action)
                report["skipped"].append(action)
                _record_action_outcome(
                    store, action, "skipped", "; ".join(action["reasons"])
                )
            if not store.load_failed:
                try:
                    store.save()
                except (MaintenanceError, OSError) as exc:
                    report.setdefault("reporting_errors", []).append(
                        f"could not persist inventory state: {exc}"
                    )
            _record_provenance_events(cfg, scan, report["warnings"])
            _decorate_inventory_report(report, ctx, cfg, store, scan)
        # Always attempt a final measurement; if it fails keep the last known
        # state but never claim recovery.
        try:
            final = measure()
            if not final.get("complete", False):
                recovery_blocked = True
        except (MaintenanceError, OSError, ValueError) as exc:
            report["failures"].append(f"final disk measurement failed: {exc}")
            # Keep the last known values for context but mark them unusable so
            # _finish cannot derive a delta from a pre-action snapshot.
            final = dict(current)
            final["complete"] = False
            recovery_blocked = True
        return _finish(report, before, final, cfg, dry_run, recovery_blocked)
    finally:
        if handle is not None:
            reporting.close_lock(handle)


def monitor(cfg: dict, runner=None, use_lock: bool = True) -> int:
    handle = None
    try:
        if use_lock:
            try:
                handle = reporting.acquire_lock()
            except (MaintenanceError, OSError) as exc:
                return _monitor(cfg, runner, lock_error=str(exc))
        return _monitor(cfg, runner)
    finally:
        if handle is not None:
            reporting.close_lock(handle)


LIFECYCLE_NOTE = "handled by the lifecycle sweep; see `t3-maintenance lifecycle`"
LIFECYCLE_STAGES = (
    # First: a container of a finished task can hold its workspace open.
    "task-docker",
    "workspace-artifacts",
    "runtime-versions",
    "redundant-tools",
    "browser-caches",
)


def lifecycle_sweep(cfg: dict, runner=None, *, apply: bool) -> dict:
    """Reclaim what finished work left behind, whatever the disk usage."""
    report = {"generated_at": iso(), "applied": apply, "stages": {}, "errors": []}
    passes = {
        "task-docker": lambda on: taskdocker.sweep(cfg, runner, apply=on),
        "workspace-artifacts": lambda on: workspaces.sweep(cfg, runner, apply=on),
        "runtime-versions": lambda on: retirement.runtimes(cfg, apply=on),
        "redundant-tools": lambda on: duplicates.sweep(cfg, runner, apply=on),
        # Last, because evicting workspaces can remove the last browser user.
        "browser-caches": lambda on: retirement.browsers(cfg, apply=on),
    }
    for stage in LIFECYCLE_STAGES:
        if apply and not cfg["automatic_stages"][stage]:
            if stage == taskdocker.STAGE:
                try:
                    taskdocker.tidy()
                except (MaintenanceError, OSError) as exc:
                    report["errors"].append(f"{stage}: {exc}")
            continue
        try:
            if apply:
                resources.check_stop()
            result = passes[stage](apply)
        except Exception as exc:  # one broken stage must not stop the others
            report["errors"].append(f"{stage}: {exc}")
            continue
        report["stages"][stage] = {"enabled": cfg["automatic_stages"][stage], **result}
        report["errors"].extend(f"{stage}: {error}" for error in result["errors"])
    return report


def lifecycle_enabled(cfg: dict) -> bool:
    return (
        cfg.get("host_mode") == "dedicated"
        and cfg["automatic_cleanup"]
        and not cfg["lifecycle_dry_run"]
        and any(cfg["automatic_stages"][stage] for stage in LIFECYCLE_STAGES)
    )


def _run_lifecycle(cfg: dict, runner, disk: dict, errors: list) -> tuple[dict, dict]:
    """Sweep, then measure the signed change on the filesystem itself."""
    report = lifecycle_sweep(cfg, runner, apply=True)
    errors.extend(report["errors"][:4])
    removed = {
        stage: len(result["removed"])
        for stage, result in report["stages"].items()
        if result["removed"]
    }
    summary = {"removed": removed, "net_available_delta_kib": 0}
    if "task-docker" in report["stages"]:
        waiting = report["stages"]["task-docker"]["needs_approval"]
        summary["docker_needs_approval"] = len(waiting)
    if removed:
        try:
            after = storage.disk_state(runner=runner)
            if after.get("complete"):
                summary["net_available_delta_kib"] = storage.reclaimed_kib(disk, after)
                disk = after
        except (MaintenanceError, OSError, ValueError) as exc:
            errors.append(f"disk recheck failed: {exc}")
    report["summary"] = summary
    try:
        reporting.write_report("lifecycle", report)
    except (MaintenanceError, OSError) as exc:
        errors.append(f"could not persist lifecycle report: {exc}")
    return summary, disk


def _monitor(cfg: dict, runner=None, *, lock_error=None) -> int:
    now = int(utcnow().timestamp())
    policy = cfg["monitoring"]
    interval = policy["sample_interval_minutes"] * 60
    errors = [lock_error] if lock_error else []
    try:
        state = telemetry.load_state()
    except (MaintenanceError, OSError, ValueError) as exc:
        state = {}
        errors.append(f"monitor state unreadable: {exc}")
        # This is derived telemetry only. Rebuild it under the maintenance
        # lock after emitting the error, then wait for the next tick to sweep.
        derived_state_error = True
    else:
        derived_state_error = False

    try:
        disk = storage.disk_state(runner=runner)
    except (MaintenanceError, OSError, ValueError) as exc:
        disk = {"filesystems": [], "complete": False}
        errors.append(f"disk measurement failed: {exc}")
    if not disk.get("complete"):
        errors.extend(disk.get("measurement_errors") or ["disk measurement incomplete"])

    if policy["capacity_policy"]:
        # Existing manual cleanup profiles remain explicit. Automatic recovery uses
        # an achievable target while retaining a gap between trigger and recovery.
        cfg = {
            **cfg,
            "cleanup_threshold": 85,
            "critical_threshold": 90,
            "target_threshold": 82,
            "_capacity_policy": True,
        }

    memory = resources.report(cfg)

    swept = None
    if not lock_error and not (
        lifecycle_enabled(cfg) and cfg["automatic_stages"][workspaces.STAGE]
    ):
        # Turning the stage off must not strand an interrupted removal.
        errors.extend(workspaces.recover(delete=False)[1][:4])
    if (
        disk.get("complete")
        and not lock_error
        and not derived_state_error
        and lifecycle_enabled(cfg)
        and now
        >= state.get("last_lifecycle", 0) + policy["lifecycle_interval_minutes"] * 60
    ):
        state["last_lifecycle"] = now
        sweep_cfg = cfg
        if storage.pressure_status(disk, cfg)["active"]:
            # Free what is known to be safe first. Downloads can wait.
            calm = {**cfg["workspaces"], "compare_with_registry": False}
            sweep_cfg = {**cfg, "workspaces": calm, "_comparison_paused": True}
        swept, disk = _run_lifecycle(sweep_cfg, runner, disk, errors)

    pressure = storage.pressure_status(disk, cfg)
    previous_attempt = state.get("attempt") or {}
    last_sample = state.get("allocation") or {}
    baseline_due = now >= last_sample.get("at", 0) + interval
    if baseline_due and disk.get("complete"):
        try:
            telemetry.deliver(
                {
                    "event": "storage-heartbeat",
                    "at": iso(),
                    "host": os.uname().nodename,
                    "available_kib": storage.filesystem_available(disk),
                    "execution": "inventory-starting",
                    "critical": pressure["critical"],
                }
            )
        except (MaintenanceError, OSError) as exc:
            errors.append(str(exc))
    if baseline_due and disk.get("complete") and not lock_error:
        try:
            evidence = workspaces.Evidence(cfg, runner)
            current = telemetry.allocation_sample(
                telemetry.roots(evidence.snapshot.projects.values()),
                os.stat("/").st_dev,
            )
            rows = workspaces.assess(cfg, evidence=evidence, inspect=False)
        except (OSError, MaintenanceError) as exc:
            errors.append(f"allocation scan failed: {exc}")
        else:
            if current["scan_errors"]:
                errors.append(
                    f"allocation scan had {current['scan_errors']} unreadable paths"
                )
            comparable = not current["scan_errors"] and not last_sample.get(
                "scan_errors"
            )
            current["category_delta_bytes"] = {
                key: value - last_sample["category_bytes"][key]
                for key, value in current["category_bytes"].items()
                if comparable and key in last_sample.get("category_bytes", {})
            }
            root = next(
                (item for item in disk["filesystems"] if item.get("path") == "/"), None
            )
            if root and "artifact_bytes" in current:
                classes = telemetry.storage_classes(
                    current, rows["artifacts"], root["used_kib"] * 1024
                )
                before = last_sample.get("classes") or {}
                current["classes"] = classes
                current["unexplained_growth_bytes"] = (
                    classes["unattributed"] - before["unattributed"]
                    if comparable and "unattributed" in before
                    else None
                )
            current.pop("artifact_bytes", None)
            last_sample = state["allocation"] = {**current, "at": now}

    budgets = {
        "workspace_artifacts": {
            "allocated_bytes": last_sample.get("workspace_artifact_bytes"),
            "limit_bytes": policy["workspace_artifacts_mib"] * telemetry.MIB,
            "enforcement": "reclaimed when the owning task settles"
            if lifecycle_enabled(cfg)
            else "report only",
        },
        "download_caches": {
            "allocated_bytes": last_sample.get("category_bytes", {}).get(
                "download-caches"
            ),
            "limit_bytes": policy["download_caches_mib"] * telemetry.MIB,
            "enforcement": "native locked caches only",
        },
    }
    for budget in budgets.values():
        value = budget["allocated_bytes"]
        budget["over_budget"] = value is not None and value > budget["limit_bytes"]
    budget_pressure = budgets["download_caches"]["over_budget"]
    recovery_pending = bool(state.get("recovery_pending") or pressure["active"])
    if storage.target_status(disk, cfg)["reached"]:
        recovery_pending = False

    began_under_pressure = recovery_pending
    severity = (
        "critical" if pressure["critical"] else "warning" if recovery_pending else "ok"
    )
    reason = "backoff" if now < previous_attempt.get("retry_at", 0) else "idle"
    last_inventory = state.get("last_inventory", 0)
    on_cadence = now >= last_inventory + interval
    worsened = severity == "critical" and previous_attempt.get("severity") != "critical"
    due = recovery_pending or (
        cfg.get("host_mode") == "dedicated" and (on_cadence or budget_pressure)
    )
    execution = "measurement-failed" if not disk.get("complete") else "sampled"
    if lock_error:
        execution = "blocked"
    result = None
    if (
        disk.get("complete")
        and not lock_error
        and not derived_state_error
        and cfg["automatic_cleanup"]
        and any(cfg["automatic_stages"].values())
        and due
        and (reason != "backoff" or worsened)
    ):
        state["last_inventory"] = now
        # A failed state write must prevent mutation. Persist the attempted
        # sweep before starting so crashes and failed writes cannot spin.
        attempt = {
            "at": now,
            "severity": severity,
            "retry_at": now + policy["retry_initial_minutes"] * 60,
            "no_progress": previous_attempt.get("no_progress", 0),
            "outcome": "interrupted",
            "execution": "in-progress",
        }
        state["attempt"] = attempt
        try:
            telemetry.save_state(state)
            result = cleanup(
                {
                    **cfg,
                    "_recovery_pending": recovery_pending,
                    "_aggregate_cache_pressure": budget_pressure,
                },
                automatic=True,
                runner=runner,
                use_lock=False,
            )
        except (MaintenanceError, OSError, ValueError) as exc:
            errors.append(f"cleanup failed: {exc}")
            execution = "failed"
        else:
            disk = result.get("disk_after") or disk
            recovery_pending = recovery_pending and not result.get(
                "target_reached", False
            )
            execution = (
                "failed"
                if result.get("failures") or result.get("reporting_errors")
                else "completed"
            )
            errors.extend(result.get("failures", [])[:3])
            errors.extend(result.get("reporting_errors", [])[:3])
            attempt["outcome"] = result.get("recovery_result")
        attempt["execution"] = execution
        progress = bool(result and result.get("reclaimed_kib", 0) >= 16 * 1024)
        misses = 0 if progress else min(attempt["no_progress"] + 1, 16)
        attempt["no_progress"] = misses
        attempt["retry_at"] = now + 60 * min(
            policy["retry_max_minutes"],
            policy["retry_initial_minutes"] * 2 ** max(0, misses - 1),
        )
        reason = "attempted"

    pressure = storage.pressure_status(disk, cfg)
    recovery_pending = bool(recovery_pending or pressure["active"])
    # Last, and only with space to spare: freeing space must never wait for it.
    resumed = None
    if (
        not lock_error
        and not pressure["active"]
        and not resources.stopping()
        and lifecycle_enabled(cfg)
        and cfg["automatic_stages"][workspaces.STAGE]
    ):
        try:
            resumed = workspaces.resume(cfg, runner)
        except (MaintenanceError, OSError, ValueError) as exc:
            errors.append(f"resumed tasks could not be checked: {exc}")
        else:
            errors.extend(resumed["errors"][:4])
    available = storage.filesystem_available(disk)
    # Compare the same worst filesystem over consecutive samples.
    filesystem = min(available, key=available.get) if available else None
    free = available.get(filesystem)
    history = [
        row
        for row in state.get("history", [])
        if row[0] >= now - 6 * 3600 and row[1] == filesystem
    ][-71:]
    if free is not None:
        history.append([now, filesystem, free])
    growth = (
        len(history) >= 3
        and history[0][2] - history[-1][2] >= policy["growth_alert_mib"] * 1024
        and history[-3][2] > history[-2][2] > history[-1][2]
    )
    state["history"] = history
    state["recovery_pending"] = recovery_pending
    state["heartbeat_at"] = now
    state["execution"] = execution
    state["recovery"] = (state.get("attempt") or {}).get("outcome")

    conditions = []
    if pressure["critical"]:
        conditions.append("critical-space")
    if recovery_pending:
        conditions.append("unresolved-pressure")
    if growth:
        conditions.append("sustained-growth")
    unexplained = last_sample.get("unexplained_growth_bytes")
    if unexplained and unexplained >= policy["growth_alert_mib"] * telemetry.MIB:
        conditions.append("unexplained-growth")
    if any(budget["over_budget"] for budget in budgets.values()):
        conditions.append("storage-budget-exceeded")
    if swept and "docker_needs_approval" in swept:
        state["docker_needs_approval"] = swept["docker_needs_approval"]
    if cfg["automatic_stages"][taskdocker.STAGE] and state.get("docker_needs_approval"):
        conditions.append("docker-leftovers-need-approval")
    if memory.get("tmpfs_high"):
        conditions.append("memory-held-by-tmpfs")
    if errors:
        conditions.append("maintenance-error")
    alert = state.get("alert") or {}
    key = ",".join(conditions)
    recovered = (
        (bool(alert.get("pressure")) or bool(began_under_pressure and result))
        and not recovery_pending
        and disk.get("complete")
    )
    transition = key != alert.get("key", "") or recovered
    # Elevated usage with protected data can last; repeat it daily, not hourly.
    repeat = cfg["critical_cooldown_minutes"] if pressure["critical"] else 1440
    reminder = bool(key and now >= alert.get("at", 0) + repeat * 60)
    if recovered:
        event_name = "storage-recovered"
    elif alert.get("key") or key:
        event_name = "storage-alert" if key else "conditions-cleared"
    else:
        event_name = "storage-heartbeat"
    event = {
        "event": event_name,
        "at": iso(),
        "host": os.uname().nodename,
        "conditions": conditions,
        "available_kib": available,
        "execution": execution,
        "recovery": state["recovery"],
        "sweep": reason,
        "level": pressure.get("level"),
        "lifecycle": swept,
        "resumed": resumed["restored"] if resumed else [],
        "net_available_delta_kib": result.get("reclaimed_kib") if result else None,
        "budgets_over": [
            name for name, budget in budgets.items() if budget["over_budget"]
        ],
        "errors": [str(error)[:240] for error in errors[:4]],
    }
    # Always deliver a small heartbeat when a collector is configured so it
    # can detect a stopped timer independently of local disk and journal state.
    try:
        if transition or reminder or alert.get("pending"):
            event["off_host"] = telemetry.deliver(event)
            state["alert"] = {"at": now, "key": key, "pressure": recovery_pending}
        else:
            telemetry.deliver({**event, "event": "storage-heartbeat"})
    except (MaintenanceError, OSError) as exc:
        state["alert"] = {**alert, "pending": True}
        errors.append(str(exc))

    state["budgets"] = budgets
    state["policy"] = {
        "cleanup_percent": cfg["cleanup_threshold"],
        "critical_percent": cfg["critical_threshold"],
        "target_percent": cfg["target_threshold"],
        "capacity_aware": policy["capacity_policy"],
    }
    if not lock_error:
        try:
            telemetry.save_state(state)
        except (MaintenanceError, OSError) as exc:
            errors.append(f"monitor state write failed: {exc}")
            try:
                telemetry.deliver({**event, "event": "state-write-failed"})
            except (MaintenanceError, OSError) as alert_exc:
                errors.append(str(alert_exc))

    reclaimed = bool(swept and swept["removed"] or resumed and resumed["restored"])
    if transition or reminder or reclaimed or reason == "attempted" or errors:
        event["errors"] = [str(error)[:240] for error in errors[:4]]
        print(json.dumps(event, separators=(",", ":")), flush=True)
    if resources.stopping():
        errors.append("stopped on request")
    return (
        1 if errors or execution in {"blocked", "measurement-failed", "failed"} else 0
    )
