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
import signal
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config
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
DOCKER_GLOBAL_VALUE_OPTIONS = {
    "-c",
    "--config",
    "--context",
    "-H",
    "--host",
    "-l",
    "--log-level",
    "--tlscacert",
    "--tlscert",
    "--tlskey",
}
DOCKER_GLOBAL_BOOL_OPTIONS = {"-D", "--debug", "--tls", "--tlsverify"}
COMPOSE_GLOBAL_VALUE_OPTIONS = {
    "-f",
    "--file",
    "-p",
    "--project-name",
    "--project-directory",
    "--env-file",
    "--profile",
    "--ansi",
    "--progress",
    "--parallel",
}
COMPOSE_GLOBAL_BOOL_OPTIONS = {"--compatibility", "--dry-run", "--verbose"}

CONTAINER_CREATE_COMMANDS = {"run", "create"}
NETWORK_CREATE_ACTIONS = {"create"}
VOLUME_CREATE_ACTIONS = {"create"}
IMAGE_BUILD_ACTIONS = {"build", "buildx"}
COMPOSE_CREATE_SUBCOMMANDS = {"up", "create", "run"}
PROVENANCE_SOURCE_LABELS = {
    "cli-wrapper",
    "compose-wrapper",
}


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
    session_id = _safe_task_id(env.get("OPENCODE_SESSION_ID"))
    if not session_id:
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
        rows = conn.execute(
            "SELECT thread_id, payload_json FROM "
            "orchestration_v2_projection_provider_threads"
        ).fetchall()
        matches = set()
        for row in rows:
            payload = row["payload_json"]
            if not isinstance(payload, str) or session_id not in payload:
                continue
            try:
                parsed = json.loads(payload)
            except ValueError:
                return None, None, "T3 provider thread payload is malformed"
            ref = parsed.get("nativeThreadRef") if isinstance(parsed, dict) else None
            native_id = ref.get("nativeId") if isinstance(ref, dict) else None
            if native_id == session_id:
                task = _safe_task_id(row["thread_id"])
                if not task:
                    return None, None, "T3 provider thread lacks a valid thread id"
                matches.add(task)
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
            "environment:OPENCODE_SESSION_ID->T3 provider thread",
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
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return index + 1 if index + 1 < len(args) else None
        if token in DOCKER_GLOBAL_VALUE_OPTIONS:
            index += 2
            continue
        if any(
            token.startswith(option + "=") for option in DOCKER_GLOBAL_VALUE_OPTIONS
        ):
            index += 1
            continue
        if token in DOCKER_GLOBAL_BOOL_OPTIONS or not token.startswith("-"):
            return index
        index += 1
    return None


def _compose_subcommand_index(args: list[str], start: int) -> int | None:
    index = start
    while index < len(args):
        token = args[index]
        if token in COMPOSE_GLOBAL_VALUE_OPTIONS:
            index += 2
            continue
        if any(
            token.startswith(option + "=") for option in COMPOSE_GLOBAL_VALUE_OPTIONS
        ):
            index += 1
            continue
        if token in COMPOSE_GLOBAL_BOOL_OPTIONS:
            index += 1
            continue
        if token.startswith("-"):
            # Unknown compose flag before the subcommand: fail closed rather
            # than guessing where to inject override arguments.
            return None
        return index
    return None


def _action_context(args: list[str]) -> dict | None:
    """Identify a labelable Docker create/build/compose action."""
    cmd_index = _docker_command_index(args)
    if cmd_index is None or cmd_index >= len(args):
        return None
    command = args[cmd_index]
    rest = args[cmd_index + 1 :]
    global_args = args[:cmd_index]
    if command in CONTAINER_CREATE_COMMANDS:
        return {
            "kind": "container",
            "insert_at": cmd_index + 1,
            "options": rest,
            "global_args": global_args,
            "compose": False,
        }
    if command == "container" and rest and rest[0] in CONTAINER_CREATE_COMMANDS:
        return {
            "kind": "container",
            "insert_at": cmd_index + 2,
            "options": rest[1:],
            "global_args": global_args,
            "compose": False,
        }
    if command == "network" and rest and rest[0] in NETWORK_CREATE_ACTIONS:
        return {
            "kind": "network",
            "insert_at": cmd_index + 2,
            "options": rest[1:],
            "global_args": global_args,
            "compose": False,
        }
    if command == "volume" and rest and rest[0] in VOLUME_CREATE_ACTIONS:
        return {
            "kind": "volume",
            "insert_at": cmd_index + 2,
            "options": rest[1:],
            "global_args": global_args,
            "compose": False,
        }
    if command == "build":
        return {
            "kind": "image",
            "insert_at": cmd_index + 1,
            "options": rest,
            "global_args": global_args,
            "compose": False,
        }
    if command == "image" and rest and rest[0] == "build":
        return {
            "kind": "image",
            "insert_at": cmd_index + 2,
            "options": rest[1:],
            "global_args": global_args,
            "compose": False,
        }
    if command == "buildx" and rest and rest[0] == "build":
        return {
            "kind": "image",
            "insert_at": cmd_index + 2,
            "options": rest[1:],
            "global_args": global_args,
            "compose": False,
        }
    if command == "compose":
        sub_index = _compose_subcommand_index(args, cmd_index + 1)
        if sub_index is not None:
            subcommand = args[sub_index]
            if subcommand not in COMPOSE_CREATE_SUBCOMMANDS:
                return None
            return {
                "kind": "compose",
                "compose_command_index": cmd_index,
                "compose_subcommand_index": sub_index,
                "compose_global_start": cmd_index + 1,
                "compose_global_end": sub_index,
                "options": args[sub_index:],
                "compose": True,
                "compose_subcommand": subcommand,
            }
        return None
    return None


def _existing_option_labels(options: list[str]) -> dict[str, str]:
    labels = {}
    index = 0
    while index < len(options):
        token = options[index]
        value = None
        if token in {"--label", "-l"} and index + 1 < len(options):
            value = options[index + 1]
            index += 2
        elif token.startswith("--label="):
            value = token.split("=", 1)[1]
            index += 1
        else:
            index += 1
            continue
        if value and "=" in value:
            key, label_value = value.split("=", 1)
            labels[key] = label_value
    return labels


def _merge_injected_labels(
    args: list[str],
    action: dict,
    prefix: str,
    source: str,
    task_id: str | None,
) -> list[str]:
    if action["kind"] not in {"container", "network", "volume", "image"}:
        return args
    existing = _existing_option_labels(action["options"])
    task_key = f"{prefix}.task-id"
    provenance_key = f"{prefix}.{PROVENANCE_LABEL}"
    if task_id and existing.get(task_key) not in (None, task_id):
        raise MaintenanceError(
            f"conflicting {task_key} label in command; refusing ambiguous attribution"
        )
    if existing.get(provenance_key) not in (None, *VALID_PROVENANCE):
        raise MaintenanceError(
            f"unrecognized existing {provenance_key} label; refusing to overwrite it"
        )
    if existing.get(provenance_key) not in (None, source):
        raise MaintenanceError(
            f"conflicting existing {provenance_key} label "
            f"{existing.get(provenance_key)!r}; expected {source!r}"
        )
    injected = []
    for key, value in labels_for_task(prefix, source, task_id).items():
        if key in existing:
            continue
        injected.extend(["--label", f"{key}={value}"])
    if not injected:
        return args
    insert_at = action["insert_at"]
    return [*args[:insert_at], *injected, *args[insert_at:]]


def _volume_mount_names(options: list[str]) -> list[str]:
    names = []
    index = 0
    while index < len(options):
        token = options[index]
        value = None
        if token in {"-v", "--volume", "--mount"} and index + 1 < len(options):
            value = options[index + 1]
            index += 2
        elif token.startswith("--volume="):
            value = token.split("=", 1)[1]
            index += 1
        elif token.startswith("--mount="):
            value = token.split("=", 1)[1]
            index += 1
        else:
            index += 1
            continue
        if not value:
            continue
        if token in {"-v", "--volume"} or token.startswith("--volume="):
            source = value.split(":", 1)[0]
            if (
                source
                and not source.startswith(("/", "."))
                and "/" not in source
                and source not in {"~"}
                and not source.startswith("$")
            ):
                names.append(source)
        else:
            parts = {}
            for piece in value.split(","):
                if "=" in piece:
                    key, item = piece.split("=", 1)
                    parts[key.strip()] = item.strip()
            if parts.get("type", "volume") == "volume" and (
                parts.get("source") or parts.get("src")
            ):
                source = parts.get("source") or parts.get("src")
                if "/" not in source and not source.startswith("."):
                    names.append(source)
    return sorted(set(names))


def _precreate_named_volumes(
    command: list[str],
    action: dict,
    env: dict,
    prefix: str,
    source: str,
    task_id: str | None,
    explicit_labels: dict[str, str],
) -> list[dict]:
    """Label missing named volumes before raw ``docker run/create``.

    Existing volumes are never modified or relabeled. If creation fails the
    original Docker command still runs, preserving normal CLI behaviour.
    """
    if action["kind"] != "container":
        return []
    records = []
    volume_labels = labels_for_task(prefix, source, task_id)
    for key in ("disposable", "role"):
        label_key = f"{prefix}.{key}"
        if label_key in explicit_labels:
            volume_labels[label_key] = explicit_labels[label_key]
    global_args = list(action.get("global_args") or [])
    docker_cli = command[0]
    for name in _volume_mount_names(action["options"]):
        try:
            inspect = subprocess.run(
                [docker_cli, *global_args, "volume", "inspect", name],
                env=env,
                text=True,
                capture_output=True,
                timeout=30,
            )
            if inspect.returncode == 0:
                continue
            create = [docker_cli, *global_args, "volume", "create"]
            for key, value in sorted(volume_labels.items()):
                create.extend(["--label", f"{key}={value}"])
            create.append(name)
            proc = subprocess.run(
                create, env=env, text=True, capture_output=True, timeout=30
            )
            records.append(
                {
                    "volume": name,
                    "created": proc.returncode == 0,
                    "error": (proc.stderr or "").strip()[:256]
                    if proc.returncode != 0
                    else "",
                    "labels": dict(volume_labels),
                    "at": iso(),
                }
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            records.append(
                {
                    "volume": name,
                    "created": False,
                    "error": str(exc)[:256],
                    "labels": dict(volume_labels),
                    "at": iso(),
                }
            )
    return records


def _yaml_quote(value: str) -> str:
    return json.dumps(str(value))


def _normalized_compose_labels(raw) -> dict[str, str]:
    result: dict[str, str] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if value is None:
                value = ""
            if isinstance(key, str) and isinstance(value, (str, int, float, bool)):
                result[key] = str(value)
        return result
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                result[key] = value
    return result


def _check_compose_conflicts(
    name: str, labels_config, prefix: str, expected: dict[str, str]
) -> None:
    existing = _normalized_compose_labels(labels_config)
    if not existing:
        return
    task_key = f"{prefix}.task-id"
    provenance_key = f"{prefix}.{PROVENANCE_LABEL}"
    existing_task = existing.get(task_key)
    expected_task = expected.get(task_key)
    if (
        existing_task is not None
        and expected_task is not None
        and existing_task != expected_task
    ):
        raise MaintenanceError(
            f"compose entry {name!r} carries a conflicting {task_key} label: "
            f"{existing_task!r} != {expected_task!r}"
        )
    existing_provenance = existing.get(provenance_key)
    if existing_provenance is not None:
        if existing_provenance not in VALID_PROVENANCE:
            raise MaintenanceError(
                f"compose entry {name!r} carries an unrecognized {provenance_key} label"
            )
        if existing_provenance != expected.get(provenance_key):
            raise MaintenanceError(
                f"compose entry {name!r} carries a conflicting {provenance_key} label: "
                f"{existing_provenance!r} != {expected.get(provenance_key)!r}"
            )


def _compose_override_text(
    config_data: dict, labels: dict[str, str], prefix: str = DEFAULT_PREFIX
) -> tuple[str, list[dict]]:
    services = config_data.get("services")
    if not isinstance(services, dict) or not services:
        raise MaintenanceError("compose config returned no services")
    for name, service in services.items():
        if isinstance(service, dict):
            _check_compose_conflicts(str(name), service.get("labels"), prefix, labels)
    lines = ["services:"]
    for name in sorted(services):
        lines.append(f"  {_yaml_quote(str(name))}:")
        lines.append("    labels:")
        for key, value in sorted(labels.items()):
            lines.append(f"      {_yaml_quote(key)}: {_yaml_quote(value)}")
    for section in ("volumes", "networks"):
        entries = config_data.get(section)
        if not isinstance(entries, dict) or not entries:
            continue
        managed = []
        for name, item in sorted(entries.items()):
            if isinstance(item, dict) and item.get("external"):
                continue
            if isinstance(item, dict):
                _check_compose_conflicts(
                    f"{section}.{name}", item.get("labels"), prefix, labels
                )
            managed.append(str(name))
        if not managed:
            continue
        lines.append(f"{section}:")
        for name in managed:
            lines.append(f"  {_yaml_quote(name)}:")
            lines.append("    labels:")
            for key, value in sorted(labels.items()):
                lines.append(f"      {_yaml_quote(key)}: {_yaml_quote(value)}")
    return "\n".join(lines) + "\n"


def _compose_global_value(global_args: list[str], names: set[str]) -> str | None:
    index = 0
    result = None
    while index < len(global_args):
        token = global_args[index]
        if token in names and index + 1 < len(global_args):
            result = global_args[index + 1]
            index += 2
            continue
        matched = False
        for name in names:
            if token.startswith(name + "="):
                result = token.split("=", 1)[1]
                matched = True
                break
        index += 1 if matched else 1
    return result


def _compose_has_explicit_files(global_args: list[str]) -> bool:
    index = 0
    while index < len(global_args):
        token = global_args[index]
        if token in {"-f", "--file"}:
            return True
        if token.startswith("--file=") or (
            token.startswith("-f") and token != "-f" and not token.startswith("--")
        ):
            return True
        if token in COMPOSE_GLOBAL_VALUE_OPTIONS:
            index += 2
            continue
        index += 1
    return False


def _discover_compose_files(env: dict, global_args: list[str]) -> list[str]:
    """Resolve the compose files Compose would auto-discover.

    Passing any ``-f`` on the command line disables Compose's default file
    discovery. Since the attribution wrapper appends its own file, it must
    explicitly pass the files Compose would otherwise have loaded.
    """
    configured = env.get("COMPOSE_FILE")
    if configured:
        separator = env.get("COMPOSE_PATH_SEPARATOR") or os.pathsep
        return [item for item in configured.split(separator) if item]
    project_dir = _compose_global_value(global_args, {"--project-directory"})
    base_dir = Path(project_dir) if project_dir else Path.cwd()
    if not base_dir.is_absolute():
        base_dir = Path.cwd() / base_dir
    base_names = (
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
    )
    override_names = (
        "compose.override.yml",
        "compose.override.yaml",
        "docker-compose.override.yml",
        "docker-compose.override.yaml",
    )
    files = []
    for name in base_names:
        candidate = base_dir / name
        if candidate.is_file():
            files.append(str(candidate))
            break
    for name in override_names:
        candidate = base_dir / name
        if candidate.is_file():
            files.append(str(candidate))
            break
    return files


def _prepare_compose(
    argv: list[str],
    action: dict,
    env: dict,
    real_docker: str,
    prefix: str,
    source: str,
    task_id: str | None,
) -> tuple[list[str], list[Path], list[dict]]:
    labels = labels_for_task(prefix, source, task_id)
    cmd_index = action["compose_command_index"]
    sub_index = action["compose_subcommand_index"]
    global_args = argv[action["compose_global_start"] : action["compose_global_end"]]
    prefix_args = argv[:cmd_index]
    subcommand_and_rest = argv[sub_index:]
    # Load the resolved compose model (read-only) to enumerate services and
    # top-level volumes/networks without attempting to parse YAML ourselves.
    config_command = [
        real_docker,
        *prefix_args,
        "compose",
        *global_args,
        "config",
        "--format",
        "json",
    ]
    try:
        proc = subprocess.run(
            config_command, env=env, text=True, capture_output=True, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MaintenanceError(
            f"could not inspect compose configuration for attribution: {exc}"
        )
    if proc.returncode != 0:
        raise MaintenanceError(
            "could not inspect compose configuration for attribution: "
            + (proc.stderr or proc.stdout).strip()[:512]
        )
    try:
        config_data = json.loads(proc.stdout)
    except ValueError as exc:
        raise MaintenanceError(f"compose config returned malformed JSON: {exc}")
    if not isinstance(config_data, dict):
        raise MaintenanceError("compose config returned a non-object")
    override_text = _compose_override_text(config_data, labels, prefix=prefix)
    fd, temp_name = tempfile.mkstemp(prefix="t3m-compose-", suffix=".yml")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(override_text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    override_path = Path(temp_name)
    # Preserve existing compose global options and append our override file so
    # Compose merges labels onto every service and managed volume/network.
    explicit_inputs = []
    if not _compose_has_explicit_files(global_args):
        for input_path in _discover_compose_files(env, global_args):
            explicit_inputs.extend(["-f", input_path])
    new_args = [
        *prefix_args,
        "compose",
        *global_args,
        *explicit_inputs,
        "-f",
        str(override_path),
        *subcommand_and_rest,
    ]
    return (
        new_args,
        [override_path],
        [{"override": str(override_path), "labels": labels}],
    )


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
    """Build a transparently attributed command without executing it."""
    env = dict(os.environ if env is None else env)
    if mode == "compose" and (not argv or argv[0] != "compose"):
        argv = ["compose", *argv]
    if not real_docker:
        real_docker = find_real_docker(env)
    action = _action_context(argv)
    resolved_task = task_id
    resolved_source = task_source
    resolution_reason = ""
    if action is None:
        return {
            "command": [real_docker, *argv],
            "argv": [real_docker, *argv],
            "cleanup_paths": [],
            "attribution": None,
            "task_id": resolved_task,
            "task_source": resolved_source,
            "resolution_reason": "docker command is not a labelable create/build action",
            "records": [],
        }
    if resolved_task is None and not task_id:
        resolved_task, resolved_source, resolution_reason = resolve_task_id(env)
    source = "compose-wrapper" if action["kind"] == "compose" else "cli-wrapper"
    prefix = prefix or DEFAULT_PREFIX
    if action["kind"] == "compose":
        if resolved_task is None:
            # Never invent task attribution for an unresolved compose project.
            return {
                "command": [real_docker, *argv],
                "argv": argv,
                "cleanup_paths": [],
                "attribution": None,
                "task_id": None,
                "task_source": resolved_source,
                "resolution_reason": resolution_reason
                or "no attributable T3 task environment available",
                "records": [],
                "provenance_source": source,
            }
        effective_env = env.copy()
        new_args, cleanup_paths, records = _prepare_compose(
            argv,
            action,
            effective_env,
            real_docker,
            prefix,
            source,
            resolved_task,
        )
        command = [real_docker, *new_args]
    else:
        if resolved_task is None:
            # Preserve explicit labels and normal Docker behavior even when no
            # attribution environment is available, but never invent a task.
            injected = argv
        else:
            injected = _merge_injected_labels(
                argv, action, prefix, source, resolved_task
            )
        command = [real_docker, *injected]
        cleanup_paths = []
        explicit = _existing_option_labels(action.get("options", []))
        records = []
        if resolved_task is not None and action["kind"] == "container":
            records = _precreate_named_volumes(
                command,
                action,
                env,
                prefix,
                source,
                resolved_task,
                explicit,
            )
        else:
            records = []
    return {
        "command": command,
        "argv": argv,
        "cleanup_paths": cleanup_paths,
        "attribution": labels_for_task(prefix, source, resolved_task)
        if resolved_task
        else None,
        "task_id": resolved_task,
        "task_source": resolved_source,
        "resolution_reason": resolution_reason,
        "records": records,
        "provenance_source": source,
    }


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
    except MaintenanceError as exc:
        print(f"t3-docker: {exc}", file=sys.stderr)
        return 2
    child_env = None if env is None else dict(env)
    child = None
    previous_handlers = {}
    try:
        child = subprocess.Popen(plan["command"], env=child_env)

        def _forward(signum, _frame):
            if child.poll() is None:
                try:
                    child.send_signal(signum)
                except OSError:
                    pass

        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                previous_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, _forward)
            except (OSError, ValueError):
                pass
        return child.wait()
    except OSError as exc:
        print(f"t3-docker: could not execute Docker CLI: {exc}", file=sys.stderr)
        return 127
    finally:
        for signum, handler in previous_handlers.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
        for path in plan.get("cleanup_paths", []):
            try:
                Path(path).unlink()
            except OSError:
                pass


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
        from datetime import datetime, timezone

        timestamp = iso(datetime.fromtimestamp(time_value, timezone.utc))
    elif isinstance(event.get("timeNano"), int):
        from datetime import datetime, timezone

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


def ingest_docker_events(
    lines, path: Path | None = None, *, prefix: str = DEFAULT_PREFIX
) -> dict:
    """Persist attribution evidence for wrapper-labelled Docker events.

    This is an optional audit/attachment ledger; direct Docker labels remain
    the authoritative attribution and survival mechanism across restarts.
    Unlabelled events cannot be reliably attributed and are reported skipped.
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
            "agent/terminal environments before /usr/bin so Docker/Compose commands "
            "created by tasks carry attribution labels."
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
    wrappers["files"] = wrapper_state
    wrappers["path"] = path_state
    return {
        "primary_mechanism": "Docker labels injected by t3-maintenance agent-bin CLI/Compose wrappers",
        "task_environment": [
            "T3CODE_THREAD_ID",
            "OPENCODE_SESSION_ID->T3 provider thread",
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
