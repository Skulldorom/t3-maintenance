"""Status, audit, monitoring and ownership-aware cleanup engine."""

from __future__ import annotations

import copy
from dataclasses import dataclass

from . import caches, reporting, storage, worktrees
from .docker import (
    DockerSession,
    protected_reasons,
    prune_build_cache,
    recheck_container,
    recheck_image,
    recheck_network,
    remove_container,
    remove_image,
    remove_network,
    resolve_ownership,
    verify_buildx_builder,
)
from .docker import (
    inventory as docker_inventory,
)
from .registry import Registry
from .t3state import T3Snapshot, load_t3_snapshot
from .util import MaintenanceError, failure, human_kib, iso, run

STAGE_ORDER = (
    "owned-containers",
    "owned-networks",
    "owned-images",
    "docker-build-cache",
    "uv-cache",
)
DOCKER_STAGES = {
    "owned-containers",
    "owned-networks",
    "owned-images",
    "docker-build-cache",
}
# uv-cache is the only destructive stage inherited from the validated v1
# implementation. Every other destructive stage must be explicitly validated by
# turning lifecycle_dry_run off.
DRY_RUN_BLOCKED_STAGES = set(STAGE_ORDER) - {"uv-cache"}
MANUAL_ONLY = (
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


def status_report(cfg: dict, runner=None) -> dict:
    ctx = Context.build(cfg, runner)
    disk = ctx.measure()
    inv = (
        docker_inventory(ctx.session, ctx.registry, ctx.cfg)
        if ctx.session.readable
        else None
    )
    cache_data = caches.cache_inventory(ctx.runner, cfg)
    cache_map = {entry["resource"]: entry for entry in cache_data["entries"]}
    scratch = worktrees.scratch_inventory(ctx.snapshot, ctx.runner)
    tree = worktrees.worktree_inventory(ctx.snapshot, ctx.runner)
    report = {
        "version": __import__("t3maintenance").__version__,
        "generated_at": iso(),
        "mode": _mode_label(cfg),
        "lifecycle_dry_run": cfg["lifecycle_dry_run"],
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
            "min_free_gib": cfg["min_free_gib"],
        },
        "disk": _summary(disk),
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
        "warnings": warnings_for(ctx, disk),
    }
    return report


def audit_report(cfg: dict, runner=None) -> dict:
    ctx = Context.build(cfg, runner)
    disk = ctx.measure()
    inv = (
        docker_inventory(ctx.session, ctx.registry, ctx.cfg)
        if ctx.session.readable
        else None
    )
    cache_data = caches.cache_inventory(ctx.runner, cfg)
    playwright = caches.playwright_inventory(ctx.runner, cfg)
    globals_data = caches.global_software_inventory(ctx.runner, cfg)
    tree = worktrees.worktree_inventory(ctx.snapshot, ctx.runner)
    scratch = worktrees.scratch_inventory(ctx.snapshot, ctx.runner)
    report = {
        "version": __import__("t3maintenance").__version__,
        "generated_at": iso(),
        "mode": _mode_label(cfg),
        "lifecycle_dry_run": cfg["lifecycle_dry_run"],
        "thresholds": {
            "cleanup": cfg["cleanup_threshold"],
            "critical": cfg["critical_threshold"],
            "target": cfg["target_threshold"],
            "min_free_gib": cfg["min_free_gib"],
        },
        "retention_hours": copy.deepcopy(cfg["retention_hours"]),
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
        "playwright": playwright,
        "global_software": globals_data,
        "worktrees": tree,
        "scratch": scratch,
        "protected_paths": [str(path) for path in caches.protected_paths(cfg)],
        "manual_only": [dict(item) for item in MANUAL_ONLY],
        "warnings": warnings_for(ctx, disk),
    }
    reporting.write_report("audit", report)
    return report


def resources_report(cfg: dict, runner=None, use_lock: bool = False) -> dict:
    handle = reporting.acquire_lock() if use_lock else None
    try:
        ctx = Context.build(cfg, runner)
        registry = ctx.registry
        registry_data = registry.to_dict()
        stale = []
        available = ctx.session.readable
        if available:
            inv = docker_inventory(ctx.session, ctx.registry, cfg)
            existing = {
                "container": {item.id for item in inv.containers},
                "network": {item.id for item in inv.networks},
                "image": {item.id for item in inv.images},
                "volume": {item.name for item in inv.volumes},
            }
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
            registry_error = inv.error
        else:
            registry_error = "; ".join(ctx.session.errors)
        return {
            "generated_at": iso(),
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
            "t3": _snapshot_summary(ctx.snapshot),
        }
    finally:
        if handle is not None:
            reporting.close_lock(handle)


def _new_report(cfg: dict, dry_run: bool, automatic: bool) -> dict:
    return {
        "version": __import__("t3maintenance").__version__,
        "generated_at": iso(),
        "mode": _mode_label(cfg),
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
        "actions": [],
        "ownership_decisions": [],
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
        "manual_only": [dict(item) for item in MANUAL_ONLY],
    }


def _append_action(report: dict, action: dict) -> None:
    report["actions"].append(action)
    status = action["status"]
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
    target = storage.target_status(after, cfg)
    report["disk_before"] = _summary(before)
    report["disk_after"] = _summary(after)
    report["target"] = target
    report["target_reached"] = target["reached"]
    measurement_complete = bool(before.get("complete", False)) and bool(
        after.get("complete", False)
    )
    report["reclaimed_complete"] = measurement_complete
    if measurement_complete:
        reclaimed = storage.reclaimed_kib(before, after)
        report["reclaimed_kib"] = reclaimed
        report["reclaimed_human"] = human_kib(reclaimed)
    else:
        # A partial post-measurement can silently drop filesystems from the
        # delta. Never report invented recovery from an incomplete measurement.
        report["reclaimed_kib"] = 0
        report["reclaimed_human"] = "not measured (incomplete disk measurement)"
    if dry_run:
        report["command_result"] = "dry-run"
        report["recovery_result"] = "not-attempted"
        report["result"] = "dry-run"
    else:
        failures = bool(report["failed"]) or bool(report["failures"])
        report["command_result"] = "partial" if failures else "success"
        if recovery_blocked or not after.get("complete", False):
            report["recovery_result"] = "measurement-error"
            report["result"] = "blocked"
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
                reasons.append("no eligible owned resource could be removed")
            if report["skipped"]:
                reasons.append("one or more resources were protected or skipped")
            if failures:
                reasons.append("one or more cleanup operations failed")
            if not after.get("complete", False):
                reasons.append("disk measurements are incomplete")
            report["recovery_reasons"] = reasons
    report["warnings"] = list(dict.fromkeys(report["warnings"]))
    try:
        report["report_path"] = str(reporting.write_report("cleanup", report))
    except MaintenanceError as exc:
        report["warnings"].append(f"could not persist cleanup report: {exc}")
    return report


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
                else f"docker image rm {item.id}",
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
    if not ctx.cfg["allow_host_buildkit_prune"]:
        reasons.append("host-wide BuildKit pruning is not explicitly enabled")
    details = {}
    if ctx.session.verified:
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
            return report
        try:
            before = measure()
        except (MaintenanceError, OSError, ValueError) as exc:
            report["disk_before"] = {
                "complete": False,
                "measurement_errors": [str(exc)],
            }
            report["disk_after"] = report["disk_before"]
            report["failures"].append(f"initial disk measurement failed: {exc}")
            report["command_result"] = "blocked"
            report["recovery_result"] = "measurement-error"
            report["result"] = "blocked"
            report["warnings"] = warnings_for(ctx, report["disk_before"])
            reporting.write_report("cleanup", report)
            return report
        report["warnings"] = warnings_for(ctx, before)
        report["pressure"] = storage.pressure_status(before, cfg)
        report["trigger_pressure"] = storage.pressure_status(before, cfg)
        report["recovery_target"] = storage.target_status(before, cfg)
        if not before.get("complete", False):
            report["disk_before"] = _summary(before)
            report["disk_after"] = _summary(before)
            report["failures"].append(
                "disk measurements are incomplete; cleanup blocked"
            )
            report["command_result"] = "blocked"
            report["recovery_result"] = "measurement-error"
            report["result"] = "blocked"
            reporting.write_report("cleanup", report)
            return report

        if automatic:
            if not cfg["automatic_cleanup"]:
                report.update(
                    result="disabled",
                    command_result="disabled",
                    recovery_result="not-attempted",
                    reason="automatic_cleanup is false",
                    disk_before=_summary(before),
                    disk_after=_summary(before),
                    target=storage.target_status(before, cfg),
                    target_reached=storage.target_status(before, cfg)["reached"],
                )
                reporting.write_report("cleanup", report)
                return report
            selected = [
                stage for stage in STAGE_ORDER if cfg["automatic_stages"].get(stage)
            ]
            if not selected:
                report.update(
                    result="disabled",
                    command_result="disabled",
                    recovery_result="not-attempted",
                    reason="no automatic stages are enabled",
                    disk_before=_summary(before),
                    disk_after=_summary(before),
                    target=storage.target_status(before, cfg),
                    target_reached=storage.target_status(before, cfg)["reached"],
                )
                reporting.write_report("cleanup", report)
                return report
        else:
            selected = list(STAGE_ORDER)

        pressure = storage.pressure_status(before, cfg)
        if not pressure["active"] and not force:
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
                disk_before=_summary(before),
                disk_after=_summary(before),
                target=storage.target_status(before, cfg),
                target_reached=storage.target_status(before, cfg)["reached"],
            )
            reporting.write_report("cleanup", report)
            return report

        inv = (
            docker_inventory(ctx.session, ctx.registry, cfg)
            if ctx.session.readable
            else None
        )
        if inv is not None and not inv.ok:
            report["failures"].append(f"Docker inventory failed: {inv.error}")
        if not ctx.snapshot.verified:
            report["warnings"].append(
                "T3 state unavailable; ownership-sensitive deletion remains blocked"
            )
        if ctx.registry.load_failed:
            report["warnings"].extend(ctx.registry.warnings)

        current = before
        recovery_blocked = False
        target = storage.target_status(current, cfg)
        for stage in selected:
            if target["reached"]:
                report["warnings"].append(
                    f"{stage}: skipped because the recovery target is met"
                )
                break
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
                _append_action(
                    report,
                    {
                        "stage": stage,
                        "status": "planned",
                        "command": f"docker buildx prune --force --filter until={cfg['retention_hours']['build_cache']}h --max-used-space {cfg['build_cache_keep_mib']}MiB",
                        "host_wide": True,
                        "ownership_scoped": False,
                        "builder": details,
                    },
                )
            elif stage == "uv-cache":
                uv = caches.uv_cache_inventory(ctx.runner, cfg)
                if not uv.get("ok"):
                    _append_action(
                        report,
                        {
                            "stage": stage,
                            "status": "skipped",
                            "reasons": [uv.get("error", "uv cache unavailable")],
                        },
                    )
                    continue
                _append_action(
                    report,
                    {
                        "stage": stage,
                        "status": "planned",
                        "command": "uv cache prune",
                        "concurrency_safety": "native uv cache lock",
                    },
                )

        # Execute only after the complete plan exists. This keeps dry-run
        # strictly non-mutating and gives the report a stable plan.
        docker_blocked = False
        for action in list(report["planned"]):
            if action["status"] != "planned":
                continue
            stage = action["stage"]
            if target["reached"]:
                action["status"] = "skipped"
                action["reasons"] = ["recovery target already met"]
                report["planned"].remove(action)
                report["skipped"].append(action)
                continue
            if dry_run or lifecycle_blocks(cfg, stage):
                if not dry_run:
                    action["reasons"] = [
                        "lifecycle_dry_run blocks this destructive stage"
                    ]
                continue
            if docker_blocked and stage in DOCKER_STAGES:
                action["status"] = "skipped"
                action["reasons"] = [
                    "an earlier Docker revalidation failure blocked destructive "
                    "Docker actions for this sweep"
                ]
                report["planned"].remove(action)
                report["skipped"].append(action)
                continue

            fresh = None
            fresh_inventory = None
            protected = False
            reasons = []
            if stage in DOCKER_STAGES:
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
                        continue

                if protected:
                    report["planned"].remove(action)
                    report["skipped"].append(action)
                    try:
                        current = measure()
                    except (MaintenanceError, OSError, ValueError) as exc:
                        report["failures"].append(f"disk recheck failed: {exc}")
                        recovery_blocked = True
                        break
                    target = storage.target_status(current, cfg)
                    continue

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
            if target["reached"]:
                action["status"] = "skipped"
                action["reasons"] = ["recovery target met before operation"]
                report["planned"].remove(action)
                report["skipped"].append(action)
                continue

            ok = False
            error = ""
            command = action.get("command")
            try:
                if stage == "owned-containers":
                    ok, error = remove_container(ctx.session, fresh.id)
                elif stage == "owned-networks":
                    ok, error = remove_network(ctx.session, fresh.id)
                elif stage == "owned-images":
                    ok, error = remove_image(ctx.session, fresh.id)
                elif stage == "docker-build-cache":
                    ok, error, command_args = prune_build_cache(ctx.session, cfg)
                    command = " ".join(command_args) if command_args else command
                elif stage == "uv-cache":
                    proc = ctx.runner(["uv", "cache", "prune"], timeout=600)
                    ok = proc.returncode == 0
                    error = failure(proc) if not ok else ""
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
                continue

            if ok:
                action["status"] = "executed"
            else:
                action["status"] = "failed"
                action["error"] = error
                report["failures"].append(f"{stage}: {error or 'operation failed'}")
            report["planned"].remove(action)
            (report["executed"] if ok else report["failed"]).append(action)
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
            current = after
            target = storage.target_status(current, cfg)
            if target["reached"]:
                break

        if recovery_blocked:
            report["warnings"].append(
                "cleanup stopped after an incomplete disk measurement"
            )
        if docker_blocked:
            report["warnings"].append(
                "Docker revalidation failed during this sweep; all remaining "
                "destructive Docker and BuildKit actions were blocked"
            )
        if not dry_run:
            for action in list(report["planned"]):
                action["status"] = "skipped"
                if lifecycle_blocks(cfg, action["stage"]):
                    action["reasons"] = [
                        "lifecycle_dry_run blocks this destructive stage"
                    ]
                elif target["reached"]:
                    action["reasons"] = ["recovery target met"]
                else:
                    action["reasons"] = ["cleanup stopped before this action"]
                report["planned"].remove(action)
                report["skipped"].append(action)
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
    handle = reporting.acquire_lock() if use_lock else None
    try:
        return _monitor(cfg, runner)
    finally:
        if handle is not None:
            reporting.close_lock(handle)


def _monitor(cfg: dict, runner=None) -> int:
    ctx = Context.build(cfg, runner)
    disk = ctx.measure()
    inv = (
        docker_inventory(ctx.session, ctx.registry, cfg)
        if ctx.session.readable
        else None
    )
    warnings = warnings_for(ctx, disk)
    output = {
        "generated_at": iso(),
        "disk": _summary(disk),
        "pressure": storage.pressure_status(disk, cfg),
        "mode": _mode_label(cfg),
        "t3": _snapshot_summary(ctx.snapshot),
        "warnings": warnings,
    }
    critical = storage.pressure_status(disk, cfg)["critical"]
    if critical:
        if not reporting.critical_warning_due(cfg):
            output["warnings"] = [
                warning for warning in warnings if not warning.startswith("CRITICAL:")
            ]
    cleanup_failed = False
    post_disk = disk
    if storage.pressure_status(disk, cfg)["active"] and cfg["automatic_cleanup"]:
        try:
            result = cleanup(
                cfg,
                automatic=True,
                runner=ctx.runner,
                ctx=ctx,
                use_lock=False,
            )
        except MaintenanceError as exc:
            output["cleanup"] = {
                "result": "skipped",
                "reason": str(exc),
                "failures": [],
            }
        else:
            output["cleanup"] = {
                "result": result.get("result"),
                "command_result": result.get("command_result"),
                "recovery_result": result.get("recovery_result"),
                "reclaimed": result.get("reclaimed_human"),
                "target_reached": result.get("target_reached"),
                "failures": result.get("failures", []),
                "report": result.get("report_path"),
            }
            cleanup_failed = bool(result.get("failures"))
            post_disk = result.get("disk_after", disk)
            if result.get("result") in {"blocked", "partial"}:
                output["cleanup"]["actions"] = [
                    action
                    for action in result.get("actions", [])
                    if action.get("status") in {"failed", "protected"}
                ][:20]
    inventory_failed = (not ctx.session.readable) or (inv is not None and not inv.ok)
    critical = storage.pressure_status(post_disk, cfg)["critical"]
    if warnings or output.get("cleanup"):
        print(__import__("json").dumps(output, indent=2))
    return 1 if critical or inventory_failed or cleanup_failed else 0
