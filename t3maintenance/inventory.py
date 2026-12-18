"""Persistent resource inventory and cross-restart tracking metadata."""

from __future__ import annotations

import copy
import fnmatch
import json
from pathlib import Path

from . import config
from .util import (
    MaintenanceError,
    atomic_write_json,
    ensure_private_dir,
    is_within,
    iso,
    load_json,
    parse_timestamp,
)

SCHEMA = 1
MAX_OUTCOMES = 10
MAX_ABSENT_RECORDS = 5000
ALL_CATEGORIES = {
    "docker-containers",
    "docker-volumes",
    "docker-networks",
    "docker-images",
    "package-caches",
    "logs",
    "t3-runtime",
    "playwright-browsers",
    "worktrees",
    "scratch",
}

DEFAULT_RECORD = {
    "kind": "",
    "id": "",
    "name": "",
    "category": "docker",
    "instance_token": None,
    "present": True,
    "first_seen_at": None,
    "last_seen_at": None,
    "last_missing_at": None,
    "last_activity_at": None,
    "last_activity_source": None,
    "created_at": None,
    "size_bytes": None,
    "reclaimable_estimate_bytes": None,
    "task_id": None,
    "association_source": None,
    "association_evidence": None,
    "shared": False,
    "survive_completion": False,
    "recreatable": False,
    "references": [],
    "protection_status": "unmanaged",
    "protected_reasons": [],
    "protected_reason_categories": [],
    "cleanup_eligible": False,
    "cleanup_reason": "",
    "previous_outcomes": [],
    "details": {},
}

LIST_KEYS = {
    "references",
    "protected_reasons",
    "protected_reason_categories",
    "previous_outcomes",
}
BOOL_KEYS = {
    "present",
    "shared",
    "survive_completion",
    "recreatable",
    "cleanup_eligible",
}
DICT_KEYS = {"details"}


def inventory_path() -> Path:
    return config.state_dir() / "inventory.json"


def _key(kind: str, identity: str) -> str:
    return f"{kind}:{identity}"


def _safe_text(value, limit: int = 512) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    if any(char in value for char in "\0\r\n"):
        value = value.replace("\0", "").replace("\r", "").replace("\n", " ")
    return value[:limit]


def _sanitize_observation(obs: dict) -> dict:
    if not isinstance(obs, dict):
        raise MaintenanceError("inventory observation must be an object")
    kind = _safe_text(obs.get("kind"))
    identity = _safe_text(obs.get("id"))
    if not kind or not identity:
        raise MaintenanceError("inventory observation requires kind and id")
    cleaned = copy.deepcopy(DEFAULT_RECORD)
    cleaned["kind"] = kind
    cleaned["id"] = identity
    cleaned["name"] = _safe_text(obs.get("name") or identity)
    cleaned["category"] = _safe_text(obs.get("category") or kind) or "docker"
    for key in DEFAULT_RECORD:
        if key in {"kind", "id", "name", "category"}:
            continue
        if key not in obs:
            continue
        value = obs[key]
        if key in BOOL_KEYS:
            cleaned[key] = bool(value) if value is not None else False
        elif key in LIST_KEYS:
            if not isinstance(value, list):
                value = [value]
            if key == "previous_outcomes":
                cleaned[key] = copy.deepcopy(value[-MAX_OUTCOMES:])
            elif key == "references":
                cleaned[key] = [_safe_text(item, 256) for item in value if item]
            else:
                cleaned[key] = [_safe_text(item) for item in value if item]
        elif key in DICT_KEYS:
            cleaned[key] = copy.deepcopy(value) if isinstance(value, dict) else {}
        elif key in {"instance_token", "token"}:
            cleaned["instance_token"] = _safe_text(value, 256)
        elif key in {
            "first_seen_at",
            "last_seen_at",
            "last_missing_at",
            "last_activity_at",
            "created_at",
            "task_id",
            "association_source",
            "association_evidence",
            "last_activity_source",
            "protection_status",
            "cleanup_reason",
        }:
            cleaned[key] = _safe_text(value)
        elif key in {"size_bytes", "reclaimable_estimate_bytes"}:
            cleaned[key] = value if type(value) is int and value >= 0 else None
        else:
            cleaned[key] = value
    return cleaned


class ResourceInventory:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else inventory_path()
        self.resources: dict[str, dict] = {}
        self.updated_at: str | None = None
        self.load_failed = False
        self.warnings: list[str] = []
        self.last_scan_complete: bool | None = None
        # When the scan behind the saved records began. Events from this
        # moment on have not been considered yet.
        self.scan_started_at: str | None = None
        self.event_generation: str | None = None

    @classmethod
    def load(cls, path: Path | None = None) -> "ResourceInventory":
        target = Path(path) if path else inventory_path()
        inv = cls(target)
        try:
            raw = load_json(target, missing_ok=True)
        except MaintenanceError as exc:
            inv.load_failed = True
            inv.warnings.append(
                f"persisted inventory could not be loaded: {exc}; lifecycle cleanup blocked"
            )
            return inv
        if raw is None:
            return inv
        if not isinstance(raw, dict):
            inv.load_failed = True
            inv.warnings.append(
                "persisted inventory is not an object; lifecycle cleanup blocked"
            )
            return inv
        if raw.get("schema") != SCHEMA:
            inv.load_failed = True
            inv.warnings.append(
                "persisted inventory has an unsupported schema; lifecycle cleanup blocked"
            )
            return inv
        resources = raw.get("resources")
        if not isinstance(resources, dict):
            inv.load_failed = True
            inv.warnings.append("persisted inventory resources table is malformed")
            return inv
        try:
            for key, record in resources.items():
                if not isinstance(record, dict) or not isinstance(key, str):
                    raise ValueError(f"invalid inventory entry {key!r}")
                kind = record.get("kind")
                identity = record.get("id")
                if not isinstance(kind, str) or not isinstance(identity, str):
                    raise ValueError(f"inventory entry {key!r} lacks kind/id")
                if key != _key(kind, identity):
                    raise ValueError(f"inventory key {key!r} does not match identity")
                merged = copy.deepcopy(DEFAULT_RECORD)
                unknown = set(record) - set(DEFAULT_RECORD)
                if unknown:
                    raise ValueError(
                        f"inventory entry {key!r} has unknown keys: "
                        + ", ".join(sorted(unknown))
                    )
                merged.update(copy.deepcopy(record))
                inv.resources[key] = merged
        except (TypeError, ValueError) as exc:
            inv.resources = {}
            inv.load_failed = True
            inv.warnings.append(f"persisted inventory is invalid: {exc}")
            return inv
        inv.updated_at = raw.get("updated_at")
        inv.last_scan_complete = raw.get("last_scan_complete")
        inv.scan_started_at = raw.get("scan_started_at")
        inv.event_generation = raw.get("event_generation")
        return inv

    def save(self) -> None:
        if self.load_failed:
            raise MaintenanceError(
                "persisted inventory could not be loaded; refusing to overwrite it"
            )
        ensure_private_dir(self.path.parent)
        self.updated_at = iso()
        absent = [
            key
            for key, record in self.resources.items()
            if record.get("present") is False
        ]
        if len(absent) > MAX_ABSENT_RECORDS:
            absent.sort(
                key=lambda key: (
                    str(self.resources[key].get("last_missing_at") or ""),
                    key,
                )
            )
            for key in absent[:-MAX_ABSENT_RECORDS]:
                del self.resources[key]
        payload = {
            "schema": SCHEMA,
            "updated_at": self.updated_at,
            "last_scan_complete": self.last_scan_complete,
            "scan_started_at": self.scan_started_at,
            "event_generation": self.event_generation,
            "resources": {key: self.resources[key] for key in sorted(self.resources)},
        }
        atomic_write_json(self.path, payload, mode=0o600)

    def observe(
        self,
        observations: list[dict],
        *,
        complete_categories: set[str] | None = None,
        started_at: str | None = None,
    ) -> None:
        """Merge live observations without losing tracking metadata.

        A complete scan marks records in the scanned categories that were not
        observed as ``present: false``. Saving caps this absent history. An
        incomplete scan preserves every previous record untouched except for the
        resources actually observed. A changed instance token (recreated image,
        reused volume name, container/network recreated) resets tracking so old
        metadata and cleanup outcomes can never authorize a new instance.
        """
        now = iso()
        if self.load_failed:
            return
        observed_keys = set()
        for obs in observations:
            clean = _sanitize_observation(obs)
            key = _key(clean["kind"], clean["id"])
            observed_keys.add(key)
            existing = self.resources.get(key)
            same_instance = False
            if existing is not None:
                old_token = existing.get("instance_token")
                new_token = clean.get("instance_token")
                if new_token is not None or old_token is not None:
                    same_instance = old_token == new_token
                else:
                    same_instance = True
                if existing.get("present") is False:
                    same_instance = False
            if existing is None or not same_instance:
                clean["first_seen_at"] = started_at or now
                clean["last_seen_at"] = now
                clean["previous_outcomes"] = []
                if clean.get("created_at") is None and existing is not None:
                    clean["created_at"] = None
                if clean.get("last_activity_at") is None:
                    clean["last_activity_at"] = clean.get("created_at")
            else:
                clean["first_seen_at"] = existing.get("first_seen_at") or now
                clean["last_seen_at"] = now
                clean["previous_outcomes"] = copy.deepcopy(
                    existing.get("previous_outcomes") or []
                )
                if clean.get("created_at") is None:
                    clean["created_at"] = existing.get("created_at")
                if clean.get("last_activity_at") is None:
                    clean["last_activity_at"] = existing.get("last_activity_at")
                    clean["last_activity_source"] = existing.get("last_activity_source")
            clean["present"] = True
            clean.pop("last_missing_at", None)
            self.resources[key] = clean
        if complete_categories is not None:
            categories = set(complete_categories)
            self.last_scan_complete = ALL_CATEGORIES <= categories
            for key, record in self.resources.items():
                if key in observed_keys:
                    continue
                if record.get("category") not in categories:
                    continue
                if record.get("present", True):
                    record["present"] = False
                    record["last_missing_at"] = now

    def record_outcome(
        self,
        kind: str,
        identity: str,
        *,
        action: str,
        result: str,
        reason: str = "",
        at: str | None = None,
    ) -> None:
        if self.load_failed:
            return
        record = self.resources.get(_key(kind, identity))
        if record is None:
            return
        outcomes = list(record.get("previous_outcomes") or [])
        outcomes.append(
            {
                "at": at or iso(),
                "action": _safe_text(action, 128),
                "result": _safe_text(result, 128),
                "reason": _safe_text(reason, 256) or "",
            }
        )
        record["previous_outcomes"] = outcomes[-MAX_OUTCOMES:]

    def present_records(self) -> list[dict]:
        return [
            record for record in self.resources.values() if record.get("present", True)
        ]

    def stale_records(self) -> list[dict]:
        return [
            record
            for record in self.resources.values()
            if not record.get("present", True)
        ]

    def summary(self) -> dict:
        present = self.present_records()
        managed = [
            item for item in present if item.get("protection_status") == "managed"
        ]
        unmanaged = [
            item for item in present if item.get("protection_status") != "managed"
        ]
        protected = [
            item
            for item in present
            if item.get("protection_status") in {"protected", "unmanaged"}
            or item.get("protected_reasons")
        ]
        by_category: dict[str, dict] = {}
        for item in present:
            category = item.get("category") or item.get("kind") or "other"
            bucket = by_category.setdefault(
                category,
                {
                    "total": 0,
                    "managed": 0,
                    "protected": 0,
                    "reclaimable_estimate_bytes": 0,
                    "cleanup_eligible": 0,
                },
            )
            bucket["total"] += 1
            if item.get("protection_status") == "managed":
                bucket["managed"] += 1
            else:
                bucket["protected"] += 1
            estimate = item.get("reclaimable_estimate_bytes")
            if type(estimate) is int and estimate > 0:
                if item.get("cleanup_eligible"):
                    bucket["reclaimable_estimate_bytes"] += estimate
                    bucket["cleanup_eligible"] += 1
        reason_counts: dict[str, int] = {}
        for item in present:
            for reason in item.get("protected_reasons") or []:
                reason_counts[reason] = reason_counts.get(reason, 0) + 1
        return {
            "path": str(self.path),
            "loaded": not self.load_failed,
            "warnings": list(self.warnings),
            "updated_at": self.updated_at,
            "last_scan_complete": self.last_scan_complete,
            "total": len(present),
            "managed": len(managed),
            "unmanaged": len(unmanaged),
            "protected": len(protected),
            "cleanup_eligible": sum(
                1 for item in present if item.get("cleanup_eligible")
            ),
            "by_category": dict(sorted(by_category.items())),
            "protected_reasons": dict(
                sorted(reason_counts.items(), key=lambda pair: (-pair[1], pair[0]))
            ),
            "stale_records": len(self.stale_records()),
        }


def remove_missing_categories(records: list[dict]) -> set[str]:
    return {record.get("category") or record.get("kind") for record in records}


def exclusion_match(kind: str, item_id: str, name: str | None, cfg: dict) -> str | None:
    plural = {
        "container": "containers",
        "image": "images",
        "network": "networks",
        "volume": "volumes",
    }.get(kind, kind)
    patterns = cfg.get("exclusions", {}).get(plural, [])
    for pattern in patterns:
        for candidate in (item_id, name or ""):
            if candidate and fnmatch.fnmatchcase(candidate, pattern):
                return f"excluded by configured {plural} pattern {pattern!r}"
    return None


def path_excluded(path, cfg: dict) -> str | None:
    target = Path(path)
    for raw in cfg.get("exclusions", {}).get("paths", []) or []:
        candidate = Path(raw)
        try:
            if is_within(target, candidate) or fnmatch.fnmatchcase(
                str(target), str(raw)
            ):
                return f"excluded by configured path rule {raw!r}"
        except OSError:
            if str(target) == raw:
                return f"excluded by configured path rule {raw!r}"
    return None


def load_inventory(path: Path | None = None) -> ResourceInventory:
    return ResourceInventory.load(path)


def _check_timestamp_order(record: dict) -> bool:
    first = parse_timestamp(record.get("first_seen_at"))
    last = parse_timestamp(record.get("last_seen_at"))
    if first is None or last is None:
        return False
    return first <= last


def strict_inventory_json(payload: dict) -> dict:
    """Deduplicate Python sets / non-JSON-safe values fail closed."""
    try:
        return json.loads(json.dumps(payload, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise MaintenanceError(f"inventory payload is not JSON serializable: {exc}")
