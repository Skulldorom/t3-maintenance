"""Configuration schema, conservative defaults and backwards-compatible migration."""

from __future__ import annotations

import copy
import os
import re
from pathlib import Path

from .util import MaintenanceError, atomic_write_json, load_json, utcnow

CONFIG_VERSION = 3

DEFAULT_CONFIG = {
    "config_version": CONFIG_VERSION,
    "host_mode": "shared",
    "cleanup_threshold": 70,
    "critical_threshold": 85,
    "target_threshold": 60,
    "min_free_gib": 3.0,
    "maintenance_interval_minutes": 5,
    "monitoring": {
        "capacity_policy": True,
        "sample_interval_minutes": 180,
        "lifecycle_interval_minutes": 15,
        "retry_initial_minutes": 30,
        "retry_max_minutes": 240,
        "workspace_artifacts_mib": 3072,
        "download_caches_mib": 1536,
        "growth_alert_mib": 1024,
        # Used space, in GiB, that separates idle, normal, elevated and
        # critical. Zero for every key keeps the percentage policy.
        "idle_used_gib": 0,
        "normal_used_gib": 0,
        "critical_used_gib": 0,
        # An optimisation goal, only ever reported. Zero leaves it out.
        "goal_used_gib": 0,
    },
    # Reproducible files of finished work, reclaimed whatever the disk usage.
    "workspaces": {
        "settled_grace_minutes": 30,
        "orphan_idle_hours": 24,
        "project_checkouts": False,
        "build_outputs": [],
        "browser_unreferenced_hours": 72,
        # Reinstall what was removed when its task continues.
        "restore_on_resume": False,
        # Send package names and versions to registry.npmjs.org to check trees
        # that no lockfile proves.
        "compare_with_registry": False,
    },
    # Limits on the utility itself and everything it starts.
    "safeguards": {
        "memory_high_mib": 1536,
        "memory_max_mib": 2048,
        "cpu_quota_percent": 200,
        "tasks_max": 512,
        # Optional heavy work waits while the host has less to spare than this.
        "min_available_memory_mib": 2560,
        "min_free_disk_mib": 1024,
        "max_memory_pressure_percent": 10,
        "max_io_pressure_percent": 40,
        # Files on tmpfs occupy memory. Alert above this share of it.
        "tmpfs_alert_percent": 25,
    },
    "automatic_cleanup": False,
    "lifecycle_dry_run": True,
    "automatic_stages": {
        "owned-containers": False,
        "owned-networks": False,
        "owned-images": False,
        "docker-build-cache": False,
        "uv-cache": False,
        # v0.3 dedicated-host stages. They remain disabled everywhere until an
        # operator explicitly opts into dedicated mode and enables each stage.
        "abandoned-containers": False,
        "unused-networks": False,
        "unused-images": False,
        "disposable-volumes": False,
        # Unattributed Docker-anonymous volumes with no container reference.
        "anonymous-volumes": False,
        "package-caches": False,
        # node_modules, virtual environments and build output of settled tasks.
        "workspace-artifacts": False,
        "logs": False,
        "runtime-versions": False,
        "browser-caches": False,
        # Builds of agent tools that nothing starts, and unused uv Pythons.
        "redundant-tools": False,
        # Containers, networks, volumes, images and build cache of finished tasks.
        "task-docker": False,
    },
    "allow_host_buildkit_prune": False,
    "retention_hours": {
        "containers": 12,
        "networks": 12,
        "images": 24,
        "build_cache": 24,
    },
    "build_cache_keep_mib": 512,
    "critical_cooldown_minutes": 60,
    "recent_protection_hours": 24,
    "retired_task_grace_hours": 24,
    "dedicated": {
        "retention_minutes": {
            "completed_task_grace": 30,
            "stopped_containers": 60,
            "volumes": 60,
            "anonymous_volumes": 60,
            "networks": 60,
            "images": 1440,
            "build_cache": 1440,
            "logs": 10080,
            "runtime_versions": 20160,
            "browsers": 43200,
        },
        "critical_retention_minutes": {
            "completed_task_grace": 5,
            "stopped_containers": 15,
            "volumes": 15,
            "anonymous_volumes": 15,
            "networks": 15,
            "images": 360,
            "build_cache": 360,
            "logs": 1440,
            "runtime_versions": 1440,
            "browsers": 1440,
        },
        "buildkit_budget_mib": 2048,
        "cache_budgets_mib": {
            "npm": 1024,
            "npx": 512,
            "pnpm": 512,
            "uv": 1024,
            "pip": 512,
            "corepack": 256,
            "apt": 256,
            "t3_compile": 256,
            "opencode": 256,
        },
        "cache_retention_hours": 168,
        "log_max_total_mib": 256,
        "log_compress_after_hours": 24,
        "runtime_versions_keep": 2,
        "stop_timeout_seconds": 10,
        "allow_unsynchronized_container_stop": False,
        "allow_unsynchronized_volume_removal": False,
        "critical_escalate_safe_caches": True,
    },
    "capabilities": {
        "docker": True,
        "buildkit": True,
        "package_caches": True,
        "logs": True,
        "runtime_versions": True,
        "browser_caches": True,
    },
    "exclusions": {
        "containers": [],
        "volumes": [],
        "images": [],
        "networks": [],
        "paths": [],
    },
    "docker": {
        # How long after its last task settles a resource still waits.
        "settled_grace_minutes": 60,
        "recovery_registries": [],
        "allowed_endpoints": [
            "unix:///var/run/docker.sock",
            "unix:///run/docker.sock",
        ],
    },
    "ownership": {
        "label_prefix": "io.t3code",
        "owner": "t3code",
    },
    "protected_paths": [],
}

AUTOMATIC_STAGE_KEYS = tuple(DEFAULT_CONFIG["automatic_stages"])
V1_STAGE_KEYS = ("docker-build-cache", "docker-images", "uv-cache")
V1_KEYS = {
    "cleanup_threshold",
    "critical_threshold",
    "target_threshold",
    "automatic_cleanup",
    "automatic_stages",
}
HOST_MODES = ("shared", "dedicated")


def _env_path(name: str, default: Path) -> Path:
    return Path(os.environ.get(name, str(default)))


def base_dir() -> Path:
    return _env_path("T3_MAINT_BASE", Path("/opt/t3-maintenance"))


def config_path() -> Path:
    return _env_path("T3_MAINT_CONFIG", base_dir() / "config.json")


def state_dir() -> Path:
    return _env_path("T3_MAINT_STATE", base_dir() / "state")


def project_root() -> Path:
    return _env_path("T3_MAINT_PROJECT_ROOT", Path("/opt/t3code"))


def scratch_root() -> Path:
    return _env_path("T3_MAINT_SCRATCH_ROOT", Path("/opt/t3code/scratch"))


def t3_base_dir() -> Path:
    return _env_path("T3_MAINT_T3_BASE", project_root())


def t3_runtime_dir() -> Path:
    default = Path.home() / ".t3" / "runtime" / "versions"
    return _env_path("T3_MAINT_T3_RUNTIME", default)


def protected_conversation() -> Path | None:
    value = os.environ.get("T3_MAINT_PROTECTED_CONVERSATION")
    return Path(value) if value else None


def lock_path() -> Path:
    return _env_path("T3_MAINT_LOCK", base_dir() / "maintenance.lock")


def state_db_path() -> Path:
    return t3_base_dir() / "userdata" / "statev2.sqlite"


def is_dedicated(cfg: dict) -> bool:
    return cfg.get("host_mode") == "dedicated"


def _migrate_v1(raw: dict) -> tuple[dict, list[str]]:
    notes = []
    migrated = copy.deepcopy(DEFAULT_CONFIG)
    for key in (
        "cleanup_threshold",
        "critical_threshold",
        "target_threshold",
        "automatic_cleanup",
    ):
        if key in raw:
            migrated[key] = raw[key]
    old_stages = raw.get("automatic_stages", {})
    if not isinstance(old_stages, dict):
        raise MaintenanceError("automatic_stages must be an object")
    unknown_stages = set(old_stages) - set(V1_STAGE_KEYS)
    if unknown_stages:
        raise MaintenanceError(
            "stage is not automatic-safe: " + ", ".join(sorted(unknown_stages))
        )
    if isinstance(old_stages, dict):
        if old_stages.get("uv-cache") is True:
            migrated["automatic_stages"]["uv-cache"] = True
        if old_stages.get("docker-images") is True:
            # The v1 stage used host-wide `docker image prune --all`. Preserve
            # the operator's intent only through the ownership-aware stage.
            migrated["automatic_stages"]["owned-images"] = True
            notes.append(
                "migrated docker-images to ownership-aware owned-images; "
                "unowned images are no longer pruned"
            )
        if old_stages.get("docker-build-cache") is True:
            # v2 build-cache pruning is host-wide BuildKit and needs an explicit
            # opt-in plus a separate stage flag.
            notes.append(
                "disabled legacy host-wide docker-build-cache pruning; "
                "set allow_host_buildkit_prune=true explicitly to re-enable it"
            )
    notes.append(
        "migrated v1 config to v3; host_mode remains shared "
        "(dedicated mode requires explicit opt-in)"
    )
    return migrated, notes


V2_KEYS = {
    "config_version",
    "cleanup_threshold",
    "critical_threshold",
    "target_threshold",
    "min_free_gib",
    "automatic_cleanup",
    "lifecycle_dry_run",
    "automatic_stages",
    "allow_host_buildkit_prune",
    "retention_hours",
    "build_cache_keep_mib",
    "critical_cooldown_minutes",
    "recent_protection_hours",
    "retired_task_grace_hours",
    "docker",
    "ownership",
    "protected_paths",
}
V2_STAGE_KEYS = {
    "owned-containers",
    "owned-networks",
    "owned-images",
    "docker-build-cache",
    "uv-cache",
}


def _migrate_v2(raw: dict) -> tuple[dict, list[str]]:
    notes = [
        "migrated v2 config to v3; host_mode remains shared "
        "(dedicated mode requires explicit opt-in); new dedicated stages remain disabled"
    ]
    unknown = set(raw) - V2_KEYS
    if unknown:
        raise MaintenanceError("unknown v2 config keys: " + ", ".join(sorted(unknown)))
    migrated = copy.deepcopy(DEFAULT_CONFIG)
    # v2 did not know about dedicated mode or dedicated lifecycle keys. Only
    # copy keys that existed in the v2 schema so migration can never silently
    # enable dedicated mode or a new stage.
    for key, value in raw.items():
        if key in {"config_version", "automatic_stages"}:
            continue
        if key in V2_KEYS:
            migrated[key] = copy.deepcopy(value)
    old_stages = raw.get("automatic_stages", {})
    if not isinstance(old_stages, dict):
        raise MaintenanceError("automatic_stages must be an object")
    unknown_stages = set(old_stages) - V2_STAGE_KEYS
    if unknown_stages:
        raise MaintenanceError(
            "unknown v2 stages: " + ", ".join(sorted(unknown_stages))
        )
    for key, value in old_stages.items():
        if type(value) is not bool:
            raise MaintenanceError(f"automatic_stages.{key} must be true or false")
        migrated["automatic_stages"][key] = value
    migrated["config_version"] = CONFIG_VERSION
    return migrated, notes


def _require_object(value, name: str) -> dict:
    if not isinstance(value, dict):
        raise MaintenanceError(f"{name} must be a JSON object")
    return value


def _require_bool(value, name: str) -> bool:
    if type(value) is not bool:
        raise MaintenanceError(f"{name} must be true or false")
    return value


def _require_int(value, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise MaintenanceError(f"{name} must be an integer from {low} to {high}")
    return value


def _merge_nested(defaults: dict, raw: dict, name: str) -> dict:
    unknown = set(raw) - set(defaults)
    if unknown:
        raise MaintenanceError(f"unknown {name} keys: " + ", ".join(sorted(unknown)))
    merged = copy.deepcopy(defaults)
    merged.update(raw)
    return merged


def _validate_string_list(value, name: str) -> list[str]:
    if not isinstance(value, list):
        raise MaintenanceError(f"{name} must be a list")
    result = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise MaintenanceError(f"{name} entries must be non-empty strings")
        if len(item) > 512 or any(char in item for char in "\0\r\n"):
            raise MaintenanceError(f"{name} contains unsafe characters")
        result.append(item)
    return result


def validate_config(raw) -> tuple[dict, list[str]]:
    """Return a validated config and migration notes without mutating disk."""
    raw = _require_object(raw, "config")
    notes = []
    if "config_version" not in raw:
        if set(raw) <= V1_KEYS:
            raw, notes = _migrate_v1(raw)
        else:
            raw = copy.deepcopy(raw)
            raw["config_version"] = CONFIG_VERSION
    elif type(raw.get("config_version")) is not int:
        raise MaintenanceError(f"config_version must be the integer {CONFIG_VERSION}")
    elif raw["config_version"] == 2:
        raw, notes = _migrate_v2(raw)
    elif raw["config_version"] != CONFIG_VERSION:
        raise MaintenanceError(f"config_version must be the integer {CONFIG_VERSION}")

    unknown = set(raw) - set(DEFAULT_CONFIG)
    if unknown:
        raise MaintenanceError("unknown config keys: " + ", ".join(sorted(unknown)))
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(raw)

    if cfg["host_mode"] not in HOST_MODES:
        raise MaintenanceError("host_mode must be 'shared' or 'dedicated'")

    for key in ("cleanup_threshold", "critical_threshold", "target_threshold"):
        _require_int(cfg[key], key, 0, 100)
    if not (
        cfg["target_threshold"] < cfg["cleanup_threshold"] < cfg["critical_threshold"]
    ):
        raise MaintenanceError(
            "thresholds must satisfy target_threshold < cleanup_threshold < critical_threshold"
        )
    if type(cfg["min_free_gib"]) not in (int, float) or isinstance(
        cfg["min_free_gib"], bool
    ):
        raise MaintenanceError("min_free_gib must be a number")
    if not 0 <= float(cfg["min_free_gib"]) <= 1_000_000:
        raise MaintenanceError("min_free_gib must be between 0 and 1000000")

    for key in (
        "automatic_cleanup",
        "lifecycle_dry_run",
        "allow_host_buildkit_prune",
    ):
        _require_bool(cfg[key], key)
    _require_int(
        cfg["maintenance_interval_minutes"],
        "maintenance_interval_minutes",
        1,
        1440,
    )
    _require_int(cfg["build_cache_keep_mib"], "build_cache_keep_mib", 0, 10_000_000)
    _require_int(cfg["critical_cooldown_minutes"], "critical_cooldown_minutes", 0, 1440)
    _require_int(cfg["recent_protection_hours"], "recent_protection_hours", 0, 8760)
    _require_int(cfg["retired_task_grace_hours"], "retired_task_grace_hours", 0, 8760)

    monitor = _merge_nested(
        DEFAULT_CONFIG["monitoring"],
        _require_object(cfg["monitoring"], "monitoring"),
        "monitoring",
    )
    _require_bool(monitor["capacity_policy"], "monitoring.capacity_policy")
    used_keys = ("idle_used_gib", "normal_used_gib", "critical_used_gib")
    _require_int(monitor["goal_used_gib"], "monitoring.goal_used_gib", 0, 1000000)
    for key in set(monitor) - {"capacity_policy", "goal_used_gib", *used_keys}:
        _require_int(monitor[key], f"monitoring.{key}", 1, 1000000)
    used = [
        _require_int(monitor[key], f"monitoring.{key}", 0, 1000000) for key in used_keys
    ]
    if any(used) and not 0 < used[0] < used[1] < used[2]:
        raise MaintenanceError(
            "monitoring idle, normal and critical used GiB must be set together "
            "and increase"
        )
    if any(used) and not monitor["capacity_policy"]:
        raise MaintenanceError(
            "monitoring used GiB levels require monitoring.capacity_policy"
        )
    if monitor["retry_initial_minutes"] > monitor["retry_max_minutes"]:
        raise MaintenanceError("monitoring initial retry must not exceed the maximum")
    cfg["monitoring"] = monitor

    workspaces = _merge_nested(
        DEFAULT_CONFIG["workspaces"],
        _require_object(cfg["workspaces"], "workspaces"),
        "workspaces",
    )
    for key in ("project_checkouts", "restore_on_resume", "compare_with_registry"):
        _require_bool(workspaces[key], f"workspaces.{key}")
    for key in (
        "settled_grace_minutes",
        "orphan_idle_hours",
        "browser_unreferenced_hours",
    ):
        _require_int(workspaces[key], f"workspaces.{key}", 1, 1000000)
    outputs = workspaces["build_outputs"]
    if not isinstance(outputs, list) or not set(map(str, outputs)) <= {
        "dist",
        "build",
        "out",
    }:
        raise MaintenanceError("workspaces.build_outputs may list dist, build and out")
    cfg["workspaces"] = workspaces

    limits = _merge_nested(
        DEFAULT_CONFIG["safeguards"],
        _require_object(cfg["safeguards"], "safeguards"),
        "safeguards",
    )
    for key, value in limits.items():
        # Lower values could not finish a sweep; zero would mean no limit.
        low = {"memory_high_mib": 256, "memory_max_mib": 256, "tasks_max": 64}
        high = 100 if key.startswith("max_") or key.startswith("tmpfs") else 1000000
        _require_int(value, f"safeguards.{key}", low.get(key, 1), high)
    if limits["memory_high_mib"] > limits["memory_max_mib"]:
        raise MaintenanceError("safeguards.memory_high_mib must not exceed the maximum")
    cfg["safeguards"] = limits

    stages = _require_object(cfg["automatic_stages"], "automatic_stages")
    unknown_stages = set(stages) - set(AUTOMATIC_STAGE_KEYS)
    if unknown_stages:
        raise MaintenanceError(
            "stage is not automatic-safe: " + ", ".join(sorted(unknown_stages))
        )
    merged_stages = {key: False for key in AUTOMATIC_STAGE_KEYS}
    for key, value in stages.items():
        _require_bool(value, f"automatic_stages.{key}")
        merged_stages[key] = value
    cfg["automatic_stages"] = merged_stages
    if (
        merged_stages["docker-build-cache"]
        and not cfg["allow_host_buildkit_prune"]
        and cfg["host_mode"] != "dedicated"
    ):
        raise MaintenanceError(
            "automatic_stages.docker-build-cache requires allow_host_buildkit_prune=true"
        )

    dedicated_stages = {
        "abandoned-containers",
        "unused-networks",
        "unused-images",
        "disposable-volumes",
        "anonymous-volumes",
        "package-caches",
        "workspace-artifacts",
        "logs",
        "runtime-versions",
        "browser-caches",
    }
    if cfg["host_mode"] != "dedicated" and any(
        merged_stages.get(key) for key in dedicated_stages
    ):
        raise MaintenanceError(
            "dedicated lifecycle stages require host_mode='dedicated'"
        )

    retention = _require_object(cfg["retention_hours"], "retention_hours")
    unknown_retention = set(retention) - set(DEFAULT_CONFIG["retention_hours"])
    if unknown_retention:
        raise MaintenanceError(
            "unknown retention_hours keys: " + ", ".join(sorted(unknown_retention))
        )
    merged_retention = copy.deepcopy(DEFAULT_CONFIG["retention_hours"])
    for key, value in retention.items():
        _require_int(value, f"retention_hours.{key}", 1, 8760)
        merged_retention[key] = value
    cfg["retention_hours"] = merged_retention

    dedicated = _merge_nested(
        DEFAULT_CONFIG["dedicated"],
        _require_object(cfg["dedicated"], "dedicated"),
        "dedicated",
    )
    for section in (
        "retention_minutes",
        "critical_retention_minutes",
        "cache_budgets_mib",
    ):
        defaults = DEFAULT_CONFIG["dedicated"][section]
        values = _merge_nested(
            defaults,
            _require_object(dedicated.get(section), f"dedicated.{section}"),
            f"dedicated.{section}",
        )
        for key, value in values.items():
            _require_int(value, f"dedicated.{section}.{key}", 0, 10_000_000)
        dedicated[section] = values
    for key in (
        "buildkit_budget_mib",
        "cache_retention_hours",
        "log_max_total_mib",
        "log_compress_after_hours",
        "runtime_versions_keep",
        "stop_timeout_seconds",
    ):
        low = 1 if key in {"runtime_versions_keep", "stop_timeout_seconds"} else 0
        _require_int(dedicated[key], f"dedicated.{key}", low, 10_000_000)
    if dedicated["runtime_versions_keep"] < 2:
        raise MaintenanceError(
            "dedicated.runtime_versions_keep must retain current plus at least one rollback (>=2)"
        )
    _require_bool(
        dedicated["critical_escalate_safe_caches"],
        "dedicated.critical_escalate_safe_caches",
    )
    _require_bool(
        dedicated["allow_unsynchronized_container_stop"],
        "dedicated.allow_unsynchronized_container_stop",
    )
    _require_bool(
        dedicated["allow_unsynchronized_volume_removal"],
        "dedicated.allow_unsynchronized_volume_removal",
    )
    cfg["dedicated"] = dedicated

    capabilities = _merge_nested(
        DEFAULT_CONFIG["capabilities"],
        _require_object(cfg["capabilities"], "capabilities"),
        "capabilities",
    )
    for key, value in capabilities.items():
        _require_bool(value, f"capabilities.{key}")
    cfg["capabilities"] = capabilities

    exclusions = _merge_nested(
        DEFAULT_CONFIG["exclusions"],
        _require_object(cfg["exclusions"], "exclusions"),
        "exclusions",
    )
    for key in exclusions:
        exclusions[key] = _validate_string_list(exclusions[key], f"exclusions.{key}")
    cfg["exclusions"] = exclusions

    docker = _merge_nested(
        DEFAULT_CONFIG["docker"], _require_object(cfg["docker"], "docker"), "docker"
    )
    endpoints = docker.get("allowed_endpoints")
    if not isinstance(endpoints, list) or not endpoints:
        raise MaintenanceError("docker.allowed_endpoints must be a non-empty list")
    normalized = []
    for endpoint in endpoints:
        if not isinstance(endpoint, str) or not endpoint.startswith("unix:///"):
            raise MaintenanceError(
                "docker.allowed_endpoints entries must be local unix:/// socket URLs"
            )
        if any(char in endpoint for char in "\0\r\n?#"):
            raise MaintenanceError(
                "docker.allowed_endpoints contains unsafe characters"
            )
        normalized.append(endpoint)
    registries = _validate_string_list(
        docker["recovery_registries"], "docker.recovery_registries"
    )
    if any(
        not re.fullmatch(r"[a-z0-9][a-z0-9.-]*[.][a-z0-9.-]+(?::[0-9]{1,5})?", name)
        for name in registries
    ):
        raise MaintenanceError(
            "docker.recovery_registries requires explicit registry hostnames"
        )
    _require_int(
        docker["settled_grace_minutes"], "docker.settled_grace_minutes", 1, 1000000
    )
    docker["recovery_registries"] = registries
    docker["allowed_endpoints"] = normalized
    cfg["docker"] = docker

    ownership = _merge_nested(
        DEFAULT_CONFIG["ownership"],
        _require_object(cfg["ownership"], "ownership"),
        "ownership",
    )
    for key in ("label_prefix", "owner"):
        value = ownership.get(key)
        if not isinstance(value, str) or not value.strip():
            raise MaintenanceError(f"ownership.{key} must be a non-empty string")
        if any(char.isspace() for char in value):
            raise MaintenanceError(f"ownership.{key} must not contain whitespace")
    cfg["ownership"] = ownership

    protected = _validate_string_list(cfg["protected_paths"], "protected_paths")
    for item in protected:
        if not item.startswith("/"):
            raise MaintenanceError("protected_paths entries must be absolute paths")
    cfg["protected_paths"] = protected
    return cfg, notes


def set_automatic_stages(
    enable, disable=(), *, apply: bool = False, path: Path | None = None
) -> dict:
    """Turn automatic stages on or off in the live config file.

    Only the named stage flags change. The result is validated before anything
    is written, and the previous file is kept beside it.
    """
    target = Path(path) if path else config_path()
    raw = load_json(target)
    if not isinstance(raw, dict) or raw.get("config_version") != CONFIG_VERSION:
        raise MaintenanceError(
            f"config must be version {CONFIG_VERSION}; run the installer to migrate it"
        )
    enable, disable = list(enable), list(disable)
    unknown = (set(enable) | set(disable)) - set(AUTOMATIC_STAGE_KEYS)
    if unknown:
        raise MaintenanceError("unknown stages: " + ", ".join(sorted(unknown)))
    both = set(enable) & set(disable)
    if both:
        raise MaintenanceError(
            "stages both enabled and disabled: " + ", ".join(sorted(both))
        )
    before, _notes = validate_config(raw)
    updated = copy.deepcopy(raw)
    stages = dict(updated.get("automatic_stages") or {})
    stages.update({key: True for key in enable})
    stages.update({key: False for key in disable})
    updated["automatic_stages"] = stages
    after, _notes = validate_config(updated)
    changes = {
        key: {"from": before["automatic_stages"][key], "to": value}
        for key, value in after["automatic_stages"].items()
        if before["automatic_stages"][key] != value
    }
    result = {
        "result": "unchanged" if not changes else ("updated" if apply else "planned"),
        "applied": False,
        "config": str(target),
        "changes": changes,
        "automatic_cleanup": after["automatic_cleanup"],
        "lifecycle_dry_run": after["lifecycle_dry_run"],
        "host_mode": after["host_mode"],
    }
    if apply and changes:
        stamp = utcnow().strftime("%Y%m%d-%H%M%S-%f")
        backup = target.with_name(f"{target.name}.bak-{stamp}")
        atomic_write_json(backup, raw, mode=0o600)
        atomic_write_json(target, updated, mode=0o600)
        result.update(applied=True, backup=str(backup))
    return result


def load_config(path: Path | None = None) -> dict:
    target = Path(path) if path else config_path()
    raw = load_json(target)
    cfg, _notes = validate_config(raw)
    return cfg


def load_config_with_notes(path: Path | None = None) -> tuple[dict, list[str]]:
    target = Path(path) if path else config_path()
    raw = load_json(target)
    return validate_config(raw)
