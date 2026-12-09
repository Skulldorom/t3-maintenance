"""Explicit, atomic ownership registry and release ledger."""

from __future__ import annotations

import copy
import re
import uuid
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
OPTIONAL_FIELDS = {"daemon_id", "instance_token"}
RELEASE_FIELDS = {
    "release_id",
    "kind",
    "resource_id",
    "task_id",
    "released_at",
    "released_by",
    "reason",
    "previous",
    "revoked_at",
    "revoked_by",
}

ID_PATTERNS = {
    "container": re.compile(r"^[0-9a-f]{64}$"),
    "network": re.compile(r"^[0-9a-f]{64}$"),
    "image": re.compile(r"^sha256:[0-9a-f]{64}$"),
    "volume": re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$"),
}
DAEMON_ID_PATTERN = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")


class RegistryError(MaintenanceError):
    pass


def validate_identity(kind: str, identity: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"unsupported kind {kind!r}")
    if not isinstance(identity, str) or not ID_PATTERNS[kind].match(identity):
        raise ValueError(
            f"{kind} identity must be an exact immutable identifier, not {identity!r}"
        )
    return identity


def validate_daemon_id(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not DAEMON_ID_PATTERN.match(value):
        raise ValueError("daemon_id must be a short, safe daemon identity string")
    return value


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
    daemon_id: str | None = None
    instance_token: str | None = None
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
            "daemon_id": self.daemon_id,
            "instance_token": self.instance_token,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "OwnershipRecord":
        if not isinstance(raw, dict):
            raise ValueError("record must be a JSON object")
        unknown = set(raw) - FIELDS - OPTIONAL_FIELDS
        missing = FIELDS - set(raw)
        if unknown:
            raise ValueError("unknown fields: " + ", ".join(sorted(unknown)))
        if missing:
            raise ValueError("missing fields: " + ", ".join(sorted(missing)))
        for key in ("kind", "id", "name", "task_id", "role", "owner", "adopted_at"):
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise ValueError(f"{key} must be a non-empty string")
        validate_identity(raw["kind"], raw["id"])
        for value in (raw["name"], raw["task_id"], raw["role"], raw["owner"]):
            if any(char in value for char in "\0\r\n"):
                raise ValueError("registry text fields contain unsafe characters")
        if raw["kind"] == "volume" and raw["id"] != raw["name"]:
            raise ValueError("volume identity is its name")
        if parse_timestamp(raw["adopted_at"]) is None:
            raise ValueError("adopted_at must be an ISO timestamp")
        if type(raw["disposable"]) is not bool:
            raise ValueError("disposable must be true or false")
        daemon_id = validate_daemon_id(raw.get("daemon_id"))
        instance_token = raw.get("instance_token")
        if instance_token is not None:
            if (
                not isinstance(instance_token, str)
                or not instance_token
                or len(instance_token) > 256
                or any(char in instance_token for char in "\0\r\n")
            ):
                raise ValueError("instance_token must be a short safe string")
        return cls(
            kind=raw["kind"],
            id=raw["id"],
            name=raw["name"],
            task_id=raw["task_id"],
            role=raw["role"],
            owner=raw["owner"],
            adopted_at=raw["adopted_at"],
            disposable=raw["disposable"],
            daemon_id=daemon_id,
            instance_token=instance_token,
        )


@dataclass
class ReleaseRecord:
    release_id: str
    kind: str
    resource_id: str
    task_id: str
    released_at: str
    released_by: str
    reason: str
    previous: dict | None = None
    revoked_at: str | None = None
    revoked_by: str | None = None

    @property
    def active(self) -> bool:
        return self.revoked_at is None

    def to_dict(self) -> dict:
        return {
            "release_id": self.release_id,
            "kind": self.kind,
            "resource_id": self.resource_id,
            "task_id": self.task_id,
            "released_at": self.released_at,
            "released_by": self.released_by,
            "reason": self.reason,
            "previous": copy.deepcopy(self.previous),
            "revoked_at": self.revoked_at,
            "revoked_by": self.revoked_by,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "ReleaseRecord":
        if not isinstance(raw, dict):
            raise ValueError("release record must be a JSON object")
        unknown = set(raw) - RELEASE_FIELDS
        if unknown:
            raise ValueError("unknown release fields: " + ", ".join(sorted(unknown)))
        for key in ("release_id", "kind", "resource_id", "task_id", "reason"):
            if not isinstance(raw.get(key), str) or not raw[key].strip():
                raise ValueError(f"release {key} must be a non-empty string")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", raw["release_id"]):
            raise ValueError("release_id contains unsafe characters")
        validate_identity(raw["kind"], raw["resource_id"])
        if parse_timestamp(raw["released_at"]) is None:
            raise ValueError("released_at must be an ISO timestamp")
        if not isinstance(raw["released_by"], str) or not raw["released_by"].strip():
            raise ValueError("released_by must be a non-empty string")
        revoked_at = raw.get("revoked_at")
        if revoked_at is not None and parse_timestamp(revoked_at) is None:
            raise ValueError("revoked_at must be null or an ISO timestamp")
        previous = raw.get("previous")
        if previous is not None:
            previous = OwnershipRecord.from_dict(previous).to_dict()
        revoked_by = raw.get("revoked_by")
        if revoked_by is not None and not isinstance(revoked_by, str):
            raise ValueError("revoked_by must be null or a string")
        return cls(
            release_id=raw["release_id"],
            kind=raw["kind"],
            resource_id=raw["resource_id"],
            task_id=raw["task_id"],
            released_at=raw["released_at"],
            released_by=raw["released_by"],
            reason=raw["reason"],
            previous=previous,
            revoked_at=revoked_at,
            revoked_by=revoked_by,
        )


@dataclass
class Registry:
    path: Path
    resources: dict[str, OwnershipRecord] = field(default_factory=dict)
    releases: dict[str, ReleaseRecord] = field(default_factory=dict)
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
        if set(raw) - {"schema", "updatedAt", "resources", "releases"}:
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
        raw_releases = raw.get("releases", {})
        if not isinstance(raw_releases, dict):
            return registry._invalid(
                f"ownership registry {target} has a malformed releases object"
            )
        releases = {}
        for key, value in raw_releases.items():
            try:
                release = ReleaseRecord.from_dict(value)
            except (TypeError, ValueError) as exc:
                return registry._invalid(f"release entry {key!r} is invalid: {exc}")
            if release.release_id != key:
                return registry._invalid(
                    f"release key {key!r} does not match its release_id"
                )
            if key in releases:
                return registry._invalid(f"duplicate release id {key!r}")
            releases[key] = release
        registry.releases = releases
        return registry

    def _invalid(self, warning: str) -> "Registry":
        self.resources = {}
        self.releases = {}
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

    def put(
        self, record: OwnershipRecord, *, allow_unbound_upgrade: bool = False
    ) -> None:
        if self.load_failed:
            raise RegistryError(
                "ownership registry could not be loaded; refusing to overwrite it"
            )
        try:
            OwnershipRecord.from_dict(record.to_dict())
        except (TypeError, ValueError) as exc:
            raise RegistryError(f"invalid ownership record: {exc}") from exc
        validate_identity(record.kind, record.id)
        validate_daemon_id(record.daemon_id)
        if not isinstance(record.role, str) or not record.role.strip():
            raise RegistryError("ownership record requires a non-empty role")
        key = self.key(record.kind, record.id)
        existing = self.resources.get(key)
        if existing and existing.to_dict() != record.to_dict():
            previous = existing.to_dict()
            candidate = record.to_dict()
            if allow_unbound_upgrade:
                # Repair a legacy record only when the field was absent. A
                # present conflicting binding or instance token must never be
                # overwritten by re-adoption.
                for field in ("daemon_id", "instance_token"):
                    if previous.get(field) is None:
                        previous.pop(field, None)
                        candidate.pop(field, None)
                if previous == candidate:
                    self.resources[key] = record
                    return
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

    def add_release(self, release: ReleaseRecord) -> None:
        if self.load_failed:
            raise RegistryError(
                "ownership registry could not be loaded; refusing to modify it"
            )
        if release.release_id in self.releases:
            raise RegistryError(f"release {release.release_id} already exists")
        validate_identity(release.kind, release.resource_id)
        if release.active and self.active_release(
            release.kind, release.resource_id, release.task_id
        ):
            raise RegistryError(
                "an active release already exists for this resource and task"
            )
        self.releases[release.release_id] = release

    def active_release(
        self, kind: str, resource_id: str, task_id: str | None = None
    ) -> ReleaseRecord | None:
        for release in self.releases.values():
            if not release.active:
                continue
            if release.kind != kind or release.resource_id != resource_id:
                continue
            if task_id is not None and release.task_id != task_id:
                continue
            return release
        return None

    def revoke_release(self, release_id: str, revoked_by: str) -> ReleaseRecord:
        if self.load_failed:
            raise RegistryError(
                "ownership registry could not be loaded; refusing to modify it"
            )
        release = self.releases.get(release_id)
        if release is None:
            raise RegistryError(f"unknown release id: {release_id}")
        if not release.active:
            raise RegistryError(f"release {release_id} is already revoked")
        release.revoked_at = iso(utcnow())
        release.revoked_by = revoked_by
        if release.previous is not None:
            self.put(OwnershipRecord.from_dict(release.previous))
        return release

    @staticmethod
    def new_release_id() -> str:
        return uuid.uuid4().hex

    def to_dict(self) -> dict:
        return {
            "schema": SCHEMA,
            "updatedAt": iso(utcnow()),
            "resources": {
                key: record.to_dict() for key, record in sorted(self.resources.items())
            },
            "releases": {
                key: release.to_dict() for key, release in sorted(self.releases.items())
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
