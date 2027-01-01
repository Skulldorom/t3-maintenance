"""Remove what finished tasks left in Docker.

Docker on a dedicated host serves agent tasks. So a container, network, volume
or image belongs to the tasks that made or used it, and goes when all of them
are finished, unless somebody marked it persistent. Disk usage plays no part.

Who made a resource is known from, in this order: its task label, an adoption,
the worktree its Compose project or bind mounts live in, and what the Docker
wrapper noted. T3's own history of commands covers resources made without the
wrapper. Anything else waits for a person, and so does data or a running
container that is older than this policy.

T3 offers no lock. The wrapper that agents run instead of ``docker`` takes a
shared lock and leaves a note before each command; a removal holds the lock
exclusively and reads all evidence again under it. So a command either comes
first and protects its resources, or waits and finds them gone.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from . import config, docker, resources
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
LOCK_SECONDS = 60

# Docker commands that make or use something. Listing and removing do neither.
_VERBS = (
    r"(?:run|create|start|restart|unpause|exec|build|pull|tag|load|import|commit"
    r"|up|watch|bake)"
)
_TOOL = r"(?:\bdocker(?:-compose)?\b|\bcompose\b|\$\{?DC\b)"
USES = re.compile(rf"{_TOOL}.*?\s{_VERBS}(?=\s|$)", re.DOTALL)
BUILDS = re.compile(rf"{_TOOL}.*?\s(?:build|bake|commit|up)(?=\s|$)", re.DOTALL)


# --- State shared with the wrapper -------------------------------------------


def state_path() -> Path:
    return config.state_dir() / "task-docker.json"


def notes_path() -> Path:
    return config.state_dir() / "task-docker-notes.jsonl"


def removed_path() -> Path:
    return config.state_dir() / "task-docker-removed.json"


def builds_dir() -> Path:
    return config.state_dir() / "task-docker-builds"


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


def note(task: str, *, project: str | None = None, build: str | None = None) -> None:
    """Called by the wrapper, under the shared lock, before a command starts."""
    row = {"at": iso(), "task": task, "project": project, "build": build}
    line = json.dumps({key: value for key, value in row.items() if value}) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
    handle = os.open(notes_path(), flags, 0o600)
    try:
        os.write(handle, line.encode())
    finally:
        os.close(handle)


def load_state() -> dict:
    state = load_json(state_path(), missing_ok=True)
    if state is None:
        state = {}
    sections = ("known", "approved", "kept", "projects", "builds", "active")
    if not isinstance(state, dict) or any(
        not isinstance(state.get(name, {}), dict) for name in sections
    ):
        # It holds what people marked persistent, so guessing is not an option.
        raise MaintenanceError(f"{state_path()} is damaged; restore or remove it")
    for name in sections:
        state.setdefault(name, {})
    return state


def _absorb_notes(state: dict) -> None:
    """Merge what the wrapper wrote. The caller holds the lock."""
    try:
        text = notes_path().read_text("utf-8")
    except FileNotFoundError:
        text = ""
    for line in text.splitlines():
        try:
            row = json.loads(line)
            task, at = str(row["task"]), str(row["at"])
        except (ValueError, KeyError, TypeError):
            continue
        state["active"][task] = max(at, state["active"].get(task, ""))
        if row.get("project"):
            state["projects"].setdefault(str(row["project"]), {})[task] = at
        if row.get("build"):
            # Filled in once the build succeeds, perhaps hours later.
            state["builds"].setdefault(str(row["build"]), {"task": task, "at": at})
    for name, row in list(state["builds"].items()):
        if row.get("image"):
            continue
        path = builds_dir() / Path(name).name
        try:
            image = path.read_text("utf-8").strip()
        except FileNotFoundError:
            image = ""
        if re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            row["image"] = image
        elif _older(row.get("at"), days=7):
            del state["builds"][name]


def _older(value, **span) -> bool:
    moment = parse_timestamp(value)
    return moment is None or utcnow() - moment > timedelta(**span)


def _save(state: dict) -> None:
    """Write the merged state, then drop the notes it now contains."""
    atomic_write_json(state_path(), state)
    for path in (notes_path(),):
        path.unlink(missing_ok=True)
    for name, row in state["builds"].items():
        if row.get("image"):
            (builds_dir() / Path(name).name).unlink(missing_ok=True)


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
    suspects: dict[str, str] = field(default_factory=dict)
    size: int = 0
    status: str = ""
    reason: str = ""
    root: str = ""

    @property
    def identity(self) -> str:
        return self.item.name if self.kind == "volume" else self.item.id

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
    for row in rows:
        _direct_owners(row, cfg, snapshot, state)
    _ask_history(view)
    for row in rows:
        for identity in row.containers:
            other = containers.get(identity)
            if other is None:
                row.decide("keep", "its container could not be identified")
                continue
            for task in other.owners:
                row.owners.setdefault(task, f"used by container {other.names[0]}")
            for task in other.suspects:
                row.suspects.setdefault(task, f"used by container {other.names[0]}")
    _remember(view)
    return view


def _direct_owners(row: Resource, cfg: dict, snapshot, state: dict) -> None:
    item, owners = row.item, row.owners
    prefix = cfg["ownership"]["label_prefix"]
    # An image hands its labels to every container made from it, so a label on
    # an image names the task that built it only if our wrapper never sets one.
    if row.kind != "image" and (task := (item.labels or {}).get(f"{prefix}.task-id")):
        owners[task] = "task label"
    if item.ownership and item.ownership.owned and item.ownership.task_id:
        owners.setdefault(item.ownership.task_id, "adopted for this task")
    if row.kind == "container":
        tasks, _shared, _evidence = _association_from_mounts(item, cfg, snapshot)
        for task in tasks:
            owners.setdefault(task, "its files are in this task's worktree")
    for task in state["projects"].get(row.project or "", {}):
        owners.setdefault(task, f"task ran Compose project {row.project}")
    if row.kind == "image":
        for build in state["builds"].values():
            if build.get("image") == row.identity:
                owners.setdefault(build["task"], "built by this task")
    known = state["known"].get(row.key or "", {})
    for task, evidence in known.get("owners", {}).items():
        owners.setdefault(task, evidence)
    row.suspects.update(known.get("suspects", {}))


def _remember(view: View) -> None:
    """Keep evidence that can vanish, such as the container of a volume."""
    before = view.state["known"]
    view.state["known"] = {
        row.key: {
            "owners": row.owners,
            "suspects": row.suspects,
            # T3 writes a command down with some delay, so ask again at first.
            "asked": before.get(row.key, {}).get("asked", False)
            or (row.created is not None and _older(iso(row.created), hours=1)),
        }
        for row in view.rows
        if row.key
    }


def _database() -> sqlite3.Connection:
    path = Path(config.state_db_path())
    conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _named(names: list[str], text: str) -> bool:
    """Whether a command spells one of these names out in full."""
    for name in names:
        base, _, label = name.rpartition(":")
        word = re.escape(name)
        if base and label == "latest":
            word = re.escape(base) + "(?::latest)?"
        if re.search(rf"(?<![\w./-]){word}(?![\w.:-])", text):
            return True
    return False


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
    try:
        conn = _database()
        try:
            for row in open_rows:
                # Docker rounds some times down to the second.
                start = iso(row.created + timedelta(seconds=1))
                end = iso(row.created - timedelta(seconds=1))
                commands = conn.execute(
                    f"SELECT thread_id, json_extract(payload_json, '$.input') "
                    f"FROM {ITEMS} WHERE type = 'command_execution' "
                    "AND updated_at >= ? "
                    "AND json_extract(payload_json, '$.startedAt') <= ? "
                    "AND COALESCE(json_extract(payload_json, '$.completedAt'), '9') >= ?",
                    (end, start, end),
                ).fetchall()
                _judge(row, [(task, _text(text)) for task, text in commands])
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise MaintenanceError(f"T3 history could not be read: {exc}") from exc


def _judge(row: Resource, commands: list[tuple[str, str]]) -> None:
    makers = [(task, text) for task, text in commands if USES.search(text)]
    names = row.names + ([row.project] if row.project else [])
    untagged = row.kind == "image" and not names
    certain = [
        task
        for task, text in makers
        if (BUILDS.search(text) if untagged else _named(names, text))
    ]
    if certain:
        # Every task that ran Docker at that moment has to be finished.
        for task, _text_ in makers:
            row.owners[task] = "its Docker command was running at the time"
    else:
        for task, _text_ in commands:
            row.suspects[task] = "a command of this task was running at the time"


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
        used = view.state["active"].get(member)
        if used and not _older(used, minutes=view.grace):
            return f"task {member}: used Docker less than {view.grace} minutes ago"
    return None


def _protection(row: Resource, cfg: dict, state: dict) -> str | None:
    """Why a resource stays whatever happens to its tasks."""
    item = row.item
    if row.key is None:
        return "Docker gave no creation time for it"
    if mark := state["kept"].get(row.key):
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


def _open_commands(view: View) -> dict[str, list[str]]:
    """Docker commands of the tasks that are not finished."""
    tasks = [
        task
        for task, thread in view.snapshot.threads.items()
        if thread.deleted_at is None and unfinished(view, task)
    ]
    if not tasks:
        return {}
    found: dict[str, list[str]] = {}
    try:
        conn = _database()
        try:
            for task in tasks:
                for (text,) in conn.execute(
                    f"SELECT json_extract(payload_json, '$.input') FROM {ITEMS} "
                    "WHERE thread_id = ? AND type = 'command_execution'",
                    (task,),
                ):
                    lines = re.split(r"[\n;|&]+", _text(text).replace("\\\n", " "))
                    for line in lines:
                        if USES.search(line):
                            found.setdefault(task, []).append(line)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise MaintenanceError(f"T3 history could not be read: {exc}") from exc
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
        approved = row.key in view.state["approved"]
        gone = [task for task in row.owners if task not in view.snapshot.threads]
        here = [task for task in row.owners if task not in gone]
        waiting = next(filter(None, (unfinished(view, t) for t in here)), None)
        names = [
            name for name in row.names if row.kind != "volume" or not row.item.anonymous
        ]
        user = next(
            (
                task
                for task, lines in in_use.items()
                if any(_named(names, line) for line in lines)
            ),
            None,
        )
        old = row.created is None or row.created < since
        if waiting:
            row.decide("keep", waiting)
        elif approved:
            row.decide("remove", "approved by a person")
        elif gone:
            row.decide("approve", f"T3 no longer knows task {gone[0]}")
        elif not row.owners:
            row.decide("approve", "no task is known to have made it")
        elif user:
            # For things older than the policy a person may know better.
            row.decide(
                "approve" if old else "keep",
                f"task {user} is open and used this name",
            )
        elif old and row.kind == "volume":
            row.decide("approve", "holds data and is older than this policy")
        elif old and row.kind == "container" and row.item.running:
            row.decide("approve", "is running and is older than this policy")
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
                # Removing the container would leave its data without a user.
                if other and row.kind == "volume" and row.status == "approve":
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
        "tasks": row.owners or row.suspects,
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


def _remove_unit(view: View, cfg: dict, rows: list[Resource]) -> str | None:
    """Take one group away, or put it back when its task continues."""
    session = view.session
    session.assert_daemon_identity()
    _log_removal(rows)
    running = [row for row in rows if row.kind == "container" and row.item.running]
    seconds = cfg["dedicated"]["stop_timeout_seconds"]
    stopped = []
    for row in running:
        done, error = docker.stop_container(session, row.identity, seconds)
        if not done:
            _restart(session, stopped)
            return f"{row.title} could not be stopped: {error}"
        stopped.append(row)
    if stopped:
        # Stopping takes a while. Ask T3 once more before anything is lost.
        view.snapshot = load_t3_snapshot(cfg=cfg)
        tasks = {task for row in rows for task in row.owners}
        approved = all(row.key in view.state["approved"] for row in rows)
        resumed = [
            task
            for task in tasks
            if (task in view.snapshot.threads or not approved)
            and unfinished(view, task)
        ]
        if not view.snapshot.verified or resumed:
            _restart(session, stopped)
            return "its task continued; the containers were started again"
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


def _restart(session, rows: list[Resource]) -> None:
    for row in rows:
        _call(session, "start", row.identity)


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
        _absorb_notes(state)
        if apply:
            state.setdefault("since", iso())
        view = gather(cfg, session, state)
        decide(view, cfg)
        if apply:
            _forget_old(view)
            _save(state)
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
        _absorb_notes(state)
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
        _save(state)


def _forget_old(view: View) -> None:
    """Drop notes about things that no longer exist."""
    state = view.state
    live = {row.key for row in view.rows}
    for name in ("approved", "kept"):
        state[name] = {key: row for key, row in state[name].items() if key in live}
    projects = {row.project for row in view.rows}
    state["projects"] = {
        name: {
            task: at
            for task, at in tasks.items()
            if name in projects or not _older(at, days=7)
        }
        for name, tasks in state["projects"].items()
        if name in projects or not all(_older(at, days=7) for at in tasks.values())
    }
    images = {row.identity for row in view.of("image")}
    state["builds"] = {
        name: row
        for name, row in state["builds"].items()
        if row.get("image") in images or not _older(row.get("at"), days=7)
    }
    state["active"] = {
        task: at for task, at in state["active"].items() if not _older(at, days=7)
    }


def _build_cache(cfg: dict, session, view: View, report: dict) -> None:
    """Empty the build cache when no open task has built anything."""
    if not cfg["capabilities"]["buildkit"] or any(
        BUILDS.search(line) for lines in _open_commands(view).values() for line in lines
    ):
        return
    # T3 records a command when it ends; the wrapper noted it when it began.
    if any(
        unfinished(view, str(row.get("task"))) for row in view.state["builds"].values()
    ):
        return
    size = docker.disk_usage(session)["build_cache_bytes"]
    if not size:
        return
    done, reason, _details = docker.verify_buildx_builder(session)
    if not done:
        report["errors"].append(f"build cache: {reason}")
        return
    with lock() as obtained:
        if not obtained or notes_path().exists():
            return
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
        _absorb_notes(state)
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
            chosen += [row for row in found if row not in chosen]
        if any(row.key is None for row in chosen):
            raise MaintenanceError("Docker gave no creation time for one of these")
        if apply:
            for row in chosen:
                if action == "approve":
                    state["approved"][row.key] = {"at": iso(), "name": row.title}
                elif action == "keep":
                    state["kept"][row.key] = {
                        "at": iso(),
                        "name": row.title,
                        "reason": reason,
                    }
                    state["approved"].pop(row.key, None)
                else:
                    state["kept"].pop(row.key, None)
            _save(state)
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
        return value in row.owners or value in row.suspects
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
