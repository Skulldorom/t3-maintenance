"""Task-aware Docker resource classification for dedicated-host mode."""

from __future__ import annotations

import re
from pathlib import Path

from . import config
from .docker import (
    ANONYMOUS_VOLUME_LABEL,
    BUILTIN_NETWORKS,
    PROTECTED_ROLES,
    anonymous_volume_problems,
)
from .inventory import exclusion_match
from .provenance import PROVENANCE_LABEL, VALID_PROVENANCE
from .util import (
    age_hours,
    canonical_path,
    is_within,
    iso,
    parse_timestamp,
    paths_overlap,
    utcnow,
)

DISPOSABLE_ROLES = {
    "ci",
    "e2e",
    "ephemeral",
    "integration",
    "scratch",
    "temp",
    "temporary",
    "test",
    "tests",
}
SHARED_BIND_ROOTS = (Path("/"),)  # replaced by project/scratch checks below


def _label(labels: dict, prefix: str, name: str) -> str | None:
    value = labels.get(f"{prefix}.{name}")
    return value if isinstance(value, str) else None


def retention_minutes(cfg: dict, key: str, *, critical: bool = False) -> int:
    dedicated = cfg.get("dedicated", {})
    if critical:
        return int(
            dedicated.get("critical_retention_minutes", {}).get(
                key, dedicated.get("retention_minutes", {}).get(key, 0)
            )
        )
    return int(dedicated.get("retention_minutes", {}).get(key, 0))


def _minutes_age(value, now) -> float | None:
    parsed = parse_timestamp(value) if isinstance(value, str) else value
    if parsed is None:
        return None
    return max(0.0, (now - parsed).total_seconds() / 60.0)


def _dedupe(values):
    return list(dict.fromkeys(value for value in values if value))


_REASON_CATEGORY_PATTERNS = (
    ("stage_disabled", ("cleanup is disabled; enable",)),
    ("retention", ("volume observed unused for",)),
    (
        "task_activity",
        ("task protection", "task completed too recently", "task is still live"),
    ),
    (
        "task_unverified",
        ("T3 state", "task association unverified", "T3 task", "provider session"),
    ),
    (
        "task_association",
        (
            "no reliable task association",
            "associated task",
            "disagrees with worktree",
            "belongs to a different task",
            "disagrees with ownership",
            "different task",
            "multiple tasks",
            "shared by multiple tasks",
            "shared across tasks",
            "mounts worktrees from multiple tasks",
            "mounts a worktree shared",
            "volume is associated with a different task",
            "volume is referenced by containers from multiple tasks",
            "volume is referenced by a container of another task",
        ),
    ),
    (
        "explicit_protection",
        (
            "resource is marked",
            "protected resource role",
            "protected resource role:",
            "resource is pinned",
            "resource is shared",
            "resource is not marked disposable",
            "resource is not proven disposable",
            "unclassified named volume",
            "unreferenced anonymous volume",
            "unreferenced volume",
            "anonymous volume ownership",
            "named volume is not explicitly labelled",
            "image is not proven disposable",
            "network is not proven disposable",
            "idle host reconciliation",
            "host has active tasks",
            "host is no longer idle",
            "unassociated volume is protected",
            "unassociated network is protected",
            "unassociated image is protected",
            "unassociated volume requires",
            "unassociated network requires",
            "unassociated image requires",
            "unassociated container",
            "no reliable task association;",
        ),
    ),
    (
        "malformed_metadata",
        (
            "malformed",
            "invalid resource role",
            "unparseable",
            "unknown",
            "missing",
            "could not be verified",
            "could not be inspected",
            "unusable",
            "invalid ",
            "conflicts with",
            "conflicting",
            "provenance",
            "label disagrees",
            "ownership record",
            "ownership",
            "unsupported",
        ),
    ),
    (
        "persistent_workload",
        (
            "restart policy",
            "survive-completion",
            "shared container",
            "shared container",
            "persistent",
            "non-local driver",
            "built-in",
            "bind mount covers",
            "shared scratch root",
        ),
    ),
    (
        "data_volume",
        (
            "mounts volume",
            "mounts protected volume",
            "mounts unclassified named volume",
            "volume ",
            "volume is still referenced",
            "volume attachment",
            "volume uses",
        ),
    ),
    (
        "reference",
        (
            "still referenced by a container",
            "still has attached containers",
            "referenced by a container",
            "attached container",
            "attached to",
            "referenced by",
            "already exists",
        ),
    ),
    (
        "bind_mount",
        (
            "bind mount",
            "scratch",
            "project root outside",
            "worktree",
            "working_dir",
        ),
    ),
    (
        "retention",
        (
            "age ",
            "age is unknown",
            "stopped for",
            "stopped time",
            "start time",
            "activity",
            "grace",
            "retention",
        ),
    ),
    (
        "host_state",
        (
            "disk",
            "daemon",
            "docker inventory",
            "Docker inventory",
            "endpoint",
            "host_mode",
            "capability",
        ),
    ),
    (
        "policy",
        (
            "excluded",
            "exclusion",
            "configured protected",
            "protected path",
            "unsafe",
            "symlink",
            "outside the verified",
            "outside expected root",
        ),
    ),
    (
        "resource_state",
        (
            "status ",
            "no longer exists",
            "creation time",
            "instance identity",
            "still running",
            "stop failed",
            "unexpected",
        ),
    ),
)


def reason_category(reason: str) -> str:
    text = str(reason or "")
    lowered = text.lower()
    for category, patterns in _REASON_CATEGORY_PATTERNS:
        if any(pattern.lower() in lowered for pattern in patterns):
            return category
    return "other"


def reason_categories(reasons) -> list[str]:
    return sorted({reason_category(reason) for reason in reasons if reason})


def _with_categories(result: dict, reasons: list[str]) -> dict:
    result["protected_reason_categories"] = reason_categories(reasons)
    return result


def task_proof(snapshot, cfg: dict, task_id: str | None, *, critical: bool = False):
    if not task_id:
        return False, "resource has no verified task association", None
    if snapshot is None or not snapshot.verified:
        return False, "T3 state unavailable; task completion is unverified", None
    grace = retention_minutes(cfg, "completed_task_grace", critical=critical)
    ok, reason = snapshot.task_completed_for_cleanup(task_id, grace)
    if ok:
        return True, reason, grace
    # Shared-mode retirement/settlement proofs remain valid with their own
    # stricter grace periods; they still require no live activity.
    retired, retired_reason = snapshot.task_retired(task_id)
    if retired:
        return True, retired_reason, None
    settled, settled_reason = snapshot.task_settled(task_id)
    if settled:
        return True, settled_reason, None
    return (
        False,
        f"task protection: {reason}"
        + ("" if reason == retired_reason else f" ({settled_reason})"),
        grace,
    )


def _association_from_labels(item, cfg: dict, snapshot, *, kind: str | None = None):
    prefix = cfg["ownership"]["label_prefix"]
    labels = item.labels or {}
    ownership = item.ownership
    result = {
        "task_id": None,
        "source": None,
        "evidence": None,
        "shared": False,
        "survive_completion": False,
        "recreatable": False,
        "pinned": False,
        "disposable": None,
        "role": None,
        "provenance": None,
        "reasons": [],
    }
    for label_name, field in (
        ("shared", "shared"),
        ("survive-completion", "survive_completion"),
        ("recreatable", "recreatable"),
        ("pinned", "pinned"),
    ):
        raw = _label(labels, prefix, label_name)
        if raw is None:
            continue
        if raw == "true":
            result[field] = True
        elif raw == "false":
            result[field] = False
        else:
            result["reasons"].append(
                f"malformed {label_name} label; resource protected"
            )
            # Fail closed for safety-relevant labels.
            if field != "recreatable":
                result[field] = True
    if ownership is not None and ownership.malformed:
        result["reasons"].append(ownership.reason or "malformed ownership")
    if ownership is not None and ownership.conflict:
        result["reasons"].append(ownership.reason or "conflicting ownership")
    if (
        ownership is not None
        and ownership.owned
        and not (ownership.malformed or ownership.conflict)
    ):
        result["task_id"] = ownership.task_id
        result["source"] = ownership.source
        result["evidence"] = ownership.reason
        result["disposable"] = bool(ownership.disposable)
        result["role"] = ownership.role
        if ownership.task_id:
            # A release/label may also mark a task; task proof is checked later.
            result["reasons"].extend([])
    label_task = _label(labels, prefix, "task-id")
    if label_task:
        if result["task_id"] is None:
            result["task_id"] = label_task
            result["source"] = "label"
            result["evidence"] = f"{prefix}.task-id label"
        elif result["task_id"] != label_task:
            result["reasons"].append(
                "task-id label disagrees with ownership record; resource protected"
            )
    if result["task_id"] and snapshot is not None and snapshot.verified:
        if result["task_id"] not in snapshot.threads:
            result["reasons"].append(
                "associated task is not present in verified T3 state"
            )
    elif result["task_id"] and (snapshot is None or not snapshot.verified):
        result["reasons"].append("T3 state unavailable; task association unverified")
    provenance = _label(labels, prefix, PROVENANCE_LABEL)
    if provenance is not None:
        if len(provenance) > 64 or provenance not in VALID_PROVENANCE:
            result["reasons"].append(
                f"malformed or unrecognized {prefix}.{PROVENANCE_LABEL} label; resource protected"
            )
        else:
            result["provenance"] = provenance
            result["evidence"] = "; ".join(
                part
                for part in [
                    result["evidence"],
                    f"{prefix}.{PROVENANCE_LABEL}={provenance}",
                ]
                if part
            )
    label_disposable = _label(labels, prefix, "disposable")
    if label_disposable is not None:
        if label_disposable not in {"true", "false"}:
            result["reasons"].append("malformed disposable label")
        elif result["disposable"] is not None and result["disposable"] != (
            label_disposable == "true"
        ):
            result["reasons"].append(
                "disposable label disagrees with ownership record; resource protected"
            )
        else:
            result["disposable"] = label_disposable == "true"
    label_role = _label(labels, prefix, "role")
    if (
        label_role is not None
        and result["role"] is not None
        and label_role.strip() != result["role"].strip()
    ):
        result["reasons"].append(
            "role label disagrees with ownership record; resource protected"
        )
    role = label_role if label_role is not None else result["role"]
    if role is not None:
        if len(role) > 128 or any(char in role for char in "\0\r\n"):
            result["reasons"].append("invalid resource role label")
        else:
            result["role"] = role
    role_norm = (result["role"] or "").strip().lower()
    if role_norm in PROTECTED_ROLES:
        result["reasons"].append(f"protected resource role: {result['role']}")
    if result["pinned"]:
        result["reasons"].append("resource is pinned by label")
    if result["shared"]:
        result["reasons"].append("resource is marked shared across tasks")
    if result["survive_completion"]:
        result["reasons"].append("resource is marked survive-completion")
    scoped_disposal = _label(labels, prefix, "disposable-task")
    if scoped_disposal is not None and kind == "container":
        if not scoped_disposal or scoped_disposal != result["task_id"]:
            result["reasons"].append(
                "disposable-task label does not match task attribution"
            )
        elif result["disposable"] is None and not result["reasons"]:
            result["disposable"] = True
    if result["disposable"] is None:
        if label_disposable is not None:
            result["disposable"] = label_disposable == "true"
        elif role_norm in DISPOSABLE_ROLES:
            # An explicit disposable role may classify a resource as disposable
            # even without ownership labels. Task-associated resources still
            # require a verified task completion proof; unassociated resources
            # are only reconciled on a verified idle host.
            result["disposable"] = True
    if result["disposable"] is False:
        result["reasons"].append("resource is not marked disposable")
    return result


def _bind_sources(container) -> list[Path]:
    result = []
    for mount in container.mounts or []:
        if not isinstance(mount, dict):
            continue
        mount_type = str(mount.get("Type") or "").lower()
        name = mount.get("Name")
        source = mount.get("Source")
        if mount_type == "bind" or (source and not name):
            if isinstance(source, str) and source.startswith("/"):
                result.append(Path(source))
    return result


def _container_volume_names(container) -> list[str]:
    result = []
    for mount in container.mounts or []:
        if not isinstance(mount, dict):
            continue
        mount_type = str(mount.get("Type") or "").lower()
        name = mount.get("Name")
        if mount_type == "volume" or (name and not mount_type):
            if isinstance(name, str) and name:
                result.append(name)
    return sorted(set(result))


def _path_worktree_candidates(path: Path, snapshot) -> set[str]:
    if snapshot is None or not snapshot.verified:
        return set()
    candidates = set()
    for thread in snapshot.threads.values():
        if not thread.worktree_path:
            continue
        try:
            if is_within(path, Path(thread.worktree_path)):
                candidates.add(thread.id)
        except (OSError, RuntimeError):
            continue
    return candidates


def _association_from_mounts(container, cfg: dict, snapshot):
    evidence = []
    candidates: set[str] = set()
    shared = False
    for path in _bind_sources(container):
        root_scratch = config.scratch_root()
        if is_within(path, root_scratch):
            try:
                relative = path.resolve().relative_to(root_scratch.resolve())
            except (OSError, ValueError, RuntimeError):
                relative = None
            if relative is not None and relative.parts:
                if relative.parts[0] in (
                    snapshot.threads if snapshot and snapshot.verified else {}
                ):
                    candidates.add(relative.parts[0])
                    evidence.append(
                        f"bind mount under task scratch path {relative.parts[0]}"
                    )
            continue
        found = _path_worktree_candidates(path, snapshot)
        if len(found) > 1:
            shared = True
            evidence.append("bind mount is inside a worktree shared by multiple tasks")
        candidates.update(found)
        if found:
            evidence.append(
                f"bind mount {path} maps to worktree task(s) {sorted(found)}"
            )
    working_dir = _label(
        container.labels or {}, "com.docker.compose.project", "working_dir"
    )
    if working_dir and working_dir.startswith("/"):
        found = _path_worktree_candidates(Path(working_dir), snapshot)
        if len(found) > 1:
            shared = True
        candidates.update(found)
        if found:
            evidence.append(
                f"compose working_dir {working_dir} maps to task(s) {sorted(found)}"
            )
    return candidates, shared, evidence


def assess_container(
    container,
    cfg: dict,
    snapshot,
    *,
    volumes_by_name: dict | None = None,
    critical: bool = False,
    now=None,
    just_stopped: bool = False,
) -> dict:
    now = now or utcnow()
    labels_assoc = _association_from_labels(container, cfg, snapshot, kind="container")
    reasons = list(labels_assoc["reasons"])
    task_id = labels_assoc["task_id"]
    source = labels_assoc["source"]
    evidence = labels_assoc["evidence"]
    shared = labels_assoc["shared"]
    survive = labels_assoc["survive_completion"]
    disposable = labels_assoc["disposable"]
    role = labels_assoc["role"]

    mount_candidates, mount_shared, mount_evidence = _association_from_mounts(
        container, cfg, snapshot
    )
    if mount_shared:
        shared = True
        reasons.append("container mounts a worktree shared by multiple tasks")
    if mount_candidates:
        if task_id and task_id not in mount_candidates:
            if len(mount_candidates) == 1:
                reasons.append(
                    "container label/ownership task disagrees with worktree mount evidence"
                )
            else:
                shared = True
                reasons.append("container mounts worktrees from multiple tasks")
        elif not task_id:
            if len(mount_candidates) == 1:
                task_id = next(iter(mount_candidates))
                source = "worktree_mount"
                evidence = "; ".join(mount_evidence)
            else:
                shared = True
                reasons.append("container mounts worktrees from multiple tasks")
        evidence = "; ".join(x for x in [evidence, *mount_evidence] if x)
    if (
        task_id
        and mount_candidates
        and task_id in mount_candidates
        and not labels_assoc["source"]
    ):
        source = "worktree_mount"
        evidence = "; ".join(mount_evidence)

    if shared:
        if "resource is marked shared across tasks" not in reasons:
            reasons.append("resource is shared across tasks")
    if survive and "resource is marked survive-completion" not in reasons:
        reasons.append("resource is marked survive-completion")
    if labels_assoc["pinned"] and "resource is pinned by label" not in reasons:
        reasons.append("resource is pinned by label")

    exclusion = exclusion_match("container", container.id, container.name, cfg)
    if exclusion:
        reasons.append(exclusion)

    if container.restart_policy and container.restart_policy.lower() not in {
        "no",
        "none",
        "",
    }:
        reasons.append(
            f"restart policy {container.restart_policy!r} indicates a persistent service"
        )

    # Mount/data safety. A container that mounts a persistent/unclassified
    # named volume or a bind path outside its completed task worktree/scratch is
    # never treated as disposable.
    volume_names = _container_volume_names(container)
    for mount in container.mounts or []:
        if not isinstance(mount, dict) or (
            mount.get("Type") not in {"bind", "tmpfs", "volume"}
            or (mount.get("Type") == "volume" and not mount.get("Name"))
            or (
                mount.get("Type") == "bind"
                and not str(mount.get("Source", "")).startswith("/")
            )
        ):
            reasons.append("container has unknown or incomplete mount metadata")
    for name in volume_names:
        volume = (volumes_by_name or {}).get(name)
        if volume is None:
            reasons.append(f"mounts volume {name} that could not be inspected")
            survive = True
            continue
        explicit = _volume_explicit(volume, cfg, snapshot, critical=critical)
        anonymous = volume.anonymous and name not in container.named_volume_mounts
        vol_disposable = explicit["disposable"]
        other_referrers = set(volume.attached) - {container.id}
        if other_referrers:
            reasons.append(f"volume {name} is referenced by another container")
            survive = True
        if explicit["reasons"]:
            reasons.append(
                f"mounts protected volume {name}: " + "; ".join(explicit["reasons"])
            )
            survive = True
        elif not vol_disposable and not anonymous:
            reasons.append(
                f"mounts unclassified named volume {name}; volume is not proven disposable"
            )
            survive = True
        elif explicit["task_id"] and task_id and explicit["task_id"] != task_id:
            reasons.append(f"volume {name} is associated with a different task")
            survive = True
        elif explicit["task_id"] and not task_id:
            task_id = explicit["task_id"]
            source = explicit.get("source") or "volume_association"
            evidence = explicit.get("evidence")
    for path in _bind_sources(container):
        root_scratch = config.scratch_root()
        if is_within(path, root_scratch):
            try:
                scratch_resolved = root_scratch.resolve()
                path_resolved = path.resolve()
                relative = path_resolved.relative_to(scratch_resolved)
            except (OSError, ValueError, RuntimeError):
                reasons.append(
                    f"bind mount {path} could not be verified inside a task scratch folder"
                )
                survive = True
                continue
            if not relative.parts:
                reasons.append(
                    "bind mount covers the shared scratch root instead of a task scratch folder"
                )
                survive = True
                continue
            known_threads = (
                snapshot.threads if snapshot is not None and snapshot.verified else {}
            )
            if relative.parts[0] not in known_threads:
                reasons.append(
                    f"bind mount {path} is inside scratch outside a verified task scratch folder"
                )
                survive = True
                continue
            if task_id and relative.parts[0] != task_id:
                reasons.append(
                    f"bind mount {path} belongs to a different task scratch folder"
                )
                survive = True
                continue
            continue
        found = _path_worktree_candidates(path, snapshot)
        if not found:
            if is_within(path, config.project_root()):
                reasons.append(
                    f"bind mount {path} is inside the project root outside a verified task worktree"
                )
            else:
                reasons.append(
                    f"bind mount {path} is outside the verified task worktree/scratch"
                )
            survive = True
        elif task_id and task_id not in found:
            reasons.append(f"bind mount {path} belongs to a different task worktree")
            survive = True

    if disposable is not True and not any(
        "not marked disposable" in reason for reason in reasons
    ):
        reasons.append("resource is not proven disposable")

    # A container without a task association may be reconciled only on a
    # verified idle host and only when explicitly classified disposable.
    if task_id is None:
        idle = snapshot is not None and snapshot.verified and snapshot.is_idle()
        explicit_disposable = (
            labels_assoc.get("disposable") is True
            or (role or "").strip().lower() in DISPOSABLE_ROLES
        )
        if idle and explicit_disposable and not reasons:
            source = "idle_host"
            evidence = "idle host reconciliation of explicitly disposable resource"
        else:
            reasons.append(
                "no reliable task association; unlabelled/unmanaged container is protected unless explicitly adopted"
            )
    else:
        ok, proof_reason, _grace = task_proof(snapshot, cfg, task_id, critical=critical)
        if not ok:
            reasons.append(proof_reason)

    grace_minutes = retention_minutes(cfg, "completed_task_grace", critical=critical)
    if source == "idle_host" and not (snapshot is not None and snapshot.is_idle()):
        reasons.append("host is no longer idle; idle reconciliation cancelled")

    if disposable is False and "resource is not marked disposable" not in reasons:
        reasons.append("resource is not marked disposable")
    if role and role.strip().lower() in PROTECTED_ROLES:
        reasons.append(f"protected resource role: {role}")

    # Age/grace evidence.
    created_ts = parse_timestamp(container.created)
    created_minutes = _minutes_age(created_ts, now) if created_ts is not None else None
    if created_minutes is None:
        reasons.append("container creation time is unknown")
    proof_reason = None
    if task_id is not None:
        _ok, proof_reason, _grace = task_proof(
            snapshot, cfg, task_id, critical=critical
        )
    last_activity = (
        container.finished_at if not container.running else container.started_at
    )
    activity_ts = parse_timestamp(last_activity) if last_activity else None

    if container.running:
        if container.auto_remove:
            reasons.append("Docker AutoRemove would bypass post-stop and volume checks")
        if not cfg.get("dedicated", {}).get(
            "allow_unsynchronized_container_stop", False
        ):
            reasons.append(
                "automatic shutdown requires allow_unsynchronized_container_stop"
            )
        # A running container's activity must be proven old from its latest
        # start (or creation) timestamp; if start time is missing or malformed,
        # fail closed rather than trusting an old creation timestamp.
        if container.started_at:
            if activity_ts is None:
                reasons.append("container start time is unparseable")
                last_activity = container.started_at
            else:
                last_activity = container.started_at
        elif created_ts is not None:
            reasons.append(
                "container start time is unknown; running activity is unverified"
            )
            activity_ts = None
            last_activity = container.created
        else:
            reasons.append(
                "container start time is unknown; running activity is unverified"
            )
        activity_minutes = (
            _minutes_age(activity_ts, now) if activity_ts is not None else None
        )
        if activity_minutes is None:
            reasons.append("container activity age is unknown")
        elif activity_minutes < grace_minutes:
            reasons.append(
                f"container activity age {activity_minutes:.1f}m is below the "
                f"{grace_minutes}m abandoned-running grace"
            )
    elif not just_stopped:
        stopped_minutes = retention_minutes(
            cfg, "stopped_containers", critical=critical
        )
        if container.stopped_hours is None:
            reasons.append("container stop time is unknown")
        elif container.stopped_hours * 60 < stopped_minutes:
            reasons.append(
                f"container stopped for {container.stopped_hours * 60:.1f}m, below "
                f"{stopped_minutes}m disposable retention"
            )

    if not container.running and container.status.lower() not in {
        "exited",
        "created",
        "dead",
    }:
        reasons.append(f"unexpected container status {container.status!r}")

    reasons = _dedupe(reasons)
    eligible = not reasons
    size = container.size_bytes
    return _with_categories(
        {
            "kind": "container",
            "id": container.id,
            "name": container.name,
            "instance_token": container.instance_token,
            "created": container.created,
            "running": container.running,
            "task_id": task_id,
            "association_source": source,
            "association_evidence": evidence,
            "shared": shared,
            "survive_completion": survive,
            "recreatable": labels_assoc["recreatable"],
            "disposable": disposable,
            "verified_disposable": bool(
                disposable is True
                and not any(
                    not reason.startswith(
                        (
                            "container activity age ",
                            "container stopped for ",
                        )
                    )
                    for reason in reasons
                )
            ),
            "role": role,
            "size_bytes": size,
            "reclaimable_estimate_bytes": size,
            "last_activity_at": last_activity,
            "last_activity_source": "container_state",
            "references": volume_names,
            "container_references": [],
            "protected_reasons": reasons,
            "protection_status": "managed"
            if eligible
            else (
                "unmanaged"
                if task_id is None
                and (container.ownership is None or not container.ownership.owned)
                else "protected"
            ),
            "cleanup_eligible": eligible,
            "cleanup_reason": (
                "verified completed task with disposable container and no active dependency"
                if eligible
                else "; ".join(reasons)
            ),
            "requires_stop": bool(container.running),
            "task_proof_reason": proof_reason,
        },
        reasons,
    )


def _volume_explicit(volume, cfg: dict, snapshot, *, critical: bool = False) -> dict:
    labels_assoc = _association_from_labels(volume, cfg, snapshot, kind="volume")
    reasons = list(labels_assoc["reasons"])
    task_id = labels_assoc["task_id"]
    source = labels_assoc["source"]
    evidence = labels_assoc["evidence"]
    disposable = labels_assoc["disposable"]
    role = labels_assoc["role"]
    shared = labels_assoc["shared"]
    survive_completion = labels_assoc["survive_completion"]
    recreatable = labels_assoc["recreatable"]
    exclusion = exclusion_match("volume", volume.name, volume.name, cfg)
    if exclusion:
        reasons.append(exclusion)
    if volume.mountpoint:
        reasons.extend(volume_path_protections(volume.mountpoint, cfg))
    if volume.driver != "local":
        reasons.append(f"volume uses non-local or unknown driver {volume.driver!r}")
    if volume.driver_options not in (None, {}):
        reasons.append(
            "volume uses custom driver options; backing storage is unverified"
        )
    if not reasons and task_id:
        if snapshot is None:
            reasons.append("T3 state unavailable; task completion is unverified")
        else:
            ok, proof_reason, _ = task_proof(snapshot, cfg, task_id, critical=critical)
            if not ok:
                reasons.append(proof_reason)
    return {
        "task_id": task_id,
        "source": source,
        "evidence": evidence,
        "role": role,
        "disposable": bool(disposable),
        "shared": shared,
        "survive_completion": survive_completion,
        "recreatable": recreatable,
        "owned": bool(volume.ownership and volume.ownership.owned),
        "reasons": _dedupe(reasons),
    }


def assess_volume(
    volume,
    cfg: dict,
    snapshot,
    *,
    containers_by_id: dict | None = None,
    container_assessments: dict | None = None,
    inventory_record: dict | None = None,
    daemon_id: str | None = None,
    critical: bool = False,
    now=None,
) -> dict:
    now = now or utcnow()
    explicit = _volume_explicit(volume, cfg, snapshot, critical=critical)
    reasons = list(explicit["reasons"])
    task_id = explicit["task_id"]
    source = explicit["source"]
    evidence = explicit["evidence"]
    role = explicit["role"]
    disposable = explicit["disposable"]
    survive = explicit["survive_completion"]
    shared = explicit["shared"]
    references = list(volume.attached)

    attached_assessments = []
    for container_id in volume.attached:
        assessment = (container_assessments or {}).get(container_id)
        if assessment is None:
            # A reference that was not assessed cannot authorize deletion.
            reasons.append(
                f"attached container {container_id} could not be safely assessed"
            )
            continue
        attached_assessments.append(assessment)
    if volume.attached:
        reasons.append("volume is still referenced by a container")
    if attached_assessments:
        tasks = {
            item.get("task_id") for item in attached_assessments if item.get("task_id")
        }
        if len(tasks) > 1:
            shared = True
            reasons.append("volume is referenced by containers from multiple tasks")
        elif len(tasks) == 1 and not task_id:
            owner = next(iter(tasks))
            task_id = owner
            task_source = next(
                (
                    item.get("association_source")
                    for item in attached_assessments
                    if item.get("task_id") == owner
                ),
                "container_mount",
            )
            source = "container_mount"
            evidence = (
                f"referenced by task-associated container(s) "
                f"({', '.join(sorted(volume.attached))}) via {task_source}"
            )
        for item in attached_assessments:
            if item.get("shared"):
                shared = True
                reasons.append("volume is attached to a shared container")
            if item.get("survive_completion"):
                survive = True
                reasons.append("volume is attached to a survive-completion container")
            if item.get("task_id") and task_id and item.get("task_id") != task_id:
                reasons.append("volume is referenced by a container of another task")
            if not item.get("cleanup_eligible"):
                # The container is protected (active/unclassified), so the
                # volume it still references is protected as well.
                reasons.append(
                    "volume attachment is not proven disposable: "
                    + item.get("cleanup_reason", "container is protected")
                )
        if not explicit["owned"] and len(tasks) <= 1 and not volume.anonymous:
            if not disposable:
                reasons.append(
                    "named volume is not explicitly labelled/adopted as disposable"
                )
        if volume.anonymous and not explicit["owned"] and not explicit["reasons"]:
            # Anonymous Docker volumes created for a disposable test container
            # are classified disposable only when the container itself is a
            # verified task-associated disposable test resource.
            if attached_assessments and all(
                item.get("cleanup_eligible")
                and item.get("disposable") is True
                and (
                    containers_by_id is None
                    or (
                        item["id"] in containers_by_id
                        and volume.name
                        not in containers_by_id[item["id"]].named_volume_mounts
                    )
                )
                for item in attached_assessments
            ):
                disposable = True
                source = source or "anonymous_container_volume"
                evidence = (
                    evidence
                    or "anonymous volume attached only to verified disposable test container"
                )
            elif task_id:
                # Preserve the task association but require explicit proof.
                disposable = bool(disposable)
    if not volume.attached:
        # Unreferenced is not disposable. Only explicit classification or
        # previously verified tracking metadata (same instance) can authorize.
        previous = inventory_record if isinstance(inventory_record, dict) else {}
        previous_details = previous.get("details")
        if not isinstance(previous_details, dict):
            previous_details = {}
        if not explicit["owned"] and disposable is not True:
            prev_token = previous.get("instance_token")
            same_token = bool(
                prev_token
                and volume.instance_token
                and prev_token == volume.instance_token
            )
            prev_disposable = bool(previous_details.get("verified_disposable"))
            prev_task = previous.get("task_id")
            if (
                prev_disposable
                and prev_task
                and same_token
                and volume.anonymous
                and previous_details.get("disposal_proof_version") == 3
                and daemon_id
                and previous_details.get("daemon_id") == daemon_id
                and previous.get("present") is True
                and not explicit["reasons"]
                and task_id in (None, prev_task)
            ):
                task_id = prev_task
                disposable = True
                source = "inventory_history"
                evidence = (
                    "previously verified disposable volume for this exact instance"
                )
            elif volume.anonymous:
                reasons.append("unreferenced anonymous volume is not proven disposable")
            else:
                reasons.append("unreferenced volume is not classified as disposable")
    if task_id is None:
        idle = snapshot is not None and snapshot.verified and snapshot.is_idle()
        if idle and disposable is True:
            source = source or "idle_host"
            evidence = (
                evidence or "idle host reconciliation of explicitly disposable volume"
            )
        else:
            if snapshot is None or not snapshot.verified:
                reasons.append("T3 state unavailable; unassociated volume is protected")
            elif not idle:
                reasons.append(
                    "host has active tasks; unassociated volume requires explicit adoption or task association"
                )
            elif not reasons:
                reasons.append(
                    "no reliable task association; volume is protected unless explicitly classified"
                )
    elif snapshot is None or not snapshot.verified:
        reasons.append("T3 state unavailable; task completion is unverified")
    else:
        ok, proof_reason, _ = task_proof(snapshot, cfg, task_id, critical=critical)
        if not ok:
            reasons.append(proof_reason)
    if disposable is False and not reasons:
        reasons.append("volume is not marked disposable")

    age_minutes = None
    created = volume.created
    if created is None or not isinstance(created, str):
        reasons.append("volume creation time is unknown")
    else:
        age_minutes = _minutes_age(created, now)
        if age_minutes is None:
            reasons.append("volume creation time is unparseable")
    retention = retention_minutes(cfg, "volumes", critical=critical)
    if age_minutes is not None and age_minutes < retention:
        reasons.append(
            f"volume age {age_minutes:.1f}m is below {retention}m disposable retention"
        )
    if volume.anonymous and explicit["owned"] and disposable is False:
        reasons.append("anonymous volume ownership is not disposable")

    if not cfg.get("dedicated", {}).get("allow_unsynchronized_volume_removal", False):
        reasons.append("volume removal requires allow_unsynchronized_volume_removal")
    reference_only = "volume is still referenced by a container"
    pending_after_removal = bool(
        volume.attached
        and attached_assessments
        and all(item.get("cleanup_eligible") for item in attached_assessments)
        and disposable is True
        and not [reason for reason in reasons if reason != reference_only]
    )
    reasons = _dedupe(reasons)
    eligible = not reasons
    hard_reasons = [
        reason
        for reason in reasons
        if reason
        not in {
            reference_only,
            "volume removal requires allow_unsynchronized_volume_removal",
        }
        and not reason.startswith("volume age ")
    ]
    verified_disposable = bool(disposable is True and not hard_reasons)
    return _with_categories(
        {
            "pending_after_container_removal": pending_after_removal,
            "kind": "volume",
            "id": volume.name,
            "name": volume.name,
            "instance_token": volume.instance_token,
            "created": created,
            "task_id": task_id,
            "association_source": source,
            "association_evidence": evidence,
            "shared": shared,
            "survive_completion": survive,
            "disposable": disposable,
            "verified_disposable": verified_disposable,
            "anonymous": bool(volume.anonymous),
            "role": role,
            "size_bytes": volume.size_bytes,
            "reclaimable_estimate_bytes": volume.size_bytes,
            "cleanup_stage": "disposable-volumes",
            "last_activity_at": created,
            "last_activity_source": "docker_volume_created",
            "references": references,
            "protected_reasons": reasons,
            "protection_status": "managed"
            if eligible
            else (
                "unmanaged"
                if not explicit["owned"] and task_id is None
                else "protected"
            ),
            "cleanup_eligible": eligible,
            "cleanup_reason": (
                "verified disposable volume with all references removed"
                if eligible
                else (
                    "eligible to be verified after referenced disposable containers are removed"
                    if pending_after_removal
                    else "; ".join(reasons)
                )
            ),
        },
        reasons,
    )


ANONYMOUS_STAGE = "anonymous-volumes"
# Labels that describe where an anonymous volume came from, not who keeps it.
NEUTRAL_VOLUME_LABEL_PREFIXES = ("org.testcontainers",)


def _same_tracked_instance(volume, previous, daemon_id) -> bool:
    """The stored record describes this exact volume on this exact daemon."""
    details = previous.get("details") if isinstance(previous, dict) else None
    return bool(
        isinstance(details, dict)
        and previous.get("present") is True
        and daemon_id
        and details.get("daemon_id") == daemon_id
        and volume.instance_token
        and previous.get("instance_token") == volume.instance_token
    )


def track_unreferenced(
    volume, previous, *, daemon_id=None, last_activity: float | None = None, now=None
):
    """When this volume was first reliably observed without any reference.

    Creation time is never used. The clock restarts whenever the volume is
    attached, recreated, seen on another daemon, missing from a scan, or was
    mounted and released between two scans.
    """
    now = now or utcnow()
    if volume.attached or not daemon_id or not volume.instance_token:
        return None
    if not _same_tracked_instance(volume, previous, daemon_id):
        return now
    since = parse_timestamp(previous["details"].get("unreferenced_since"))
    first = parse_timestamp(previous.get("first_seen_at"))
    last = parse_timestamp(previous.get("last_seen_at"))
    if not (first and since and last and first <= since <= last <= now):
        return now
    if last_activity is not None and last_activity > since.timestamp():
        return now
    return since


def volume_path_protections(mountpoint, cfg, *, require_existing=False):
    reasons = []
    try:
        target = canonical_path(mountpoint, missing_ok=not require_existing)
        if require_existing and not target.is_dir():
            raise ValueError("volume mountpoint is not a directory")
        for raw in cfg.get("protected_paths", []):
            if paths_overlap(target, canonical_path(raw, missing_ok=True)):
                reasons.append(f"volume overlaps configured protected path {raw!r}")
        for raw in cfg.get("exclusions", {}).get("paths", []):
            # A wildcard can match a descendant. Its literal directory prefix
            # bounds the part of the tree where a match could occur.
            literal = re.split(r"[?*\[]", raw, maxsplit=1)[0]
            candidate = Path(literal)
            if literal != raw and not literal.endswith("/"):
                candidate = candidate.parent
            if paths_overlap(target, canonical_path(candidate, missing_ok=True)):
                reasons.append(f"volume overlaps configured excluded path rule {raw!r}")
    except (OSError, RuntimeError, ValueError):
        reasons.append(
            "volume mountpoint or configured path identity could not be verified"
        )
    return reasons


def assess_anonymous_volume(
    volume,
    cfg: dict,
    snapshot,
    *,
    containers=(),
    previous: dict | None = None,
    daemon_id: str | None = None,
    activity: dict | None = None,
    critical: bool = False,
    now=None,
) -> dict:
    """Decide the dedicated-host policy for an unreferenced anonymous volume.

    Task attribution is not required and other live tasks are irrelevant. An
    explicit task or ownership mark on the volume itself is still honoured.
    ``activity`` is ``docker.recent_events`` output for the time since the
    previous scan.
    """
    now = now or utcnow()
    activity = activity or {"ok": True, "volume_activity": {}}
    truncated = activity.get("possibly_truncated", False)
    since = track_unreferenced(
        volume,
        None
        if truncated or activity.get("continuity_reset") or not activity["ok"]
        else previous,
        daemon_id=daemon_id,
        last_activity=activity["volume_activity"].get(volume.name),
        now=now,
    )
    mounts_incomplete = any(not container.mounts_complete() for container in containers)
    if mounts_incomplete or not activity["ok"]:
        since = None
    reasons = []
    if cfg.get("host_mode") != "dedicated":
        reasons.append("anonymous volume cleanup requires host_mode='dedicated'")
    elif not cfg["automatic_stages"].get(ANONYMOUS_STAGE):
        reasons.append(
            f"anonymous volume cleanup is disabled; enable the {ANONYMOUS_STAGE} stage"
        )
    if not cfg.get("capabilities", {}).get("docker", True):
        reasons.append("capability 'docker' is disabled in configuration")
    if not daemon_id:
        reasons.append("Docker daemon locality is unverified")
    reasons.extend(anonymous_volume_problems(volume))
    prefix = cfg["ownership"]["label_prefix"]
    custom = sorted(
        key
        for key in volume.labels or {}
        if key != ANONYMOUS_VOLUME_LABEL
        and not key.startswith((f"{prefix}.", *NEUTRAL_VOLUME_LABEL_PREFIXES))
    )
    if custom:
        reasons.append("volume carries custom labels; it was created deliberately")
    marks = _association_from_labels(volume, cfg, snapshot, kind="volume")
    reasons.extend(marks["reasons"])
    if marks["task_id"] and not marks["reasons"]:
        ok, proof, _grace = task_proof(
            snapshot, cfg, marks["task_id"], critical=critical
        )
        if not ok:
            reasons.append(proof)
    exclusion = exclusion_match("volume", volume.name, volume.name, cfg)
    if exclusion:
        reasons.append(exclusion)
    if volume.mountpoint:
        reasons.extend(
            volume_path_protections(volume.mountpoint, cfg, require_existing=True)
        )
    if volume.uncertain_bind_references:
        reasons.append("bind mount path identity could not be verified")
    if volume.attached:
        reasons.append("volume is still referenced by a container")
    if mounts_incomplete:
        reasons.append(
            "a container has unreadable mount metadata; volume references "
            "are incomplete"
        )
    if truncated:
        reasons.append(
            "Docker event history may be truncated; unused retention restarted"
        )
    if not activity["ok"]:
        reasons.append(
            "recent Docker volume activity could not be verified: "
            + str(activity.get("error") or "events unavailable")
        )
    retention = retention_minutes(cfg, "anonymous_volumes", critical=critical)
    unused = None
    if since is not None:
        unused = max(0.0, (now - since).total_seconds() / 60.0)
        if unused < retention:
            reasons.append(
                f"volume observed unused for {unused:.1f}m, below "
                f"{retention}m anonymous retention"
            )
    elif not volume.attached:
        reasons.append("the time the volume became unused is unknown")
    reasons = _dedupe(reasons)
    return {
        "eligible": not reasons,
        "reasons": reasons,
        "task_id": marks["task_id"],
        "unreferenced_since": iso(since) if since else None,
        "unused_minutes": unused,
        "retention_minutes": retention,
        # Only the retention clock stands between this volume and removal.
        "waiting": bool(reasons)
        and all(item.startswith("volume observed unused for") for item in reasons),
    }


def _last_user(volume, previous, containers: dict, daemon_id) -> dict:
    """Which container last used a volume. Evidence for people, never for deletion.

    Docker does not copy container labels to volumes that an image's VOLUME
    declaration creates, so this is lost once the container is gone unless it
    is carried over here.
    """
    for container_id in volume.attached:
        item = containers.get(container_id)
        if item:
            return {
                "container": item.get("name"),
                "task_id": item.get("task_id"),
            }
    if _same_tracked_instance(volume, previous, daemon_id):
        last = previous["details"].get("last_user")
        if isinstance(last, dict):
            return last
    return {}


def _apply_anonymous_policy(result: dict, policy: dict, volume) -> None:
    """Merge the anonymous policy into the general volume assessment."""
    result["unreferenced_since"] = policy["unreferenced_since"]
    if not volume.anonymous:
        return
    if volume.attached:
        if not result["cleanup_eligible"]:
            reasons = _dedupe([*result["protected_reasons"], *policy["reasons"]])
            result["protected_reasons"] = reasons
            result["cleanup_reason"] = "; ".join(reasons)
            _with_categories(result, reasons)
        return
    result["anonymous_policy"] = policy
    if policy["eligible"]:
        result.update(
            cleanup_eligible=True,
            cleanup_stage=ANONYMOUS_STAGE,
            task_id=policy["task_id"],
            association_source="anonymous_policy",
            association_evidence=(
                "Docker-anonymous volume with no container reference"
            ),
            protection_status="managed",
            cleanup_reason=(
                f"unreferenced anonymous volume observed unused for "
                f"{policy['unused_minutes']:.0f}m "
                f"(retention {policy['retention_minutes']}m)"
            ),
        )
        reasons = []
    elif result["cleanup_eligible"]:
        return
    elif any("cleanup is disabled" in item for item in policy["reasons"]):
        reasons = _dedupe([*result["protected_reasons"], policy["reasons"][0]])
    elif any("requires host_mode" in item for item in policy["reasons"]):
        return
    else:
        reasons = policy["reasons"]
    result["protected_reasons"] = reasons
    if reasons:
        result["cleanup_reason"] = "; ".join(reasons)
    _with_categories(result, reasons)


def assess_network(
    network, cfg: dict, snapshot, *, critical: bool = False, now=None
) -> dict:
    now = now or utcnow()
    labels_assoc = _association_from_labels(network, cfg, snapshot, kind="network")
    reasons = list(labels_assoc["reasons"])
    task_id = labels_assoc["task_id"]
    source = labels_assoc["source"]
    evidence = labels_assoc["evidence"]
    disposable = labels_assoc["disposable"]
    exclusion = exclusion_match("network", network.id, network.name, cfg)
    if exclusion:
        reasons.append(exclusion)
    if network.name in BUILTIN_NETWORKS:
        reasons.append("built-in Docker network")
    if network.attached:
        reasons.append("network still has attached containers")
    if task_id:
        ok, proof_reason, _ = task_proof(snapshot, cfg, task_id, critical=critical)
        if not ok:
            reasons.append(proof_reason)
        if disposable is not True:
            reasons.append("network is not proven disposable")
    else:
        # Idleness does not establish disposal intent.
        if snapshot is None or not snapshot.verified:
            reasons.append("T3 state unavailable; unassociated network is protected")
        elif not snapshot.is_idle():
            reasons.append(
                "host has active tasks; unassociated network requires explicit adoption or task association"
            )
        else:
            source = source or "idle_host"
            evidence = (
                evidence
                or "verified idle host reconciliation of unused non-builtin network"
            )
            if disposable is not True:
                reasons.append("resource is not explicitly proven disposable")
    age_minutes = _minutes_age(network.created, now)
    retention = retention_minutes(cfg, "networks", critical=critical)
    if age_minutes is None:
        reasons.append("network creation time is unknown")
    elif age_minutes < retention:
        reasons.append(
            f"network age {age_minutes:.1f}m is below {retention}m disposable retention"
        )
    reasons = _dedupe(reasons)
    eligible = not reasons
    return _with_categories(
        {
            "kind": "network",
            "id": network.id,
            "name": network.name,
            "instance_token": network.instance_token,
            "created": network.created,
            "task_id": task_id,
            "association_source": source,
            "association_evidence": evidence,
            "shared": labels_assoc["shared"],
            "survive_completion": labels_assoc["survive_completion"],
            "disposable": disposable,
            "role": labels_assoc["role"],
            "size_bytes": None,
            "reclaimable_estimate_bytes": None,
            "last_activity_at": network.created,
            "last_activity_source": "docker_network_created",
            "references": list(network.attached),
            "protected_reasons": reasons,
            "protection_status": "managed"
            if eligible
            else (
                "unmanaged"
                if not (network.ownership and network.ownership.owned)
                and task_id is None
                else "protected"
            ),
            "cleanup_eligible": eligible,
            "cleanup_reason": (
                "unused non-builtin temporary network past retention"
                if eligible
                else "; ".join(reasons)
            ),
        },
        reasons,
    )


def assess_image(
    image, cfg: dict, snapshot, *, critical: bool = False, now=None
) -> dict:
    now = now or utcnow()
    labels_assoc = _association_from_labels(image, cfg, snapshot, kind="image")
    reasons = list(labels_assoc["reasons"])
    task_id = labels_assoc["task_id"]
    source = labels_assoc["source"]
    evidence = labels_assoc["evidence"]
    disposable = labels_assoc["disposable"]
    exclusion = exclusion_match(
        "image", image.id, image.tags[0] if image.tags else "", cfg
    )
    if exclusion:
        reasons.append(exclusion)
    if len(image.tags) > 1:
        for tag in image.tags:
            matched = exclusion_match("image", image.id, tag, cfg)
            if matched:
                reasons.append(matched)
    if image.container_references:
        reasons.append("image is referenced by a container")
    if task_id:
        ok, proof_reason, _ = task_proof(snapshot, cfg, task_id, critical=critical)
        if not ok:
            reasons.append(proof_reason)
        if disposable is not True:
            reasons.append("image is not proven disposable")
    else:
        # An unreferenced image can be the only copy of a local build.
        if snapshot is None or not snapshot.verified:
            reasons.append("T3 state unavailable; unassociated image is protected")
        elif not snapshot.is_idle():
            reasons.append(
                "host has active tasks; unassociated image requires explicit adoption or task association"
            )
        else:
            source = source or "idle_host"
            evidence = evidence or "verified idle host reconciliation of unused image"
            if disposable is not True:
                reasons.append("resource is not explicitly proven disposable")
    recovery_refs = [
        ref
        for ref in image.repo_digests
        if ref.split("/", 1)[0] in cfg["docker"].get("recovery_registries", ())
    ]
    if cfg.get("_automatic_image_guard") and not recovery_refs:
        reasons.append(
            "automatic image removal requires a digest at an approved recovery registry"
        )
    age_hours = image.age_hours
    if age_hours is None:
        created_age = age_hours_fallback(image.created, now)
        age_hours = created_age
    tagged_age = age_hours_fallback(getattr(image, "last_tag_time", None), now)
    if tagged_age is not None:
        age_hours = tagged_age if age_hours is None else min(age_hours, tagged_age)
    last_activity_at = image.created
    last_tag_time = getattr(image, "last_tag_time", None)
    created_ts = parse_timestamp(image.created)
    tagged_ts = parse_timestamp(last_tag_time)
    if tagged_ts is not None and (created_ts is None or tagged_ts >= created_ts):
        last_activity_at = last_tag_time
    retention_min = retention_minutes(cfg, "images", critical=critical)
    if cfg.get("_automatic_image_guard"):
        retention_min = max(retention_min, 7 * 24 * 60)
    if age_hours is None:
        reasons.append("image creation time is unknown")
    elif age_hours * 60 < retention_min:
        reasons.append(
            f"image age {age_hours:.1f}h is below {retention_min / 60:.1f}h disposable retention"
        )
    reasons = _dedupe(reasons)
    eligible = not reasons
    return _with_categories(
        {
            "kind": "image",
            "id": image.id,
            "name": image.tags[0] if image.tags else image.id,
            "instance_token": image.instance_token,
            "created": image.created,
            "task_id": task_id,
            "association_source": source,
            "association_evidence": evidence,
            "shared": labels_assoc["shared"],
            "survive_completion": labels_assoc["survive_completion"],
            "recreatable": labels_assoc["recreatable"],
            "disposable": disposable,
            "recovery_refs": recovery_refs,
            "role": labels_assoc["role"],
            "size_bytes": image.size_bytes,
            "reclaimable_estimate_bytes": image.size_bytes,
            "last_activity_at": last_activity_at,
            "last_activity_source": (
                "docker_image_last_tag_time"
                if last_activity_at != image.created
                else "docker_image_created"
            ),
            "references": list(image.container_references),
            "protected_reasons": reasons,
            "protection_status": "managed"
            if eligible
            else (
                "unmanaged"
                if not (image.ownership and image.ownership.owned) and task_id is None
                else "protected"
            ),
            "cleanup_eligible": eligible,
            "cleanup_reason": (
                "unused image past retention with no container references"
                if eligible
                else "; ".join(reasons)
            ),
        },
        reasons,
    )


def age_hours_fallback(created, now):
    hours = age_hours(created, now)
    return hours


def assess_inventory_volumes(inv, cfg, snapshot, *, critical=False, now=None) -> dict:
    volumes_by_name = {item.name: item for item in inv.volumes}
    containers_by_id = {item.id: item for item in inv.containers}
    container_assessments = {}
    for container in inv.containers:
        container_assessments[container.id] = assess_container(
            container,
            cfg,
            snapshot,
            volumes_by_name=volumes_by_name,
            critical=critical,
            now=now,
        )
    return volumes_by_name, containers_by_id, container_assessments


def assess_all_docker(
    inv,
    cfg: dict,
    snapshot,
    *,
    critical: bool = False,
    previous_records=None,
    daemon_id=None,
    now=None,
    activity=None,
) -> dict:
    now = now or utcnow()
    previous_records = previous_records or {}
    volumes_by_name = {item.name: item for item in inv.volumes}
    containers = {}
    for item in inv.containers:
        containers[item.id] = assess_container(
            item,
            cfg,
            snapshot,
            volumes_by_name=volumes_by_name,
            critical=critical,
            now=now,
        )
    volumes = {}
    containers_by_id = {item.id: item for item in inv.containers}
    for item in inv.volumes:
        key = f"volume:{item.name}"
        volumes[item.name] = assess_volume(
            item,
            cfg,
            snapshot,
            containers_by_id=containers_by_id,
            container_assessments=containers,
            inventory_record=previous_records.get(key),
            daemon_id=daemon_id,
            critical=critical,
            now=now,
        )
        previous = previous_records.get(key)
        _apply_anonymous_policy(
            volumes[item.name],
            assess_anonymous_volume(
                item,
                cfg,
                snapshot,
                containers=inv.containers,
                previous=previous,
                daemon_id=daemon_id,
                activity=activity,
                critical=critical,
                now=now,
            ),
            item,
        )
        volumes[item.name]["last_user"] = _last_user(
            item, previous, containers, daemon_id
        )
    networks = {
        item.id: assess_network(item, cfg, snapshot, critical=critical, now=now)
        for item in inv.networks
    }
    images = {
        item.id: assess_image(item, cfg, snapshot, critical=critical, now=now)
        for item in inv.images
    }
    return {
        "containers": containers,
        "volumes": volumes,
        "networks": networks,
        "images": images,
    }


def docker_observations(assessments: dict, inv, *, daemon_id=None) -> list[dict]:
    """Convert assessments into persistent inventory observations."""
    observations = []
    for kind, items in (
        ("container", assessments["containers"].values()),
        ("volume", assessments["volumes"].values()),
        ("network", assessments["networks"].values()),
        ("image", assessments["images"].values()),
    ):
        details_map = {}
        if kind == "container":
            details_map = {item.id: item for item in inv.containers}
        elif kind == "volume":
            details_map = {item.name: item for item in inv.volumes}
        elif kind == "network":
            details_map = {item.id: item for item in inv.networks}
        else:
            details_map = {item.id: item for item in inv.images}
        for item in items:
            live = details_map.get(item["id"])
            details = {
                "cleanup_reason": item.get("cleanup_reason"),
                "verified_disposable": bool(
                    item.get("verified_disposable", item.get("disposable"))
                ),
                "disposal_proof_version": 3,
                "daemon_id": daemon_id,
                "role": item.get("role"),
                "anonymous": item.get("anonymous", False),
                "running": item.get("running"),
                "unreferenced_since": item.get("unreferenced_since"),
                "last_user": item.get("last_user") or {},
                "tags": getattr(live, "tags", None) if kind == "image" else None,
                "provenance_labels": {
                    key: value[:256]
                    for key, value in getattr(live, "labels", {}).items()
                    if key
                    in {
                        "com.docker.compose.project",
                        "com.docker.compose.service",
                        "org.opencontainers.image.source",
                        "org.opencontainers.image.revision",
                    }
                },
                "recovery_refs": item.get("recovery_refs", []),
            }
            observations.append(
                {
                    "kind": kind,
                    "id": item["id"],
                    "name": item["name"],
                    "category": f"docker-{kind}s",
                    "instance_token": item.get("instance_token"),
                    "created_at": item.get("created"),
                    "last_activity_at": item.get("last_activity_at"),
                    "last_activity_source": item.get("last_activity_source"),
                    "size_bytes": item.get("size_bytes"),
                    "reclaimable_estimate_bytes": item.get(
                        "reclaimable_estimate_bytes"
                    ),
                    "task_id": item.get("task_id"),
                    "association_source": item.get("association_source"),
                    "association_evidence": item.get("association_evidence"),
                    "shared": item.get("shared", False),
                    "survive_completion": item.get("survive_completion", False),
                    "recreatable": item.get("recreatable", False),
                    "references": item.get("references", []),
                    "protection_status": item.get("protection_status"),
                    "protected_reasons": item.get("protected_reasons", []),
                    "protected_reason_categories": item.get(
                        "protected_reason_categories", []
                    ),
                    "cleanup_eligible": item.get("cleanup_eligible", False),
                    "cleanup_reason": item.get("cleanup_reason", ""),
                    "details": details,
                }
            )
    return observations
