"""Automatic Docker provenance attribution for T3 Code tasks.

T3 Code exports ``T3CODE_THREAD_ID`` to terminal/agent children. Some provider
runtimes (for example a shared OpenCode server) launch tools without that
variable, but export their native session id (``OPENCODE_SESSION_ID``); T3's
read-only state database maps that id back to the conversation. This module
turns that environment into Docker labels through transparent CLI/Compose
wrappers and records optional Docker event evidence.

Labels are attribution evidence, not blind deletion permission. The lifecycle
classifier still requires a verified completed task, safe mounts/volumes,
absence of restart policies and protected labels, and retention/grace proof.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config, docker, dockercli
from .util import (
    MaintenanceError,
    atomic_write_json,
    ensure_private_dir,
    iso,
    load_json,
)

PROVENANCE_LABEL = "provenance"
VALID_PROVENANCE = {"cli-wrapper", "compose-wrapper", "event-monitor"}
EVENTS_SCHEMA = 1
DEFAULT_PREFIX = "io.t3code"
WRAPPER_MARKER = "T3-MAINT-DOCKER-WRAPPER"

# Docker global options that consume the following argument. Everything before
# the subcommand is preserved byte-for-byte.
RAW_CREATE_POSITIONS = {
    ("run",): "container",
    ("create",): "container",
    ("container", "run"): "container",
    ("container", "create"): "container",
    ("network", "create"): "network",
    ("volume", "create"): "volume",
}


# Session ids that providers export to the commands they run, for environments
# where T3's own variable is missing. T3 stores the same ids.
PROVIDER_SESSION_VARIABLES = (
    "OPENCODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_CODE_SESSION_ID",
)


def _safe_task_id(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 256:
        return None
    if any(char in value for char in "\0\r\n"):
        return None
    return value


def _safe_label_value(value) -> str | None:
    if value is None:
        return None
    value = str(value)
    if not value or len(value) > 512 or any(char in value for char in "\0\r\n"):
        return None
    return value


def resolve_task_id(env=None, state_db=None) -> tuple[str | None, str | None, str]:
    """Resolve the calling Docker operation to a T3 conversation id.

    Returns ``(task_id, source, reason)``. Only authoritative T3 environment or
    a unique read-only provider-session mapping is accepted. Ambiguity and
    unreadable state fail closed with no attribution.
    """
    env = os.environ if env is None else env
    direct = _safe_task_id(env.get("T3CODE_THREAD_ID"))
    if direct:
        return direct, "environment:T3CODE_THREAD_ID", "T3 agent thread environment"
    sessions = {
        name: value
        for name in PROVIDER_SESSION_VARIABLES
        if (value := _safe_task_id(env.get(name)))
    }
    if not sessions:
        return (
            None,
            None,
            "no T3CODE_THREAD_ID or provider session environment available",
        )
    target = Path(state_db) if state_db else config.state_db_path()
    if not target.exists():
        return None, None, f"T3 state database not found at {target}"
    try:
        uri = f"{target.absolute().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as exc:
        return None, None, f"could not open T3 state database read-only: {exc}"
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        matches = set()
        sources = []
        for name, session_id in sessions.items():
            rows = {
                row["thread_id"]
                for row in conn.execute(
                    "SELECT DISTINCT thread_id FROM orchestration_v2_projection_provider_threads "
                    "WHERE json_extract(payload_json, '$.nativeThreadRef.nativeId') = ? LIMIT 3",
                    (session_id,),
                )
            }
            if rows:
                sources.append(name)
            # One provider started inside another must agree on the task.
            matches |= rows
        if any(
            not _safe_task_id(task) or _safe_task_id(task) != task for task in matches
        ):
            return None, None, "T3 provider thread lacks a valid thread id"
        if len(matches) != 1:
            return (
                None,
                None,
                f"provider session maps to {len(matches)} T3 tasks; not attributing",
            )
        task = next(iter(matches))
        exists = conn.execute(
            "SELECT 1 FROM orchestration_v2_projection_threads WHERE thread_id = ?",
            (task,),
        ).fetchone()
        if exists is None:
            return None, None, "mapped T3 task is absent from the thread projection"
        return (
            task,
            f"environment:{sources[0]}->T3 provider thread",
            "unique read-only T3 provider-session mapping",
        )
    except sqlite3.Error as exc:
        return None, None, f"could not resolve provider session in T3 state: {exc}"
    finally:
        conn.close()


def labels_for_task(prefix: str, source: str, task_id: str | None) -> dict[str, str]:
    if source not in VALID_PROVENANCE:
        raise MaintenanceError(f"unknown provenance source: {source}")
    labels = {f"{prefix}.{PROVENANCE_LABEL}": source}
    if task_id:
        labels[f"{prefix}.task-id"] = task_id
    return labels


def _is_wrapper_path(path: Path) -> bool:
    try:
        if path.resolve().parent == (config.base_dir() / "agent-bin").resolve():
            return True
        with path.open("rb") as handle:
            head = handle.read(4096)
        return WRAPPER_MARKER.encode() in head
    except OSError:
        return False


def find_real_docker(env=None, *, exclude_dir: Path | None = None) -> str:
    env = os.environ if env is None else env
    configured = env.get("T3_MAINT_REAL_DOCKER")
    if configured:
        candidate = Path(configured)
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            raise MaintenanceError(
                f"T3_MAINT_REAL_DOCKER is not an executable file: {configured}"
            )
        if _is_wrapper_path(candidate):
            raise MaintenanceError(
                f"T3_MAINT_REAL_DOCKER points at a wrapper, not the real Docker CLI: {configured}"
            )
        return str(candidate)
    excluded = set()
    if exclude_dir is not None:
        try:
            excluded.add(Path(exclude_dir).resolve())
        except OSError:
            pass
    try:
        excluded.add((config.base_dir() / "agent-bin").resolve())
    except OSError:
        pass
    candidates = []
    for directory in env.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / "docker"
        try:
            resolved_parent = candidate.resolve().parent
        except OSError:
            continue
        if resolved_parent in excluded:
            continue
        if candidate.is_file() and os.access(candidate, os.X_OK):
            if not _is_wrapper_path(candidate):
                return str(candidate)
    for fallback in ("/usr/bin/docker", "/bin/docker", "/usr/local/bin/docker"):
        candidate = Path(fallback)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            if not _is_wrapper_path(candidate):
                candidates.append(str(candidate))
    if candidates:
        return candidates[0]
    found = shutil.which("docker", path=env.get("PATH"))
    if found and not _is_wrapper_path(Path(found)):
        return found
    raise MaintenanceError("real docker CLI executable could not be located")


def _docker_command_index(args: list[str]) -> int | None:
    index = dockercli.skip_globals(args)
    return index if index < len(args) else None


def _action_context(args: list[str]) -> int | None:
    index = _docker_command_index(args)
    if index is not None:
        for words in RAW_CREATE_POSITIONS:
            if tuple(args[index : index + len(words)]) == words:
                return index + len(words)
    return None


def _labels_safe(args: list[str], prefix: str) -> bool:
    # Deliberately over-match, including in entrypoint arguments. A bypass
    # costs attribution only. Never read a label file or guess CLI flag arity.
    for arg in args:
        if arg == "-" or arg.startswith("--label-file"):
            return False
        if arg.startswith("-") and not arg.startswith("--") and "l" in arg:
            return False
        if any(f"{prefix}.{name}" in arg for name in ("task-id", PROVENANCE_LABEL)):
            return False
    return True


def _verified_connection(argv: list[str], env: dict, real_docker: str):
    """Pin supported CLI invocations to exactly the socket we verify.

    Explicit contexts, custom CLI configs, TLS, and builder selectors are
    bypassed, not normalized. In particular a plugin can select a different
    endpoint from the Docker CLI; builds are never rewritten.
    """
    index = _docker_command_index(argv)
    if index is None or index >= len(argv):
        return None
    if any(
        env.get(key)
        for key in (
            "DOCKER_CONTEXT",
            "DOCKER_CONFIG",
            "DOCKER_TLS",
            "DOCKER_TLS_VERIFY",
            "DOCKER_CERT_PATH",
            "BUILDX_BUILDER",
            "BUILDX_CONFIG",
        )
    ):
        return None
    options = argv[:index]
    host = env.get("DOCKER_HOST")
    if options:
        if host:
            return None
        if len(options) == 2 and options[0] in {"-H", "--host"}:
            host = options[1]
        elif len(options) == 1 and options[0].startswith("--host="):
            host = options[0].split("=", 1)[1]
        else:
            return None
    try:
        if not host:
            selection = subprocess.run(
                [real_docker, "context", "show"],
                env=env,
                text=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
            )
            if selection.returncode or selection.stdout.strip() != "default":
                return None
            host = "unix:///var/run/docker.sock"
        if not host.startswith("unix:///") or any(c in host for c in "\0\r\n?#"):
            return None
        endpoint = "unix://" + str(Path(host[7:]).resolve())
        cfg = config.load_config()
        pinned_env = dict(env)
        pinned_env.pop("DOCKER_HOST", None)

        def runner(args, timeout=30, **_kwargs):
            return subprocess.run(
                [real_docker, "--host", endpoint, *args[1:]],
                env=pinned_env,
                text=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
            )

        session = docker.DockerSession(cfg, runner=runner)
        if endpoint not in session._allowed_endpoints():
            return None
        local, reason = docker.verify_local_daemon(endpoint)
        if not local:
            return None
        session.endpoint = endpoint
        if not session._info():
            return None
        session.peer_reason = reason
        session.verified = True
        return ["--host", endpoint, *argv[index:]], pinned_env, session
    except (
        MaintenanceError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        return None


def build_wrapped_command(
    argv: list[str],
    *,
    mode: str = "docker",
    env=None,
    real_docker: str | None = None,
    prefix: str = DEFAULT_PREFIX,
    task_id: str | None = None,
    task_source: str | None = None,
) -> dict:
    """Plan attribution without creating any Docker resources."""
    env = dict(os.environ if env is None else env)
    if mode == "compose" and (not argv or argv[0] != "compose"):
        argv = ["compose", *argv]
    real_docker = real_docker or find_real_docker(env)
    original = [real_docker, *argv]
    plan = {
        "command": original,
        "argv": argv,
        "original": original,
        "env": env,
        "original_env": env,
        "cleanup_paths": [],
        "attribution": None,
        "task_id": None,
        "task_source": None,
        "resolution_reason": "command or endpoint not supported for attribution",
        "records": [],
    }
    insert_at = _action_context(argv)
    if insert_at is None or not _labels_safe(argv[insert_at:], prefix):
        return plan
    task, task_source, reason = (
        (_safe_task_id(task_id), task_source, "explicit task")
        if task_id
        else resolve_task_id(env)
    )
    if not task:
        plan["resolution_reason"] = reason
        return plan
    connection = _verified_connection(argv, env, real_docker)
    if connection is None:
        return plan
    pinned, pinned_env, session = connection
    insert_at = _action_context(pinned)
    labels = labels_for_task(prefix, "cli-wrapper", task)
    # A command-scoped declaration, independent of provenance. Only container
    # writable layers and their proven anonymous mounts are in scope. Explicit
    # labels (including valueless keep flags) always take precedence.
    if (
        env.get("T3_MAINT_DISPOSABLE_TASK") == task
        and session.cfg.get("host_mode") == "dedicated"
        and pinned[insert_at - 1] in {"run", "create"}
        and pinned[2] in {"run", "create", "container"}
        and not any(
            f"{prefix}.disposable" in arg or f"{prefix}.role" in arg
            for arg in pinned[insert_at:]
        )
    ):
        # A separate label preserves a negative disposition inherited from the
        # image. Lifecycle validates the marker against the resolved task.
        labels[f"{prefix}.disposable-task"] = task
    injected = [
        arg for key, value in labels.items() for arg in ("--label", f"{key}={value}")
    ]
    plan.update(
        command=[real_docker, *pinned[:insert_at], *injected, *pinned[insert_at:]],
        env=pinned_env,
        session=session,
        attribution=labels,
        task_id=task,
        task_source=task_source,
        resolution_reason=reason,
    )
    return plan


# Notes of the command this process is about to become. They stay locked.
_held: list[int] = []
COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml")
COMPOSE_FILES += ("docker-compose.yml",)


def _compose_plan(
    real: str, before: list[str], words: list[str], env: dict
) -> tuple[str | None, str | None, dict]:
    """Project name, folder and the names Compose will use, asked from Compose."""
    at = dockercli.skip_globals(words, dockercli.COMPOSE_VALUES)
    options, folder, files = words[:at], None, []
    for name, value in dockercli.global_options(options, dockercli.COMPOSE_VALUES)[1]:
        if name == "--project-directory":
            folder = value
        elif name in {"-f", "--file"}:
            files.append(value)
    files = files or [
        name for name in env.get("COMPOSE_FILE", "").split(os.pathsep) if name
    ]
    if "-" in files:
        # The file comes from standard input, which is not ours to read.
        return dockercli.compose_project(options), None, {}
    here = Path.cwd()
    if not folder and files:
        folder = str(Path(files[0]).parent)
    if not folder:
        found = (
            parent
            for parent in (here, *here.parents)
            if any((parent / name).exists() for name in COMPOSE_FILES)
        )
        folder = str(next(found, here))
    proc = subprocess.run(
        [real, *before, "compose", *options, "config", "--format", "json"],
        env=env,
        text=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
    )
    plan = json.loads(proc.stdout) if proc.returncode == 0 else {}
    return (
        plan.get("name")
        or dockercli.compose_project(options)
        or env.get("COMPOSE_PROJECT_NAME"),
        str(here / folder),
        plan,
    )


def _compose_names(command, plan: dict) -> None:
    """Add what Compose makes, and what it takes from elsewhere."""
    for kind in ("volume", "network"):
        for entry in (plan.get(f"{kind}s") or {}).values():
            name = (entry or {}).get("name")
            if (entry or {}).get("external"):
                command.uses.add(name)
            else:
                command.make(kind, name)
    for name, service in (plan.get("services") or {}).items():
        image = service.get("image") or f"{command.project}-{name}"
        command.make("image", image)


def _reaches_local_daemon(real: str, options: list[str], env: dict) -> bool:
    """Whether a command goes to the daemon that this utility maintains.

    Docker itself resolves ``--host``, ``--context``, ``DOCKER_HOST``,
    ``DOCKER_CONTEXT`` and the current context. What cannot be proven is not local.
    """
    try:
        proc = subprocess.run(
            [real, *options, "context", "inspect"]
            + ["--format", '{{(index .Endpoints "docker").Host}}'],
            env=env,
            text=True,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
        host = proc.stdout.strip()
        if proc.returncode or not host.startswith("unix:///"):
            return False
        endpoint = "unix://" + str(Path(host[7:]).resolve())
        session = docker.DockerSession(config.load_config())
        return (
            endpoint in session._allowed_endpoints()
            and docker.verify_local_daemon(endpoint)[0]
        )
    except (
        MaintenanceError,
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        return False


def _other_builder(words: list[str], env: dict) -> bool:
    """Whether a build runs in a selected builder, which can be on another host."""
    for index, word in enumerate(words):
        if word == "--builder" or word.startswith("--builder="):
            value = word.partition("=")[2] or "".join(words[index + 1 : index + 2])
            return value != "default"
    if env.get("BUILDX_BUILDER"):
        return env["BUILDX_BUILDER"] != "default"
    home = env.get("DOCKER_CONFIG") or str(Path(env.get("HOME", "/root")) / ".docker")
    folder = Path(env.get("BUILDX_CONFIG") or Path(home) / "buildx")
    try:
        current = json.loads((folder / "current").read_text("utf-8"))
        return (current.get("Name") or "default") != "default"
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError):
        return True


def announce(argv: list[str], env: dict, real: str, task: str | None) -> list[str]:
    """Note whose command this is, and wait briefly while a cleanup is at work.

    Returns extra arguments for a build, which make Docker write down the id of
    the new image. Nothing else about the command changes, and a command for
    another daemon does not change at all.
    """
    from . import taskdocker

    index = _docker_command_index(argv)
    command = dockercli.parse(argv[index:]) if task and index is not None else None
    if command is None:
        return []
    directory = None
    if command.compose:
        command.project = command.project or env.get("COMPOSE_PROJECT_NAME")
        try:
            project, directory, plan = _compose_plan(
                real, argv[:index], argv[index + 1 :], env
            )
            command.project = project or command.project
            _compose_names(command, plan)
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            pass  # T3's history and the worktree still name the task.
    local = _reaches_local_daemon(real, argv[:index], env)
    if command.builds and local and _other_builder(argv[index:], env):
        command.makes.pop("image", None)
        local = command.compose  # Its containers still run here.
    if not local:
        # Or nobody could tell. What it uses still protects, as do its project
        # and its build; only the evidence of making goes.
        command.makes, command.tags = {}, set()
    row = {
        "uses": sorted(filter(None, command.uses)),
        "makes": {kind: sorted(names) for kind, names in command.makes.items()},
        "copies": sorted(command.copies),
        "tags": sorted(command.tags),
        "builds": command.builds,
        "project": command.project,
        "directory": directory,
        "elsewhere": not local,
    }
    name = uuid.uuid4().hex
    with taskdocker.lock(shared=True, seconds=taskdocker.WRAPPER_SECONDS):
        handle = taskdocker.note(
            task, {key: value for key, value in row.items() if value}, name
        )
    os.set_inheritable(handle, True)
    _held.append(handle)
    if (
        not local
        or command.verb != "build"
        or command.compose
        or dockercli.writes_elsewhere(argv[index:])
        or any(
            word.startswith(("--iidfile", "--check", "--call", "--print"))
            for word in argv[index:]
        )
    ):
        return []
    return ["--iidfile", str(taskdocker.notes_dir() / f"{name}.iid")]


def release_notes() -> None:
    """Only for a caller that does not become the command, such as a test."""
    while _held:
        os.close(_held.pop())


def run_wrapped(
    argv: list[str],
    *,
    mode: str = "docker",
    env=None,
    real_docker: str | None = None,
    prefix: str = DEFAULT_PREFIX,
    task_id: str | None = None,
) -> int:
    try:
        plan = build_wrapped_command(
            list(argv),
            mode=mode,
            env=env,
            real_docker=real_docker,
            prefix=prefix,
            task_id=task_id,
        )
        if plan.get("session"):
            try:
                plan["session"].assert_daemon_identity()
            except (MaintenanceError, OSError, ValueError, subprocess.SubprocessError):
                plan["command"], plan["env"] = plan["original"], plan["original_env"]
        command = plan["command"]
        try:
            task = (
                _safe_task_id(task_id) or plan.get("task_id") or resolve_task_id(env)[0]
            )
            extra = announce(plan["argv"], plan["original_env"], command[0], task)
        except (MaintenanceError, OSError, ValueError, sqlite3.Error):
            extra = []  # A note is never worth failing the command for.
        if extra:
            words = _docker_command_index(plan["argv"])
            at = len(command) - len(plan["argv"]) + words + 1
            at += plan["argv"][words] in dockercli.GROUPS
            command = [*command[:at], *extra, *command[at:]]
        os.execvpe(command[0], command, plan["env"])
    except (MaintenanceError, OSError) as exc:
        print(f"t3-docker: {exc}", file=sys.stderr)
        return 127
    return 127  # exec never returns


# ---------------------------------------------------------------------------
# Optional Docker event evidence ledger


def events_path() -> Path:
    return config.state_dir() / "provenance-events.json"


def _event_lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


def _sanitize_event_record(event: dict, prefix: str = DEFAULT_PREFIX) -> dict | None:
    if not isinstance(event, dict):
        return None
    kind = event.get("Type") or event.get("type")
    status = event.get("status") or event.get("Action") or event.get("action")
    if not isinstance(kind, str) or kind not in {
        "container",
        "network",
        "volume",
        "image",
    }:
        return None
    if not isinstance(status, str) or not status or len(status) > 128:
        return None
    if status.startswith(("exec_", "health_status")):
        # Frequent, useless as evidence, and exec events quote full commands.
        return None
    actor = event.get("Actor") or event.get("actor") or {}
    if not isinstance(actor, dict):
        return None
    attributes = actor.get("Attributes") or actor.get("attributes") or {}
    if not isinstance(attributes, dict):
        attributes = {}
    labels = {}
    for key, value in attributes.items():
        if isinstance(key, str) and (
            key.startswith(f"{prefix}.") or key.startswith("com.docker.")
        ):
            labels[key] = str(value)
    task_id = _safe_task_id(labels.get(f"{prefix}.task-id"))
    provenance = labels.get(f"{prefix}.{PROVENANCE_LABEL}")
    if not task_id or provenance not in VALID_PROVENANCE:
        return None
    actor_id = actor.get("ID") or actor.get("id")
    if not isinstance(actor_id, str) or not actor_id:
        return None
    name = attributes.get("name") or attributes.get("Name")
    if isinstance(name, str):
        name = name.lstrip("/")
    else:
        name = actor_id
    time_value = event.get("time") or event.get("Time")
    if isinstance(time_value, (int, float)) and not isinstance(time_value, bool):
        timestamp = iso(datetime.fromtimestamp(time_value, timezone.utc))
    elif isinstance(event.get("timeNano"), int):
        timestamp = iso(datetime.fromtimestamp(event["timeNano"] / 1e9, timezone.utc))
    else:
        timestamp = iso()
    return {
        "kind": kind,
        "id": actor_id[:256],
        "name": name[:256] if isinstance(name, str) else actor_id[:256],
        "action": status[:128],
        "task_id": task_id,
        "provenance": provenance,
        "labels": labels,
        "updated_at": timestamp,
    }


def parse_docker_event_line(line: str, prefix: str = DEFAULT_PREFIX) -> dict | None:
    if not isinstance(line, str) or not line.strip():
        return None
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return _sanitize_event_record(value, prefix)


def _volume_use(line: str) -> tuple[str, str, str] | None:
    """Return ``(volume, container id, time)`` for a volume mount event."""
    try:
        event = json.loads(line)
        if event["Type"] != "volume" or event["Action"] != "mount":
            return None
        volume = event["Actor"]["ID"]
        container = event["Actor"]["Attributes"]["container"]
        moment = datetime.fromtimestamp(event["timeNano"] / 1e9, timezone.utc)
    except (ValueError, KeyError, TypeError, OverflowError, OSError):
        return None
    if not isinstance(volume, str) or not isinstance(container, str):
        return None
    return volume[:256], container[:256], iso(moment)


def ingest_docker_events(
    lines, path: Path | None = None, *, prefix: str = DEFAULT_PREFIX
) -> dict:
    """Persist attribution evidence for wrapper-labelled Docker events.

    This is an optional audit/attachment ledger; direct Docker labels remain
    the authoritative attribution and survival mechanism across restarts.
    Unlabelled events cannot be reliably attributed and are reported skipped,
    except that a volume mounted by an already recorded container inherits that
    container's task. The ledger is evidence for people; it never authorizes or
    blocks cleanup.
    """
    target = Path(path) if path else events_path()
    ensure_private_dir(target.parent)
    if target.is_symlink():
        raise MaintenanceError(f"refusing symlinked provenance event ledger: {target}")
    lock_target = _event_lock_path(target)
    lock_fd = os.open(lock_target, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        raw = load_json(target, missing_ok=True)
        if raw is None:
            data = {"schema": EVENTS_SCHEMA, "updated_at": iso(), "records": {}}
        elif (
            not isinstance(raw, dict)
            or raw.get("schema") != EVENTS_SCHEMA
            or not isinstance(raw.get("records"), dict)
        ):
            raise MaintenanceError("provenance event ledger is corrupt")
        else:
            data = raw
        ingested = 0
        skipped = 0
        for line in lines:
            event = (
                parse_docker_event_line(line, prefix=prefix)
                if isinstance(line, str)
                else None
            )
            if event is None and isinstance(line, str) and (use := _volume_use(line)):
                # Docker never copies a container's labels to the volumes its
                # image declares. The mount event is the only link.
                volume, container_id, moment = use
                owner = data["records"].get(f"container:{container_id}")
                if isinstance(owner, dict) and _safe_task_id(owner.get("task_id")):
                    event = {
                        "kind": "volume",
                        "id": volume,
                        "name": volume,
                        "action": "mount",
                        "task_id": owner["task_id"],
                        "provenance": "event-monitor",
                        "container": owner.get("name"),
                        "labels": {},
                        "updated_at": moment,
                    }
            if event is None:
                skipped += 1
                continue
            key = f"{event['kind']}:{event['id']}"
            existing = data["records"].get(key)
            history = []
            if isinstance(existing, dict) and isinstance(existing.get("history"), list):
                history = existing["history"][-19:]
            history.append(
                {
                    "at": event["updated_at"],
                    "action": event["action"],
                    "task_id": event["task_id"],
                }
            )
            event["history"] = history[-20:]
            data["records"][key] = event
            ingested += 1
        if len(data["records"]) > 5000:
            for key in sorted(
                data["records"],
                key=lambda item: str(data["records"][item].get("updated_at") or ""),
            )[: len(data["records"]) - 5000]:
                data["records"].pop(key, None)
        data["updated_at"] = iso()
        atomic_write_json(target, data, mode=0o600)
        return {"ingested": ingested, "skipped": skipped, "path": str(target)}
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def _wrapper_script(mode: str, prefix: str, base: Path | None = None) -> str:
    base_path = Path(base).resolve() if base else config.base_dir()
    if mode not in {"docker", "compose"}:
        raise MaintenanceError(f"unknown wrapper mode: {mode}")
    marker = WRAPPER_MARKER
    return f"""#!/usr/bin/env python3
# {marker}: transparent Docker/Compose attribution wrapper.
# Add this directory to agent/terminal PATH (before /usr/bin) to attribute
# Docker resources created by T3 tasks. PATH is never modified automatically.
import sys
from pathlib import Path

BASE = Path({str(base_path)!r})
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
from t3maintenance.provenance import run_wrapped  # noqa: E402

if __name__ == "__main__":
    sys.exit(
        run_wrapped(
            sys.argv[1:],
            mode={mode!r},
            prefix={prefix!r},
        )
    )
"""


def wrapper_scripts(
    prefix: str = DEFAULT_PREFIX, base: Path | None = None
) -> dict[str, str]:
    prefix = prefix or DEFAULT_PREFIX
    return {
        "docker": _wrapper_script("docker", prefix, base),
        "docker-compose": _wrapper_script("compose", prefix, base),
    }


def wrapper_paths(prefix: str = DEFAULT_PREFIX, base: Path | None = None) -> dict:
    agent_bin = (Path(base) if base else config.base_dir()) / "agent-bin"
    return {
        "directory": str(agent_bin),
        "docker": str(agent_bin / "docker"),
        "docker_compose": str(agent_bin / "docker-compose"),
        "label_prefix": prefix,
        "activation": (
            "Add the wrapper directory to the PATH of the T3 Code service and "
            "agent/terminal environments before /usr/bin after verifying the caller's "
            "permissions; only supported raw Docker create commands receive labels."
        ),
        "path_modified": False,
    }


def _wrapper_file_state(path: Path) -> dict:
    state = {
        "path": str(path),
        "exists": False,
        "is_symlink": False,
        "executable": False,
        "marker": False,
    }
    try:
        info = path.lstat()
    except FileNotFoundError:
        return state
    except OSError as exc:
        state["error"] = str(exc)
        return state
    state["exists"] = True
    if path.is_symlink():
        state["is_symlink"] = True
        return state
    state["executable"] = bool(info.st_mode & 0o111)
    try:
        head = path.read_bytes()[:4096].decode("utf-8", "replace")
    except OSError as exc:
        state["error"] = str(exc)
        return state
    state["marker"] = WRAPPER_MARKER in head
    return state


def _path_precedence(wrapper_dir: Path) -> dict:
    entries = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
    resolved_wrapper = None
    try:
        resolved_wrapper = str(wrapper_dir.resolve())
    except OSError:
        pass
    positions = []
    for index, entry in enumerate(entries):
        try:
            if str(Path(entry).resolve()) == resolved_wrapper:
                positions.append(index)
        except OSError:
            continue
    real = None
    try:
        real = find_real_docker()
    except MaintenanceError as exc:
        return {
            "wrapper_path_position": positions[0] if positions else None,
            "active": False,
            "real_docker": None,
            "error": str(exc),
        }
    first_docker = None
    for index, entry in enumerate(entries):
        candidate = Path(entry) / "docker"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            first_docker = candidate
            break
    active = bool(
        positions
        and first_docker is not None
        and first_docker.parent.resolve()
        == (wrapper_dir.resolve() if wrapper_dir.exists() else wrapper_dir)
    )
    return {
        "wrapper_path_position": positions[0] if positions else None,
        "first_docker_on_path": str(first_docker) if first_docker else None,
        "active": active,
        "real_docker": real,
    }


def provenance_summary(prefix: str = DEFAULT_PREFIX) -> dict:
    """Read-only summary of attribution mechanisms and optional event ledger."""
    path = events_path()
    ledger_error = None
    records = {}
    try:
        if path.is_symlink():
            ledger_error = f"refusing symlinked provenance event ledger: {path}"
        else:
            raw = load_json(path, missing_ok=True)
            if raw is None:
                records = {}
            elif (
                not isinstance(raw, dict)
                or raw.get("schema") != EVENTS_SCHEMA
                or not isinstance(raw.get("records"), dict)
            ):
                ledger_error = "provenance event ledger is corrupt"
            else:
                records = raw.get("records", {})
    except MaintenanceError as exc:
        ledger_error = str(exc)
    wrappers = wrapper_paths(prefix)
    wrapper_state = {
        "docker": _wrapper_file_state(Path(wrappers["docker"])),
        "docker_compose": _wrapper_file_state(Path(wrappers["docker_compose"])),
    }
    path_state = _path_precedence(Path(wrappers["directory"]))
    task, source, reason = resolve_task_id()
    try:
        config.load_config()
        config_readable = True
    except (MaintenanceError, OSError):
        config_readable = False
    wrappers["caller"] = {
        "config_readable": config_readable,
        "task_resolved": task is not None,
        "task_source": source,
        "task_resolution": reason,
        "note": "Attribution also requires an allowlisted native Docker peer visible to this caller.",
    }
    wrappers["files"] = wrapper_state
    wrappers["path"] = path_state
    return {
        "primary_mechanism": "Labels on supported local Docker create commands; a note of the task for Compose projects and builds",
        "task_environment": [
            "T3CODE_THREAD_ID",
            *(f"{name}->T3 provider thread" for name in PROVIDER_SESSION_VARIABLES),
        ],
        "labels": [f"{prefix}.task-id", f"{prefix}.{PROVENANCE_LABEL}"],
        "provenance_sources": sorted(VALID_PROVENANCE),
        "wrappers": wrappers,
        "event_ledger": {
            "path": str(path),
            "present": bool(records),
            "records": len(records),
            "error": ledger_error,
        },
        "unwrapped_docker": (
            "Raw Docker commands that bypass the wrappers cannot be reliably attributed "
            "and fail closed unless explicitly adopted/labelled."
        ),
        "named_volume_rule": (
            "Wrapper provenance alone never marks a named volume disposable; require an "
            "explicit disposable/test role label or manual adoption."
        ),
        "manual_adoption": (
            "Use `t3-maintenance adopt --kind <container|volume|network|image> "
            "--name|--id <resource> --task-id <task> --role test --apply` for "
            "pre-existing/unattributed resources; agent-bin PATH activation is manual."
        ),
    }
