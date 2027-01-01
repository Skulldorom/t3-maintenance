"""Docker inventory, endpoint/peer verification and ownership decisions."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import stat
import struct
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .registry import OwnershipRecord, Registry, validate_identity
from .util import (
    MaintenanceError,
    age_hours,
    canonical_path,
    failure,
    paths_overlap,
    run,
    utcnow,
)

BUILTIN_NETWORKS = {"bridge", "host", "none"}
PROTECTED_ROLES = {
    "cache",
    "data",
    "database",
    "db",
    "keep",
    "persistent",
    "postgres",
    "protected",
    "state",
    "volume",
}
DOCKERD_BINARY = Path("/usr/bin/dockerd")
SAFE_DAEMON_ID = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
# Docker sets this label itself when it creates a volume without a name.
ANONYMOUS_VOLUME_LABEL = "com.docker.volume.anonymous"
GENERATED_VOLUME_NAME = re.compile(r"^[0-9a-f]{64}$")
# The daemon keeps only this many events in memory; a full window may have
# dropped older ones.
DOCKER_EVENT_BUFFER = 256
INVENTORY_ATTEMPTS = 3


class DockerError(MaintenanceError):
    pass


def _resolve_endpoint_path(path: str) -> str:
    try:
        return str(Path(path).resolve())
    except (OSError, RuntimeError) as exc:
        raise DockerError(f"could not resolve Docker socket: {exc}")


def _peer_credentials(peer: socket.socket):
    layout = struct.Struct("3i")
    return layout.unpack(
        peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, layout.size)
    )


def _socket_inodes(path: str, net_unix: str | None = None) -> set[str]:
    """Return every listening inode advertised for a Unix socket path.

    A replaced or stale listener can leave more than one listening entry with
    the same pathname in ``/proc/net/unix``. Callers must treat more than one
    inode as ambiguous rather than trusting any single owner.
    """
    if net_unix is None:
        try:
            with open("/proc/net/unix", encoding="utf-8") as handle:
                net_unix = handle.read()
        except OSError:
            return set()
    inodes = set()
    for line in net_unix.splitlines():
        fields = line.split()
        # fields[5] is the socket state: 01 is LISTENING.
        if len(fields) >= 8 and fields[7] == path and fields[5] == "01":
            inodes.add(fields[6])
    return inodes


def _socket_owner_pids(
    path: str,
    *,
    proc_root: Path = Path("/proc"),
    net_unix: str | None = None,
) -> set[int]:
    """Find processes holding the listening socket for a Unix socket path.

    systemd socket activation makes ``SO_PEERCRED`` report PID 1 even though
    dockerd is the process that accepts and serves the connection. Resolving
    the socket inode back to its file descriptors lets us verify the real
    daemon instead of trusting the inherited-socket peer id alone.
    """
    inodes = _socket_inodes(path, net_unix=net_unix)
    if not inodes:
        return set()
    markers = {f"socket:[{inode}]" for inode in inodes}
    owners = set()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return set()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            descriptors = list((entry / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                if os.readlink(descriptor) in markers:
                    owners.add(int(entry.name))
                    break
            except OSError:
                continue
    return owners


def _daemon_process_reason(
    pid: int,
    binary: Path,
    binary_info,
    *,
    proc_root: Path = Path("/proc"),
    self_proc: Path = Path("/proc/self"),
    expected_uid: int = 0,
) -> tuple[bool, str]:
    base = proc_root / str(pid)
    try:
        peer_exe = os.stat(base / "exe")
        peer_binary = Path(os.readlink(base / "exe"))
        peer_mount = os.stat(base / "ns/mnt")
        self_mount = os.stat(self_proc / "ns/mnt")
        peer_root = os.stat(base / "root")
        self_root = os.stat(self_proc / "root")
    except OSError as exc:
        return False, f"could not inspect candidate daemon pid {pid}: {exc}"
    same_file = False
    try:
        same_file = os.path.samestat(binary_info, peer_exe)
    except OSError:
        same_file = False
    if not same_file and peer_binary != binary:
        return False, "Docker socket peer is not the native dockerd binary"
    if not stat.S_ISREG(peer_exe.st_mode) or peer_exe.st_uid != expected_uid:
        return False, (
            f"candidate daemon pid {pid} is not a regular file owned by "
            f"uid {expected_uid}"
        )
    if peer_exe.st_mode & 0o022:
        return False, f"candidate daemon pid {pid} is writable by group or others"
    try:
        if not os.path.samestat(peer_mount, self_mount):
            return False, "Docker daemon is in a different mount namespace"
        if not os.path.samestat(peer_root, self_root):
            return False, "Docker daemon is in a different root filesystem"
    except OSError as exc:
        return False, f"could not compare daemon namespaces: {exc}"
    return True, f"verified native local dockerd process {pid}"


def verify_local_daemon(
    endpoint: str,
    expected_binary: Path | None = None,
    *,
    proc_root: Path = Path("/proc"),
    self_proc: Path = Path("/proc/self"),
    peer_factory=None,
    net_unix: str | None = None,
    expected_uid: int = 0,
) -> tuple[bool, str]:
    """Verify the Unix socket peer is the native root-owned dockerd.

    A local socket pathname alone does not prove locality: it can be a proxy
    or a forwarded remote socket. Linux ``SO_PEERCRED`` combined with the
    peer's executable and mount namespace proves the process answering us is
    the distribution's dockerd on this host. Socket-activated listeners report
    the socket manager as the peer, so the listening socket inode is resolved
    to the real daemon process. Anything unverifiable is treated as
    metadata-only.
    """
    if not sys.platform.startswith("linux") or not hasattr(socket, "SO_PEERCRED"):
        return False, "peer credential verification is unavailable on this platform"
    if not endpoint.startswith("unix:///"):
        return False, "peer verification only supports local unix sockets"
    path = endpoint[len("unix://") :]
    try:
        if peer_factory is not None:
            pid, uid, _gid = peer_factory(path)
        else:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                peer.settimeout(5)
                peer.connect(path)
                pid, uid, _gid = _peer_credentials(peer)
    except (OSError, struct.error) as exc:
        return False, f"could not inspect Docker socket peer: {exc}"
    if uid != expected_uid:
        return False, (
            f"Docker socket peer uid {uid} does not match expected uid {expected_uid}"
        )
    binary = Path(expected_binary or DOCKERD_BINARY)
    try:
        binary_info = os.stat(binary, follow_symlinks=False)
    except OSError as exc:
        return False, f"could not stat native dockerd binary {binary}: {exc}"
    if not stat.S_ISREG(binary_info.st_mode) or binary_info.st_uid != expected_uid:
        return False, (f"{binary} is not a regular file owned by uid {expected_uid}")
    if binary_info.st_mode & 0o022:
        return False, f"{binary} is writable by group or others"
    reasons = []
    # The connected peer's own credential is authoritative. Only fall back to
    # resolving the listening socket when the peer is the socket manager
    # (PID 1 under systemd socket activation) or is unknown. Accepting any
    # same-path owner would let a stale dockerd listener validate a proxy peer.
    if pid > 0:
        ok, reason = _daemon_process_reason(
            pid,
            binary,
            binary_info,
            proc_root=proc_root,
            self_proc=self_proc,
            expected_uid=expected_uid,
        )
        if ok:
            return True, reason
        reasons.append(reason)
        if pid != 1:
            return False, reason
    listening = _socket_inodes(path, net_unix=net_unix)
    if len(listening) != 1:
        detail = (
            "no listening socket inode"
            if not listening
            else f"{len(listening)} competing listening inodes for one path"
        )
        return False, (
            "cannot prove which Docker socket listener accepted this connection: "
            + detail
        )
    candidates = _socket_owner_pids(path, proc_root=proc_root, net_unix=net_unix)
    candidates.discard(pid)
    if not candidates:
        return False, reasons[0] if reasons else "no inspectable daemon process"
    for candidate in sorted(candidates):
        ok, reason = _daemon_process_reason(
            candidate,
            binary,
            binary_info,
            proc_root=proc_root,
            self_proc=self_proc,
            expected_uid=expected_uid,
        )
        if ok:
            return True, reason
        reasons.append(reason)
    return False, reasons[0] if reasons else "no native dockerd candidate verified"


@dataclass
class DockerSession:
    cfg: dict
    runner: object = None
    endpoint: str | None = None
    root_dir: str | None = None
    verified: bool = False
    readable: bool = False
    metadata_only: bool = False
    daemon_id: str | None = None
    daemon_name: str | None = None
    server_version: str | None = None
    peer_reason: str = ""
    peer_checker: object = None
    errors: list[str] = field(default_factory=list)
    last_prune_reported: str | None = None

    def __post_init__(self):
        self.runner = self.runner or run

    def verify(self, peer_checker=None) -> dict:
        self.errors = []
        self.endpoint = None
        self.root_dir = None
        self.verified = False
        self.readable = False
        self.metadata_only = False
        self.daemon_id = None
        self.daemon_name = None
        self.server_version = None
        self.peer_reason = ""
        try:
            endpoint = self._endpoint()
        except DockerError as exc:
            self.errors.append(str(exc))
            return self.status()
        allowed = self._allowed_endpoints()
        if endpoint not in allowed:
            self.errors.append(
                f"Docker endpoint {endpoint} is not in the configured local allowlist"
            )
            return self.status()
        self.endpoint = endpoint
        info = self._info()
        if info is None:
            return self.status()
        self.readable = True
        checker = peer_checker or verify_local_daemon
        self.peer_checker = checker
        try:
            local, reason = checker(endpoint)
        except Exception as exc:  # fail closed on any verifier defect
            local, reason = False, f"peer verifier failed: {exc}"
        self.peer_reason = reason
        if not local:
            self.metadata_only = True
            self.errors.append(
                "Docker daemon locality could not be verified; running in "
                f"metadata-only mode: {reason}"
            )
            return self.status()
        self.verified = True
        return self.status()

    def event_generation(self, *, peer_reason=None) -> str | None:
        """Docker's info ID survives restarts; its verified process does not."""
        match = re.fullmatch(
            r"verified native local dockerd process (\d+)",
            peer_reason or self.peer_reason,
        )
        if not self.verified or not match:
            return None
        pid = match[1]
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            if not boot or fields[0] in {"Z", "X"}:
                return None
            return f"{self.endpoint}|{self.daemon_id}|{boot}|{pid}|{int(fields[19])}"
        except (OSError, IndexError, ValueError):
            return None

    def _allowed_endpoints(self) -> set[str]:
        result = set()
        for item in self.cfg["docker"]["allowed_endpoints"]:
            path = item[len("unix://") :]
            result.add("unix://" + _resolve_endpoint_path(path))
        return result

    def docker_env(self) -> dict:
        """Environment pinned to the endpoint verified for this run."""
        if not self.endpoint:
            raise DockerError("Docker endpoint is not known")
        env = os.environ.copy()
        for key in (
            "DOCKER_CONTEXT",
            "DOCKER_TLS",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "DOCKER_API_VERSION",
        ):
            env.pop(key, None)
        env["DOCKER_HOST"] = self.endpoint
        return env

    # Kept for callers that explicitly mean a mutating command.
    def mutation_env(self) -> dict:
        if not self.verified:
            raise DockerError("Docker endpoint is not verified")
        return self.docker_env()

    def call(self, args, timeout: int = 60, mutating: bool = False):
        env = self.mutation_env() if mutating else self.docker_env()
        return self.runner(list(args), timeout=timeout, env=env)

    def _info(self) -> dict | None:
        proc = self.call(["docker", "info", "--format", "{{json .}}"], timeout=60)
        if proc.returncode != 0:
            self.errors.append(f"docker info failed: {failure(proc)}")
            return None
        try:
            raw = json.loads(proc.stdout)
        except ValueError as exc:
            self.errors.append(f"docker info returned malformed JSON: {exc}")
            return None
        if not isinstance(raw, dict):
            self.errors.append("docker info returned a non-object")
            return None
        root = raw.get("DockerRootDir")
        if not isinstance(root, str):
            self.errors.append("docker info returned an invalid DockerRootDir")
            return None
        root = root.strip()
        if not root.startswith("/") or any(char in root for char in "\0\r\n"):
            self.errors.append("docker info returned an invalid DockerRootDir")
            return None
        daemon_id = raw.get("ID")
        if not isinstance(daemon_id, str) or not SAFE_DAEMON_ID.match(daemon_id):
            self.errors.append("docker info returned no usable daemon identity")
            return None
        name = raw.get("Name")
        if not isinstance(name, str) or any(char in name for char in "\0\r\n"):
            self.errors.append("docker info returned an invalid daemon name")
            return None
        version = raw.get("ServerVersion")
        self.root_dir = root
        self.daemon_id = daemon_id
        self.daemon_name = name
        self.server_version = version if isinstance(version, str) else None
        return raw

    def assert_daemon_identity(self) -> dict:
        """Re-read daemon info and prove it is still the verified daemon."""
        if not self.verified or not self.endpoint:
            raise DockerError("Docker daemon is not verified for destructive work")
        previous = (self.daemon_id, self.daemon_name, self.root_dir)
        info = self._info()
        if info is None:
            raise DockerError("could not re-read Docker daemon identity")
        current = (info.get("ID"), info.get("Name"), info.get("DockerRootDir"))
        if previous != current:
            # Never let a failed revalidation silently rebind the session to a
            # different daemon; restore the verified identity before refusing.
            self.daemon_id, self.daemon_name, self.root_dir = previous
            raise DockerError(
                "Docker daemon identity changed since verification; refusing to mutate"
            )
        checker = self.peer_checker or verify_local_daemon
        try:
            local, reason = checker(self.endpoint)
        except Exception as exc:  # fail closed on any verifier defect
            local, reason = False, f"peer verifier failed: {exc}"
        if not local:
            self.peer_reason = reason
            raise DockerError(
                "Docker socket locality could not be re-verified before mutation: "
                f"{reason}"
            )
        if (
            reason != self.peer_reason
            and self.event_generation(peer_reason=reason) != self.event_generation()
        ):
            raise DockerError("Docker daemon process changed since verification")
        return info

    def _endpoint(self) -> str:
        docker_host = os.environ.get("DOCKER_HOST")
        docker_context = os.environ.get("DOCKER_CONTEXT")
        if docker_host and docker_context:
            raise DockerError(
                "both DOCKER_HOST and DOCKER_CONTEXT are set; refusing ambiguity"
            )
        if docker_host:
            endpoint = docker_host
        else:
            args = [
                "docker",
                "context",
                "inspect",
                "--format",
                '{{(index .Endpoints "docker").Host}}',
            ]
            if docker_context:
                args.append(docker_context)
            proc = self.runner(args)
            if proc.returncode != 0:
                raise DockerError(
                    f"could not verify Docker context endpoint: {failure(proc)}"
                )
            endpoint = (proc.stdout.strip().splitlines() or [""])[-1].strip()
        if not endpoint.startswith("unix:///"):
            raise DockerError(
                f"refusing non-local Docker endpoint: {endpoint or '<empty>'}"
            )
        if any(char in endpoint for char in "\0\r\n?#"):
            raise DockerError("Docker endpoint contains unsafe characters")
        return "unix://" + _resolve_endpoint_path(endpoint[len("unix://") :])

    def status(self) -> dict:
        return {
            "verified": self.verified,
            "readable": self.readable,
            "metadata_only": self.metadata_only,
            "endpoint": self.endpoint,
            "root_dir": self.root_dir,
            "daemon_id": self.daemon_id,
            "daemon_name": self.daemon_name,
            "server_version": self.server_version,
            "peer_verification": self.peer_reason,
            "errors": list(self.errors),
        }


def _json_inspect(session: DockerSession, kind: str, ids: list[str]) -> list[dict]:
    records = []
    for offset in range(0, len(ids), 100):
        chunk = ids[offset : offset + 100]
        proc = session.call(["docker", kind, "inspect", *chunk], timeout=120)
        if proc.returncode != 0:
            raise DockerError(f"docker {kind} inspect failed: {failure(proc)}")
        try:
            values = json.loads(proc.stdout)
        except ValueError as exc:
            raise DockerError(f"docker {kind} inspect returned malformed JSON: {exc}")
        if not isinstance(values, list) or len(values) != len(chunk):
            raise DockerError(
                f"docker {kind} inspect returned {len(values) if isinstance(values, list) else 0} "
                f"of {len(chunk)} requested records"
            )
        for requested, value in zip(chunk, values):
            if not isinstance(value, dict):
                raise DockerError(f"docker {kind} inspect returned a non-object")
            identity = value.get("Id") or value.get("Name") or value.get("ID")
            if not isinstance(identity, str) or identity != requested:
                raise DockerError(
                    f"docker {kind} inspect returned an unexpected identity for {requested}"
                )
            records.append(value)
    return records


def _ids(session: DockerSession, args: list[str]) -> list[str]:
    proc = session.call(args, timeout=120)
    if proc.returncode != 0:
        raise DockerError(f"{' '.join(args)} failed: {failure(proc)}")
    return sorted({line.strip() for line in proc.stdout.splitlines() if line.strip()})


def _labels(raw) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise DockerError("Docker labels are not an object")
    result = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise DockerError("Docker label keys and values must be strings")
        result[key] = value
    return result


def instance_token(kind: str, raw: dict) -> str | None:
    """Fingerprint the live Docker object instance, not only its content ID.

    A Docker image ID is a content digest: deleting and re-pulling the same
    image yields the same ID. The image config creation time plus the daemon's
    local last-tag time distinguish that recreated instance. Containers and
    networks already have random immutable IDs; their creation time is added as
    a defensive check. Missing data returns ``None`` and protects the resource.
    """
    created = raw.get("CreatedAt") if kind == "volume" else raw.get("Created")
    if not isinstance(created, str) or not created.strip():
        return None
    if any(char in created for char in "\0\r\n"):
        return None
    if kind == "volume":
        metadata = {
            key: raw.get(key)
            for key in ("Labels", "Driver", "Options", "Scope", "Mountpoint")
        }
        digest = hashlib.sha256(
            json.dumps(metadata, sort_keys=True).encode()
        ).hexdigest()
        return f"volume:{created}|{digest}"
    if kind == "image":
        metadata = raw.get("Metadata")
        last_tag = metadata.get("LastTagTime") if isinstance(metadata, dict) else None
        if last_tag is not None and (
            not isinstance(last_tag, str) or any(char in last_tag for char in "\0\r\n")
        ):
            return None
        return f"image:{created}|{last_tag or ''}"
    return f"{kind}:{created}"


def _verify_instance_token(
    kind: str, record, live_token: str | None, allow_legacy_repair: bool = False
) -> str | None:
    """Return an error when a record cannot prove the live instance identity."""
    if record.instance_token is None:
        if kind in {"image", "volume"} and not allow_legacy_repair:
            return f"{kind} record predates instance identity; re-adopt it explicitly"
        # Containers and networks have random immutable IDs, so a legacy record
        # without a creation token is still bound to one exact resource. An
        # explicit re-adoption may also repair a legacy image record.
        return None
    if live_token is None:
        return "live Docker instance identity is unavailable"
    if record.instance_token != live_token:
        return "record belongs to a different Docker instance; re-adopt it"
    return None


@dataclass
class Ownership:
    owned: bool = False
    source: str | None = None
    task_id: str | None = None
    role: str | None = None
    disposable: bool = False
    malformed: bool = False
    conflict: bool = False
    released: bool = False
    released_at: str | None = None
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "owned": self.owned,
            "source": self.source,
            "task_id": self.task_id,
            "role": self.role,
            "disposable": self.disposable,
            "malformed": self.malformed,
            "conflict": self.conflict,
            "released": self.released,
            "released_at": self.released_at,
            "reason": self.reason,
        }


def _label_ownership(kind: str, labels: dict[str, str], cfg: dict) -> Ownership:
    prefix = cfg["ownership"]["label_prefix"]
    managed = labels.get(f"{prefix}.managed")
    if managed is None:
        return Ownership(reason="unowned: no management label")
    if managed != "true":
        return Ownership(malformed=True, reason="malformed managed label")
    required = {
        "owner": labels.get(f"{prefix}.owner"),
        "resource": labels.get(f"{prefix}.resource"),
        "task": labels.get(f"{prefix}.task-id"),
        "disposable": labels.get(f"{prefix}.disposable"),
    }
    if any(value is None for value in required.values()):
        return Ownership(malformed=True, reason="incomplete ownership labels")
    if required["owner"] != cfg["ownership"]["owner"]:
        return Ownership(malformed=True, reason="ownership label owner does not match")
    if required["resource"] != kind:
        return Ownership(
            malformed=True, reason="ownership label resource kind does not match"
        )
    if required["disposable"] not in {"true", "false"}:
        return Ownership(
            malformed=True, reason="disposable label must be true or false"
        )
    role = labels.get(f"{prefix}.role")
    if role is not None:
        if len(role) > 128 or any(char in role for char in "\0\r\n"):
            return Ownership(malformed=True, reason="invalid ownership role label")
    return Ownership(
        owned=True,
        source="labels",
        task_id=required["task"],
        role=role,
        disposable=required["disposable"] == "true",
        reason="verified ownership labels",
    )


def _label_role_matches(label_role: str | None, record_role: str | None) -> bool:
    """An absent label role is neutral; a present role must match the record."""
    label = (label_role or "").strip()
    record = (record_role or "").strip()
    return not label or label == record


def resolve_ownership(
    kind: str,
    resource_id: str,
    labels: dict[str, str],
    cfg: dict,
    registry: Registry,
    daemon_id: str | None = None,
    require_daemon_binding: bool = True,
    live_instance_token: str | None = None,
    allow_legacy_instance_repair: bool = False,
) -> Ownership:
    if registry.load_failed:
        return Ownership(
            malformed=True,
            reason="ownership registry is unavailable or corrupt; deletion blocked",
        )
    release = registry.active_release(kind, resource_id)
    if release is not None:
        # An active release is explicit, resource-specific authorization for
        # cleanup. It never applies to the conversation, worktree or any other
        # resource. The prior record supplies the task, role, disposability and
        # daemon binding; without them the release is untrusted and report-only.
        try:
            prior = OwnershipRecord.from_dict(release.previous)
        except (TypeError, ValueError) as exc:
            return Ownership(
                malformed=True,
                released=True,
                reason=(
                    f"active ownership release {release.release_id} has no valid "
                    f"prior record; cleanup blocked: {exc}"
                ),
            )
        if (
            prior.kind != kind
            or prior.id != resource_id
            or prior.task_id != release.task_id
        ):
            return Ownership(
                malformed=True,
                released=True,
                reason=(
                    f"active ownership release {release.release_id} does not match "
                    "this resource; cleanup blocked"
                ),
            )
        if prior.owner != cfg["ownership"]["owner"]:
            return Ownership(
                conflict=True,
                released=True,
                reason="released record owner does not match configuration",
            )
        if not prior.daemon_id:
            return Ownership(
                malformed=True,
                released=True,
                reason=(
                    f"active ownership release {release.release_id} has no Docker "
                    "daemon binding; cleanup blocked until re-adopted"
                ),
            )
        if not daemon_id:
            return Ownership(
                malformed=True,
                released=True,
                reason="cannot verify the release's Docker daemon binding",
            )
        if prior.daemon_id != daemon_id:
            return Ownership(
                conflict=True,
                released=True,
                reason="released record was adopted from a different Docker daemon",
            )
        token_error = _verify_instance_token(kind, prior, live_instance_token)
        if token_error:
            return Ownership(
                malformed=True,
                released=True,
                reason=f"active release cannot be verified: {token_error}",
            )
        by_label = _label_ownership(kind, labels, cfg)
        if by_label.owned and (
            by_label.task_id != prior.task_id
            or not _label_role_matches(by_label.role, prior.role)
            or bool(by_label.disposable) != bool(prior.disposable)
        ):
            return Ownership(
                conflict=True,
                released=True,
                reason="ownership labels disagree with the active release",
            )
        if by_label.malformed:
            return by_label
        return Ownership(
            owned=True,
            released=True,
            source="release",
            task_id=prior.task_id,
            role=prior.role,
            disposable=prior.disposable,
            released_at=release.released_at,
            reason=(f"explicitly released by {release.released_by}: {release.reason}"),
        )
    by_label = _label_ownership(kind, labels, cfg)
    record = registry.get(kind, resource_id)
    if record is not None:
        if record.kind != kind or record.id != resource_id:
            return Ownership(malformed=True, reason="registry identity mismatch")
        if record.owner != cfg["ownership"]["owner"]:
            return Ownership(
                conflict=True, reason="registry owner does not match configuration"
            )
        if not record.daemon_id:
            if require_daemon_binding:
                return Ownership(
                    malformed=True,
                    reason=(
                        "registry record has no Docker daemon binding; release and "
                        "re-adopt it explicitly"
                    ),
                )
        elif not daemon_id:
            return Ownership(
                malformed=True, reason="cannot verify registry daemon binding"
            )
        elif record.daemon_id != daemon_id:
            return Ownership(
                conflict=True,
                reason="registry record was adopted from a different Docker daemon",
            )
        token_error = _verify_instance_token(
            kind,
            record,
            live_instance_token,
            allow_legacy_repair=allow_legacy_instance_repair,
        )
        if token_error:
            return Ownership(
                malformed=True,
                reason=f"registry record cannot be verified: {token_error}",
            )
        if by_label.owned:
            if (
                by_label.task_id != record.task_id
                or not _label_role_matches(by_label.role, record.role)
                or bool(by_label.disposable) != bool(record.disposable)
            ):
                return Ownership(
                    conflict=True,
                    reason="ownership labels and registry record disagree",
                )
        if by_label.malformed:
            return by_label
        return Ownership(
            owned=True,
            source="registry",
            task_id=record.task_id,
            role=record.role,
            disposable=record.disposable,
            reason="verified registry adoption",
        )
    return by_label


@dataclass
class Container:
    id: str
    name: str
    created: str
    running: bool
    status: str
    finished_at: str | None
    image_id: str
    labels: dict[str, str]
    mounts: list
    ownership: Ownership | None = None
    stopped_hours: float | None = None
    instance_token: str | None = None
    started_at: str | None = None
    restart_policy: str | None = None
    size_bytes: int | None = None
    auto_remove: bool = False
    named_volume_mounts: set[str] = field(default_factory=set)
    # Names and ids. Docker lists only running containers on the network itself.
    networks: set[str] = field(default_factory=set)

    def mounts_complete(self) -> bool:
        """False when any mount cannot be mapped to a volume name or path."""
        for mount in self.mounts:
            if not isinstance(mount, dict):
                return False
            kind = mount.get("Type")
            if kind == "volume":
                if not isinstance(mount.get("Name"), str) or not mount["Name"]:
                    return False
            elif kind == "bind":
                if not str(mount.get("Source") or "").startswith("/"):
                    return False
            elif not isinstance(kind, str) or not kind:
                return False
        return True

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "created": self.created,
            "running": self.running,
            "status": self.status,
            "finished_at": self.finished_at,
            "started_at": self.started_at,
            "restart_policy": self.restart_policy,
            "size_bytes": self.size_bytes,
            "image_id": self.image_id,
            "labels": self.labels,
            "mounts": self.mounts,
            "ownership": self.ownership.to_dict() if self.ownership else None,
            "stopped_hours": self.stopped_hours,
            "instance_token": self.instance_token,
        }


@dataclass
class Network:
    id: str
    name: str
    driver: str
    created: str
    labels: dict[str, str]
    attached: list
    ownership: Ownership | None = None
    age_hours: float | None = None
    instance_token: str | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "driver": self.driver,
            "created": self.created,
            "labels": self.labels,
            "attached": self.attached,
            "ownership": self.ownership.to_dict() if self.ownership else None,
            "age_hours": self.age_hours,
            "instance_token": self.instance_token,
        }


@dataclass
class Image:
    id: str
    tags: list
    created: str
    size_bytes: int | None
    labels: dict[str, str]
    ownership: Ownership | None = None
    age_hours: float | None = None
    container_references: list = field(default_factory=list)
    instance_token: str | None = None
    last_tag_time: str | None = None
    repo_digests: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tags": self.tags,
            "created": self.created,
            "last_tag_time": self.last_tag_time,
            "repo_digests": self.repo_digests,
            "size_bytes": self.size_bytes,
            "labels": self.labels,
            "ownership": self.ownership.to_dict() if self.ownership else None,
            "age_hours": self.age_hours,
            "container_references": self.container_references,
            "instance_token": self.instance_token,
        }


@dataclass
class Volume:
    name: str
    driver: str
    created: str | None
    labels: dict[str, str]
    attached: list
    anonymous: bool
    ownership: Ownership | None = None
    age_hours: float | None = None
    size_bytes: int | None = None
    size_reason: str = "not measured: Docker disk usage was not available"
    instance_token: str | None = None
    driver_options: dict | None = None
    scope: str | None = None
    mountpoint: str | None = None
    uncertain_bind_references: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "driver": self.driver,
            "created": self.created,
            "age_hours": self.age_hours,
            "labels": self.labels,
            "attached": self.attached,
            "anonymous": self.anonymous,
            "unused": not self.attached,
            "ownership": self.ownership.to_dict() if self.ownership else None,
            "size_bytes": self.size_bytes,
            "size_reason": None if self.size_bytes is not None else self.size_reason,
            "instance_token": self.instance_token,
        }


@dataclass
class Inventory:
    ok: bool = False
    error: str | None = None
    containers: list = field(default_factory=list)
    networks: list = field(default_factory=list)
    images: list = field(default_factory=list)
    volumes: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "error": self.error,
            "containers": [item.to_dict() for item in self.containers],
            "networks": [item.to_dict() for item in self.networks],
            "images": [item.to_dict() for item in self.images],
            "volumes": [item.to_dict() for item in self.volumes],
            "warnings": self.warnings,
        }


def inspect_containers(
    session: DockerSession, registry: Registry, cfg: dict
) -> list[Container]:
    ids = _ids(
        session,
        ["docker", "ps", "-aq", "--no-trunc"],
    )
    result = []
    now = utcnow()
    for raw in _json_inspect(session, "container", ids) if ids else []:
        state = raw.get("State") or {}
        config_raw = raw.get("Config") or {}
        if not isinstance(state, dict) or not isinstance(config_raw, dict):
            raise DockerError(
                "docker container inspect returned malformed State/Config"
            )
        running = state.get("Running")
        if type(running) is not bool:
            raise DockerError("docker container inspect returned malformed Running")
        labels = _labels(config_raw.get("Labels"))
        finished = state.get("FinishedAt")
        item = Container(
            id=raw["Id"],
            name=str(raw.get("Name") or "").lstrip("/"),
            created=str(raw.get("Created") or ""),
            running=running,
            status=str(state.get("Status") or ""),
            finished_at=finished,
            image_id=str(raw.get("Image") or ""),
            labels=labels,
            mounts=raw.get("Mounts") if isinstance(raw.get("Mounts"), list) else [None],
        )
        if not running and finished:
            item.stopped_hours = age_hours(finished, now)
        item.instance_token = instance_token("container", raw)
        joined = (raw.get("NetworkSettings") or {}).get("Networks") or {}
        item.networks = set(joined) | {
            value["NetworkID"]
            for value in joined.values()
            if isinstance(value, dict) and value.get("NetworkID")
        }
        started = state.get("StartedAt")
        item.started_at = started if isinstance(started, str) else None
        host_config = raw.get("HostConfig") or {}
        restart = (
            host_config.get("RestartPolicy") if isinstance(host_config, dict) else None
        )
        # Missing AutoRemove is ambiguous for running containers: stopping
        # may implicitly delete data before the volume stage.
        item.auto_remove = (
            not isinstance(host_config, dict)
            or host_config.get("AutoRemove") is not False
        )
        if isinstance(host_config, dict):
            # Docker preserves named -v sources in Binds and --mount sources
            # in Mounts. VolumesFrom never proves this container created data.
            for bind in host_config.get("Binds") or []:
                if isinstance(bind, str) and ":" in bind:
                    item.named_volume_mounts.add(bind.split(":", 1)[0])
            for mount in host_config.get("Mounts") or []:
                if isinstance(mount, dict) and isinstance(mount.get("Source"), str):
                    item.named_volume_mounts.add(mount["Source"])
            if host_config.get("VolumesFrom"):
                item.named_volume_mounts.update(
                    mount["Name"]
                    for mount in item.mounts
                    if isinstance(mount, dict) and isinstance(mount.get("Name"), str)
                )
        if isinstance(restart, dict):
            name = restart.get("Name")
            item.restart_policy = name if isinstance(name, str) else None
        size_rw = raw.get("SizeRw")
        if type(size_rw) is int and size_rw >= 0:
            item.size_bytes = size_rw
        item.ownership = resolve_ownership(
            "container",
            item.id,
            labels,
            cfg,
            registry,
            session.daemon_id,
            live_instance_token=item.instance_token,
        )
        result.append(item)
    return result


def inspect_networks(
    session: DockerSession, registry: Registry, cfg: dict
) -> list[Network]:
    ids = _ids(session, ["docker", "network", "ls", "-q", "--no-trunc"])
    result = []
    for raw in _json_inspect(session, "network", ids) if ids else []:
        labels = _labels(raw.get("Labels"))
        attached = sorted((raw.get("Containers") or {}).keys())
        item = Network(
            id=raw["Id"],
            name=str(raw.get("Name") or ""),
            driver=str(raw.get("Driver") or ""),
            created=str(raw.get("Created") or ""),
            labels=labels,
            attached=attached,
        )
        item.age_hours = age_hours(item.created)
        item.instance_token = instance_token("network", raw)
        item.ownership = resolve_ownership(
            "network",
            item.id,
            labels,
            cfg,
            registry,
            session.daemon_id,
            live_instance_token=item.instance_token,
        )
        result.append(item)
    return result


def inspect_images(
    session: DockerSession, registry: Registry, cfg: dict, containers: list[Container]
) -> list[Image]:
    ids = _ids(session, ["docker", "image", "ls", "-aq", "--no-trunc"])
    used = {}
    for container in containers:
        used.setdefault(container.image_id, []).append(container.id)
    result = []
    for raw in _json_inspect(session, "image", ids) if ids else []:
        config_raw = raw.get("Config") or {}
        if not isinstance(config_raw, dict):
            raise DockerError("docker image inspect returned malformed Config")
        labels = _labels(config_raw.get("Labels"))
        metadata = raw.get("Metadata")
        last_tag = metadata.get("LastTagTime") if isinstance(metadata, dict) else None
        size = raw.get("Size")
        item = Image(
            id=raw["Id"],
            tags=sorted(raw.get("RepoTags") or []),
            created=str(raw.get("Created") or ""),
            size_bytes=size if type(size) is int and size >= 0 else None,
            labels=labels,
            container_references=list(used.get(raw["Id"], [])),
            last_tag_time=last_tag if isinstance(last_tag, str) and last_tag else None,
            repo_digests=[
                digest
                for digest in (raw.get("RepoDigests") or [])
                if isinstance(digest, str)
                and re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", digest)
            ],
        )
        # BuildKit may preserve the base image's config Created timestamp even
        # when the image was just built. The daemon's LastTagTime is the more
        # recent freshness signal and must reset retention conservatively.
        ages = [
            value
            for value in (
                age_hours(item.created),
                age_hours(item.last_tag_time),
            )
            if value is not None
        ]
        item.age_hours = min(ages) if ages else None
        item.instance_token = instance_token("image", raw)
        item.ownership = resolve_ownership(
            "image",
            item.id,
            labels,
            cfg,
            registry,
            session.daemon_id,
            live_instance_token=item.instance_token,
        )
        result.append(item)
    return result


def attach_references(volumes: list[Volume], containers: list[Container]) -> None:
    """Record every container, running or not, that references each volume."""
    by_name: dict[str, set[str]] = {}
    bind_sources: list[tuple[Path | None, str]] = []
    for container in containers:
        for name in container.named_volume_mounts:
            by_name.setdefault(name, set()).add(container.id)
        for mount in container.mounts:
            if not isinstance(mount, dict):
                continue
            name = mount.get("Name") or mount.get("Source")
            if isinstance(name, str):
                by_name.setdefault(name, set()).add(container.id)
            source = mount.get("Source")
            if mount.get("Type") == "bind":
                try:
                    resolved = canonical_path(source)
                except (OSError, RuntimeError, TypeError, ValueError):
                    resolved = None
                bind_sources.append((resolved, container.id))
    for volume in volumes:
        attached = set(by_name.get(volume.name, set()))
        volume.uncertain_bind_references = False
        if bind_sources:
            try:
                root = canonical_path(volume.mountpoint)
            except (OSError, RuntimeError, TypeError, ValueError):
                root = None
            for source, container_id in bind_sources:
                try:
                    if source is None or root is None:
                        raise ValueError("bind path could not be resolved")
                    overlaps = paths_overlap(root, source)
                except (OSError, ValueError):
                    volume.uncertain_bind_references = True
                    overlaps = True
                if overlaps:
                    attached.add(container_id)
        volume.attached = sorted(attached)


def inspect_volumes(
    session: DockerSession, registry: Registry, cfg: dict, containers: list[Container]
) -> list[Volume]:
    names = _ids(session, ["docker", "volume", "ls", "-q"])
    result = []
    for raw in _json_inspect(session, "volume", names) if names else []:
        name = raw.get("Name")
        if not isinstance(name, str) or not name:
            raise DockerError("docker volume inspect returned malformed Name")
        labels = _labels(raw.get("Labels"))
        item = Volume(
            name=name,
            driver=str(raw.get("Driver") or ""),
            created=raw.get("CreatedAt"),
            labels=labels,
            attached=[],
            anonymous=labels.get(ANONYMOUS_VOLUME_LABEL) is not None,
            driver_options=raw.get("Options"),
            scope=raw.get("Scope") if isinstance(raw.get("Scope"), str) else None,
            mountpoint=(
                raw.get("Mountpoint")
                if isinstance(raw.get("Mountpoint"), str)
                else None
            ),
        )
        item.age_hours = age_hours(item.created)
        item.instance_token = instance_token("volume", raw)
        item.ownership = resolve_ownership(
            "volume",
            name,
            labels,
            cfg,
            registry,
            session.daemon_id,
            live_instance_token=item.instance_token,
        )
        result.append(item)
    attach_references(result, containers)
    return result


def anonymous_volume_problems(volume: Volume) -> list[str]:
    """Why Docker's own metadata does not prove a plain anonymous volume.

    The generated-looking name alone proves nothing: the daemon's label, the
    name, the driver, the options, the scope and the mountpoint must all agree.
    """
    if not volume.anonymous:
        if GENERATED_VOLUME_NAME.match(volume.name):
            return [
                "volume has a generated-looking name but lacks Docker's "
                "anonymous-volume label"
            ]
        return ["named volume; anonymous volume cleanup never applies"]
    problems = []
    if not GENERATED_VOLUME_NAME.match(volume.name):
        problems.append(
            "volume carries Docker's anonymous label but has an explicit name"
        )
    if volume.driver != "local":
        problems.append(f"volume uses non-local or unknown driver {volume.driver!r}")
    if volume.driver_options not in (None, {}):
        problems.append(
            "volume uses custom driver options; backing storage is unverified"
        )
    if volume.scope != "local":
        problems.append(f"volume scope {volume.scope!r} is not local")
    if not volume.mountpoint or not volume.mountpoint.endswith(
        f"/volumes/{volume.name}/_data"
    ):
        problems.append("volume mountpoint is missing or unexpected")
    if volume.instance_token is None:
        problems.append("volume instance identity is unavailable")
    return problems


def parse_docker_size(value) -> int | None:
    """Parse Docker's decimal human sizes such as ``164.3MB``."""
    match = re.fullmatch(
        r"\s*([0-9]+(?:\.[0-9]+)?)\s*([kKMGTP]?)(i?)B\s*", str(value or "")
    )
    if not match:
        return None
    number, unit, binary = match.groups()
    power = " KMGTP".index(unit.upper()) if unit else 0
    return int(float(number) * (1024 if binary else 1000) ** power)


def disk_usage(session: DockerSession) -> dict:
    """Informational sizes as Docker reports them; never deletion evidence."""
    result = {
        "ok": False,
        "error": None,
        "volumes": {},
        "build_cache_bytes": None,
        "build_cache_reclaimable": None,
        "image_unique_bytes": {},
    }
    if not session.readable:
        result["error"] = "Docker endpoint is not readable"
        return result
    proc = session.call(
        ["docker", "system", "df", "-v", "--format", "{{json .}}"], timeout=300
    )
    if proc.returncode != 0:
        result["error"] = f"docker system df failed: {failure(proc)}"
        return result
    try:
        raw = json.loads(proc.stdout)
        volumes = raw.get("Volumes") or []
        cache = raw.get("BuildCache")
        if not isinstance(cache, list):
            raise ValueError("BuildCache is not an array")
        for image in raw.get("Images") or []:
            identity = image.get("ID")
            unique = parse_docker_size(image.get("UniqueSize"))
            if isinstance(identity, str) and unique is not None:
                result["image_unique_bytes"][identity.removeprefix("sha256:")] = unique
        result["build_cache_reclaimable"] = bool(
            any(
                str(item.get("InUse")).lower() == "false"
                and str(item.get("Shared")).lower() == "false"
                and (parse_docker_size(item.get("Size")) or 0) > 0
                for item in cache
            )
        )
        for item in volumes:
            size = parse_docker_size(item.get("Size"))
            if size is not None and isinstance(item.get("Name"), str):
                result["volumes"][item["Name"]] = size
        result["build_cache_bytes"] = sum(
            parse_docker_size(item.get("Size")) or 0
            for item in cache
            if str(item.get("Shared")).lower() != "true"
        )
    except (ValueError, AttributeError, TypeError) as exc:
        result["error"] = f"docker system df returned malformed data: {exc}"
        return result
    result["ok"] = True
    return result


def recent_events(session: DockerSession, since, *, until=None) -> dict:
    """Read the daemon's buffered events since ``since`` without following.

    ``volume_activity`` maps volume names to their latest use. It exposes a
    volume that was mounted and released between two maintenance sweeps.
    """
    result = {
        "ok": True,
        "error": None,
        "lines": [],
        "volume_activity": {},
        "possibly_truncated": False,
    }
    if since is None:
        return result
    # One second of overlap: the CLI filter has whole-second granularity.
    start = int(since.timestamp()) - 1
    # Keep fractional seconds so Docker includes events from the current second.
    end = (until or utcnow()).isoformat()
    proc = session.call(
        [
            "docker",
            "events",
            "--since",
            str(start),
            "--until",
            end,
            "--format",
            "{{json .}}",
        ],
        timeout=60,
    )
    if proc.returncode != 0:
        result.update(ok=False, error=f"docker events failed: {failure(proc)}")
        return result
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    result["lines"] = lines
    result["possibly_truncated"] = len(lines) >= DOCKER_EVENT_BUFFER
    for line in lines:
        try:
            event = json.loads(line)
            kind = event.get("Type")
            if (
                not isinstance(kind, str)
                or type(event.get("timeNano")) is not int
                or not 0 < event["timeNano"] <= 2**63 - 1
            ):
                raise ValueError("event lacks type or time")
            action = event.get("Action")
            name = (event.get("Actor") or {}).get("ID")
            nanos = event.get("timeNano")
            if kind != "volume" or action not in {"create", "mount", "unmount"}:
                continue
            if not isinstance(name, str) or type(nanos) is not int:
                raise ValueError("volume event lacks identity or time")
        except (ValueError, AttributeError) as exc:
            result.update(ok=False, error=f"docker events are malformed: {exc}")
            return result
        seconds = nanos / 1e9
        previous = result["volume_activity"].get(name, 0.0)
        result["volume_activity"][name] = max(previous, seconds)
    return result


def _vanished(exc: Exception) -> bool:
    return "no such" in str(exc).lower()


def inventory(session: DockerSession, registry: Registry, cfg: dict) -> Inventory:
    """Read a complete inventory, retrying when a resource vanishes mid-read.

    Test containers come and go between ``ls`` and ``inspect``. A retry starts
    from scratch; a partial result is never returned.
    """
    result = Inventory(ok=False, error="Docker inventory was not attempted")
    for _attempt in range(INVENTORY_ATTEMPTS):
        result = _inventory_once(session, registry, cfg)
        if result.ok or not _vanished(result.error or ""):
            break
    return result


def _inventory_once(session: DockerSession, registry: Registry, cfg: dict) -> Inventory:
    if not session.readable:
        return Inventory(
            ok=False,
            error="; ".join(session.errors) or "Docker endpoint is not readable",
        )
    try:
        containers = inspect_containers(session, registry, cfg)
        networks = inspect_networks(session, registry, cfg)
        images = inspect_images(session, registry, cfg, containers)
        volumes = inspect_volumes(session, registry, cfg, containers)
    except DockerError as exc:
        return Inventory(ok=False, error=str(exc))
    return Inventory(
        ok=True,
        containers=containers,
        networks=networks,
        images=images,
        volumes=volumes,
    )


def recheck_container(
    session: DockerSession, registry: Registry, cfg: dict, identity: str
) -> Container:
    values = inspect_containers(session, registry, cfg)
    for item in values:
        if item.id == identity:
            return item
    raise DockerError(f"container {identity} disappeared after inventory")


def recheck_network(
    session: DockerSession, registry: Registry, cfg: dict, identity: str
) -> Network:
    values = inspect_networks(session, registry, cfg)
    for item in values:
        if item.id == identity:
            return item
    raise DockerError(f"network {identity} disappeared after inventory")


def recheck_image(
    session: DockerSession, registry: Registry, cfg: dict, identity: str
) -> tuple[Image, list[Container]]:
    containers = inspect_containers(session, registry, cfg)
    values = inspect_images(session, registry, cfg, containers)
    for item in values:
        if item.id == identity:
            return item, containers
    raise DockerError(f"image {identity} disappeared after inventory")


def recheck_volume(
    session: DockerSession, registry: Registry, cfg: dict, name: str
) -> Volume:
    containers = inspect_containers(session, registry, cfg)
    values = inspect_volumes(session, registry, cfg, containers)
    for item in values:
        if item.name == name:
            return item
    raise DockerError(f"volume {name} disappeared after inventory")


def recheck_unreferenced_volume(
    session: DockerSession,
    registry: Registry,
    cfg: dict,
    name: str,
    before_references=None,
) -> tuple[Volume | None, list[Container]]:
    """Freshly read one volume and then, last of all, every container.

    Containers are read last so that the reference check is the final evidence
    before removal. ``before_references`` runs slower checks ahead of it.
    """
    for attempt in range(INVENTORY_ATTEMPTS):
        try:
            volume = next(
                (
                    item
                    for item in inspect_volumes(session, registry, cfg, [])
                    if item.name == name
                ),
                None,
            )
            if volume is None:
                return None, []
            if before_references is not None:
                before_references(volume)
            containers = inspect_containers(session, registry, cfg)
            attach_references([volume], containers)
            return volume, containers
        except DockerError as exc:
            if not _vanished(exc) or attempt == INVENTORY_ATTEMPTS - 1:
                raise
    raise DockerError(f"volume {name} could not be re-inspected")


def label_protection(labels: dict, cfg: dict) -> str | None:
    """Why a resource's own labels forbid removing it."""
    prefix = cfg["ownership"]["label_prefix"]
    for protection in ("pinned", "shared", "survive-completion"):
        if labels.get(f"{prefix}.{protection}") not in (None, "false"):
            return f"resource protected by {protection} label"
    if labels.get(f"{prefix}.disposable") not in (None, "true"):
        return "explicit disposable label protects this resource"
    role = labels.get(f"{prefix}.role")
    if role is not None and role.strip().lower() in PROTECTED_ROLES:
        return f"protected resource role: {role}"
    return None


def protected_reasons(
    kind: str,
    item,
    cfg: dict,
    snapshot,
    now=None,
) -> tuple[bool, list[str]]:
    from .inventory import exclusion_match

    identity = item.name if kind == "volume" else item.id
    exclusion = exclusion_match(kind, identity, getattr(item, "name", None), cfg)
    if exclusion:
        return True, [exclusion]
    for tag in getattr(item, "tags", ()):
        exclusion = exclusion_match(kind, item.id, tag, cfg)
        if exclusion:
            return True, [exclusion]
    ownership = item.ownership
    reasons = []
    if ownership is None or not ownership.owned:
        reasons.append(
            ownership.reason if ownership else "ownership could not be determined"
        )
        return True, reasons
    if ownership.malformed:
        reasons.append(ownership.reason or "malformed ownership")
        return True, reasons
    if ownership.conflict:
        reasons.append(ownership.reason or "conflicting ownership")
        return True, reasons
    if not ownership.task_id:
        reasons.append("owned resource has no task reference")
        return True, reasons
    protection = label_protection(item.labels or {}, cfg)
    if protection:
        return True, [protection]
    if not ownership.disposable:
        reasons.append("ownership record is not marked disposable")
        return True, reasons
    if ownership.role and ownership.role.strip().lower() in PROTECTED_ROLES:
        reasons.append(f"protected resource role: {ownership.role}")
        return True, reasons
    if snapshot is None or not snapshot.verified:
        reasons.append("T3 state unavailable; ownership-sensitive deletion blocked")
        return True, reasons
    retired, retirement_reason = snapshot.task_retired(ownership.task_id)
    if not retired:
        # A genuinely settled conversation automatically authorizes cleanup of
        # its owned disposable resources; no per-resource release is needed.
        # An explicit release remains a separate, resource-scoped proof.
        settled, settlement_reason = snapshot.task_settled(ownership.task_id)
        if settled:
            retirement_reason = settlement_reason
        elif ownership.released:
            completed, completion_reason = snapshot.task_completed(
                ownership.task_id, since=ownership.released_at
            )
            if completed:
                retirement_reason = completion_reason
            else:
                reasons.append(
                    f"T3 task protection: {retirement_reason}; "
                    f"{settlement_reason}; {completion_reason}"
                )
                return True, reasons
        else:
            reasons.append(
                f"T3 task protection: {retirement_reason}; {settlement_reason}"
            )
            return True, reasons
    if kind == "container":
        if item.running:
            reasons.append("running containers are never stopped or removed")
            return True, reasons
        if item.stopped_hours is None:
            reasons.append("container stopped time is unknown")
            return True, reasons
        if item.stopped_hours < cfg["retention_hours"]["containers"]:
            reasons.append(
                f"stopped for {item.stopped_hours:.1f}h, below "
                f"{cfg['retention_hours']['containers']}h retention"
            )
            return True, reasons
    if kind == "network":
        if item.attached:
            reasons.append("network still has attached containers")
            return True, reasons
        if not item.name or item.name in BUILTIN_NETWORKS:
            reasons.append("built-in Docker network")
            return True, reasons
        if item.age_hours is None:
            reasons.append("network creation time is unknown")
            return True, reasons
        if item.age_hours < cfg["retention_hours"]["networks"]:
            reasons.append(
                f"network age {item.age_hours:.1f}h is below "
                f"{cfg['retention_hours']['networks']}h retention"
            )
            return True, reasons
    if kind == "image":
        if item.container_references:
            reasons.append("image is referenced by a container")
            return True, reasons
        if item.age_hours is None:
            reasons.append("image creation time is unknown")
            return True, reasons
        if item.age_hours < cfg["retention_hours"]["images"]:
            reasons.append(
                f"image age {item.age_hours:.1f}h is below "
                f"{cfg['retention_hours']['images']}h retention"
            )
            return True, reasons
    if kind == "volume":
        reasons.append("volumes are report-only and never removed")
        return True, reasons
    return False, reasons


def _require_verified(session: DockerSession) -> str | None:
    if not session.verified:
        return "Docker daemon is not verified; destructive operation refused"
    return None


def remove_container(session: DockerSession, identity: str) -> tuple[bool, str]:
    error = _require_verified(session)
    if error:
        return False, error
    try:
        validate_identity("container", identity)
    except ValueError as exc:
        return False, str(exc)
    proc = session.call(["docker", "rm", identity], timeout=120, mutating=True)
    return proc.returncode == 0, failure(proc) if proc.returncode else ""


def remove_network(session: DockerSession, identity: str) -> tuple[bool, str]:
    error = _require_verified(session)
    if error:
        return False, error
    try:
        validate_identity("network", identity)
    except ValueError as exc:
        return False, str(exc)
    proc = session.call(
        ["docker", "network", "rm", identity], timeout=120, mutating=True
    )
    return proc.returncode == 0, failure(proc) if proc.returncode else ""


def remove_image(session: DockerSession, identity: str) -> tuple[bool, str]:
    error = _require_verified(session)
    if error:
        return False, error
    try:
        validate_identity("image", identity)
    except ValueError as exc:
        return False, str(exc)
    proc = session.call(
        ["docker", "image", "rm", "--no-prune", identity], timeout=120, mutating=True
    )
    return proc.returncode == 0, failure(proc) if proc.returncode else ""


def remove_volume(session: DockerSession, name: str) -> tuple[bool, str]:
    error = _require_verified(session)
    if error:
        return False, error
    try:
        validate_identity("volume", name)
    except ValueError as exc:
        return False, str(exc)
    proc = session.call(["docker", "volume", "rm", name], timeout=120, mutating=True)
    return proc.returncode == 0, failure(proc) if proc.returncode else ""


def stop_container(
    session: DockerSession, identity: str, timeout_seconds: int = 10
) -> tuple[bool, str]:
    """Gracefully stop one exact container. Never uses --force."""
    error = _require_verified(session)
    if error:
        return False, error
    try:
        validate_identity("container", identity)
    except ValueError as exc:
        return False, str(exc)
    timeout = max(1, min(int(timeout_seconds), 300))
    proc = session.call(
        ["docker", "stop", "--time", str(timeout), identity],
        timeout=timeout + 60,
        mutating=True,
    )
    return proc.returncode == 0, failure(proc) if proc.returncode else ""


def _buildx_call(session: DockerSession, args: list[str], *, timeout: int):
    """Use a fresh CLI config: no selected builders, plugins or named contexts."""
    with tempfile.TemporaryDirectory(prefix="t3m-buildx-") as directory:
        env = session.mutation_env()
        for key in tuple(env):
            if key.startswith("BUILDX_"):
                env.pop(key, None)
        env["DOCKER_CONFIG"] = directory
        return session.runner(args, timeout=timeout, env=env)


def buildx_prune_supported(session: DockerSession) -> tuple[bool, str]:
    proc = _buildx_call(session, ["docker", "buildx", "prune", "--help"], timeout=30)
    if proc.returncode != 0:
        return False, f"could not inspect docker buildx prune: {failure(proc)}"
    help_text = proc.stdout
    if "--filter" not in help_text or "--max-used-space" not in help_text:
        return False, "installed Docker/BuildKit lacks required prune options"
    return True, ""


def verify_buildx_builder(session: DockerSession) -> tuple[bool, str, dict]:
    """Prove the active builder is the local Docker driver, not a remote node."""
    if not session.verified:
        return False, "Docker daemon is not verified", {}
    proc = _buildx_call(
        session, ["docker", "buildx", "inspect", "--builder", "default"], timeout=60
    )
    if proc.returncode != 0:
        return (
            False,
            f"could not inspect the active buildx builder: {failure(proc)}",
            {},
        )
    drivers = []
    endpoints = []
    for raw_line in proc.stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("Driver:"):
            drivers.append(line.split(":", 1)[1].strip())
        elif line.startswith("Endpoint:"):
            endpoints.append(line.split(":", 1)[1].strip())
    driver = drivers[0] if len(drivers) == 1 else None
    details = {"driver": driver, "endpoints": endpoints}
    if driver != "docker":
        return (
            False,
            f"active buildx builder uses driver {driver!r}, not the local docker driver",
            details,
        )
    if len(endpoints) != 1 or not endpoints[0]:
        return (
            False,
            "default buildx builder did not report exactly one endpoint",
            details,
        )
    for endpoint in endpoints:
        if endpoint in {"", "default"}:
            continue
        if not endpoint.startswith("unix:///"):
            return False, f"buildx builder endpoint {endpoint!r} is not local", details
        resolved = "unix://" + _resolve_endpoint_path(endpoint[len("unix://") :])
        if resolved != session.endpoint:
            return (
                False,
                f"buildx builder endpoint {resolved} is not the verified daemon",
                details,
            )
    return True, "verified local docker-driver builder", details


def prune_build_cache(
    session: DockerSession,
    cfg: dict,
    *,
    until_hours: float | None = None,
    budget_mib: int | None = None,
    escalate: bool = False,
) -> tuple[bool, str, list]:
    """Prune unused build cache down to a budget.

    BuildKit skips records that a running build holds, whatever the flags.
    ``escalate`` is for critical pressure on dedicated hosts: it ignores the
    age filter, and a budget of zero also includes internal/frontend records.
    """
    session.last_prune_reported = None
    error = _require_verified(session)
    if error:
        return False, error, []
    dedicated = cfg.get("host_mode") == "dedicated"
    if not cfg["allow_host_buildkit_prune"] and not dedicated:
        return False, "host-wide BuildKit pruning is not explicitly enabled", []
    if dedicated and not cfg.get("capabilities", {}).get("buildkit", True):
        return False, "capability 'buildkit' is disabled in configuration", []
    if escalate and not dedicated:
        return False, "build cache escalation requires dedicated host mode", []
    ok, reason, _details = verify_buildx_builder(session)
    if not ok:
        return False, reason, []
    ok, reason = buildx_prune_supported(session)
    if not ok:
        return False, reason, []
    retention = until_hours
    if retention is None:
        retention = (
            cfg.get("dedicated", {})
            .get("retention_minutes", {})
            .get("build_cache", 1440)
            / 60.0
            if dedicated
            else cfg["retention_hours"]["build_cache"]
        )
    keep = budget_mib
    if keep is None:
        keep = (
            cfg.get("dedicated", {}).get("buildkit_budget_mib", 2048)
            if dedicated
            else cfg["build_cache_keep_mib"]
        )
    command = build_prune_command(retention, keep, escalate=escalate)
    session.assert_daemon_identity()
    proc = _buildx_call(session, command, timeout=1800)
    reported = re.findall(r"^Total:\s*(\S+)", proc.stdout or "", re.MULTILINE)
    session.last_prune_reported = reported[-1] if reported else None
    return proc.returncode == 0, failure(proc) if proc.returncode else "", command


def build_prune_command(
    until_hours: float, budget_mib: int, *, escalate: bool = False
) -> list[str]:
    command = ["docker", "buildx", "prune", "--force"]
    if not escalate:
        hours = float(until_hours)
        text = f"{int(hours)}h" if hours.is_integer() else f"{hours}h"
        command += ["--filter", f"until={text}"]
    elif budget_mib <= 0:
        command.append("--all")
    if budget_mib > 0 or not escalate:
        command += ["--max-used-space", f"{budget_mib}MiB"]
    return command + ["--builder", "default"]
