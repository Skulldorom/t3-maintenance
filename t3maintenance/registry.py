"""Explicit, atomic ownership registry for Docker resources."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from .util import (
    MaintenanceError,
    atomic_write_json,
    ensure_private_dir,
    iso,
    load_json,
    parse_timestamp,
    utcnow,
)

SCHEMA = 1
KINDS = {"container", "image", "network", "volume"}
FIELDS = {
    "kind",
    "id",
    "name",
    "task_id",
    "role",
    "owner",
    "adopted_at",
    "disposable",
}


class RegistryError(MaintenanceError):
    pass


@dataclass
class OwnershipRecord:
    kind: str
    id: str
    name: str
    task_id: str
    role: str
    owner: str
    adopted_at: str
    disposable: bool = True
    source: str = "registry"

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "id": self.id,
            "name": self.name,
            "task_id": self.task_id,
            "role": self.role,
            "owner": self.owner,
            "adopted_at": self.adopted_at,
            "disposable": self.disposable,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "OwnershipRecord":
        if not isinstance(raw, dict):
            raise ValueError("record must be a JSON object")
        unknown = set(raw) - FIELDS
        missing = FIELDS - set(raw)
        if unknown:
            raise ValueError("unknown fields: " + ", ".join(sorted(unknown)))
        if missing:
            raise ValueError("missing fields: " + ", ".join(sorted(missing)))
        for key in ("kind", "id", "name", "task_id", "role", "owner", "adopted_at"):
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise ValueError(f"{key} must be a non-empty string")
        if raw["kind"] not in KINDS:
            raise ValueError(f"unsupported kind {raw['kind']!r}")
        if any(char in raw["id"] for char in "\0\r\n"):
            raise ValueError("id contains unsafe characters")
        if raw["kind"] == "image" and not raw["id"].startswith("sha256:"):
            raise ValueError("image ids must be immutable sha256 content ids")
        if raw["kind"] in {"container", "network"} and len(raw["id"]) < 12:
            raise ValueError("container and network ids are too short")
        if raw["kind"] == "volume" and raw["id"] != raw["name"]:
            raise ValueError("volume identity is its name")
        if parse_timestamp(raw["adopted_at"]) is None:
            raise ValueError("adopted_at must be an ISO timestamp")
        if type(raw["disposable"]) is not bool:
            raise ValueError("disposable must be true or false")
        return cls(**raw)


@dataclass
class Registry:
    path: Path
    resources: dict[str, OwnershipRecord] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    load_failed: bool = False

    @classmethod
    def load(cls, path: Path | None = None) -> "Registry":
        target = Path(path) if path else config.state_dir() / "ownership.json"
        registry = cls(path=target)
        try:
            raw = load_json(target, missing_ok=True)
        except MaintenanceError as exc:
            return registry._invalid(str(exc))
        if raw is None:
            return registry
        if not isinstance(raw, dict):
            return registry._invalid(
                f"ownership registry {target} must contain a JSON object"
            )
        schema = raw.get("schema")
        if type(schema) is not int or schema != SCHEMA:
            return registry._invalid(
                f"ownership registry {target} has unsupported schema (expected {SCHEMA})"
            )
        if set(raw) - {"schema", "updatedAt", "resources"}:
            return registry._invalid(
                f"ownership registry {target} has unknown top-level keys"
            )
        if "resources" not in raw or not isinstance(raw["resources"], dict):
            return registry._invalid(
                f"ownership registry {target} is missing the resources object"
            )
        parsed = {}
        identities = set()
        for key, value in raw["resources"].items():
            if not isinstance(key, str) or ":" not in key:
                return registry._invalid(f"invalid registry key {key!r}")
            kind, separator, identity = key.partition(":")
            if not separator or not kind or not identity:
                return registry._invalid(f"invalid registry key {key!r}")
            try:
                record = OwnershipRecord.from_dict(value)
            except (TypeError, ValueError) as exc:
                return registry._invalid(f"registry entry {key!r} is invalid: {exc}")
            if record.kind != kind or record.id != identity:
                return registry._invalid(
                    f"registry key {key!r} does not match its kind and immutable id"
                )
            marker = (record.kind, record.id)
            if marker in identities:
                return registry._invalid(f"duplicate registry identity {key!r}")
            identities.add(marker)
            record.source = "registry"
            parsed[key] = record
        registry.resources = parsed
        return registry

    def _invalid(self, warning: str) -> "Registry":
        self.resources = {}
        self.load_failed = True
        self.warnings.append(warning + "; ownership-sensitive deletion is blocked")
        return self

    @staticmethod
    def key(kind: str, resource_id: str) -> str:
        return f"{kind}:{resource_id}"

    def get(self, kind: str, resource_id: str) -> OwnershipRecord | None:
        if self.load_failed:
            return None
        return self.resources.get(self.key(kind, resource_id))

    def put(self, record: OwnershipRecord) -> None:
        if self.load_failed:
            raise RegistryError(
                "ownership registry could not be loaded; refusing to overwrite it"
            )
        key = self.key(record.kind, record.id)
        existing = self.resources.get(key)
        if existing and existing.to_dict() != record.to_dict():
            raise RegistryError(
                f"registry already contains a different record for {key}"
            )
        self.resources[key] = record

    def remove(self, kind: str, resource_id: str) -> bool:
        if self.load_failed:
            raise RegistryError(
                "ownership registry could not be loaded; refusing to modify it"
            )
        return self.resources.pop(self.key(kind, resource_id), None) is not None

    def to_dict(self) -> dict:
        return {
            "schema": SCHEMA,
            "updatedAt": iso(utcnow()),
            "resources": {
                key: record.to_dict() for key, record in sorted(self.resources.items())
            },
        }

    def save(self) -> None:
        if self.load_failed:
            raise RegistryError(
                "ownership registry could not be loaded; refusing to overwrite it"
            )
        ensure_private_dir(self.path.parent)
        atomic_write_json(self.path, self.to_dict(), mode=0o600)

    def snapshot(self) -> dict:
        return copy.deepcopy(self.to_dict())
