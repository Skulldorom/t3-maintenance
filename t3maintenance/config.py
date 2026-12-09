"""Configuration schema, conservative defaults and v1 migration."""

from __future__ import annotations

import copy
import os
from pathlib import Path

from .util import MaintenanceError, load_json

CONFIG_VERSION = 2

DEFAULT_CONFIG = {
    "config_version": CONFIG_VERSION,
    "cleanup_threshold": 75,
    "critical_threshold": 85,
    "target_threshold": 60,
    "min_free_gib": 3.0,
    "automatic_cleanup": False,
    "lifecycle_dry_run": True,
    "automatic_stages": {
        "owned-containers": False,
        "owned-networks": False,
        "owned-images": False,
        "docker-build-cache": False,
        "uv-cache": False,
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
    "docker": {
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


def protected_conversation() -> Path | None:
    value = os.environ.get("T3_MAINT_PROTECTED_CONVERSATION")
    return Path(value) if value else None


def lock_path() -> Path:
    return _env_path("T3_MAINT_LOCK", base_dir() / "maintenance.lock")


def state_db_path() -> Path:
    return t3_base_dir() / "userdata" / "statev2.sqlite"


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
    elif (
        type(raw.get("config_version")) is not int
        or raw["config_version"] != CONFIG_VERSION
    ):
        raise MaintenanceError(f"config_version must be the integer {CONFIG_VERSION}")

    unknown = set(raw) - set(DEFAULT_CONFIG)
    if unknown:
        raise MaintenanceError("unknown config keys: " + ", ".join(sorted(unknown)))
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(raw)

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
    _require_int(cfg["build_cache_keep_mib"], "build_cache_keep_mib", 0, 10_000_000)
    _require_int(cfg["critical_cooldown_minutes"], "critical_cooldown_minutes", 0, 1440)
    _require_int(cfg["recent_protection_hours"], "recent_protection_hours", 0, 8760)
    _require_int(cfg["retired_task_grace_hours"], "retired_task_grace_hours", 0, 8760)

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
    if merged_stages["docker-build-cache"] and not cfg["allow_host_buildkit_prune"]:
        raise MaintenanceError(
            "automatic_stages.docker-build-cache requires allow_host_buildkit_prune=true"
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

    protected = cfg["protected_paths"]
    if not isinstance(protected, list):
        raise MaintenanceError("protected_paths must be a list")
    for item in protected:
        if not isinstance(item, str) or not item.startswith("/"):
            raise MaintenanceError("protected_paths entries must be absolute paths")
        if any(char in item for char in "\0\r\n"):
            raise MaintenanceError("protected_paths contains unsafe characters")
    cfg["protected_paths"] = list(protected)
    return cfg, notes


def load_config(path: Path | None = None) -> dict:
    target = Path(path) if path else config_path()
    raw = load_json(target)
    cfg, _notes = validate_config(raw)
    return cfg


def load_config_with_notes(path: Path | None = None) -> tuple[dict, list[str]]:
    target = Path(path) if path else config_path()
    raw = load_json(target)
    return validate_config(raw)
