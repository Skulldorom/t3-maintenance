"""Reclaim reproducible files from finished task workspaces.

T3 Code removes the worktrees it created once their thread settles. It never
removes a worktree no thread references, and it keeps every scratch folder that
holds a repository, so the dependencies installed there outlive the task. This
module removes only those dependencies and build products. Source, Git data,
uncommitted changes and conversation history are never candidates.

There is no lock shared with T3, so removal is two-phase. A directory is first
renamed out of the workspace, which is atomic and reversible. T3 state and
processes are then read again. A task that resumed before the rename is visible
at that point and gets its directory back. A task that resumes afterwards finds
the dependencies absent, exactly as in a fresh checkout.
"""

from __future__ import annotations

import base64
import binascii
import errno
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import caches, config, content, docker, host, installs, resources
from .inventory import path_excluded
from .t3state import T3Snapshot, load_t3_snapshot
from .util import (
    MaintenanceError,
    atomic_write_json,
    ensure_private_dir,
    failure,
    is_within,
    iso,
    load_json,
    run,
    utcnow,
)

STAGE = "workspace-artifacts"
DEPENDENCIES = {"node_modules", ".venv", "venv"}
TOOL_CACHES = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache"}
# Written by one tool, which recreates them. Names such as "build" and "out" are
# also used for original work, so they need an explicit setting.
TOOL_OUTPUTS = {".next", ".turbo", ".vite", "test-results", "playwright-report"}
BUILD_OUTPUTS = {"dist", "build", "out"}
ARTIFACT_NAMES = {*DEPENDENCIES, *TOOL_CACHES, *TOOL_OUTPUTS, *BUILD_OUTPUTS}
VALUABLE = re.compile(
    r"^\.env|\.(pem|key|p12|pfx|kdbx|sqlite3?|db|bak|dump|sql)$|credential|secret",
    re.IGNORECASE,
)
MAX_DEPTH = 64
MAX_ENTRIES = 3_000_000
# Repository configuration is written by agents. Do not run programs it names.
GIT = [
    "git",
    "--no-optional-locks",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
]
PENDING, COMMITTED = "p.", "c."
# Ends the reason for a tree that a registry comparison could still clear.
UNCHECKED = "not yet compared with the package registry"
# Each comparison downloads a project's packages, so a pass does only a few.
CHECKS_PER_PASS = 2


@dataclass
class Workspace:
    path: Path
    git: bool
    artifacts: list[Path] = field(default_factory=list)
    links: list[tuple[Path, Path]] = field(default_factory=list)
    last_change: float = 0.0
    errors: list[str] = field(default_factory=list)


def managed_roots() -> list[Path]:
    return [config.t3_base_dir() / "worktrees", config.scratch_root()]


def discover(root: Path) -> list[Workspace]:
    """Find the workspaces directly under a managed root, and nested checkouts."""
    if root.is_symlink() or not root.is_dir():
        return []
    return [
        space
        for child in sorted(root.iterdir())
        if child.is_dir() and not child.is_symlink()
        for space in examine(child)
    ]


def examine(start: Path) -> list[Workspace]:
    """Find checkouts and artifact directories without entering artifacts.

    The start directory owns whatever lies in no nested checkout.
    """
    found: list[Workspace] = []
    device = start.lstat().st_dev
    pending = [(start, None, 1)]
    while pending:
        directory, owner, depth = pending.pop()
        if owner is None or _is_checkout(directory):
            owner = Workspace(directory, _is_checkout(directory))
            found.append(owner)
        try:
            with os.scandir(directory) as entries:
                children = list(entries)
        except OSError as exc:
            owner.errors.append(f"{directory} could not be read: {exc}")
            continue
        for child in children:
            path = Path(child.path)
            try:
                info = child.stat(follow_symlinks=False)
            except OSError as exc:
                owner.errors.append(f"{path} could not be read: {exc}")
                continue
            if stat.S_ISLNK(info.st_mode):
                owner.links.append((path, Path(os.path.realpath(path))))
                continue
            if not stat.S_ISDIR(info.st_mode):
                owner.last_change = max(owner.last_change, info.st_mtime)
                continue
            if info.st_dev != device or child.name == ".git":
                continue
            if child.name in ARTIFACT_NAMES:
                owner.artifacts.append(path)
                try:
                    owner.links.extend(_linked_packages(path))
                except OSError as exc:
                    owner.errors.append(f"{path} could not be read: {exc}")
                owner.last_change = max(owner.last_change, info.st_mtime)
            elif depth >= MAX_DEPTH:
                owner.errors.append(f"{path} is nested too deeply to inspect")
            else:
                pending.append((path, owner, depth + 1))
    return found


def _linked_packages(artifact: Path) -> list[tuple[Path, Path]]:
    """Local folders that an install uses in place instead of copying."""
    found = []
    if artifact.name == "node_modules":
        for pattern in ("*", "@*/*"):
            for path in artifact.glob(pattern):
                if path.is_symlink():
                    found.append((path, Path(os.path.realpath(path))))
    elif artifact.name in {".venv", "venv"}:
        for path in artifact.glob("lib/python*/site-packages/*.pth"):
            for line in path.read_text("utf-8", "replace").splitlines():
                if line.startswith("/"):
                    found.append((path, Path(os.path.realpath(line.strip()))))
    return found


def _is_checkout(path: Path) -> bool:
    return os.path.lexists(path / ".git")


class Evidence:
    """One consistent reading of T3, processes, mounts and containers."""

    def __init__(self, cfg: dict, runner=None, snapshot: T3Snapshot | None = None):
        self.cfg = cfg
        self.runner = runner or run
        self.snapshot = snapshot or load_t3_snapshot(cfg=cfg)
        self._scanner = None
        self._container_mounts = None
        self._mounts = None
        # Failures that stop every removal. They must not pass as "protected".
        self.problems: list[str] = []
        if not self.snapshot.verified:
            detail = "; ".join(self.snapshot.warnings[:2])
            self._problem(f"T3 state is unavailable or incomplete: {detail}")

    def _problem(self, message: str) -> str:
        if message not in self.problems:
            self.problems.append(message)
        return message

    def _git(self, workspace: Path, *args: str):
        return self.runner([*GIT, "-C", str(workspace), *args], timeout=60)

    def processes(self, paths) -> str | None:
        if self._scanner is None:
            self._scanner = host._ActivityScanner(
                host.PROC_ROOT, exclude_pids={os.getpid()}
            )
        if not self._scanner.known:
            return self._problem(
                f"process activity could not be verified: {self._scanner.error}"
            )
        active = self._scanner.find(paths)
        if active:
            pids = sorted({item["pid"] for item in active})[:5]
            return "in use by process " + ", ".join(map(str, pids))
        return None

    def mounted(self, path: Path) -> str | None:
        if self._mounts is None:
            try:
                rows = (host.PROC_ROOT / "self/mountinfo").read_text().splitlines()
            except OSError as exc:
                return self._problem(f"mounts could not be verified: {exc}")
            self._mounts = [
                Path(re.sub(r"\\(\d{3})", lambda m: chr(int(m[1], 8)), row.split()[4]))
                for row in rows
            ]
        if any(is_within(mount, path) for mount in self._mounts):
            return "contains a mount point"
        return None

    def containers(self, workspace: Path) -> str | None:
        if not self.cfg["capabilities"]["docker"]:
            return None
        if self._container_mounts is None:
            # The daemon on this host, whatever context somebody has selected.
            session = docker.DockerSession(self.cfg, self.runner)
            session.verify()
            if not session.verified:
                return self._problem(
                    "container mounts could not be verified: "
                    + "; ".join(session.errors)
                )
            listing = session.call(["docker", "ps", "-aq", "--no-trunc"])
            if listing.returncode != 0:
                return self._problem(
                    f"container mounts could not be verified: {failure(listing)}"
                )
            sources = []
            ids = listing.stdout.split()
            if ids:
                result = session.call(["docker", "container", "inspect", *ids])
                if result.returncode != 0:
                    return self._problem(
                        f"container mounts could not be verified: {failure(result)}"
                    )
                try:
                    for item in json.loads(result.stdout):
                        for mount in item.get("Mounts") or []:
                            if mount.get("Source"):
                                sources.append(Path(os.path.realpath(mount["Source"])))
                except (ValueError, TypeError, AttributeError) as exc:
                    return self._problem(f"container mounts could not be read: {exc}")
            self._container_mounts = sources
        real = Path(os.path.realpath(workspace))
        if any(
            is_within(source, real) or is_within(real, source)
            for source in self._container_mounts
            if source != Path("/")
        ):
            return "mounted by a container"
        return None

    def ownership(self, workspace: Workspace) -> tuple[str | None, list[str]]:
        """Why T3 may still need this workspace, and the threads that own it."""
        snapshot, now = self.snapshot, utcnow()
        policy = self.cfg["workspaces"]
        if not snapshot.verified:
            return "T3 state is unavailable or incomplete", []
        real = Path(os.path.realpath(workspace.path))
        owners = []
        for thread in snapshot.threads.values():
            folder = thread.worktree_path
            if folder is None:
                # It works in the project folder. That can only protect: a
                # finished one says nothing about the other folders there.
                folder = snapshot.projects.get(thread.project_id)
                finished, _reason = snapshot.workspace_released(
                    thread.id, policy["settled_grace_minutes"], now
                )
                if finished:
                    continue
                if folder is None:
                    return self._problem(
                        f"unsettled task {thread.id} has no known folder"
                    ), [thread.id]
            bound = Path(os.path.realpath(folder))
            if is_within(real, bound) or is_within(bound, real):
                owners.append(thread.id)
        for owner in owners:
            ok, reason = snapshot.workspace_released(
                owner, policy["settled_grace_minutes"], now
            )
            if not ok:
                return reason, owners
        if owners:
            return None, owners
        # No thread names this folder. An agent made it by hand, so the thread
        # using it is unknown and every plausible one must be ruled out.
        idle = timedelta(hours=policy["orphan_idle_hours"])
        latest = self._git_change(workspace)
        if latest is None:
            return "Git activity could not be verified", []
        changed = datetime.fromtimestamp(
            max(latest, workspace.last_change), timezone.utc
        )
        if now - changed < idle:
            return "no thread owns this folder and it changed recently", []
        project = self.project_of(workspace)
        scratch = os.path.realpath(config.scratch_root())
        for thread in snapshot.threads.values():
            if thread.deleted_at is not None and not thread.live_activity:
                continue
            finished, _reason = snapshot.workspace_released(
                thread.id, policy["settled_grace_minutes"], now
            )
            if finished:
                continue
            if thread.created_at is None or thread.created_at <= changed:
                return "an unsettled task may have created this folder", []
            root = snapshot.projects.get(thread.project_id)
            if (
                project is None
                or root is None
                or os.path.realpath(root) in {project, scratch}
            ):
                return "an unsettled task may be using this folder", []
        return None, []

    def _git_change(self, workspace: Workspace) -> float | None:
        """Commits and staging touch only the Git directory, not the files."""
        if not workspace.git:
            return 0.0
        proc = self._git(workspace.path, "rev-parse", "--absolute-git-dir")
        if proc.returncode != 0:
            return None
        times = [0.0]
        for name in ("HEAD", "index", "logs/HEAD"):
            try:
                times.append((Path(proc.stdout.strip()) / name).stat().st_mtime)
            except FileNotFoundError:
                continue
            except OSError:
                return None
        return max(times)

    def project_of(self, workspace: Workspace) -> str | None:
        if not workspace.git:
            return None
        proc = self._git(
            workspace.path, "rev-parse", "--path-format=absolute", "--git-common-dir"
        )
        if proc.returncode != 0:
            return None
        return os.path.realpath(Path(proc.stdout.strip()).parent)

    def reproducible(self, workspace: Workspace, artifact: Path) -> str | None:
        """Why this directory might hold something a rebuild cannot restore."""
        name = artifact.name
        inputs: list[Path] = []
        if name in DEPENDENCIES:
            inputs = dependency_inputs(artifact)
            if not inputs:
                return "no lockfile or requirements describe these dependencies"
            if install_command(inputs[-1], self.runner) is None:
                return f"{installs.manager(inputs[-1])} is not available to restore it"
        elif name in BUILD_OUTPUTS:
            if name not in self.cfg["workspaces"]["build_outputs"]:
                return "may hold original work; not listed in workspaces.build_outputs"
            try:
                manifest = json.loads((artifact.parent / "package.json").read_text())
                build = manifest["scripts"]["build"]
            except (OSError, ValueError, KeyError, TypeError):
                build = None
            if not isinstance(build, str) or not build.strip():
                return "no build script recreates this directory"
        if not workspace.git:
            if name in DEPENDENCIES or name in TOOL_CACHES:
                return None
            return "not in a Git checkout, so it may be original work"
        relative = str(artifact.relative_to(workspace.path))
        tracked = self._git(workspace.path, "ls-files", "--", relative)
        if tracked.returncode != 0 or tracked.stdout.strip():
            return "contains files tracked by Git"
        ignored = self._git(workspace.path, "check-ignore", "-q", "--", relative)
        if ignored.returncode == 1:
            return "not ignored by Git"
        if ignored.returncode != 0:
            return f"Git could not be read: {failure(ignored)}"
        if inputs:
            names = [str(item.relative_to(workspace.path)) for item in inputs]
            known = self._git(
                workspace.path, "ls-files", "--error-unmatch", "--", *names
            )
            if known.returncode != 0:
                return "the lockfile or manifest is not committed"
            # Compare raw content. "git diff" would rewrite the index, which
            # reads as activity, and could run a configured filter.
            committed = self._git(
                workspace.path, "rev-parse", *(f"HEAD:{item}" for item in names)
            )
            current = self._git(
                workspace.path, "hash-object", "--no-filters", "--", *names
            )
            if (
                committed.returncode != 0
                or current.returncode != 0
                or committed.stdout.split() != current.stdout.split()
            ):
                return "the lockfile or manifest has uncommitted changes"
        return None

    def blocker(self, workspace: Workspace, paths) -> tuple[str | None, list[str]]:
        """Everything that can change while a task starts or resumes."""
        reason, owners = self.ownership(workspace)
        return (
            reason
            or self.processes([workspace.path, *paths])
            or self.containers(workspace.path)
        ), owners


def dependency_inputs(artifact: Path) -> list[Path]:
    """The manifest and lockfile that can recreate a dependency directory."""
    parent = artifact.parent
    if artifact.name == "node_modules":
        locks = (*installs.NPM_LOCKS, "pnpm-lock.yaml", "yarn.lock")
        choices = [("package.json", lock) for lock in locks]
    else:
        # uv keeps a project's environment in .venv and nowhere else.
        choices = [("pyproject.toml", "uv.lock")] if artifact.name == ".venv" else []
        choices.append(("requirements.txt",))
    for names in choices:
        if all((parent / name).is_file() for name in names):
            return [parent / name for name in names]
    return []


def install_command(lock: Path, runner=None) -> list[str] | None:
    """The command that recreates a directory exactly as its lockfile says."""
    tool = installs.manager(lock)
    if tool in {"uv", "pip"}:
        uv = caches.resolve_tool("uv")
        return uv and [uv, "sync", "--frozen"]
    found = caches.resolve_tool(tool)
    command = [found] if found else None
    if command is None and tool != "npm":
        corepack = caches.resolve_tool("corepack")
        command = corepack and [corepack, tool]
    if not command:
        return None
    if tool == "npm":
        return [*command, "ci"]
    if tool == "yarn" and "__metadata:" in lock.read_text("utf-8", "replace")[:4096]:
        return [*command, "install", "--immutable"]
    return [*command, "install", "--frozen-lockfile"]


def describe_install(artifact: Path) -> dict:
    """What ``restore`` needs to recreate and check this directory."""
    if artifact.name == "node_modules":
        return {"browsers": (artifact / "playwright-core").is_dir()}
    version = None
    text = (artifact / "pyvenv.cfg").read_text("utf-8", "replace")
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() in {"version", "version_info"}:
            version = ".".join(value.strip().split(".")[:2])
    packages = installs.uv_packages(artifact)
    return {"python": version, "packages": sorted(packages), "versions": packages}


def inspect_tree(artifact: Path, origin: Path | None = None) -> tuple[str | None, int]:
    """Look for local work inside an artifact and count bytes removal frees.

    ``origin`` is the directory's usual place when it has been moved. Blocks
    count only when every hard link to the file is inside the tree, so files
    shared with a package store are not reported as recoverable.
    """
    origin = origin or artifact
    top = artifact.lstat()
    links: dict[int, int] = {}
    freed = entries = 0
    dependency = origin.name in DEPENDENCIES
    pending = [(artifact, not dependency)]
    while pending:
        directory, check_names = pending.pop()
        try:
            with os.scandir(directory) as children:
                rows = [
                    (c.name, c.path, c.stat(follow_symlinks=False)) for c in children
                ]
        except OSError as exc:
            return f"contents could not be read: {exc}", 0
        for child, path, info in rows:
            entries += 1
            if entries > MAX_ENTRIES:
                return "too many files to inspect", 0
            if info.st_dev != top.st_dev:
                return "contains another filesystem", 0
            if child == ".git":
                return "contains a Git repository", 0
            if stat.S_ISDIR(info.st_mode):
                freed += info.st_blocks * 512
                # Packages ship files with such names, and those are verified.
                # Tool caches beside them are not.
                # pnpm keeps its packages in .pnpm.
                unverified = (
                    child.startswith(".")
                    and child != ".pnpm"
                    and (directory == artifact or directory.name == "node_modules")
                )
                pending.append((Path(path), check_names or unverified))
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                return "contains a socket, pipe or device", 0
            if check_names and VALUABLE.search(child):
                return f"{child} may be a credential or data file", 0
            links[info.st_ino] = links.get(info.st_ino, 0) + 1
            if links[info.st_ino] == info.st_nlink:
                freed += info.st_blocks * 512
    if dependency:
        inputs = dependency_inputs(origin)
        if not inputs:
            return "no lockfile or requirements describe these dependencies", 0
        problem = _install_problem(artifact, inputs[-1])
        if problem:
            return problem, 0
    return None, freed + top.st_blocks * 512


def _install_problem(artifact: Path, lock: Path) -> str | None:
    tool = installs.manager(lock)
    if tool in {"uv", "pip"}:
        return installs.uv_problem(artifact, lock)
    if not installs.completed(artifact, tool):
        return f"no completed {tool} installation was recorded"
    problem = installs.npm_problem(artifact, lock) if tool == "npm" else UNCHECKED
    if problem is None:
        return None
    try:
        checked, difference = content.recorded(artifact)
    except (OSError, MaintenanceError) as exc:
        return f"{problem}; earlier checks could not be read: {exc}"
    if checked and difference is None:
        return None
    detail = difference if checked else UNCHECKED
    return detail if problem == UNCHECKED else f"{problem}; {detail}"


def assess(
    cfg: dict, runner=None, *, evidence: Evidence | None = None, inspect: bool = True
) -> dict:
    """Classify every artifact directory. Never changes anything."""
    evidence = evidence or Evidence(cfg, runner)
    spaces, errors = [], []
    for root in managed_roots():
        try:
            spaces.extend(discover(root))
        except OSError as exc:
            errors.append(f"{root} could not be listed: {exc}")
    checkouts = []
    for root in evidence.snapshot.projects.values():
        path = Path(root)
        if any(
            is_within(path, managed) or is_within(managed, path)
            for managed in managed_roots()
        ):
            continue
        if path.is_dir() and not path.is_symlink() and path.parent != path:
            checkouts.extend(examine(path))
    # A link to "/" or to all workspaces shows no use of any particular one.
    roots = [root.resolve() for root in managed_roots()]
    links = [
        (link, target)
        for space in spaces + checkouts
        for link, target in space.links
        if not any(is_within(root, target) for root in roots)
    ]
    if cfg["workspaces"]["project_checkouts"]:
        spaces = spaces + checkouts
    rows = []
    for space in spaces:
        if not space.artifacts:
            continue
        if space.errors:
            shared, owners = space.errors[0], []
            errors.append(f"{space.path} could not be inspected: {space.errors[0]}")
        else:
            shared, owners = evidence.blocker(space, space.artifacts)
        for artifact in space.artifacts:
            reason = shared or path_excluded(artifact, cfg)
            active = shared is not None and not space.errors
            if reason is None and any(
                is_within(artifact, Path(item)) for item in cfg["protected_paths"]
            ):
                reason = "configured protected path"
            if reason is None and any(
                (is_within(target, artifact) or is_within(artifact, target))
                and space.path not in link.parents
                for link, target in links
            ):
                reason = "another workspace links to this directory"
            reason = (
                reason
                or evidence.mounted(artifact)
                or evidence.reproducible(space, artifact)
            )
            size = None
            if reason is None and inspect:
                try:
                    reason, size = inspect_tree(artifact)
                except OSError as exc:
                    reason = f"could not be inspected: {exc}"
            rows.append(
                {
                    "path": str(artifact),
                    "workspace": str(space.path),
                    "owners": owners,
                    "eligible": reason is None,
                    "state": "eligible"
                    if reason is None
                    else "active"
                    if active
                    else "protected",
                    "reason": reason,
                    "reclaimable_bytes": size or 0,
                }
            )
    errors.extend(evidence.problems)
    return {"artifacts": rows, "errors": errors, "workspaces": spaces}


def quarantine_dir() -> Path:
    return config.state_dir() / "evicting"


def _quarantine_name(prefix: str, origin: Path) -> str:
    # The name alone records the origin, so recovery needs no file that a full
    # disk could refuse to write.
    return prefix + base64.urlsafe_b64encode(os.fsencode(origin)).decode()


def _origin(name: str) -> Path | None:
    try:
        decoded = base64.b64decode(name[2:], altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None
    origin = Path(os.fsdecode(decoded))
    if not origin.is_absolute() or origin.name not in ARTIFACT_NAMES:
        return None
    return origin


def _move(source: Path, destination: Path) -> None:
    """Atomic rename that follows no symlink and replaces nothing."""
    source_fd = host._open_directory_nofollow(source.parent)
    try:
        target_fd = host._open_directory_nofollow(destination.parent)
        try:
            host._rename_noreplace(
                source_fd, source.name, destination.name, destination_fd=target_fd
            )
        finally:
            os.close(target_fd)
    finally:
        os.close(source_fd)


def recover(*, delete: bool = True) -> tuple[list[str], list[str]]:
    """Finish or undo evictions that a crash or reboot interrupted.

    Without ``delete`` only undo: the stage is off or in dry run.
    """
    notes, errors = [], []
    root = quarantine_dir()
    if not root.is_dir() or root.is_symlink():
        return notes, errors
    for entry in sorted(root.iterdir()):
        origin = _origin(entry.name)
        if entry.is_symlink() or not entry.is_dir() or origin is None:
            errors.append(f"unrecognised entry in {root}: {entry.name}")
            continue
        try:
            if entry.name.startswith(PENDING):
                try:
                    _move(entry, origin)
                    notes.append(f"returned {origin} after an interrupted eviction")
                    continue
                except OSError as exc:
                    if exc.errno not in {errno.EEXIST, errno.ENOENT}:
                        raise
                if not delete:
                    notes.append(f"kept {entry}: {origin} was replaced or is gone")
                    continue
                # A new installation took its place, or the workspace is gone.
                # This copy may be the one that was found to hold local work.
                problem = inspect_tree(entry, origin)[0]
                if problem:
                    errors.append(
                        f"kept {entry}, which cannot go back to {origin}: {problem}"
                    )
                    continue
                committed = root / _quarantine_name(COMMITTED, origin)
                _move(entry, committed)
                entry = committed
            elif not entry.name.startswith(COMMITTED):
                errors.append(f"unrecognised entry in {root}: {entry.name}")
                continue
            elif not delete:
                notes.append(f"kept {entry}: its removal had started")
                continue
            shutil.rmtree(entry)
            notes.append(f"finished removing {origin}")
        except (OSError, MaintenanceError) as exc:
            errors.append(f"could not recover {entry}: {exc}")
    return notes, errors


def _reexamine(space: Workspace) -> Workspace:
    """Read the workspace again: new files mean somebody is working there."""
    for found in examine(space.path):
        if found.path == space.path:
            return found
    raise MaintenanceError(f"{space.path} is gone")


def evict(
    cfg: dict, space: Workspace, artifacts: list[Path], runner=None
) -> dict[Path, tuple[str, str]]:
    """Remove a workspace's artifacts together. Maps each to (outcome, reason)."""
    outcome: dict[Path, tuple[str, str]] = {}
    moved: dict[Path, Path] = {}
    try:
        device = quarantine_dir().lstat().st_dev
        # Inspecting the other workspaces took time; read everything again.
        fresh = Evidence(cfg, runner)
        space = _reexamine(space)
        shared, _owners = fresh.blocker(space, artifacts)
        shared = shared or (space.errors[0] if space.errors else None)
    except (OSError, MaintenanceError) as exc:
        return {artifact: ("failed", str(exc)) for artifact in artifacts}
    for artifact in artifacts:
        pending = quarantine_dir() / _quarantine_name(PENDING, artifact)
        try:
            before = artifact.lstat()
            reason = shared
            if reason is None and len(pending.name) > 255:
                reason = "path is too long to record"
            if reason is None and before.st_dev != device:
                outcome[artifact] = (
                    "failed",
                    "maintenance state is on another filesystem",
                )
                continue
            reason = (
                reason or fresh.mounted(artifact) or fresh.reproducible(space, artifact)
            )
            if reason:
                outcome[artifact] = ("protected", reason)
                continue
            _move(artifact, pending)
            moved[artifact] = pending
            if not os.path.samestat(before, pending.lstat()):
                shared = "a directory was replaced before it was moved"
                break
        except (OSError, MaintenanceError) as exc:
            outcome[artifact] = ("failed", str(exc))
    if not moved:
        return outcome
    # Files may have been written between the inspection and the rename. Read
    # them before the final check, so that check is the last thing to happen.
    local = {}
    for artifact, pending in moved.items():
        try:
            local[artifact] = None if shared else inspect_tree(pending, artifact)[0]
        except OSError as exc:
            local[artifact] = f"could not be inspected: {exc}"
    if shared is None:
        try:
            # Open files and working directories follow the rename.
            space = _reexamine(space)
            shared, _owners = Evidence(cfg, runner).blocker(
                space, [*moved, *moved.values()]
            )
            shared = shared or (space.errors[0] if space.errors else None)
        except (OSError, MaintenanceError) as exc:
            shared = f"the final check failed: {exc}"
    for artifact, pending in moved.items():
        reason = shared or local[artifact]
        if reason is None and os.path.lexists(artifact):
            reason = "a new installation started"
        try:
            if reason:
                _move(pending, artifact)
                outcome[artifact] = ("protected", reason)
                continue
            committed = quarantine_dir() / _quarantine_name(COMMITTED, artifact)
            _move(pending, committed)
            shutil.rmtree(committed)
            outcome[artifact] = ("removed", "reproducible files of finished work")
        except (OSError, MaintenanceError) as exc:
            detail = f"{reason}; " if reason else ""
            outcome[artifact] = ("failed", f"{detail}will be retried: {exc}")
    return outcome


def records_path() -> Path:
    return config.state_dir() / "evictions.json"


def _record(rows: list[dict]) -> str | None:
    """Keep a bounded list of what was removed and how to recreate it."""
    try:
        previous = load_json(records_path(), missing_ok=True) or []
        if not isinstance(previous, list):
            previous = []
        replaced = {row["path"] for row in rows}
        kept = [row for row in previous if row.get("path") not in replaced]
        # A record that is still here belongs to an environment nobody restored
        # in full. What stands there now may be half an installation.
        older = {row.get("path"): row.get("versions") for row in previous}
        for row in rows:
            if row.get("versions") and isinstance(older.get(row["path"]), dict):
                row["versions"] = {**older[row["path"]], **row["versions"]}
        atomic_write_json(records_path(), (kept + rows)[-500:])
    except (MaintenanceError, OSError) as exc:
        return f"could not record evictions: {exc}"
    return None


def _forget(path: str) -> None:
    """Drop a record whose directory is in place again."""
    try:
        rows = load_json(records_path(), missing_ok=True) or []
        atomic_write_json(
            records_path(), [row for row in rows if row.get("path") != path]
        )
    except (MaintenanceError, OSError, AttributeError):
        # A stale record only makes restore look at a directory that exists.
        pass


def _needs_record(artifact: Path) -> bool:
    inputs = dependency_inputs(artifact) if artifact.name in DEPENDENCIES else []
    return bool(inputs) and installs.manager(inputs[-1]) == "pip"


def _compare(cfg: dict, report: dict, batches: dict) -> None:
    """Compare a few unproven installs with the registry, then reclaim them."""
    waiting = [
        row
        for row in report["protected"]
        if row["state"] == "protected" and str(row["reason"]).endswith(UNCHECKED)
    ]
    report["deferred"] = []
    if not cfg["workspaces"]["compare_with_registry"]:
        if waiting and cfg.get("_comparison_paused"):
            report["deferred"].append(
                f"{len(waiting)} installs wait to be compared until disk pressure ends"
            )
        return
    due = content.next_trees([Path(row["path"]) for row in waiting], CHECKS_PER_PASS)
    for row in [row for row in waiting if Path(row["path"]) in due]:
        resources.check_stop()
        path = Path(row["path"])
        reason = resources.shortage(
            cfg,
            disk_path=config.state_dir(),
            needed=content.DOWNLOADS * content.TARBALL_LIMIT,
        )
        try:
            if reason is not None:
                report["deferred"].append(f"{path}: {reason}")
            else:
                content.note_attempt(path)
                content.check(path, dependency_inputs(path)[-1])
                reason, size = inspect_tree(path)
        except Exception as exc:
            # Being offline is not a fault of this host. Try again later.
            reason = str(exc)
            report["deferred"].append(f"{path}: {reason}")
        if reason is None:
            report["protected"].remove(row)
            row = {**row, "eligible": True, "state": "eligible", "reason": None}
            row["reclaimable_bytes"] = size
            batches.setdefault(row["workspace"], []).append(row)
        else:
            row["reason"] = reason


def sweep(cfg: dict, runner=None, *, apply: bool) -> dict:
    """Reclaim every eligible artifact, whatever the disk usage."""
    report = {
        "generated_at": iso(),
        "applied": apply,
        "recovered": [],
        "errors": [],
        "removed": [],
        "protected": [],
        "eligible": [],
        "removed_bytes_estimate": 0,
    }
    if apply:
        ensure_private_dir(quarantine_dir())
        report["recovered"], report["errors"] = recover()
    found = assess(cfg, runner)
    report["errors"].extend(found["errors"])
    spaces = {str(space.path): space for space in found["workspaces"]}
    batches: dict[str, list[dict]] = {}
    for row in found["artifacts"]:
        if not row["eligible"]:
            report["protected"].append(row)
        elif not apply:
            report["eligible"].append(row)
        else:
            batches.setdefault(row["workspace"], []).append(row)
    if apply:
        _compare(cfg, report, batches)
    for name, rows in batches.items():
        resources.check_stop()
        details = {}
        for row in rows:
            path = Path(row["path"])
            try:
                if path.name in DEPENDENCIES:
                    details[row["path"]] = describe_install(path)
            except OSError as exc:
                report["errors"].append(f"{path} could not be described: {exc}")
        # Written first. A requirements file alone does not say which versions
        # were installed, so that environment stays without its record.
        records = [
            {**row, **details[row["path"]], "at": iso()}
            for row in rows
            if row["path"] in details
        ]
        if records and (error := _record(records)):
            report["errors"].append(error)
            rows = [row for row in rows if not _needs_record(Path(row["path"]))]
        outcomes = evict(cfg, spaces[name], [Path(row["path"]) for row in rows], runner)
        for row in rows:
            result, reason = outcomes.get(
                Path(row["path"]), ("protected", "the workspace changed")
            )
            row = {**row, "reason": reason}
            if result == "removed":
                report["removed"].append(row)
                report["removed_bytes_estimate"] += row["reclaimable_bytes"]
                continue
            if row["path"] in details and os.path.lexists(row["path"]):
                _forget(row["path"])
            report["protected"].append({**row, "eligible": False})
            if result == "failed":
                report["errors"].append(f"{row['path']}: {reason}")
    report["eligible_bytes"] = sum(
        row["reclaimable_bytes"] for row in report["eligible"]
    )
    return report


def restore(workspace: Path, runner=None, *, apply: bool) -> dict:
    """Recreate missing dependencies from the lockfiles in a workspace.

    Uses the record of what was removed when there is one. A full disk can
    prevent that record, so lockfiles without an install count too.
    """
    workspace = Path(workspace).absolute()
    records = load_json(records_path(), missing_ok=True) or []
    wanted = {
        row["path"]: row
        for row in records
        if Path(row["path"]).name in DEPENDENCIES
        and is_within(Path(row["path"]), workspace)
    }
    for base, directories, _files in os.walk(workspace):
        for name in ("node_modules", ".venv"):
            inputs = dependency_inputs(Path(base) / name)
            # Only a record says that requirements belonged to an environment.
            if inputs and installs.manager(inputs[-1]) != "pip":
                wanted.setdefault(os.path.join(base, name), {})
        directories[:] = [
            name for name in directories if name not in {*ARTIFACT_NAMES, ".git"}
        ]
    results = [
        _restore_one(Path(path), row, runner or run, apply)
        for path, row in sorted(wanted.items())
    ]
    return {
        "workspace": str(workspace),
        "applied": apply,
        "ok": workspace.is_dir()
        and all(item["result"] not in {"failed", "unavailable"} for item in results),
        "dependencies": results,
    }


def _restore_one(artifact: Path, row: dict, runner, apply: bool) -> dict:
    item = {"path": str(artifact)}
    browsers = [["npx", "--no-install", "playwright", "install"]]
    exists = os.path.lexists(artifact)
    missing = _missing(artifact, row) if exists else "not installed"
    if exists and missing is None:
        # Without a record nothing says which packages belong here.
        known = artifact.name == "node_modules" or bool(row.get("packages"))
        return {
            **item,
            "result": "already present" if known else "present, completeness unknown",
        }
    if exists and missing != NO_BROWSER:
        # Somebody else's installation, perhaps still running. Never replace it.
        return {
            **item,
            "result": "failed",
            "error": f"exists but is incomplete ({missing}); remove it to restore",
        }
    inputs = dependency_inputs(artifact)
    if not inputs:
        return {**item, "result": "unavailable", "error": "the lockfile is gone"}
    install = install_command(inputs[-1], runner)
    tool = installs.manager(inputs[-1])
    if install is None:
        return {**item, "result": "unavailable", "error": f"{tool} is not installed"}
    if exists:
        commands = browsers
    elif artifact.name == "node_modules":
        commands = [install, *(browsers if row.get("browsers") else [])]
    elif tool == "pip":
        commands = _environment_commands(install[0], artifact, row, inputs[-1])
    else:
        if row.get("python"):
            install += ["--python", row["python"]]
        commands = [install]
    item["commands"] = commands
    if not apply:
        return {**item, "result": "planned"}
    for command in commands:
        proc = _install(runner, command, artifact.parent)
        if proc.returncode != 0:
            return {**item, "result": "failed", "error": failure(proc)}
    missing = _missing(artifact, row)
    if missing and tool == "uv":
        # The default groups did not cover what was installed.
        command = [*commands[0], "--all-extras", "--all-groups"]
        commands.append(command)
        proc = _install(runner, command, artifact.parent)
        missing = failure(proc) if proc.returncode else _missing(artifact, row)
    if missing:
        return {**item, "result": "failed", "error": missing}
    _forget(str(artifact))
    return {**item, "result": "restored"}


def _environment_commands(
    uv: str, artifact: Path, row: dict, requirements: Path
) -> list[list[str]]:
    """Recreate an environment with the exact versions it had."""
    create = [uv, "venv", str(artifact)]
    if row.get("python"):
        create += ["--python", row["python"]]
    install = [uv, "pip", "install", "--python", str(artifact / "bin" / "python")]
    versions = row.get("versions")
    if not versions:
        return [create, [*install, "-r", str(requirements)]]
    pins = [f"{name}=={version}" for name, version in sorted(versions.items())]
    return [create, [*install, "--no-deps", *pins]]


INSTALL_SECONDS = 1800


def _install(runner, command: list[str], folder: Path):
    resources.check_stop()
    env = {**os.environ, "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0", "CI": "1"}
    # The service has a short PATH; install scripts look for node there.
    tools = os.path.dirname(command[0])
    if tools and tools not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = os.pathsep.join([env.get("PATH", caches.SYSTEM_TOOL_PATH), tools])
    return runner(command, timeout=INSTALL_SECONDS, cwd=str(folder), env=env)


def resume(cfg: dict, runner=None) -> dict:
    """Reinstall what a task lost when it is taken up again.

    T3 has no hook that runs when a settled task continues, so each monitor
    pass looks for it. An agent may install the packages itself at the same
    moment. An npm tree is therefore built aside and renamed into place only
    if nothing is there yet; uv holds its own lock on an environment.
    """
    report = {"restored": [], "deferred": [], "errors": []}
    rows = load_json(records_path(), missing_ok=True) or []
    rows = [
        row
        for row in rows
        if isinstance(row, dict) and row.get("owners") and not row.get("gave_up")
    ]
    if not rows or not cfg["workspaces"]["restore_on_resume"]:
        return report
    snapshot = load_t3_snapshot(cfg=cfg)
    if not snapshot.verified:
        return report
    for row in rows:
        if not any(_resumed(snapshot.threads.get(owner)) for owner in row["owners"]):
            continue
        artifact = Path(row["path"])
        if os.path.lexists(artifact) or not dependency_inputs(artifact):
            _forget(row["path"])
            continue
        resources.check_stop()
        reason = resources.shortage(cfg, disk_path=config.state_dir())
        if reason:
            report["deferred"].append(f"{artifact}: {reason}")
            continue
        # Recorded first: a run that dies here must not try again every time.
        if error := _record([{**row, "gave_up": iso()}]):
            report["errors"].append(error)
            continue
        try:
            result = _restore_aside(artifact, row, runner or run)
        except (OSError, MaintenanceError, ValueError) as exc:
            result = {"result": "failed", "error": str(exc)}
        if result["result"] in {"restored", "already present"}:
            _forget(row["path"])
            report["restored"].append(row["path"])
        elif resources.stopping():
            # Interrupted, not failed.
            _record([row])
            report["deferred"].append(f"{artifact}: stopped on request")
        else:
            # Say so once. The agent or `restore` can still install it.
            report["errors"].append(f"{artifact}: {result.get('error')}")
    return report


def _resumed(thread) -> bool:
    if thread is None or thread.deleted_at is not None or thread.archived:
        return False
    return (
        thread.live_activity
        or thread.settled_override != "settled"
        or thread.settled_at is None
        or (thread.unsettled_at is not None and thread.unsettled_at > thread.settled_at)
    )


INSTALL_SCRIPTS = {"preinstall", "install", "postinstall", "prepare", "prepublish"}


def _restore_aside(artifact: Path, row: dict, runner) -> dict:
    inputs = dependency_inputs(artifact)
    tool = installs.manager(inputs[-1])
    if tool == "uv":
        return _restore_one(artifact, row, runner, True)
    npm = tool == "npm"
    manifest = json.loads(inputs[0].read_text("utf-8")) if npm else {}
    lock = json.loads(inputs[-1].read_text("utf-8")) if npm else {}
    if (
        not npm
        or manifest.get("workspaces")
        or INSTALL_SCRIPTS & set(manifest.get("scripts") or {})
        or any(
            item.get("link")
            or str(item.get("resolved")).startswith("file:")
            # Built aside, such a script would not find the project's files.
            or item.get("hasInstallScript")
            for item in lock.get("packages", {}).values()
        )
    ):
        return {
            "result": "failed",
            "error": "this project installs from its own files; run "
            f"`t3-maintenance restore {artifact.parent} --apply`",
        }
    staging = ensure_private_dir(config.state_dir() / "staging") / "install"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        for item in (*inputs, artifact.parent / ".npmrc"):
            if item.is_file():
                shutil.copyfile(item, staging / item.name)
                (staging / item.name).chmod(0o600)
        result = _restore_one(staging / artifact.name, row, runner, True)
        if result["result"] != "restored":
            return result
        try:
            _move(staging / artifact.name, artifact)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise
            return {"result": "already present"}
        return result
    finally:
        shutil.rmtree(staging, ignore_errors=True)


BROWSER = re.compile(r"^(chromium|firefox|webkit)")
NO_BROWSER = "no Playwright browser is installed"


def _missing(artifact: Path, row: dict) -> str | None:
    """What is absent from an installation, or None when it is complete."""
    if artifact.name == "node_modules":
        if not any(
            installs.completed(artifact, tool) for tool in ("npm", "pnpm", "yarn")
        ):
            return "the installation did not complete"
        cache = Path.home() / ".cache" / "ms-playwright"
        if row.get("browsers") and not any(
            BROWSER.match(entry.name) for entry in cache.glob("*-[0-9]*")
        ):
            return NO_BROWSER
        return None
    present = installs.uv_packages(artifact)
    absent = sorted(set(row.get("packages") or []) - set(present))
    if absent:
        return "not installed: " + ", ".join(absent[:10])
    return None if present else "the installation did not complete"
