"""Explicit adoption of pre-existing Docker resources."""

from __future__ import annotations

import json

from .docker import DockerSession, _labels, instance_token, resolve_ownership
from .registry import OwnershipRecord, Registry, ReleaseRecord, validate_identity
from .util import MaintenanceError, failure, iso, utcnow

KINDS = {"container", "network", "image", "volume"}


def _inspect_one(session: DockerSession, kind: str, reference: str) -> dict:
    if kind not in KINDS:
        raise MaintenanceError(f"unsupported resource kind: {kind}")
    if not reference or any(char in reference for char in "\0\r\n"):
        raise MaintenanceError("resource reference contains unsafe characters")
    proc = session.call(["docker", kind, "inspect", reference], timeout=120)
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
        try:
            validate_identity("volume", name)
        except ValueError as exc:
            raise MaintenanceError(str(exc))
        return name, name
    identity = raw.get("Id") or raw.get("ID")
    if not isinstance(identity, str) or not identity:
        raise MaintenanceError(f"docker {kind} inspect returned no immutable id")
    try:
        validate_identity(kind, identity)
    except ValueError as exc:
        raise MaintenanceError(str(exc))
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
        raise MaintenanceError("Docker daemon locality is unverified; adoption refused")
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
    retired, retirement_reason = snapshot.task_retired(task_id)
    if retired:
        adoption_basis = retirement_reason
    else:
        completed, completion_reason = snapshot.task_completed(task_id)
        if not completed:
            raise MaintenanceError(
                "refusing to adopt for a non-retired, non-completed task: "
                f"{retirement_reason}; {completion_reason}"
            )
        adoption_basis = completion_reason

    raw = _inspect_one(session, kind, reference)
    identity, live_name = _identity(kind, raw)
    live_token = instance_token(kind, raw)
    if live_token is None:
        raise MaintenanceError(
            "Docker did not expose a stable instance identity; adoption refused"
        )
    if kind != "volume" and reference not in {identity, live_name}:
        raise MaintenanceError(
            "reference is not an exact name or full immutable id; prefix adoption is refused"
        )
    if kind == "volume" and reference != identity:
        raise MaintenanceError("volume adoption requires the exact volume name")
    active_release = registry.active_release(kind, identity)
    if active_release is not None:
        raise MaintenanceError(
            f"resource has an active ownership release {active_release.release_id}; "
            "revoke it before adopting the resource again"
        )
    existing = registry.get(kind, identity)
    labels = _labels(
        (raw.get("Config") or {}).get("Labels")
        if kind in {"container", "image"}
        else raw.get("Labels")
    )
    ownership = resolve_ownership(
        kind,
        identity,
        labels,
        cfg,
        registry,
        session.daemon_id,
        require_daemon_binding=(existing is None or existing.daemon_id is not None),
        live_instance_token=live_token,
        allow_legacy_instance_repair=True,
    )
    if ownership.conflict or ownership.malformed:
        raise MaintenanceError(
            f"resource has conflicting ownership: {ownership.reason}"
        )
    if ownership.owned and ownership.task_id != task_id:
        raise MaintenanceError(
            "resource already carries ownership for a different task; refusing to hijack it"
        )
    if existing is not None:
        if existing.task_id != task_id:
            raise MaintenanceError(
                "resource is already adopted by a different task; refusing to rebind it"
            )
        if existing.instance_token not in (None, live_token):
            raise MaintenanceError(
                "registry record belongs to a different Docker instance; "
                "the resource was recreated and cannot be adopted under the old record"
            )
        if existing.daemon_id is None or existing.instance_token is None:
            record = OwnershipRecord(
                kind=existing.kind,
                id=existing.id,
                name=existing.name,
                task_id=existing.task_id,
                role=existing.role,
                owner=existing.owner,
                adopted_at=existing.adopted_at,
                disposable=existing.disposable,
                daemon_id=session.daemon_id,
                instance_token=live_token,
            )
            result = {
                "result": "planned" if not apply else "rebound",
                "applied": False,
                "kind": kind,
                "id": identity,
                "name": record.name,
                "task_id": existing.task_id,
                "role": existing.role,
                "previous_daemon_id": existing.daemon_id,
                "daemon_id": session.daemon_id,
                "instance_token_repaired": existing.instance_token is None,
                "adoption_basis": adoption_basis,
            }
            if apply:
                registry.put(record, allow_unbound_upgrade=True)
                registry.save()
                result["applied"] = True
                result["registry"] = str(registry.path)
            return result
        return {
            "result": "already-adopted",
            "applied": False,
            "kind": kind,
            "id": identity,
            "name": live_name,
            "task_id": existing.task_id,
        }

    if ownership.owned:
        record_role = (ownership.role or role).strip()
        record_disposable = ownership.disposable
    else:
        record_role = (role or "").strip()
        record_disposable = True
    if not isinstance(record_role, str) or not record_role:
        raise MaintenanceError("adoption requires a non-empty role")
    record = OwnershipRecord(
        kind=kind,
        id=identity,
        name=live_name or identity,
        task_id=task_id,
        role=record_role,
        owner=cfg["ownership"]["owner"],
        adopted_at=iso(utcnow()),
        disposable=record_disposable,
        daemon_id=session.daemon_id,
        instance_token=live_token,
    )
    result = {
        "result": "planned" if not apply else "adopted",
        "applied": False,
        "kind": kind,
        "id": identity,
        "name": record.name,
        "task_id": task_id,
        "role": record.role,
        "disposable": record.disposable,
        "adoption_basis": adoption_basis,
        "source_ownership": ownership.to_dict(),
    }
    if apply:
        registry.put(record)
        registry.save()
        result["applied"] = True
        result["registry"] = str(registry.path)
    return result


def _exact_reference(kind: str, reference: str, identity: str, live_name: str) -> None:
    if kind == "volume":
        if reference != identity:
            raise MaintenanceError("volume release requires the exact volume name")
        return
    if reference not in {identity, live_name}:
        raise MaintenanceError(
            "reference is not an exact name or full immutable id; prefix release is refused"
        )


def release(
    kind: str,
    reference: str,
    task_id: str,
    reason: str,
    cfg: dict,
    registry: Registry,
    session: DockerSession,
    snapshot,
    apply: bool,
    actor: str = "operator",
) -> dict:
    """Revocably release one adopted resource from a completed task.

    Release authorizes cleanup of that exact resource only, after retention and
    a fresh T3/daemon revalidation. It never deletes T3 history, worktrees or
    any other resource. The auditable ledger entry can be revoked before
    cleanup to restore ownership.
    """
    if not session.verified:
        raise MaintenanceError("Docker daemon locality is unverified; release refused")
    if registry.load_failed:
        raise MaintenanceError(
            "ownership registry is unavailable; repair it before releasing resources"
        )
    if not task_id or any(char in task_id for char in "\0\r\n"):
        raise MaintenanceError("a valid T3 task id is required")
    if not reason or any(char in reason for char in "\0\r\n"):
        raise MaintenanceError("a non-empty release reason is required")
    if not actor or any(char in actor for char in "\0\r\n") or len(actor) > 128:
        raise MaintenanceError("a valid operator identity is required")
    if snapshot is None or not snapshot.verified:
        raise MaintenanceError("T3 state is unavailable; release cannot be verified")
    raw = _inspect_one(session, kind, reference)
    identity, live_name = _identity(kind, raw)
    live_token = instance_token(kind, raw)
    _exact_reference(kind, reference, identity, live_name)
    existing = registry.active_release(kind, identity, task_id)
    if existing is not None:
        return {
            "result": "already-released",
            "applied": False,
            "release_id": existing.release_id,
            "kind": kind,
            "id": identity,
            "task_id": task_id,
        }
    record = registry.get(kind, identity)
    if record is None:
        raise MaintenanceError(
            "only an explicitly adopted registry resource can be released"
        )
    if record.task_id != task_id:
        raise MaintenanceError("resource is adopted by a different task")
    labels = _labels(
        (raw.get("Config") or {}).get("Labels")
        if kind in {"container", "image"}
        else raw.get("Labels")
    )
    ownership = resolve_ownership(
        kind,
        identity,
        labels,
        cfg,
        registry,
        session.daemon_id,
        require_daemon_binding=False,
        live_instance_token=live_token,
    )
    if ownership.conflict or ownership.malformed or not ownership.owned:
        raise MaintenanceError(
            f"resource ownership could not be verified for release: {ownership.reason}"
        )
    completed, completion_reason = snapshot.task_completed(task_id)
    if not completed:
        raise MaintenanceError(
            f"refusing to release a task that is not completed: {completion_reason}"
        )
    entry = ReleaseRecord(
        release_id=Registry.new_release_id(),
        kind=kind,
        resource_id=identity,
        task_id=task_id,
        released_at=iso(utcnow()),
        released_by=actor,
        reason=reason,
        previous=record.to_dict(),
    )
    result = {
        "result": "planned" if not apply else "released",
        "applied": False,
        "release_id": entry.release_id,
        "kind": kind,
        "id": identity,
        "name": live_name,
        "task_id": task_id,
        "reason": reason,
        "released_by": actor,
        "completion": completion_reason,
        "revocable": True,
        "cleanup_authorized": True,
        "scope": "this exact resource only; T3 history and worktrees are untouched",
        "deletion": (
            "none now; cleanup may remove only this resource after its retention "
            "period and a fresh task/daemon revalidation"
        ),
    }
    if apply:
        registry.add_release(entry)
        registry.remove(kind, identity)
        registry.save()
        result["applied"] = True
        result["registry"] = str(registry.path)
    return result


def revoke(
    release_id: str,
    registry: Registry,
    apply: bool,
    actor: str = "operator",
) -> dict:
    """Revoke a release and restore the prior ownership record."""
    if registry.load_failed:
        raise MaintenanceError(
            "ownership registry is unavailable; repair it before revoking a release"
        )
    if not release_id or not release_id.strip():
        raise MaintenanceError("a release id is required")
    if not actor or any(char in actor for char in "\0\r\n") or len(actor) > 128:
        raise MaintenanceError("a valid operator identity is required")
    entry = registry.releases.get(release_id)
    if entry is None:
        raise MaintenanceError(f"unknown release id: {release_id}")
    if not entry.active:
        raise MaintenanceError(f"release {release_id} is already revoked")
    result = {
        "result": "planned" if not apply else "revoked",
        "applied": False,
        "release_id": release_id,
        "kind": entry.kind,
        "id": entry.resource_id,
        "task_id": entry.task_id,
        "from_previous_record": entry.previous is not None,
    }
    if apply:
        registry.revoke_release(release_id, actor)
        registry.save()
        result["applied"] = True
        result["registry"] = str(registry.path)
    return result
