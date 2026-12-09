"""Explicit adoption of pre-existing Docker resources."""

from __future__ import annotations

import json

from .docker import DockerSession, _labels, resolve_ownership
from .registry import OwnershipRecord, Registry
from .util import MaintenanceError, failure, iso, utcnow

KINDS = {"container", "network", "image", "volume"}


def _inspect_one(session: DockerSession, kind: str, reference: str) -> dict:
    if kind not in KINDS:
        raise MaintenanceError(f"unsupported resource kind: {kind}")
    if not reference or any(char in reference for char in "\0\r\n"):
        raise MaintenanceError("resource reference contains unsafe characters")
    proc = session.runner(["docker", kind, "inspect", reference], timeout=120)
    if proc.returncode != 0:
        raise MaintenanceError(f"docker {kind} inspect failed: {failure(proc)}")
    try:
        values = json.loads(proc.stdout)
    except ValueError as exc:
        raise MaintenanceError(f"docker {kind} inspect returned malformed JSON: {exc}")
    if (
        not isinstance(values, list)
        or len(values) != 1
        or not isinstance(values[0], dict)
    ):
        raise MaintenanceError(
            f"docker {kind} inspect did not return exactly one resource"
        )
    return values[0]


def _identity(kind: str, raw: dict) -> tuple[str, str]:
    if kind == "volume":
        name = raw.get("Name")
        if not isinstance(name, str) or not name:
            raise MaintenanceError("docker volume inspect returned no name")
        return name, name
    identity = raw.get("Id") or raw.get("ID")
    if not isinstance(identity, str) or not identity:
        raise MaintenanceError(f"docker {kind} inspect returned no immutable id")
    if kind == "image" and not identity.startswith("sha256:"):
        raise MaintenanceError("image identity is not an immutable sha256 id")
    if kind in {"container", "network"} and len(identity) < 12:
        raise MaintenanceError(f"docker {kind} returned an implausibly short id")
    name = ""
    if kind == "container":
        name = str(raw.get("Name") or "").lstrip("/")
    elif kind in {"network"}:
        name = str(raw.get("Name") or "")
    elif kind == "image":
        tags = raw.get("RepoTags") or []
        name = tags[0] if tags and isinstance(tags[0], str) else identity
    return identity, name


def adopt(
    kind: str,
    reference: str,
    task_id: str,
    role: str,
    cfg: dict,
    registry: Registry,
    session: DockerSession,
    snapshot,
    apply: bool,
    runner=None,
) -> dict:
    if not session.verified:
        raise MaintenanceError("Docker endpoint is not verified; adoption refused")
    if registry.load_failed:
        raise MaintenanceError(
            "ownership registry is unavailable; repair it before adopting resources"
        )
    if not task_id or any(char in task_id for char in "\0\r\n"):
        raise MaintenanceError("a valid T3 task id is required")
    if not role or len(role) > 128 or any(char in role for char in "\0\r\n"):
        raise MaintenanceError("a valid role is required")
    if snapshot is None or not snapshot.verified:
        raise MaintenanceError(
            "T3 state is unavailable; adoption cannot verify the task"
        )
    thread = snapshot.threads.get(task_id)
    if thread is None:
        raise MaintenanceError("task id is not present in T3 state")
    retired, reason = snapshot.task_retired(task_id)
    if not retired:
        raise MaintenanceError(f"refusing to adopt for a non-retired task: {reason}")

    raw = _inspect_one(session, kind, reference)
    identity, live_name = _identity(kind, raw)
    if kind != "volume" and reference not in {identity, live_name}:
        raise MaintenanceError(
            "reference is not an exact name or full immutable id; prefix adoption is refused"
        )
    if kind == "volume" and reference != identity:
        raise MaintenanceError("volume adoption requires the exact volume name")
    labels = _labels(
        (raw.get("Config") or {}).get("Labels")
        if kind in {"container", "image"}
        else raw.get("Labels")
    )
    ownership = resolve_ownership(kind, identity, labels, cfg, registry)
    if ownership.conflict or ownership.malformed:
        raise MaintenanceError(
            f"resource has conflicting ownership: {ownership.reason}"
        )
    if ownership.owned and ownership.task_id != task_id:
        raise MaintenanceError(
            "resource already carries ownership for a different task; refusing to hijack it"
        )
    existing = registry.get(kind, identity)
    if existing is not None:
        return {
            "result": "already-adopted",
            "applied": False,
            "kind": kind,
            "id": identity,
            "name": live_name,
            "task_id": existing.task_id,
        }

    record = OwnershipRecord(
        kind=kind,
        id=identity,
        name=live_name or identity,
        task_id=task_id,
        role=role,
        owner=cfg["ownership"]["owner"],
        adopted_at=iso(utcnow()),
        disposable=True,
    )
    result = {
        "result": "planned" if not apply else "adopted",
        "applied": False,
        "kind": kind,
        "id": identity,
        "name": record.name,
        "task_id": task_id,
        "role": role,
        "source_ownership": ownership.to_dict(),
    }
    if apply:
        registry.put(record)
        registry.save()
        result["applied"] = True
        result["registry"] = str(registry.path)
    return result
