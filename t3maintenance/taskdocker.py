"""Remove what finished tasks left in Docker.

Docker on a dedicated host serves agent tasks. So a container, network, volume
or image goes when the tasks that made and used it are finished, unless somebody
marked it persistent. Disk usage plays no part.

Two kinds of evidence are kept apart. That a task *made* something allows its
removal: a task label, an adoption, files in the task's worktree, or a command
that names it and was running when it appeared. That a task *used* something
only protects it. What nobody is known to have made waits for a person, and so
do containers and volumes older than this policy and images made by hand.

T3 offers no lock. The wrapper that agents run instead of ``docker`` leaves a
note before each command, and keeps that note locked until the command ends. It
waits briefly for a removal at work, and a removal reads all evidence again
before and after it stops containers.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from . import config, docker, dockercli, resources
from .inventory import exclusion_match
from .lifecycle import _association_from_mounts, volume_path_protections
from .registry import Registry
from .t3state import load_t3_snapshot
from .util import (
    MaintenanceError,
    atomic_write_json,
    ensure_private_dir,
    failure,
    iso,
    load_json,
    parse_timestamp,
    run,
    utcnow,
)

STAGE = "task-docker"
PROJECT = "com.docker.compose.project"
ITEMS = "orchestration_v2_projection_turn_items"
KEPT_REMOVALS = 1000
LONG_ID = re.compile(r"[0-9a-f]{64}")
HEX = re.compile(r"(?:sha256:)?[0-9a-f]+")
LOCK_SECONDS = 60

WRAPPER_SECONDS = 10
# Docker makes the networks and volumes of a container just before it.
TOGETHER = 5
TOGETHER_COMPOSE = 120

# Finds a use in any text. Generous, because a use only protects.
_VERBS = (
    r"(?:run|create|start|restart|unpause|exec|build|pull|tag|load|import|commit"
    r"|up|watch|bake|cp|connect|rename)"
)
_TOOL = r"(?:\bdocker(?:-compose)?\b|\bcompose\b|\$\{?DC\b)"
USES = re.compile(rf"{_TOOL}.*?\s{_VERBS}(?=\s|$)", re.DOTALL)
BUILDS = re.compile(rf"{_TOOL}.*?\s(?:build|bake|commit|up)(?=\s|$)", re.DOTALL)


# --- State shared with the wrapper -------------------------------------------


def state_path() -> Path:
    return config.state_dir() / "task-docker.json"


def notes_dir() -> Path:
    return config.state_dir() / "task-docker-notes"


def began_path() -> Path:
    """Shows that there was a state file, so that losing it is noticed."""
    return config.state_dir() / "task-docker-began"


def removed_path() -> Path:
    return config.state_dir() / "task-docker-removed.json"


@contextmanager
def lock(*, shared: bool = False, seconds: float = LOCK_SECONDS):
    """Yields whether the lock was obtained in time."""
    path = ensure_private_dir(config.state_dir()) / "task-docker.lock"
    handle = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    kind = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    deadline = time.monotonic() + seconds
    try:
        while True:
            try:
                fcntl.flock(handle, kind | fcntl.LOCK_NB)
                obtained = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    obtained = False
                    break
                time.sleep(0.05)
        yield obtained
    finally:
        os.close(handle)


def note(task: str, row: dict, name: str | None = None) -> int:
    """Called by the wrapper before a command starts.

    Returns an open, locked file. The command inherits it, so the lock shows
    for how long the command runs.
    """
    directory = ensure_private_dir(notes_dir())
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    handle = os.open(directory / f"{name or uuid.uuid4().hex}.json", flags, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        os.write(handle, json.dumps({"at": iso(), "task": task, **row}).encode())
    except OSError:
        os.close(handle)
        raise
    return handle


def load_state() -> dict:
    state = load_json(state_path(), missing_ok=True)
    if state is None:
        if began_path().exists():
            # Without it, nobody knows what people marked persistent.
            raise MaintenanceError(
                f"{state_path()} is missing; restore it from a backup, or remove "
                f"{began_path()} to start afresh"
            )
        state = {}
    sections = ("known", "approved", "kept", "notes", "active", "stopping")
    if not isinstance(state, dict) or any(
        not isinstance(state.get(name, {}), dict) for name in sections
    ):
        # It holds what people marked persistent, so guessing is not an option.
        raise MaintenanceError(f"{state_path()} is damaged; restore or remove it")
    for name in sections:
        state.setdefault(name, {})
    return state


def _is_running(path: Path) -> bool:
    """Whether the command that left this note still holds its lock."""
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(handle)


def _absorb_notes(state: dict) -> list[Path]:
    """Merge what the wrapper wrote; returns the files that are then done with."""
    notes, done = state["notes"], []
    for row in notes.values():
        row["live"] = False
        row.setdefault("end", iso())
    for name, row in list(notes.items()):
        # By then, every resource of that time has been looked up in the history.
        if row.get("elsewhere") and _older(row["end"], days=1):
            _fold(notes, name, row)
    for path in sorted(notes_dir().glob("*.json")):
        try:
            live = _is_running(path)
            row = json.loads(path.read_text("utf-8"))
            task, at = str(row["task"]), str(row["at"])
            if parse_timestamp(at) is None:
                raise ValueError("no time")
        except FileNotFoundError:
            continue
        except (ValueError, KeyError, TypeError) as exc:
            if live or time.time() - path.stat().st_mtime < 60:
                raise MaintenanceError("a Docker command is just starting") from exc
            done.append(path)  # Cut off, for example by a full disk.
            continue
        state["active"][task] = max(at, state["active"].get(task, ""))
        row["live"] = live
        identity = path.stem
        if not live:
            row["end"] = iso()
            image = path.with_suffix(".iid")
            if image.exists():
                text = image.read_text("utf-8").strip()
                if re.fullmatch(r"sha256:[0-9a-f]{64}", text):
                    row["image"] = text
                done.append(image)
            done.append(path)
            if (
                not row.get("makes")
                and not row.get("project")
                and not row.get("builds")
                and not row.get("elsewhere")
            ):
                _fold(notes, identity, row)
                continue
        notes[identity] = row
    return done


def _fold(notes: dict, name: str, row: dict) -> None:
    """Keep one entry, the latest, for a command that only uses and is repeated."""
    notes.pop(name, None)
    used = [row["task"], sorted(row.get("uses") or [])]
    used += [row.get(key) for key in ("project", "builds") if row.get(key)]
    identity = "use-" + hashlib.sha256(json.dumps(used).encode()).hexdigest()[:24]
    if identity not in notes or notes[identity]["end"] <= row["end"]:
        notes[identity] = {k: v for k, v in row.items() if k != "elsewhere"}


def _older(value, **span) -> bool:
    moment = parse_timestamp(value)
    return moment is None or utcnow() - moment > timedelta(**span)


def _save(state: dict, done: list[Path] | None = None) -> None:
    """Write the merged state, then drop the notes it now contains."""
    atomic_write_json(state_path(), state)
    began_path().touch(mode=0o600)
    for path in done or []:
        path.unlink(missing_ok=True)


def tidy() -> None:
    """While the stage is off, the wrapper's notes must not pile up."""
    if not notes_dir().is_dir():
        return
    with lock() as obtained:
        if not obtained:
            return
        state = load_state()
        done = _absorb_notes(state)
        state["notes"] = {
            name: row
            for name, row in state["notes"].items()
            if row["live"] or not _older(row["at"], days=30)
        }
        _save(state, done)


def with_kept(cfg: dict) -> dict:
    """The configuration, with what people marked persistent as exclusions."""
    plural = {kind: f"{kind}s" for kind in ("container", "image", "network", "volume")}
    exclusions = {
        **cfg["exclusions"],
        **{name: list(cfg["exclusions"].get(name, [])) for name in plural.values()},
    }
    try:
        for key in load_state()["kept"]:
            kind, identity = key.split("/")[:2]
            exclusions[plural[kind]].append(identity)
    except (MaintenanceError, OSError, ValueError, KeyError):
        for name in plural.values():
            exclusions[name].append("*")
    return {**cfg, "exclusions": exclusions}


# --- Evidence ----------------------------------------------------------------


@dataclass
class Resource:
    kind: str
    item: object
    key: str | None
    names: list[str]
    created: object
    project: str | None
    containers: list[str] = field(default_factory=list)
    owners: dict[str, str] = field(default_factory=dict)
    # Who used it, as evidence and last time. A use never allows a removal.
    users: dict[str, tuple[str, str]] = field(default_factory=dict)
    suspects: dict[str, str] = field(default_factory=dict)
    # Evidence that may still turn out wrong is not remembered.
    provisional: bool = False
    spellings: set[str] = field(default_factory=set)
    size: int = 0
    status: str = ""
    reason: str = ""
    root: str = ""

    @property
    def identity(self) -> str:
        return self.item.name if self.kind == "volume" else self.item.id

    @property
    def mark(self) -> str | None:
        """What a persistent mark holds on to. A new tag keeps the mark."""
        return (
            f"image/{self.identity}" if self.key and self.kind == "image" else self.key
        )

    def used_by(self, task: str, evidence: str, at: str) -> None:
        if task not in self.users or self.users[task][1] < at:
            self.users[task] = (evidence, at)

    def made_by(self, task: str, evidence: str) -> None:
        self.owners.setdefault(task, evidence)

    @property
    def title(self) -> str:
        name = self.names[0] if self.names else self.identity
        bare = name.removeprefix("sha256:")
        return f"{self.kind}:{bare[:12] if LONG_ID.fullmatch(bare) else name}"

    def decide(self, status: str, reason: str) -> None:
        self.status, self.reason = status, reason


@dataclass
class View:
    session: object
    snapshot: object
    state: dict
    rows: list[Resource]
    grace: int

    def of(self, kind: str) -> list[Resource]:
        return [row for row in self.rows if row.kind == kind]


def _key(kind: str, identity: str, token: str | None) -> str | None:
    if not token:
        return None
    return f"{kind}/{identity}/{hashlib.sha256(token.encode()).hexdigest()[:16]}"


def _resource(kind: str, item) -> Resource:
    if kind == "image":
        names = [tag for tag in item.tags if "<none>" not in tag]
        # The config date can be that of the base image.
        created = item.last_tag_time or item.created
    else:
        names, created = [item.name], item.created
    identity = item.name if kind == "volume" else item.id
    return Resource(
        kind=kind,
        item=item,
        key=_key(kind, identity, item.instance_token),
        names=names,
        created=parse_timestamp(created),
        project=(item.labels or {}).get(PROJECT),
    )


def connect(cfg: dict, runner=None):
    session = docker.DockerSession(cfg, runner or run)
    session.verify()
    if not session.verified:
        raise MaintenanceError(
            "Docker could not be verified: " + "; ".join(session.errors or ["unknown"])
        )
    return session


def gather(cfg: dict, session, state: dict) -> View:
    """Read Docker and T3, and work out whose each resource is."""
    snapshot = load_t3_snapshot(cfg=cfg)
    if not snapshot.verified:
        raise MaintenanceError("T3 state is unavailable or incomplete")
    _check_schema()
    registry = Registry.load()
    if registry.load_failed:
        raise MaintenanceError("the ownership registry cannot be read")
    found = docker.inventory(session, registry, cfg)
    if not found.ok:
        raise MaintenanceError(f"Docker could not be listed: {found.error}")
    rows = [
        *(_resource("container", item) for item in found.containers),
        *(
            _resource("network", item)
            for item in found.networks
            if item.name not in docker.BUILTIN_NETWORKS
        ),
        *(_resource("volume", item) for item in found.volumes),
        *(_resource("image", item) for item in found.images),
    ]
    view = View(session, snapshot, state, rows, cfg["docker"]["settled_grace_minutes"])
    containers = {row.identity: row for row in view.of("container")}
    for row in rows:
        if row.kind == "image":
            row.containers = list(row.item.container_references)
        elif row.kind == "volume":
            row.containers = list(row.item.attached)
        elif row.kind == "network":
            row.containers = sorted(
                {
                    *row.item.attached,
                    *(
                        other.identity
                        for other in containers.values()
                        if row.identity in other.item.networks
                        or row.names[0] in other.item.networks
                    ),
                }
            )
    images = {row.identity: row for row in view.of("image")}
    _leave_behind(view)
    _time_notes(view)
    for row in rows:
        _direct_owners(row, cfg, snapshot, state, images)
        _from_notes(row, state)
    _ask_history(view)
    for row in rows:
        for identity in row.containers:
            other = containers.get(identity)
            if other is None:
                row.decide("keep", "its container could not be identified")
                continue
            for task in {*other.owners, *other.users, *other.suspects}:
                row.used_by(task, f"used by container {other.names[0]}", iso())
            if _made_together(row, other):
                row.provisional |= other.provisional
                for task in other.owners:
                    row.made_by(task, f"made with container {other.names[0]}")
    _remember(view)
    return view


def _made_together(row: Resource, container: Resource) -> bool:
    """Docker makes a missing volume or network when it makes a container."""
    if row.kind not in {"volume", "network"} or not (row.created and container.created):
        return False
    same = row.project is not None and row.project == container.project
    seconds = TOGETHER_COMPOSE if same else TOGETHER
    return (
        container.created - timedelta(seconds=seconds)
        <= row.created
        <= container.created + timedelta(seconds=1)
    )


def _direct_owners(row: Resource, cfg: dict, snapshot, state: dict, images) -> None:
    item = row.item
    prefix = cfg["ownership"]["label_prefix"]
    task = (item.labels or {}).get(f"{prefix}.task-id")
    if task and row.kind == "container":
        # ``docker commit`` copies labels into an image, and every container
        # made from that image inherits them. That proves nothing.
        image = images.get(item.image_id)
        if image is None or (image.item.labels or {}).get(f"{prefix}.task-id") == task:
            row.suspects[task] = "its label may come from its image"
            task = None
    if task and row.kind != "image":
        row.made_by(task, "task label")
    if item.ownership and item.ownership.owned and item.ownership.task_id:
        if row.kind != "container" or item.ownership.task_id not in row.suspects:
            row.made_by(item.ownership.task_id, "adopted for this task")
    if row.kind == "container":
        tasks, _shared, _evidence = _association_from_mounts(item, cfg, snapshot)
        for task in tasks:
            evidence = "its files are in this task's worktree"
            thread = snapshot.threads[task]
            ended = thread.deleted_at or thread.settled_at
            if row.created and (ended is None or row.created <= ended):
                row.made_by(task, evidence)
            else:
                row.suspects[task] = evidence
    known = state["known"].get(row.key or "", {})
    for task, evidence in known.get("owners", {}).items():
        row.made_by(task, evidence)
    for task, (evidence, at) in known.get("users", {}).items():
        row.used_by(task, evidence, at)
    row.suspects.update(known.get("suspects", {}))


def _spelled(row: Resource, names) -> bool:
    """Whether one of these arguments of a command means this resource."""
    if not row.spellings:
        row.spellings = {*row.names}
        if row.kind == "image":
            row.spellings |= {dockercli.image_name(name) for name in row.names}
            digests = [entry.rpartition("@")[2] for entry in row.item.repo_digests]
            row.spellings |= {row.identity, *digests}
    for name in names:
        if name in row.spellings:
            return True
        if row.kind == "volume":
            continue
        digest = name.rpartition("@")[2]
        if row.kind == "image" and (
            digest in row.spellings or dockercli.image_name(name) in row.spellings
        ):
            return True
        if HEX.fullmatch(digest):
            bare = row.identity.removeprefix("sha256:")
            if bare.startswith(digest.removeprefix("sha256:")):
                return True
    return False


def _within(row: Resource, start, end) -> bool:
    if not (row.created and start and end):
        return False
    if row.kind == "volume":  # Docker gives these in whole seconds.
        start = start.replace(microsecond=0)
    return start <= row.created <= end


def _all_named(row: Resource, makes: dict) -> bool:
    """An extra name on an image shows that somebody else wants it."""
    made = makes.get(row.kind) or []
    if row.kind != "image":
        return row.names[0] in made
    made = set(map(dockercli.image_name, made))
    return bool(row.names) and {dockercli.image_name(n) for n in row.names} <= made


def _used(row: Resource, entry: dict) -> bool:
    return bool(
        (row.project and row.project == entry.get("project"))
        or entry.get("image") == row.identity
        or _spelled(row, entry.get("uses") or [])
    )


def _from_notes(row: Resource, state: dict) -> None:
    """What the wrapper noted about the command that made or used this."""
    for entry in state["notes"].values():
        task, at = entry["task"], entry.get("end") or iso()
        if _used(row, entry):
            row.used_by(task, "its Docker command used this", at)
        if entry["live"]:
            if row.kind == "image" and entry.get("builds"):
                row.used_by(task, "its build is running", at)
            continue
        if _spelled(row, entry.get("copies") or []) and row.kind == "image":
            row.suspects[task] = "made by hand, so nothing can build it again"
            continue
        if entry.get("elsewhere"):
            continue  # It made nothing here, or that could not be shown.
        # A build names its image, so its time does not matter. One without a
        # name is known by its id alone.
        if row.kind == "image" and entry.get("image") == row.identity:
            tags = [
                name
                for other in state["notes"].values()
                if other["task"] == task
                for name in other.get("tags") or []
            ]
            made = [*(entry.get("makes") or {}).get("image", []), *tags]
            if not row.names or _all_named(row, {"image": made}):
                row.made_by(task, "built by this task")
            continue
        if not _within(
            row, parse_timestamp(entry["at"]), parse_timestamp(entry["end"])
        ):
            continue
        named = _all_named(row, entry.get("makes") or {})
        if row.project and row.kind != "image":
            named = row.project == entry.get("project")
            if row.kind == "container":
                named = named and _same_folder(row, entry.get("directory"))
            else:
                named = named and row.names[0] in (entry["makes"].get(row.kind) or [])
        if named:
            row.made_by(task, "its Docker command made this")
            row.provisional |= not entry.get("timed")


def _same_folder(row: Resource, directory: str | None) -> bool:
    found = (row.item.labels or {}).get(f"{PROJECT}.working_dir")
    return bool(
        directory and found and os.path.realpath(found) == os.path.realpath(directory)
    )


def _leave_behind(view: View) -> None:
    """A client that outlives its settled task, such as ``compose up`` in the
    foreground, no longer shows that somebody needs the stack."""
    for row in view.state["notes"].values():
        thread = view.snapshot.threads.get(row["task"])
        if not row["live"] or thread is None:
            continue
        ended = thread.deleted_at or thread.settled_at or thread.archived_at
        start = parse_timestamp(row["at"])
        if ended is None or start > ended:
            continue
        if view.snapshot.workspace_released(row["task"], view.grace)[0]:
            row["live"] = False
            row["end"] = iso(min(ended, start + timedelta(hours=1)))


def _time_notes(view: View) -> None:
    """Take the end of a noted command from T3, which knows it exactly.

    The wrapper turns into the command, so it cannot write the end down. Until
    T3 has recorded the command, the end is when a run first found it ended.
    """
    waiting = [
        row
        for row in view.state["notes"].values()
        if not row["live"]
        and not row.get("timed")
        and (row.get("makes") or row.get("project"))
        and not row.get("elsewhere")
    ]
    if not waiting:
        return
    with _database() as conn:
        for row in waiting:
            start = parse_timestamp(row["at"])
            commands = conn.execute(
                "SELECT json_extract(payload_json, '$.completedAt'), "
                f"json_extract(payload_json, '$.input') LIKE '%docker%' FROM {ITEMS} "
                "WHERE thread_id = ? AND type = 'command_execution' "
                "AND updated_at >= ? "
                "AND json_extract(payload_json, '$.startedAt') <= ? "
                "AND json_extract(payload_json, '$.completedAt') >= ?",
                (
                    row["task"],
                    iso(start),
                    iso(start + timedelta(seconds=1)),
                    iso(start),
                ),
            ).fetchall()
            # Agents run commands side by side. Those that mention Docker come
            # first; the rest may be scripts that called it.
            ends = [end for end, docker_ in commands if docker_]
            found = max(ends or [end for end, _docker in commands], default=None)
            latest = min(parse_timestamp(row["end"]), start + timedelta(hours=1))
            if found and parse_timestamp(found):
                row["end"] = iso(min(latest, parse_timestamp(found)))
                row["timed"] = True
            elif _older(row["at"], hours=1):
                row["end"], row["timed"] = iso(latest), True


def _remember(view: View) -> None:
    """Keep evidence that can vanish, such as the container of a volume."""
    before = view.state["known"]
    view.state["known"] = {
        row.key: {
            "owners": {} if row.provisional else row.owners,
            "users": row.users,
            "suspects": row.suspects,
            # T3 writes a command down with some delay, so ask again at first.
            "asked": before.get(row.key, {}).get("asked", False)
            or (row.created is not None and _older(iso(row.created), hours=1)),
        }
        for row in view.rows
        if row.key
    }


@contextmanager
def _database():
    """T3's state, read-only. Any failure stops the whole stage."""
    path = Path(config.state_db_path())
    try:
        conn = sqlite3.connect(
            f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=5
        )
        try:
            conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise MaintenanceError(f"T3 history could not be read: {exc}") from exc


def _check_schema() -> None:
    """Notice when T3 renames what protects resources of an open task."""
    with _database() as conn:
        filled, commands = conn.execute(
            f"SELECT EXISTS(SELECT 1 FROM {ITEMS}), "
            f"EXISTS(SELECT 1 FROM {ITEMS} WHERE type = 'command_execution' "
            "AND json_extract(payload_json, '$.input') IS NOT NULL)"
        ).fetchone()
        orphans = conn.execute(
            "SELECT EXISTS(SELECT 1 FROM orchestration_v2_projection_threads WHERE "
            "thread_id LIKE 'thread:%' AND json_type(payload_json, '$.lineage') IS NULL)"
        ).fetchone()[0]
    if (filled and not commands) or orphans:
        raise MaintenanceError(
            "T3 stores its history in a form this version cannot read"
        )


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _mentions(row: Resource, text: str) -> bool:
    """Whether a text may mean this resource. Generous, as it only protects."""
    anonymous = row.kind == "volume" and row.item.anonymous
    names = [] if anonymous else [*row.names]
    for name in [*names, *([row.project] if row.project else [])]:
        word, after = re.escape(name), r"[\w.-]|:(?!/|r[ow]\b)"
        if row.kind == "image" and name.endswith(":latest"):
            word, after = re.escape(name[:-7]) + "(?::latest)?", r"[\w.:-]"
        if re.search(rf"(?<![\w./-]){word}(?!{after})", text):
            return True
    bare = row.identity.removeprefix("sha256:")
    return any(
        bare.startswith(found) or (row.kind == "image" and _spelled(row, [found]))
        for found in re.findall(r"(?<!\w)[0-9a-f]{6,64}(?!\w)", text)
    )


def _ask_history(view: View) -> None:
    """Find the command that was running when an unlabelled resource appeared.

    The answer does not change, so each resource is looked up once.
    """
    known = view.state["known"]
    open_rows = [
        row
        for row in view.rows
        if not row.owners
        and row.created
        and not known.get(row.key or "", {}).get("asked")
    ]
    if not open_rows:
        return
    with _database() as conn:
        for row in open_rows:
            # Docker gives the times of volumes in whole seconds.
            slack = timedelta(seconds=1 if row.kind == "volume" else 0)
            start, end = iso(row.created + slack), iso(row.created)
            found = conn.execute(
                f"SELECT thread_id, json_extract(payload_json, '$.input') "
                f"FROM {ITEMS} WHERE type = 'command_execution' "
                "AND updated_at >= ? "
                "AND json_extract(payload_json, '$.startedAt') <= ? "
                "AND COALESCE(json_extract(payload_json, '$.completedAt'), '9') >= ?",
                (end, start, end),
            ).fetchall()
            elsewhere = {
                note["task"]
                for note in view.state["notes"].values()
                if note.get("elsewhere")
                and parse_timestamp(note["at"]) <= row.created + slack
                and row.created <= (parse_timestamp(note.get("end")) or utcnow())
            }
            _judge(row, [(task, _text(text)) for task, text in found], elsewhere)


def _judge(row: Resource, found: list[tuple[str, str]], elsewhere=()) -> None:
    """Sort the tasks that ran something when this resource appeared.

    Tasks in ``elsewhere`` were working on another daemon at the time, which
    the text of their commands does not always show.
    """
    calls = [(task, text, dockercli.commands(text)) for task, text in found]
    for task, _text_, commands in calls:
        if task in elsewhere:
            for command in commands:
                command.happened_elsewhere()
    if row.kind == "image":
        for task, _text_, commands in calls:
            if any(
                _spelled(row, command.copies)
                or (not row.names and command.verb in {"commit", "import", "load"})
                for command in commands
            ):
                row.suspects[task] = "made by hand, so nothing can build it again"
                return
    for task, text, commands in calls:
        if any(_makes(row, command, text) for command in commands):
            row.made_by(task, "its Docker command made this at the time")
    for task, text, _commands in calls:
        if USES.search(text):
            row.used_by(
                task, "its Docker command was running at the time", iso(row.created)
            )
        else:
            row.suspects[task] = "a command of this task was running at the time"


def _makes(row: Resource, command: dockercli.Command, text: str) -> bool:
    if row.kind == "image" and not row.names:
        return command.builds
    if _all_named(row, command.makes):
        return True
    if not command.compose or not row.project or row.kind == "image":
        return False
    folder = (row.item.labels or {}).get(f"{PROJECT}.working_dir")
    return command.project == row.project or bool(
        command.project is None and folder and folder in text
    )


# --- Decisions ---------------------------------------------------------------


def _family(snapshot, task: str) -> set[str]:
    """A task with the tasks it works for and its own subagents."""
    found, pending = set(), [task]
    children: dict[str, list[str]] = {}
    for thread in snapshot.threads.values():
        if thread.parent_id:
            children.setdefault(thread.parent_id, []).append(thread.id)
    while pending:
        current = pending.pop()
        if current in found:
            continue
        found.add(current)
        pending += children.get(current, [])
        thread = snapshot.threads.get(current)
        if thread and thread.parent_id:
            pending.append(thread.parent_id)
    return found


def unfinished(view: View, task: str) -> str | None:
    """Why a task may still need its Docker resources, or None."""
    for member in sorted(_family(view.snapshot, task)):
        done, reason = view.snapshot.workspace_released(member, view.grace)
        if not done:
            return f"task {member}: {reason}"
        if any(
            entry["live"] and entry["task"] == member
            for entry in view.state["notes"].values()
        ):
            return f"task {member}: a Docker command is running"
        used = view.state["active"].get(member)
        if used and not _older(used, minutes=view.grace):
            return f"task {member}: used Docker less than {view.grace} minutes ago"
    return None


def _protection(row: Resource, cfg: dict, state: dict) -> str | None:
    """Why a resource stays whatever happens to its tasks."""
    item = row.item
    if row.key is None:
        return "Docker gave no creation time for it"
    if mark := state["kept"].get(row.mark):
        return f"marked persistent: {mark.get('reason') or 'no reason given'}"
    for name in row.names or [None]:
        if excluded := exclusion_match(row.kind, row.identity, name, cfg):
            return excluded
    labels = item.labels or {}
    if labels.get(f"{cfg['ownership']['label_prefix']}.persistent") not in (
        None,
        "false",
    ):
        return "labelled persistent"
    if protected := docker.label_protection(labels, cfg):
        return protected
    if item.ownership and (item.ownership.malformed or item.ownership.conflict):
        return item.ownership.reason or "its ownership records disagree"
    if any(name.startswith("com.docker.swarm.") for name in labels):
        return "managed by Docker Swarm"
    if row.kind == "container" and not item.mounts_complete():
        return "its mounts could not be read"
    if row.kind == "network" and item.driver != "bridge":
        return f"it uses the network driver {item.driver}"
    if row.kind == "volume":
        if item.driver != "local" or item.driver_options:
            return "its data may be stored outside Docker"
        if item.uncertain_bind_references:
            return "a container may mount it by path"
        if problems := volume_path_protections(item.mountpoint, cfg):
            return problems[0]
    return None


def _open_commands(view: View) -> dict[str, list[tuple[str, str]]]:
    """Docker commands of the tasks that are not finished, with their times."""
    tasks = [
        task
        for task, thread in view.snapshot.threads.items()
        if thread.deleted_at is None and unfinished(view, task)
    ]
    found: dict[str, list[tuple[str, str]]] = {}
    with _database() as conn:
        for task in tasks:
            for raw, at in conn.execute(
                f"SELECT json_extract(payload_json, '$.input'), updated_at FROM {ITEMS} "
                "WHERE thread_id = ? AND type = 'command_execution'",
                (task,),
            ):
                text = _text(raw).replace("\\\n", " ").replace("\\n", "\n")
                if not USES.search(text):
                    continue
                # Compose names a project after its folder.
                folders = re.findall(r"(?:\bcd|-f|--project-directory)\s+(\S+)", text)
                extra = " ".join(folders).replace("/", " ")
                for line in re.split(r"[\n;|&]+", text):
                    if USES.search(line):
                        line = f"{line} {extra}" if "compose" in line else line
                        found.setdefault(task, []).append((line, at))
    return found


def decide(view: View, cfg: dict) -> None:
    """Give every resource a status: remove, keep or approve."""
    since = parse_timestamp(view.state.get("since")) or utcnow()
    in_use = _open_commands(view)
    for row in view.rows:
        if row.status:
            continue
        if reason := _protection(row, cfg, view.state):
            row.decide("keep", reason)
            continue
        approval = view.state["approved"].get(row.key)
        since_approval = approval["at"] if approval else ""
        gone = [
            task
            for task in {**row.owners, **row.users}
            if task not in view.snapshot.threads
        ]
        waiting = next(
            filter(None, (unfinished(view, t) for t in row.owners if t not in gone)),
            None,
        )
        # Somebody who approves knows about the uses so far, not about later ones.
        user = next(
            (
                f"{reason}; {evidence}"
                for task, (evidence, at) in row.users.items()
                if task not in gone and at > since_approval
                if (reason := unfinished(view, task))
            ),
            None,
        )
        mentioned = next(
            (
                task
                for task, lines in in_use.items()
                if any(
                    at > since_approval and _mentions(row, line) for line, at in lines
                )
            ),
            None,
        )
        old = row.created is None or row.created < since
        if waiting or user:
            row.decide("keep", waiting or user)
        elif mentioned:
            # For things older than the policy a person may know better.
            row.decide(
                "approve" if old and not approval else "keep",
                f"task {mentioned} is open and used this name",
            )
        elif approval:
            row.decide("remove", "approved by a person")
        elif gone:
            row.decide("approve", f"T3 no longer knows task {gone[0]}")
        elif not row.owners:
            hint = next(iter(row.suspects.values()), "")
            row.decide(
                "approve",
                hint if "by hand" in hint else "no task is known to have made it",
            )
        elif old and row.kind == "volume":
            row.decide("approve", "holds data and is older than this policy")
        elif old and row.kind == "container":
            row.decide("approve", "is older than this policy")
        else:
            row.decide("remove", "every task that made or used it is finished")
    _agree(view)


def _agree(view: View) -> None:
    """Nothing goes while something that stays depends on it."""
    containers = {row.identity: row for row in view.of("container")}
    changed = True

    def hold(row: Resource, other: Resource, text: str) -> None:
        nonlocal changed
        if row.status == "remove" or (row.status, other.status) == ("approve", "keep"):
            row.root = other.root or f"{other.title}: {other.reason}"
            why = f"; {other.root}" if other.root else f": {other.reason}"
            row.decide(other.status, f"{text} {other.title}{why}")
            changed = True

    while changed:
        changed = False
        for row in view.rows:
            for identity in row.containers:
                other = containers.get(identity)
                if other and other.status != "remove":
                    hold(row, other, "used by")
                # A container goes together with the data that was made for it.
                own = row.kind == "volume" and row.owners
                if other and own and row.status == "approve":
                    hold(other, row, "uses")
        # The services of a stack work together or not at all.
        for row in containers.values():
            for other in containers.values():
                if row.project and row.project == other.project and row is not other:
                    if other.status != "remove":
                        hold(row, other, "same stack as")


def units(view: View) -> list[list[Resource]]:
    """What has to go together: a stack, or a container with what only it uses."""
    rows = [row for row in view.rows if row.status == "remove"]
    containers = {row.identity: row for row in rows if row.kind == "container"}
    group = {id(row): {id(row)} for row in rows}
    by_id = {id(row): row for row in rows}

    def join(one: Resource, two: Resource) -> None:
        merged = group[id(one)] | group[id(two)]
        for member in merged:
            group[member] = merged

    for row in rows:
        if row.kind in {"network", "volume"}:
            for identity in row.containers:
                if identity in containers:
                    join(row, containers[identity])
        for other in rows:
            if row.kind != "image" != other.kind and row.project:
                if row.project == other.project:
                    join(row, other)
    order = {"container": 0, "network": 1, "volume": 2, "image": 3}
    seen, result = set(), []
    # Images last: by then the containers that used them are gone.
    for row in sorted(rows, key=lambda item: order[item.kind]):
        if id(row) not in seen:
            seen |= group[id(row)]
            members = [by_id[member] for member in group[id(row)]]
            result.append(
                sorted(members, key=lambda item: (order[item.kind], item.title))
            )
    return result


# --- Removal -----------------------------------------------------------------


def _describe(row: Resource) -> dict:
    result = {
        "path": row.title,
        "kind": row.kind,
        "id": row.identity,
        "tasks": row.owners
        or {task: evidence for task, (evidence, _at) in row.users.items()}
        or row.suspects,
        "reason": row.reason,
        "bytes": row.size,
        "created": iso(row.created) if row.created else None,
    }
    if row.project:
        result["compose_project"] = row.project
    return result


def _recipe(row: Resource) -> dict:
    """What a resumed task needs to know to make this again. No secrets."""
    labels = row.item.labels or {}
    found = {**_describe(row), "at": iso()}
    if row.kind == "container":
        found["compose"] = {
            name: labels[f"{PROJECT}.{name}"]
            for name in ("working_dir", "config_files")
            if f"{PROJECT}.{name}" in labels
        }
        found["image_id"] = row.item.image_id
    if row.kind == "image":
        found["tags"] = row.names
        found["digests"] = row.item.repo_digests
        found["revision"] = labels.get("org.opencontainers.image.revision")
    return found


def _log_removal(rows: list[Resource]) -> None:
    previous = load_json(removed_path(), missing_ok=True) or []
    if not isinstance(previous, list):
        raise MaintenanceError(f"{removed_path()} is damaged; move it away")
    atomic_write_json(removed_path(), [*previous, *map(_recipe, rows)][-KEPT_REMOVALS:])


def _call(session, *args: str, timeout: int = 120) -> str | None:
    proc = session.call(["docker", *args], timeout=timeout, mutating=True)
    if proc.returncode == 0 or "no such" in failure(proc).lower():
        return None
    return failure(proc)


def _continued(view: View, cfg: dict, rows: list[Resource], start: str) -> bool:
    """Whether somebody needs these again since the removal began."""
    view.snapshot = load_t3_snapshot(cfg=cfg)
    if not view.snapshot.verified:
        return True
    # Stopping a container also ends the client that waits for it. So only
    # commands that began meanwhile count as a new use.
    active = dict(view.state["active"])
    _absorb_notes(view.state)
    view.state["active"] = active
    fresh = [note for note in view.state["notes"].values() if note["at"] >= start]
    for note_ in fresh:
        active[note_["task"]] = max(note_["at"], active.get(note_["task"], ""))
    _leave_behind(view)
    for row in rows:
        if any(_used(row, entry) for entry in fresh):
            return True
        for task in row.owners:
            known = task in view.snapshot.threads
            if (known or row.key not in view.state["approved"]) and unfinished(
                view, task
            ):
                return True
    return False


def _remove_unit(view: View, cfg: dict, rows: list[Resource]) -> str | None:
    """Take one group away, or put it back when its task continues."""
    session, start = view.session, iso()
    session.assert_daemon_identity()
    _log_removal(rows)
    running = [row for row in rows if row.kind == "container" and row.item.running]
    seconds = cfg["dedicated"]["stop_timeout_seconds"]
    if running:
        # If this run dies half-way, the next one knows what it had stopped.
        view.state["stopping"] = {row.identity: start for row in running}
        _save(view.state)
    stopped = []
    for row in running:
        done, error = docker.stop_container(session, row.identity, seconds)
        if not done:
            return f"{row.title} could not be stopped: {error}; " + _restart(
                view, stopped
            )
        stopped.append(row)
    # Stopping takes a while. Ask once more before anything is lost.
    if stopped and _continued(view, cfg, rows, start):
        return "its task continued; " + _restart(view, stopped)
    view.state["stopping"] = {}
    for row in rows:
        error = None
        if row.kind == "container":
            error = _call(session, "rm", row.identity)
        elif row.kind == "network":
            error = _call(session, "network", "rm", row.identity)
        elif row.kind == "volume":
            error = _call(session, "volume", "rm", row.identity)
        else:
            # An image with several names goes one name at a time.
            for name in row.names or [row.identity]:
                error = error or _call(session, "image", "rm", "--no-prune", name)
        if error:
            return f"{row.title}: {error}"
    return None


def _restart(view: View, rows: list[Resource]) -> str:
    """Start containers again, and say plainly which ones did not."""
    failed = []
    for row in rows:
        proc = view.session.call(
            ["docker", "start", row.identity], timeout=120, mutating=True
        )
        if proc.returncode:
            failed.append(f"{row.title} could not be started again: {failure(proc)}")
        else:
            view.state["stopping"].pop(row.identity, None)
    return "; ".join(failed) or "the containers were started again"


def _finish_restart(view: View, report: dict) -> None:
    """Start what an interrupted run stopped and a task needs after all."""
    left = {
        row.identity: row
        for row in view.of("container")
        if row.identity in view.state["stopping"]
        and row.status == "keep"
        and not row.item.running
    }
    view.state["stopping"] = {
        name: at for name, at in view.state["stopping"].items() if name in left
    }
    if left:
        report["errors"].append(
            "an interrupted cleanup had stopped containers that are needed; "
            + _restart(view, list(left.values()))
        )
        # One more try would only repeat the same failure.
        view.state["stopping"] = {}


def sweep(cfg: dict, runner=None, *, apply: bool) -> dict:
    report = {
        "removed": [],
        "eligible": [],
        "protected": [],
        "needs_approval": [],
        "errors": [],
    }
    if not cfg["capabilities"]["docker"]:
        return report
    session = connect(cfg, runner)
    with lock(shared=not apply) as obtained:
        if not obtained:
            raise MaintenanceError("Docker commands are still starting; trying later")
        state = load_state()
        done = _absorb_notes(state)
        if apply:
            state.setdefault("since", iso())
        view = gather(cfg, session, state)
        decide(view, cfg)
        if apply:
            _finish_restart(view, report)
            _forget_old(view)
            _save(state, done)
    sizes = _measure(session, view)
    lists = {"keep": "protected", "approve": "needs_approval"}
    for row in view.rows:
        if row.status in lists:
            report[lists[row.status]].append(_describe(row))
        elif not apply:
            report["eligible"].append(_describe(row))
    if apply:
        for unit in units(view):
            resources.check_stop()
            _remove_checked(cfg, session, [row.key for row in unit], sizes, report)
        _build_cache(cfg, session, view, report)
    return report


def _measure(session, view: View) -> dict:
    """Sizes as Docker reports them. Images count what no other image shares."""
    usage = docker.disk_usage(session)
    for row in view.rows:
        if row.kind == "volume":
            row.size = usage["volumes"].get(row.identity) or 0
        elif row.kind == "image":
            bare = row.identity.removeprefix("sha256:")
            unique = usage["image_unique_bytes"]
            row.size = next(
                (
                    size
                    for name, size in unique.items()
                    if name and bare.startswith(name)
                ),
                0,
            )
    return {row.key: row.size for row in view.rows}


def _remove_checked(
    cfg: dict, session, keys: list[str], sizes: dict, report: dict
) -> None:
    """Judge a group again under the lock, and remove it if nothing changed."""
    with lock() as obtained:
        if not obtained:
            return
        state = load_state()
        done = _absorb_notes(state)
        view = gather(cfg, session, state)
        decide(view, cfg)
        unit = next(
            (unit for unit in units(view) if {row.key for row in unit} == set(keys)),
            None,
        )
        if unit is None or (unit[0].kind == "image" and unit[0].containers):
            # Something changed. The next run looks at it afresh.
            return
        for row in unit:
            row.size = sizes.get(row.key, 0)
        error = _remove_unit(view, cfg, unit)
        left = {row.key for row in gather(cfg, session, state).rows}
        for row in unit:
            if row.key not in left:
                report["removed"].append(_describe(row))
                state["approved"].pop(row.key, None)
        if error:
            report["errors"].append(error)
        _save(state, done)


def _forget_old(view: View) -> None:
    """Drop notes about things that no longer exist."""
    state = view.state
    for name, live in (
        ("approved", {row.key for row in view.rows}),
        ("kept", {row.mark for row in view.rows}),
    ):
        state[name] = {key: row for key, row in state[name].items() if key in live}
    needed = {
        task for task in view.snapshot.threads if unfinished(view, task) is not None
    }
    state["notes"] = {
        name: row
        for name, row in state["notes"].items()
        if row["live"] or row["task"] in needed or not _older(row["at"], days=7)
    }
    state["active"] = {
        task: at for task, at in state["active"].items() if not _older(at, days=7)
    }


def _build_cache(cfg: dict, session, view: View, report: dict) -> None:
    """Empty the build cache when no open task has built anything."""
    if not cfg["capabilities"]["buildkit"] or any(
        BUILDS.search(line)
        for lines in _open_commands(view).values()
        for line, _at in lines
    ):
        return
    # T3 records a command when it ends; the wrapper noted it when it began.
    notes = dict(view.state["notes"])
    _absorb_notes({**view.state, "notes": notes, "active": {}})
    if any(
        row.get("builds") and unfinished(view, row["task"]) for row in notes.values()
    ):
        return
    size = docker.disk_usage(session)["build_cache_bytes"]
    if not size:
        return
    done, reason, _details = docker.verify_buildx_builder(session)
    if not done:
        report["errors"].append(f"build cache: {reason}")
        return
    # Without the lock: this can take minutes, BuildKit spares what a build
    # uses, and a build that misses a layer makes it again.
    session.assert_daemon_identity()
    proc = docker._buildx_call(
        session,
        ["docker", "buildx", "prune", "--force", "--all"]
        + ["--filter", f"until={view.grace}m", "--builder", "default"],
        timeout=600,
    )
    if proc.returncode:
        report["errors"].append(f"build cache: {failure(proc)}")
        return
    left = docker.disk_usage(session)["build_cache_bytes"]
    if left is not None and left < size:
        report["removed"].append(
            {
                "path": "build cache",
                "kind": "build-cache",
                "bytes": size - left,
                "reason": "no open task has built an image",
            }
        )


# --- Choices a person makes --------------------------------------------------


def choose(
    cfg: dict,
    action: str,
    names: list[str],
    reason: str = "",
    runner=None,
    *,
    apply: bool,
) -> dict:
    """Approve, keep or release resources named KIND:NAME, project:P or task:ID."""
    session = connect(cfg, runner)
    with lock() as obtained:
        if not obtained:
            raise MaintenanceError("Docker commands are still starting; try again")
        state = load_state()
        done = _absorb_notes(state)
        view = gather(cfg, session, state)
        decide(view, cfg)
        chosen: list[Resource] = []
        for name in names:
            found = [row for row in view.rows if _matches(row, name)]
            if action == "approve":
                found = [row for row in found if row.status == "approve"]
            if not found:
                raise MaintenanceError(f"nothing to {action} is called {name}")
            if action == "approve":
                # A container and its data go together.
                users = {row.identity for row in found}
                found += [
                    row
                    for row in view.of("volume")
                    if row.status == "approve" and users & set(row.containers)
                ]
            for row in found:
                if row not in chosen:
                    chosen.append(row)
        if any(row.key is None for row in chosen):
            raise MaintenanceError("Docker gave no creation time for one of these")
        if apply:
            for row in chosen:
                if action == "approve":
                    state["approved"][row.key] = {"at": iso(), "name": row.title}
                elif action == "keep":
                    state["kept"][row.mark] = {
                        "at": iso(),
                        "name": row.title,
                        "reason": reason,
                    }
                    state["approved"].pop(row.key, None)
                else:
                    state["kept"].pop(row.mark, None)
            _save(state, done)
    return {
        "action": action,
        "applied": apply,
        "resources": list(map(_describe, chosen)),
    }


def _matches(row: Resource, name: str) -> bool:
    kind, _, value = name.partition(":")
    if not value:
        raise MaintenanceError(f"{name}: write KIND:NAME, project:NAME or task:ID")
    if kind == "project":
        return row.project == value
    if kind == "task":
        return any(value in found for found in (row.owners, row.users, row.suspects))
    bare = row.identity.removeprefix("sha256:")
    short = re.fullmatch(r"[0-9a-f]{12,64}", value.removeprefix("sha256:"))
    return row.kind == kind and (
        value in row.names
        or value == row.identity
        or bool(short and bare.startswith(short[0]) and LONG_ID.fullmatch(bare))
    )


def removed(task: str | None = None) -> list[dict]:
    """What was taken away, so that a resumed task can make it again."""
    rows = load_json(removed_path(), missing_ok=True) or []
    return [row for row in rows if task is None or task in (row.get("tasks") or {})]
