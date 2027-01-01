"""Dedicated-host inventory and lifecycle for caches, logs, runtimes and browsers."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import gzip
import json
import os
import re
import shutil
import stat
import time
import zlib
from pathlib import Path

from . import caches, config
from .inventory import exclusion_match, path_excluded
from .util import (
    MaintenanceError,
    assert_no_symlink_ancestors,
    failure,
    human_kib,
    is_within,
    iso,
    load_json,
    parse_timestamp,
    process_exited,
    utcnow,
)

KIB = 1024
MIB = 1024 * 1024
ROTATED_LOG = re.compile(r"\.(\d+|gz)$")
ACTIVE_LOG_NAMES = {
    "server.trace.ndjson",
    "server.log",
    "event-loop-stalls.ndjson",
}
SAFE_CACHE_KEYS = {
    "npm",
    "npx",
    "pnpm",
    "uv",
    "pip",
    "corepack",
    "apt",
    "t3_compile",
    "opencode",
}
# How each cache can be reduced with the package manager's own command.
#   purge: empties a pure download cache, so the budget can be enforced.
#   prune: drops only what the tool knows is unreferenced, so a budget can be
#          missed without anything being wrong.
#   report: no supported native command; the budget is advisory.
CACHE_METHODS = {
    "npm": "purge",
    "npx": "purge",
    "pip": "purge",
    "apt": "purge",
    "uv": "prune",
    "pnpm": "prune",
}
# These take their own lock against concurrent users of the same cache.
SELF_LOCKING_CACHES = {"uv", "apt"}
ADVISORY_CACHE_REASONS = {
    "uv": (
        "uv only prunes unreferenced entries; `uv cache clean` can break "
        "environments that use symlink link mode"
    ),
    "pnpm": "pnpm only prunes packages that no project references",
    "corepack": (
        "corepack's cache holds installed package managers; it has no native "
        "command that skips versions in use"
    ),
    "t3_compile": "no native cleanup command exists for the T3 compile cache",
    "opencode": (
        "no native cleanup command exists and the cache holds installed "
        "provider packages"
    ),
}
# uv waits for its lock this long. A long-lived `uvx` process must not stall
# the maintenance sweep.
UV_LOCK_TIMEOUT_SECONDS = 20
# A prune that just ran has nothing left to find; do not repeat it each sweep.
PRUNE_BACKOFF_MINUTES = 60
# `npm exec` installs first, then stays resident as the parent of what it runs.
NPM_EXEC_INSTALL_MINUTES = 30
NPX_MIN_AGE_MINUTES = 60
NPX_KEY = re.compile(r"^[0-9a-f]{16}$")
# APT keeps live lock files and in-progress downloads beside .deb archives.
# Those are not cache entries and are never deleted entry-by-entry.
CACHE_PROTECTED_CHILDREN = {
    "apt": {"lock", "partial"},
}


def _cache_path_roots() -> tuple[Path, ...]:
    return (Path.home(), Path("/var/cache/apt"))


CACHE_LABEL_TO_KEY = {
    "npm download cache": "npm",
    "npx cache": "npx",
    "uv cache": "uv",
    "pip cache": "pip",
    "pnpm store": "pnpm",
    "Corepack cache": "corepack",
    "APT download cache": "apt",
}


def _du_kib(path: Path, runner=None, *, allow_missing: bool = True) -> int:
    path = Path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise MaintenanceError(f"could not stat {path}: {exc}")
    if stat.S_ISLNK(info.st_mode):
        raise MaintenanceError(f"refusing symlinked path: {path}")
    if not path.exists():
        return 0
    from .util import run

    proc = (runner or run)(["du", "-sk", "--", str(path)], timeout=120)
    if proc.returncode != 0:
        if allow_missing and not path.exists():
            return 0
        raise MaintenanceError(f"du failed for {path}: {failure(proc)}")
    parts = proc.stdout.split()
    if not parts or not parts[0].isdigit():
        raise MaintenanceError(f"du returned malformed data for {path}")
    return int(parts[0])


PROC_ROOT = Path("/proc")
PROC_IGNORED_ERRNOS = {2, 3, 20}  # ENOENT, ESRCH, ENOTDIR


class _ActivityScanner:
    """Best-effort /proc inspection with fail-closed unknown reporting.

    When maintenance runs as root every UID is inspected. An unprivileged
    maintenance process cannot inspect another UID's /proc entries; those are
    counted as skipped (a documented limitation for unprivileged runs). Any
    process we select but fail to inspect, or a missing /proc table, makes the
    result ``known=False`` so callers fail closed.
    """

    def __init__(self, proc_root: Path | None = None, exclude_pids=None):
        self.root = Path(proc_root) if proc_root is not None else PROC_ROOT
        self.exclude_pids = {
            int(pid) for pid in (exclude_pids or []) if isinstance(pid, int)
        }
        self.euid = os.geteuid()
        # An exiting process is briefly unreadable. Scan again before treating
        # the whole table as unknown; a lasting failure still fails closed.
        for delay in (0.1, 0.3, None):
            self.processes = []
            self.error = None
            self.known = True
            self.skipped_other_uid = 0
            self._load()
            if self.known or delay is None:
                break
            time.sleep(delay)

    def _unknown(self, message: str) -> None:
        if self.known:
            self.known = False
            self.error = message

    def _read_optional(self, path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except OSError as exc:
            if exc.errno in PROC_IGNORED_ERRNOS:
                return None
            self._unknown(f"{path} could not be inspected: {exc}")
            return None

    def _load(self) -> None:
        try:
            entries = list(self.root.iterdir())
        except OSError as exc:
            self._unknown(f"process table {self.root} could not be inspected: {exc}")
            return
        for entry in sorted(entries, key=lambda item: item.name):
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in self.exclude_pids:
                continue
            try:
                info = entry.stat()
            except OSError as exc:
                if exc.errno in PROC_IGNORED_ERRNOS:
                    continue
                self._unknown(f"process {pid} metadata could not be inspected: {exc}")
                continue
            if self.euid != 0 and info.st_uid != self.euid:
                self.skipped_other_uid += 1
                continue
            candidates = []
            for label, child in (("cwd", "cwd"), ("exe", "exe")):
                try:
                    link = os.readlink(entry / child)
                except OSError as exc:
                    if exc.errno not in PROC_IGNORED_ERRNOS:
                        self._unknown(
                            f"process {pid} {label} could not be inspected: {exc}"
                        )
                    continue
                normalized = _normalize_process_path(link)
                if normalized is not None:
                    candidates.append((label, normalized))
            try:
                descriptors = list((entry / "fd").iterdir())
            except OSError as exc:
                if exc.errno not in PROC_IGNORED_ERRNOS and not process_exited(entry):
                    self._unknown(
                        f"process {pid} file descriptors could not be inspected: {exc}"
                    )
                descriptors = []
            for descriptor in descriptors:
                try:
                    link = os.readlink(descriptor)
                except OSError as exc:
                    if exc.errno in PROC_IGNORED_ERRNOS:
                        continue
                    self._unknown(
                        f"process {pid} file descriptor could not be inspected: {exc}"
                    )
                    continue
                normalized = _normalize_process_path(link)
                if normalized is not None:
                    candidates.append(("fd", normalized))
            map_raw = self._read_optional(entry / "maps")
            if map_raw:
                for line in map_raw.decode("utf-8", "replace").splitlines():
                    fields = line.split(maxsplit=5)
                    if len(fields) == 6:
                        normalized = _normalize_process_path(fields[5].strip())
                        if normalized is not None:
                            candidates.append(("mmap", normalized))
            cmd_raw = self._read_optional(entry / "cmdline")
            if cmd_raw:
                for part in cmd_raw.split(b"\0"):
                    if not part:
                        continue
                    try:
                        token = part.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    normalized = _normalize_process_path(token)
                    if normalized is not None:
                        candidates.append(("cmdline", normalized))
            deduped = {}
            for via, candidate in candidates:
                deduped.setdefault(str(candidate), (via, candidate))
            self.processes.append((pid, list(deduped.values())))

    def find(self, targets) -> list[dict]:
        lookup = {}
        normalized_targets = []
        for item in targets or []:
            if not item:
                continue
            try:
                target = Path(item).absolute()
            except (OSError, RuntimeError):
                continue
            if str(target) in lookup:
                continue
            lookup[str(target)] = target
            normalized_targets.append(target)
        if not normalized_targets:
            return []
        active = []
        seen = set()
        for pid, candidates in self.processes:
            for via, candidate in candidates:
                matched = None
                current = candidate
                while True:
                    matched = lookup.get(str(current))
                    if matched is not None:
                        break
                    parent = current.parent
                    if parent == current:
                        break
                    current = parent
                if matched is None:
                    continue
                key = (str(matched), pid, via, str(candidate))
                if key in seen:
                    continue
                seen.add(key)
                active.append(
                    {
                        "target": str(matched),
                        "pid": pid,
                        "via": via,
                        "candidate": str(candidate),
                    }
                )
        return active


def _normalize_process_path(value: str) -> Path | None:
    if not isinstance(value, str) or not value.startswith("/"):
        return None
    if value.endswith(" (deleted)"):
        value = value[: -len(" (deleted)")]
    if not value.startswith("/"):
        return None
    try:
        return Path(value).absolute()
    except (OSError, RuntimeError):
        return None


def path_activity(paths, *, proc_root: Path | None = None, exclude_pids=None) -> dict:
    """Inspect /proc for processes using any target path.

    Returns ``{"known": bool, "error": str|None, "active": [...],
    "skipped_other_uid": int}``. Inability to inspect the process table or a
    same-UID process marks the result unknown so callers can fail closed.
    """
    scanner = _ActivityScanner(proc_root=proc_root, exclude_pids=exclude_pids)
    active = scanner.find(paths)
    return {
        "known": scanner.known,
        "error": scanner.error,
        "active": active,
        "skipped_other_uid": scanner.skipped_other_uid,
    }


def _activity_reasons(scan: dict, target_paths) -> list[str]:
    if not scan.get("known", False):
        return [
            "process activity could not be verified: "
            + (scan.get("error") or "process table unavailable")
        ]
    keys = {str(Path(item).absolute()) for item in target_paths if item}
    matches = [item for item in scan.get("active", []) if item.get("target") in keys]
    if not matches:
        return []
    pids = sorted({item["pid"] for item in matches})
    via = sorted({item["via"] for item in matches})
    return [
        "path is in use by active process(es) "
        + ", ".join(str(pid) for pid in pids[:5])
        + " via "
        + ", ".join(via)
    ]


def target_activity(
    path, *, proc_root: Path | None = None, exclude_pids=None
) -> tuple[bool, list[str]]:
    """Return (is_protected, reasons) for one target using fresh /proc data."""
    target = Path(path).absolute()
    scan = path_activity([target], proc_root=proc_root, exclude_pids=exclude_pids)
    reasons = _activity_reasons(scan, [target])
    return bool(reasons), reasons


def _activity_protection(scan: dict, target) -> list[str]:
    target_path = Path(target).absolute()
    return _activity_reasons(scan, [target_path])


def action_activity_reasons(
    action: dict, *, proc_root: Path | None = None
) -> list[str]:
    """Return protection reasons from fresh process activity for an action."""
    path = action.get("path")
    if not path:
        return []
    if action.get("action") == "command":
        # Native commands such as ``uv cache prune`` use their own lock and
        # are concurrency-safe by design; activity does not gate them.
        return []
    protected, reasons = target_activity(
        path, proc_root=proc_root, exclude_pids={os.getpid()}
    )
    return reasons if protected else []


# ---------------------------------------------------------------------------
# Package manager activity

_INTERPRETERS = re.compile(r"^(node|nodejs|bun|deno|python[0-9.]*)$")
_TOOL_SCRIPTS = {
    "npm": "npm",
    "npm-cli.js": "npm",
    "npx": "npx",
    "npx-cli.js": "npx",
    "pnpm": "pnpm",
    "pnpm.js": "pnpm",
    "pnpm.cjs": "pnpm",
    "pnpm.mjs": "pnpm",
    "pnpx": "pnpm",
    "pip": "pip",
    "pip3": "pip",
    "pipx": "pip",
}
_CACHE_USERS = {
    "npm": {"npm", "npx"},
    "npx": {"npm", "npx"},
    "pnpm": {"pnpm"},
    "pip": {"pip"},
}
# These npm commands only run project scripts. An install that such a script
# starts is a separate process and is seen on its own.
_NPM_SCRIPT_COMMANDS = {
    "run",
    "run-script",
    "rum",
    "urn",
    "start",
    "stop",
    "restart",
    "test",
    "t",
    "tst",
}
_NPM_EXEC_COMMANDS = {"exec", "x"}


def _package_manager(cmdline: bytes) -> tuple[str, str | None] | None:
    """Return ``(tool, subcommand)`` when a command line is a package manager."""
    args = [part.decode("utf-8", "replace") for part in cmdline.split(b"\0") if part]
    if len(args) == 1 and " " in args[0]:
        # npm replaces its command line with one string such as "npm install x".
        args = args[0].split()
    if not args:
        return None
    index = 0
    if _INTERPRETERS.match(Path(args[0]).name):
        index = 1
        while index < len(args) and args[index].startswith("-"):
            if args[index] == "-m":
                index += 1
                break
            index += 1
    if index >= len(args):
        return None
    name = Path(args[index]).name
    tool = _TOOL_SCRIPTS.get(name)
    if tool is None and re.match(r"^pip3?\.[0-9.]+$", name):
        tool = "pip"
    if tool is None:
        return None
    command = next((arg for arg in args[index + 1 :] if not arg.startswith("-")), None)
    return tool, command


def _process_age_minutes(entry: Path) -> float | None:
    try:
        # The command name may contain spaces; fields resume after the last ")".
        fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        started = int(fields[19]) / os.sysconf("SC_CLK_TCK")
        uptime = float((entry.parent / "uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return max(0.0, uptime - started) / 60.0


def package_manager_activity(key: str, *, proc_root: Path | None = None) -> list[str]:
    """Why a package manager that shares this cache may be using it right now.

    Any process that cannot be ruled out counts as active. The result never
    includes command arguments, which can hold secrets.
    """
    tools = _CACHE_USERS.get(key)
    if not tools:
        return []
    root = Path(proc_root) if proc_root is not None else PROC_ROOT
    reasons = []
    try:
        entries = [entry for entry in root.iterdir() if entry.name.isdigit()]
    except OSError as exc:
        return [f"process activity could not be verified: {exc}"]
    for entry in sorted(entries, key=lambda item: int(item.name)):
        if int(entry.name) == os.getpid():
            continue
        try:
            found = _package_manager((entry / "cmdline").read_bytes())
        except OSError as exc:
            if exc.errno in PROC_IGNORED_ERRNOS:
                continue
            return [f"process activity could not be verified: {exc}"]
        if found is None or found[0] not in tools:
            continue
        tool, command = found
        if tool == "npm" and command in _NPM_SCRIPT_COMMANDS:
            continue
        if tool == "npx" or (tool == "npm" and command in _NPM_EXEC_COMMANDS):
            age = _process_age_minutes(entry)
            if age is not None and age >= NPM_EXEC_INSTALL_MINUTES:
                continue
        reasons.append(f"{tool} is active (pid {entry.name})")
    return reasons[:5]


def _npx_keys_in_environment(
    root: Path, *, proc_root: Path | None = None
) -> tuple[set[str], str | None]:
    """npx puts its install directory on PATH for everything it starts.

    That survives a changed process title. Only the key is extracted.
    """
    pattern = re.compile(re.escape(os.fsencode(str(root))) + rb"/([0-9a-f]{16})/")
    found = set()
    base = Path(proc_root) if proc_root is not None else PROC_ROOT
    try:
        entries = [entry for entry in base.iterdir() if entry.name.isdigit()]
    except OSError as exc:
        return found, str(exc)
    for entry in entries:
        try:
            raw = (entry / "environ").read_bytes()
        except OSError as exc:
            if exc.errno in PROC_IGNORED_ERRNOS or process_exited(entry):
                continue
            if os.geteuid() != 0 and _other_user(entry):
                continue
            return found, f"process {entry.name} could not be inspected: {exc}"
        found.update(match.decode() for match in pattern.findall(raw))
    return found, None


def _other_user(entry: Path) -> bool:
    try:
        return entry.stat().st_uid != os.geteuid()
    except OSError:
        return True


def npx_removable_keys(root: Path, budget_mib: int, runner=None) -> tuple[list, list]:
    """Oldest idle npx installs to remove to meet the budget, and any reasons.

    A key is skipped while any process runs from it or it was installed
    recently.
    """
    children = [child for child in _entry_children(root) if NPX_KEY.match(child.name)]
    used, error = _npx_keys_in_environment(root)
    scan = path_activity([str(child) for child in children], exclude_pids={os.getpid()})
    if error or not scan["known"]:
        return [], [
            "process activity could not be verified: " + str(error or scan["error"])
        ]
    used.update(Path(item["target"]).name for item in scan["active"])
    sized = []
    for child in children:
        sized.append((child.lstat().st_mtime, child.name, _du_kib(child, runner)))
    remaining = sum(size for _mtime, _name, size in sized)
    cutoff = utcnow().timestamp() - NPX_MIN_AGE_MINUTES * 60
    keys = []
    skipped = False
    for mtime, name, size in sorted(sized):
        if remaining <= budget_mib * 1024:
            break
        if name in used or mtime > cutoff:
            skipped = True
            continue
        keys.append(name)
        remaining -= size
    reasons = (
        ["every removable npx install is in use or was installed recently"]
        if skipped and not keys
        else []
    )
    return keys, reasons


def _action_shape(action: dict) -> tuple[str, str]:
    kind = action.get("kind")
    if kind == "cache":
        prefix = "path" if action.get("action") == "command" else "entry"
    elif kind == "log":
        prefix = "file"
    elif kind == "runtime":
        prefix = "dir"
    elif kind == "browser":
        prefix = "dir"
    else:
        prefix = "path"
    return str(kind or ""), prefix


def action_integrity_problems(
    action: dict, cfg: dict, *, check_activity: bool = True, runner=None
) -> list[str]:
    """Defense-in-depth revalidation immediately before a host mutation."""
    path = Path(action.get("path") or "")
    root = Path(action.get("root") or "")
    if not str(path) or not str(root):
        return ["host action is missing a target or managed root"]
    if not path.exists() and not path.is_symlink():
        return ["target no longer exists"]
    kind, prefix = _action_shape(action)
    if kind == "log":
        if path.is_symlink() or not path.is_file():
            return ["log file changed or is not a regular file"]
        if path.name in ACTIVE_LOG_NAMES and not ROTATED_LOG.search(path.name):
            return ["active log file is never compressed or removed"]
    else:
        if path.is_symlink():
            return ["refusing symlinked target"]
    try:
        _assert_safe_target(path, root, cfg)
        info = path.lstat()
    except OSError as exc:
        return [str(exc)]
    except MaintenanceError as exc:
        return [str(exc)]
    expected_token = f"{prefix}:{path}:{info.st_dev}:{info.st_ino}"
    if action.get("instance_token") and action.get("instance_token") != expected_token:
        return ["resource instance changed since planning"]
    for field in ("mtime_ns", "ctime_ns", "size"):
        key = "source_size_bytes" if field == "size" else f"source_{field}"
        expected = action.get(key)
        if expected is not None and getattr(info, f"st_{field}") != expected:
            return ["resource changed since planning"]
    if (
        kind in {"cache", "runtime", "browser"}
        and action.get("action") == "delete"
        and action.get("size_bytes") is not None
    ):
        try:
            current_size = _du_kib(path, runner) * KIB
        except MaintenanceError as exc:
            noun = {
                "cache": "cache entry",
                "runtime": "runtime version",
                "browser": "browser installation",
            }.get(kind, "resource")
            return [f"{noun} could not be re-measured: {exc}"]
        if current_size != action.get("size_bytes"):
            noun = {
                "cache": "cache entry",
                "runtime": "runtime version",
                "browser": "browser installation",
            }.get(kind, "resource")
            return [f"{noun} size changed since planning"]
    if check_activity:
        reasons = action_activity_reasons(action)
        if reasons:
            return reasons
    return []


def _remove_target(path: Path, root: Path, cfg: dict) -> tuple[bool, str]:
    try:
        _assert_safe_target(path, root, cfg)
        path = Path(path)
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
        return True, ""
    except (MaintenanceError, OSError) as exc:
        return False, str(exc)


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _compress_log(
    path: Path, root: Path, cfg: dict, action: dict | None = None
) -> tuple[bool, str, int, int]:
    path = Path(path)
    target = Path(str(path) + ".gz")
    created = False
    target_identity = None
    source_fd = None
    try:
        details = dict(action or {})
        details.setdefault("kind", "log")
        details.setdefault("path", str(path))
        details.setdefault("root", str(root))
        details.setdefault("action", "compress")
        problems = action_integrity_problems(details, cfg)
        if problems:
            return False, "; ".join(problems), 0, 0
        if target.exists() or target.is_symlink():
            return False, f"compressed target already exists: {target}", 0, 0
        source_flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            source_flags |= os.O_NOFOLLOW
        source_fd = os.open(path, source_flags)
        source_info = os.fstat(source_fd)
        if not stat.S_ISREG(source_info.st_mode):
            raise MaintenanceError(f"log source is not a regular file: {path}")
        try:
            fcntl.flock(source_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MaintenanceError(f"log file is locked or active: {exc}")
        before = source_info.st_size
        source_mtime_ns = source_info.st_mtime_ns
        target_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            target_flags |= os.O_NOFOLLOW
        target_fd = os.open(target, target_flags, 0o600)
        created = True
        target_identity = os.fstat(target_fd)
        crc = 0
        total = 0
        with (
            os.fdopen(os.dup(source_fd), "rb") as source,
            os.fdopen(target_fd, "wb") as raw_dest,
        ):
            with gzip.GzipFile(
                filename="", mode="wb", fileobj=raw_dest, compresslevel=6
            ) as dest:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    crc = zlib.crc32(chunk, crc) & 0xFFFFFFFF
                    dest.write(chunk)
            raw_dest.flush()
            os.fsync(raw_dest.fileno())
            os.fchmod(raw_dest.fileno(), 0o600)
        if total != before:
            raise MaintenanceError("log file changed while it was being compressed")
        # Verify the compressed target decompresses to the exact source bytes.
        verify_size = 0
        verify_crc = 0
        with gzip.open(target, "rb") as check:
            while True:
                chunk = check.read(1024 * 1024)
                if not chunk:
                    break
                verify_size += len(chunk)
                verify_crc = zlib.crc32(chunk, verify_crc) & 0xFFFFFFFF
        if verify_size != total or verify_crc != crc:
            raise MaintenanceError("compressed log verification failed")
        target_now = target.lstat()
        if (
            stat.S_ISLNK(target_now.st_mode)
            or not stat.S_ISREG(target_now.st_mode)
            or target_now.st_dev != target_identity.st_dev
            or target_now.st_ino != target_identity.st_ino
        ):
            raise MaintenanceError("compressed log target changed during compression")
        # Revalidate the source path and activity immediately before unlink.
        source_after = os.fstat(source_fd)
        path_after = path.lstat()
        if (
            source_after.st_dev != source_info.st_dev
            or source_after.st_ino != source_info.st_ino
            or path_after.st_dev != source_info.st_dev
            or path_after.st_ino != source_info.st_ino
            or source_after.st_size != before
            or source_after.st_mtime_ns != source_mtime_ns
            or path_after.st_size != before
            or path_after.st_mtime_ns != source_mtime_ns
        ):
            raise MaintenanceError("log file changed during compression; source kept")
        protected, reasons = target_activity(path, exclude_pids={os.getpid()})
        if protected:
            raise MaintenanceError(
                "log file became active during compression; source kept: "
                + "; ".join(reasons)
            )
        if details.get("source_size_bytes") is not None and before != details.get(
            "source_size_bytes"
        ):
            raise MaintenanceError("log size changed during compression; source kept")
        if details.get("source_mtime_ns") is not None and (
            source_mtime_ns != details.get("source_mtime_ns")
        ):
            raise MaintenanceError("log mtime changed during compression; source kept")
        _fsync_directory(path.parent)
        path.unlink()
        created = False
        after = target_now.st_size
        try:
            _fsync_directory(path.parent)
        except OSError:
            # The compressed target was already fsynced and directory-durable
            # before unlink; a final fsync failure cannot restore the source.
            pass
        return True, "", before, after
    except (MaintenanceError, OSError, EOFError, zlib.error) as exc:
        message = str(exc)
        if created and target_identity is not None:
            try:
                current = target.lstat()
                if (
                    not stat.S_ISLNK(current.st_mode)
                    and stat.S_ISREG(current.st_mode)
                    and current.st_dev == target_identity.st_dev
                    and current.st_ino == target_identity.st_ino
                ):
                    target.unlink()
                elif target.exists() or target.is_symlink():
                    message += f"; unexpected target retained at {target}"
            except OSError as cleanup_exc:
                message += f"; could not remove partial target ({cleanup_exc})"
        elif created and (target.exists() or target.is_symlink()):
            message += f"; partial target retained at {target}"
        return False, message, 0, 0
    finally:
        if source_fd is not None:
            try:
                os.close(source_fd)
            except OSError:
                pass


def _assert_safe_target(path: Path, root: Path, cfg: dict) -> None:
    path = Path(path).absolute()
    root = Path(root).absolute()
    if str(path) == str(root):
        raise MaintenanceError(f"refusing to remove managed root itself: {root}")
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise MaintenanceError(f"could not inspect managed root {root}: {exc}")
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise MaintenanceError(
            f"refusing symlinked or non-directory managed root: {root}"
        )
    try:
        assert_no_symlink_ancestors(path)
    except MaintenanceError:
        raise
    try:
        root_resolved = root.resolve()
        parent_resolved = path.parent.resolve()
        path_resolved = path.resolve()
    except (OSError, RuntimeError) as exc:
        raise MaintenanceError(f"could not resolve path safely: {exc}")
    if not is_within(path_resolved, root_resolved):
        raise MaintenanceError(f"refusing path outside expected root: {path}")
    if not is_within(parent_resolved, root_resolved):
        raise MaintenanceError(f"refusing symlinked ancestor for {path}")
    try:
        info = path.lstat()
    except OSError as exc:
        raise MaintenanceError(f"could not inspect target {path}: {exc}")
    if stat.S_ISLNK(info.st_mode):
        raise MaintenanceError(f"refusing symlink target: {path}")
    if path in {
        Path("/"),
        Path.home(),
        Path("/var"),
        Path("/var/cache"),
        Path("/var/cache/apt"),
        config.project_root(),
        config.scratch_root(),
    }:
        raise MaintenanceError(f"refusing broad path target: {path}")
    for protected in cfg.get("protected_paths", []):
        if is_within(path, Path(protected)):
            raise MaintenanceError(f"refusing configured protected path: {path}")
    conversation = config.protected_conversation()
    if conversation and is_within(path, conversation):
        raise MaintenanceError(f"refusing protected conversation path: {path}")
    excluded = path_excluded(path, cfg)
    if excluded:
        raise MaintenanceError(excluded)
    # Do not allow removal of the workspace root/t3 base unless the caller
    # explicitly passed a narrower cache/log/browser/runtime root.
    for broad in (config.project_root(), config.scratch_root()):
        if path == broad:
            raise MaintenanceError(f"refusing broad protected root: {path}")


QUARANTINE_PREFIX = ".t3-maintenance-quarantine-"
HOST_REPORT_ONLY = (
    "report-only: no supported lock shared with writers, installers and launchers"
)


def _rename_noreplace(
    parent_fd: int,
    source: str,
    destination: str,
    *,
    destination_fd: int | None = None,
) -> None:
    target_fd = parent_fd if destination_fd is None else destination_fd
    # Linux renameat2 checks destination occupancy atomically, including
    # dangling symlinks and empty directories. No check-then-rename fallback.
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError:
        raise OSError(errno.ENOSYS, "atomic no-replace rename unavailable") from None
    rename.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    rename.restype = ctypes.c_int
    if rename(parent_fd, os.fsencode(source), target_fd, os.fsencode(destination), 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def _mount_id(fd: int) -> str:
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return line.split(":", 1)[1].strip()
    raise MaintenanceError("cannot verify mount identity")


def _open_directory_nofollow(path: Path) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for name in path.parts[1:]:
            if name == "..":
                raise MaintenanceError("parent traversal is not allowed")
            next_fd = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _quarantine_remove(action: dict, cfg: dict, *, runner=None) -> tuple[bool, str]:
    """Offline helper only. Automatic sweeps cannot prove writer exclusion."""
    path = Path(action["path"]).absolute()
    problems = action_integrity_problems(action, cfg, runner=runner)
    if problems:
        return False, "; ".join(problems)
    quarantine = path.with_name(QUARANTINE_PREFIX + os.urandom(16).hex())
    metadata = quarantine.with_name(quarantine.name + ".json")
    recovery = (
        f"original: {path}; quarantine: {quarantine}; metadata: {metadata}; "
        "inspect both paths offline; never overwrite the original or delete unknown contents"
    )
    fd = source_fd = None
    moved = False
    journal = False
    deleting = False
    try:
        fd = _open_directory_nofollow(path.parent)
        source_fd = os.open(path.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
        before = os.fstat(source_fd)
        _, prefix = _action_shape(action)
        token = f"{prefix}:{path}:{before.st_dev}:{before.st_ino}"
        if action.get("instance_token") != token:
            raise MaintenanceError("resource instance changed since planning")
        for key, field in (
            ("mtime_ns", "mtime_ns"),
            ("ctime_ns", "ctime_ns"),
            ("size_bytes", "size"),
        ):
            expected = action.get(f"source_{key}")
            if expected is not None and getattr(before, f"st_{field}") != expected:
                raise MaintenanceError("resource changed since planning")
        root_fd = _open_directory_nofollow(Path(action["root"]).absolute())
        try:
            if _mount_id(source_fd) != _mount_id(fd) or _mount_id(fd) != _mount_id(
                root_fd
            ):
                raise MaintenanceError(
                    "target is a mount or crosses a filesystem boundary"
                )
        finally:
            os.close(root_fd)
        if not (stat.S_ISREG(before.st_mode) and before.st_nlink == 1):
            # No recursive deletion, including same-device bind mounts.
            raise MaintenanceError(
                "offline quarantine only handles single-link regular files"
            )
        log_fd = os.open(
            metadata.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=fd,
        )
        journal = True
        with os.fdopen(log_fd, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "original": str(path),
                    "quarantine": str(quarantine),
                    "device": before.st_dev,
                    "inode": before.st_ino,
                    "created_at": iso(),
                    "recovery": recovery,
                },
                handle,
            )
            handle.flush()
            os.fsync(handle.fileno())
        os.fsync(fd)
        _rename_noreplace(fd, path.name, quarantine.name)
        moved = True
        os.fsync(fd)
        info = os.stat(quarantine.name, dir_fd=fd, follow_symlinks=False)
        if not os.path.samestat(info, before):
            raise MaintenanceError("target identity changed during quarantine")
        scan = path_activity([path, quarantine], exclude_pids={os.getpid()})
        if not scan.get("known"):
            raise MaintenanceError(
                "process activity could not be verified before removal: "
                + (scan.get("error") or "process table unavailable")
            )
        if scan.get("active"):
            raise MaintenanceError("target became active before removal")
        current = os.stat(quarantine.name, dir_fd=fd, follow_symlinks=False)
        if (
            not os.path.samestat(current, info)
            or current.st_ctime_ns != info.st_ctime_ns
            or current.st_mtime_ns != before.st_mtime_ns
            or current.st_size != before.st_size
        ):
            raise MaintenanceError("quarantined file changed before removal")
        deleting = True
        os.unlink(quarantine.name, dir_fd=fd)
        os.fsync(fd)
        os.unlink(metadata.name, dir_fd=fd)
        os.fsync(fd)
        return True, ""
    except (MaintenanceError, OSError) as exc:
        if moved and not deleting:
            try:
                current = os.stat(quarantine.name, dir_fd=fd, follow_symlinks=False)
                if not os.path.samestat(current, before):
                    raise MaintenanceError(
                        "quarantine identity does not match the original"
                    )
                _rename_noreplace(fd, quarantine.name, path.name)
                os.fsync(fd)
                return False, f"{exc}; restored original without overwrite; {recovery}"
            except (MaintenanceError, OSError) as restore_exc:
                return (
                    False,
                    f"{exc}; restore failed ({restore_exc}); retained at {quarantine}; {recovery}",
                )
        return False, f"{exc}; {recovery}" if journal else str(exc)
    finally:
        if source_fd is not None:
            os.close(source_fd)
        if fd is not None:
            os.close(fd)


def quarantine_inventory(roots) -> dict:
    """Report old and interrupted quarantine entries; never open or remove them."""
    entries, errors = [], []
    seen = set()
    for root in sorted({Path(root).absolute() for root in roots if root}):
        if root.is_symlink() or not root.is_dir():
            continue

        def walk_error(exc):
            errors.append(str(exc))

        for dirpath, dirs, files in os.walk(
            root, followlinks=False, onerror=walk_error
        ):
            for name in dirs + files:
                if name.startswith(QUARANTINE_PREFIX):
                    path = str(Path(dirpath) / name)
                    if path not in seen:
                        entries.append(path)
                        seen.add(path)
            # Do not walk orphan contents. Bound routine discovery; the
            # operator can search the listed roots offline for deeper entries.
            dirs[:] = [d for d in dirs if not d.startswith(QUARANTINE_PREFIX)]
            if len(Path(dirpath).relative_to(root).parts) >= 1:
                dirs.clear()
    return {
        "entries": sorted(entries),
        "errors": errors,
        "recovery": "Inspect original and quarantine paths offline. Never overwrite a replacement or delete unknown contents.",
    }


# ---------------------------------------------------------------------------
# Caches


def cache_inventory(
    cfg: dict, runner=None, *, critical: bool = False, previous: dict | None = None
) -> dict:
    """Measure every cache and decide, once, what may be cleaned and why not.

    Status, audit, dry runs and cleanup all read the decision from here.
    """
    base = caches.cache_inventory(runner, cfg)
    entries = []
    for entry in base.get("entries", []):
        key = CACHE_LABEL_TO_KEY.get(entry.get("resource"))
        path = entry.get("path")
        if path:
            excluded = path_excluded(path, cfg)
            if excluded:
                entry = dict(entry)
                # Exclusion is an intentional protection rule, not a failed
                # scan. Keep the scan complete so unrelated caches remain
                # manageable while this entry is reported protected.
                entry["ok"] = True
                entry["excluded"] = True
                entry["protected"] = True
                entry["protected_reasons"] = [excluded]
                entry["error"] = excluded
        budget_mib = (
            int(cfg.get("dedicated", {}).get("cache_budgets_mib", {}).get(key, 0))
            if key
            else None
        )
        item = dict(entry)
        item["key"] = key
        item["budget_mib"] = budget_mib
        item["persistent"] = False
        allowed_root = (
            any(is_within(Path(path), Path(root)) for root in _cache_path_roots())
            if path
            else False
        )
        if path and not allowed_root and item.get("ok") and not item.get("excluded"):
            item = dict(item)
            item["ok"] = False
            item["error"] = f"cache path is outside allowed cache roots: {path}"
        if item.get("ok") and path and not item.get("excluded"):
            try:
                info = Path(path).lstat()
                item["instance_token"] = f"path:{path}:{info.st_dev}:{info.st_ino}"
            except OSError:
                item["instance_token"] = f"path:{path}"
        if item.get("ok") and path:
            try:
                path_info = Path(path).lstat()
                item["source_mtime_ns"] = path_info.st_mtime_ns
                item["source_size_bytes"] = path_info.st_size
            except OSError:
                pass
        item["cleanup_strategy"] = (
            "report-only"
            if item.get("excluded")
            else (
                "native"
                if key in CACHE_METHODS
                else ("entries" if key in SAFE_CACHE_KEYS else "report-only")
            )
        )
        item["automatic"] = bool(
            item.get("ok")
            and not item.get("excluded")
            and key in SAFE_CACHE_KEYS
            and not item.get("persistent")
        )
        entries.append(item)
    home = Path.home()
    extra = [
        (
            "t3_compile",
            "T3 compile cache",
            home / ".cache" / "t3code" / "compile-cache",
            True,
            False,
        ),
        ("opencode", "OpenCode cache", home / ".cache" / "opencode", True, False),
    ]
    for key, label, path, cache_cleanable, persistent in extra:
        excluded = path_excluded(path, cfg)
        if excluded:
            entries.append(
                {
                    "ok": True,
                    "resource": label,
                    "key": key,
                    "path": str(path),
                    "error": excluded,
                    "excluded": True,
                    "protected": True,
                    "protected_reasons": [excluded],
                    "manual_command": None,
                    "automatic": False,
                    "budget_mib": int(
                        cfg.get("dedicated", {})
                        .get("cache_budgets_mib", {})
                        .get(key, 0)
                    ),
                    "persistent": False,
                    "cleanup_strategy": "report-only",
                }
            )
            continue
        try:
            kib = _du_kib(path, runner)
            err = None
        except MaintenanceError as exc:
            kib = 0
            err = str(exc)
        allowed_root = any(is_within(path, Path(root)) for root in _cache_path_roots())
        if allowed_root and err is None:
            try:
                info = path.lstat()
                token = f"path:{path}:{info.st_dev}:{info.st_ino}"
            except OSError:
                token = f"path:{path}"
        else:
            token = f"path:{path}"
            if err is None:
                err = f"cache path is outside allowed cache roots: {path}"
        item = {
            "ok": err is None,
            "resource": label,
            "key": key,
            "path": str(path),
            "instance_token": token,
            "size_kib": kib,
            "size_human": human_kib(kib),
            "manual_command": caches.MANUAL_CACHE_COMMANDS.get(label),
            "automatic": bool(cache_cleanable and err is None),
            "budget_mib": int(
                cfg.get("dedicated", {}).get("cache_budgets_mib", {}).get(key, 0)
            ),
            "persistent": False,
            "cleanup_strategy": "entries" if cache_cleanable else "report-only",
        }
        if err:
            item["error"] = err
        entries.append(item)
    # Persistent data/installations are inventoried and explicitly protected.
    persistent_entries = [
        (
            "opencode_data",
            "OpenCode persistent data",
            home / ".local" / "share" / "opencode",
        ),
        (
            "uv_python",
            "UV Python installations",
            home / ".local" / "share" / "uv" / "python",
        ),
        (
            "uv_tools",
            "UV tool installations",
            home / ".local" / "share" / "uv" / "tools",
        ),
    ]
    for key, label, path in persistent_entries:
        try:
            kib = _du_kib(path, runner)
            err = None
        except MaintenanceError as exc:
            kib = 0
            err = str(exc)
        item = {
            "ok": err is None,
            "resource": label,
            "key": key,
            "path": str(path),
            "size_kib": kib,
            "size_human": human_kib(kib),
            "budget_mib": None,
            "persistent": True,
            "cleanup_strategy": "report-only",
            "protection": "persistent data/installations are never deleted",
        }
        if err:
            item["error"] = err
        entries.append(item)
    for entry in entries:
        budget_mib = entry.get("budget_mib")
        size_kib = entry.get("size_kib")
        entry["over_budget"] = bool(
            type(budget_mib) is int
            and budget_mib >= 0
            and type(size_kib) is int
            and size_kib > budget_mib * 1024
        )
        _decide_cache(entry, cfg, runner, critical=critical, previous=previous)
    return {
        "ok": all(entry.get("ok") for entry in entries),
        "entries": entries,
        "command_errors": base.get("command_errors", []),
        "budgets_mib": dict(cfg.get("dedicated", {}).get("cache_budgets_mib", {})),
        "destructive_policy": dict(base.get("destructive_policy", {})),
        "dedicated_policy": (
            "package-manager-native commands only; caches without one have an "
            "advisory budget; persistent data/installations are protected"
        ),
    }


def _decide_cache(
    entry: dict, cfg: dict, runner, *, critical: bool, previous: dict | None
) -> None:
    """Set the enforcement class, eligibility and reasons on one cache entry."""
    key = entry.get("key")
    method = CACHE_METHODS.get(key)
    aggregate_apt = bool(
        key == "apt"
        and cfg.get("_aggregate_cache_pressure")
        and (entry.get("size_kib") or 0) > 16 * 1024
    )
    if aggregate_apt:
        entry["over_budget"] = True
    over = entry["over_budget"]
    entry["cleanup_eligible"] = False
    entry["cleanup_reasons"] = reasons = []
    if entry.get("persistent") or entry.get("excluded"):
        entry["budget_enforcement"] = "protected"
        reasons.append(entry.get("error") or entry.get("protection") or "protected")
        return
    entry["budget_enforcement"] = {
        "purge": "enforced",
        "prune": "partial",
        None: "advisory",
    }[method]
    if not entry.get("ok"):
        reasons.append(entry.get("error") or "cache could not be inspected")
        return
    if method is None:
        reasons.append(ADVISORY_CACHE_REASONS.get(key, HOST_REPORT_ONLY))
        return
    if key != "apt" and not entry.get("tool"):
        entry["budget_enforcement"] = "advisory"
        reasons.append(
            f"{key if key != 'npx' else 'npm'} is not installed for the "
            "maintenance user, so no native cleanup command is available"
        )
        return
    if method == "purge":
        if not over:
            reasons.append("within the configured budget")
            return
    else:
        escalate = critical and cfg.get("dedicated", {}).get(
            "critical_escalate_safe_caches", True
        )
        if not (over or escalate or _cache_age_stale(entry, cfg, runner)):
            reasons.append("within the configured budget and retention")
            return
        age = _minutes_since_last_prune(key, entry, previous)
        if age is not None and age < PRUNE_BACKOFF_MINUTES:
            reasons.append(f"already pruned {age:.0f}m ago")
            if over:
                reasons.append(ADVISORY_CACHE_REASONS[key])
            return
    path = Path(entry["path"])
    if not path.is_dir():
        reasons.append("cache directory does not exist")
        return
    blocked = _cache_busy_reasons(key, path)
    if key == "npx" and not blocked:
        if not _npx_rm_supported(entry["tool"], runner):
            entry["budget_enforcement"] = "advisory"
            reasons.append("the installed npm has no `npm cache npx rm` command")
            return
        try:
            entry["npx_keys"], blocked = npx_removable_keys(
                path, entry["budget_mib"], runner
            )
        except (MaintenanceError, OSError) as exc:
            blocked = [f"npx cache could not be inspected: {exc}"]
        if not entry.get("npx_keys") and not blocked:
            blocked = ["no recognized npx install can be removed"]
    if not blocked:
        try:
            native_cache_command(
                key, path, cfg, tool=entry.get("tool"), npx_keys=entry.get("npx_keys")
            )
        except MaintenanceError as exc:
            blocked = [str(exc)]
    reasons.extend(blocked)
    entry["cleanup_eligible"] = not blocked


def _cache_busy_reasons(key: str, path: Path) -> list[str]:
    if key in SELF_LOCKING_CACHES:
        return []
    reasons = package_manager_activity(key)
    if key != "npx" and not reasons:
        # npx installs are checked one by one.
        reasons = target_activity(path, exclude_pids={os.getpid()})[1]
    return reasons


def _npx_rm_supported(tool: str, runner) -> bool:
    try:
        proc = caches.package_command(runner, [tool, "cache", "--help"], timeout=30)
    except MaintenanceError:
        return False
    return "npx rm" in (proc.stdout or "")


def _minutes_since_last_prune(key, entry, previous) -> float | None:
    record = (previous or {}).get(f"cache:{key}") or {}
    if record.get("instance_token") != entry.get("instance_token"):
        return None
    for outcome in reversed(record.get("previous_outcomes") or []):
        if outcome.get("result") == "executed":
            at = parse_timestamp(outcome.get("at"))
            if at is None or at > utcnow():
                return None
            return (utcnow() - at).total_seconds() / 60.0
    return None


def cache_budget_report(cache_data: dict) -> list[dict]:
    """Usage against budget for every cache, with the reason it stays."""
    rows = []
    for entry in cache_data.get("entries", []):
        rows.append(
            {
                "cache": entry.get("key"),
                "resource": entry.get("resource"),
                "path": entry.get("path"),
                "size_kib": entry.get("size_kib"),
                "size_human": entry.get("size_human"),
                "budget_mib": entry.get("budget_mib"),
                "over_budget": entry.get("over_budget"),
                "budget_enforcement": entry.get("budget_enforcement"),
                "cleanup_eligible": entry.get("cleanup_eligible"),
                "reasons": list(entry.get("cleanup_reasons") or []),
                "manual_command": entry.get("manual_command"),
            }
        )
    return rows


def _cache_age_stale(entry: dict, cfg: dict, runner=None) -> bool:
    path = Path(entry.get("path") or "")
    if not entry.get("automatic") or not str(path) or not path.exists():
        return False
    retention_hours = int(cfg.get("dedicated", {}).get("cache_retention_hours", 168))
    try:
        age = utcnow().timestamp() - path.lstat().st_mtime
    except OSError:
        return False
    return age >= retention_hours * 3600


def _entry_children(path: Path) -> list[Path]:
    if not path.exists() or path.is_symlink() or not path.is_dir():
        return []
    result = []
    try:
        for child in path.iterdir():
            try:
                info = child.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            result.append(child)
    except OSError as exc:
        raise MaintenanceError(f"could not list cache entries in {path}: {exc}")
    return sorted(result, key=lambda item: item.name)


def _entries_cleanup_plan(
    entry: dict, cfg: dict, runner, *, critical: bool, now_ts: float
) -> list[dict]:
    path = Path(entry["path"])
    budget_bytes = int(entry.get("budget_mib") or 0) * MIB
    retention_hours = int(cfg.get("dedicated", {}).get("cache_retention_hours", 168))
    if critical:
        # Shorter retention is allowed only under critical pressure for already
        # recreatable cache entries. Recent entries remain protected.
        retention_hours = min(retention_hours, 24)
    try:
        children = _entry_children(path)
    except MaintenanceError:
        return []
    measured = []
    protected_children = CACHE_PROTECTED_CHILDREN.get(entry.get("key"), set())
    for child in children:
        if child.name in protected_children or path_excluded(child, cfg):
            continue
        try:
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode):
                continue
            size_kib = _du_kib(child, runner)
        except (OSError, MaintenanceError):
            continue
        measured.append(
            {
                "child": child,
                "mtime": info.st_mtime,
                "size": size_kib * KIB,
                "mtime_ns": info.st_mtime_ns,
                "source_size": info.st_size,
                "token": f"entry:{child}:{info.st_dev}:{info.st_ino}",
                "reason": "",
            }
        )
    if measured:
        scan = path_activity(
            [str(item["child"]) for item in measured],
            exclude_pids={os.getpid()},
        )
        if not scan.get("known", False):
            entry["activity_error"] = (
                "cache process activity could not be verified: "
                + (scan.get("error") or "process table unavailable")
            )
            return []
        active = {match["target"] for match in scan.get("active", [])}
        for item in measured:
            if str(item["child"].absolute()) in active:
                item["protected"] = True
                item["protected_reason"] = "cache entry is in use by an active process"
    selected_keys = set()
    selected = []
    # Old entries are removed after retention regardless of budget.
    keep = []
    for item in measured:
        if item.get("protected"):
            keep.append(item)
            continue
        if now_ts - item["mtime"] >= retention_hours * 3600:
            item["reason"] = (
                f"{entry.get('resource')} entry older than {retention_hours}h retention"
            )
            selected.append(item)
            selected_keys.add(item["child"])
        else:
            keep.append(item)
    remaining = sum(item["size"] for item in keep)
    # Under budget enforcement remove oldest entries until the budget is met.
    # Never remove entries inside retention unless over budget (these are
    # recreatable cache entries, and entries modified very recently are still
    # retained when under budget).
    if budget_bytes and remaining > budget_bytes:
        for item in sorted(keep, key=lambda row: (row["mtime"], row["child"].name)):
            if item.get("protected"):
                continue
            if item["child"] in selected_keys:
                continue
            item["reason"] = (
                f"{entry.get('resource')} over budget {entry.get('budget_mib')} MiB"
            )
            selected.append(item)
            selected_keys.add(item["child"])
            remaining -= item["size"]
            if remaining <= budget_bytes:
                break
    return [
        {
            "kind": "cache",
            "id": f"{entry.get('key')}:{item['child'].name}",
            "name": str(item["child"]),
            "path": str(item["child"]),
            "root": str(path),
            "stage": "package-caches",
            "command": f"remove cache entry {item['child']}",
            "size_bytes": item["size"],
            "reclaimable_estimate_bytes": item["size"],
            "instance_token": item["token"],
            "source_mtime_ns": item["mtime_ns"],
            "source_size_bytes": item["source_size"],
            "record_kind": "cache",
            "record_id": entry.get("key") or entry.get("id"),
            "cache_root_token": entry.get("instance_token"),
            "action": "delete",
            "reason": item["reason"],
        }
        for item in selected
    ]


def plan_cache_actions(
    cache_data: dict,
    cfg: dict,
    runner=None,
    *,
    critical: bool = False,
    now=None,
    errors: list[str] | None = None,
) -> list[dict]:
    now_ts = (now or utcnow()).timestamp()
    actions = []
    for entry in cache_data.get("entries", []):
        if not entry.get("ok") or entry.get("persistent"):
            continue
        key = entry.get("key")
        if key not in SAFE_CACHE_KEYS or not entry.get("automatic"):
            continue
        size_kib = entry.get("size_kib") or 0
        budget_kib = (entry.get("budget_mib") or 0) * 1024
        over = bool(entry.get("over_budget"))
        if entry.get("cleanup_strategy") == "native":
            if not entry.get("cleanup_eligible"):
                continue
        elif not (over or critical or _cache_age_stale(entry, cfg, runner)):
            continue
        if entry.get("cleanup_strategy") == "native":
            try:
                command = native_cache_command(
                    key,
                    Path(entry["path"]),
                    cfg,
                    tool=entry.get("tool"),
                    npx_keys=entry.get("npx_keys"),
                    deep=over,
                )
            except MaintenanceError as exc:
                message = f"could not plan native cleanup for {key}: {exc}"
                if errors is None:
                    raise MaintenanceError(message) from exc
                errors.append(message)
                continue
            actions.append(
                {
                    "kind": "cache",
                    "key": key,
                    "id": key,
                    "resource": entry.get("resource"),
                    "name": entry.get("path"),
                    "path": str(entry.get("path") or ""),
                    "stage": "package-caches",
                    "action": "command",
                    "command": command,
                    "command_text": " ".join(command),
                    "tool": command[0],
                    "tool_identity": caches.executable_identity(Path(command[0])),
                    "npx_keys": entry.get("npx_keys"),
                    "deep": over,
                    "budget_mib": entry.get("budget_mib"),
                    "method": CACHE_METHODS[key],
                    "instance_token": entry.get("instance_token"),
                    "source_mtime_ns": entry.get("source_mtime_ns"),
                    "source_size_bytes": entry.get("source_size_bytes"),
                    "cache_path": str(entry.get("path") or ""),
                    "record_kind": "cache",
                    "record_id": key,
                    "size_bytes": size_kib * KIB,
                    "reclaimable_estimate_bytes": _cache_estimate(
                        key, size_kib, budget_kib
                    ),
                    "reason": (
                        f"{entry.get('resource')} size {entry.get('size_human')} exceeds budget {entry.get('budget_mib')} MiB"
                        if over
                        else f"{entry.get('resource')} is past retention or critical escalation"
                    ),
                    "critical": critical,
                }
            )
        elif entry.get("cleanup_strategy") == "entries":
            entry_actions = _entries_cleanup_plan(
                entry, cfg, runner, critical=critical, now_ts=now_ts
            )
            actions.extend(entry_actions)
        # report-only entries are never planned
    return actions


def _cache_estimate(key: str, size_kib: int, budget_kib: int) -> int | None:
    """Expected bytes freed, or None when only the tool itself can tell."""
    if CACHE_METHODS.get(key) != "purge":
        return None
    if key == "npx":
        return max(0, size_kib - budget_kib) * KIB
    return size_kib * KIB


def _native_arguments(
    key: str, path: Path, tool: str | None, npx_keys, deep: bool = False
) -> list[str]:
    if key == "apt":
        if path != caches.APT_CACHE_PATH:
            raise MaintenanceError("APT cache is not at the system location")
        tool = tool or "apt-get"
        executable = caches.resolve_tool(tool)
        if not executable or Path(tool).name != "apt-get":
            raise MaintenanceError("untrusted apt-get executable")
        return [
            executable,
            "-o",
            f"Dir::Cache::archives={path}",
            "-o",
            "Debug::NoLocking=false",
            "-o",
            "Dir::State::lists=",
            "-o",
            "Dir::Cache::pkgcache=",
            "-o",
            "Dir::Cache::srcpkgcache=",
            "clean",
        ]
    executable = {"npx": "npm"}.get(key, key)
    tool = tool or executable
    names = {executable, "pip3"} if key == "pip" else {executable}
    executable_path = caches.resolve_tool(tool)
    if Path(tool).name not in names or not executable_path:
        raise MaintenanceError(f"untrusted {key} executable: {tool}")
    tool = executable_path
    if key == "uv":
        # Over budget, drop every wheel that can be downloaded again and keep
        # those built here. Installed environments hold their own links.
        extra = ["--ci"] if deep else []
        return [tool, "cache", "prune", *extra, "--cache-dir", str(path)]
    if key == "pip":
        return [tool, "cache", "purge", "--cache-dir", str(path)]
    if key == "pnpm":
        # pnpm has no flag that names the versioned store directory; the caller
        # confirms that `pnpm store path` still returns the planned path.
        return [tool, "store", "prune"]
    # npm removes fixed children of its cache root, so pin that root.
    child = {"npm": "_cacache", "npx": "_npx"}[key]
    if path.name != child:
        raise MaintenanceError(f"unexpected {key} cache directory: {path}")
    if key == "npm":
        return [tool, "cache", "clean", "--force", "--cache", str(path.parent)]
    if not npx_keys or not all(NPX_KEY.match(str(item)) for item in npx_keys):
        raise MaintenanceError("no verified npx install to remove")
    return [tool, "cache", "npx", "rm", *npx_keys, "--cache", str(path.parent)]


def native_cache_command(
    key: str,
    path: Path,
    cfg: dict,
    *,
    tool: str | None = None,
    npx_keys=None,
    deep: bool = False,
) -> list[str]:
    if key not in CACHE_METHODS or not path.is_absolute():
        raise MaintenanceError("native cache target is not verified")
    _assert_safe_target(path, path.parent, cfg)
    for protected in caches.protected_paths(cfg):
        if is_within(path, protected) or is_within(protected, path):
            raise MaintenanceError(f"native cache overlaps protected path: {protected}")
    for rule in cfg.get("exclusions", {}).get("paths", []):
        # A wildcard that could match anywhere below the cache is unsafe for
        # a native command that cannot exclude individual entries.
        literal = re.split(r"[?*\[]", rule, maxsplit=1)[0]
        candidate = Path(literal)
        if literal != rule and not literal.endswith("/"):
            candidate = candidate.parent
        if (
            not candidate.is_absolute()
            or is_within(path, candidate)
            or is_within(candidate, path)
        ):
            raise MaintenanceError(f"native cache overlaps excluded path rule {rule!r}")
    return _native_arguments(key, path, tool, npx_keys, deep)


def expected_cache_command(action: dict, cfg: dict) -> list[str]:
    """Rebuild the only command an action may run, from verified parts."""
    return native_cache_command(
        action.get("key") or action.get("id"),
        Path(action.get("cache_path") or action.get("path") or ""),
        cfg,
        tool=action.get("tool"),
        npx_keys=action.get("npx_keys"),
        deep=action.get("deep") is True,
    )


def cache_action_blockers(action: dict, runner) -> list[str]:
    """Last check for running users of a cache, just before its command."""
    key = action.get("key")
    path = Path(action.get("cache_path") or action.get("path") or "")
    reasons = _cache_busy_reasons(key, path)
    if key == "npx" and not reasons:
        keys = set(action.get("npx_keys") or [])
        used, error = _npx_keys_in_environment(path)
        if error:
            reasons = [f"process activity could not be verified: {error}"]
        elif keys & used:
            reasons = ["an npx install came into use since planning"]
        else:
            for name in sorted(keys):
                reasons.extend(
                    target_activity(path / name, exclude_pids={os.getpid()})[1]
                )
    if key == "pnpm" and not reasons:
        tool = action.get("tool") or "pnpm"
        live, error = caches._command_path(runner, [tool, "store", "path"])
        if live != path:
            reasons = [f"pnpm store path changed since planning: {error or live}"]
    return reasons


def execute_cache_action(action: dict, cfg: dict, runner) -> tuple[bool, str, dict]:
    if action.get("action") == "command":
        path = Path(action.get("cache_path") or action.get("path") or "")
        try:
            if not path.exists() and not path.is_symlink():
                return False, "cache path no longer exists", {"path": str(path)}
            if path.is_symlink() or not path.is_dir():
                return (
                    False,
                    "cache path changed or is not a real directory",
                    {"path": str(path)},
                )
            _assert_safe_target(path, path.parent, cfg)
            info = path.lstat()
            token = f"path:{path}:{info.st_dev}:{info.st_ino}"
            if action.get("instance_token") and action.get("instance_token") != token:
                return (
                    False,
                    "cache directory instance changed since planning",
                    {"path": str(path)},
                )
        except (MaintenanceError, OSError) as exc:
            return False, str(exc), {"path": str(path)}
        key = action.get("key") or action.get("id")
        try:
            expected = expected_cache_command(action, cfg)
        except MaintenanceError as exc:
            return False, str(exc), {"path": str(path)}
        command = action.get("command")
        if not expected or not isinstance(command, list) or list(command) != expected:
            return False, "native cache command is not verified", {"path": str(path)}
        details = {
            "command": " ".join(command),
            "strategy": (
                "native-locked-command"
                if key in SELF_LOCKING_CACHES
                else "native-command-after-activity-check"
            ),
        }
        blocked = cache_action_blockers({**action, "key": key}, runner)
        if blocked:
            details["busy"] = True
            return False, "; ".join(blocked), details
        identity = caches.executable_identity(Path(command[0]))
        if not identity or identity != action.get("tool_identity"):
            return False, "package-manager executable changed since planning", details
        env = {"UV_LOCK_TIMEOUT": str(UV_LOCK_TIMEOUT_SECONDS)} if key == "uv" else None
        try:
            proc = caches.package_command(runner, command, timeout=600, env=env)
        except MaintenanceError as exc:
            return False, str(exc), details
        ok = proc.returncode == 0
        error = "" if ok else failure(proc)
        if not ok and (
            (key == "uv" and "waiting for lock" in error.lower())
            or (key == "apt" and "lock" in error.lower())
        ):
            details["busy"] = True
        try:
            details["size_after_kib"] = _du_kib(path, runner)
        except MaintenanceError as exc:
            details["measurement_error"] = str(exc)
        return ok, error, details
    if action.get("action") == "delete":
        path = Path(action["path"])
        ok, error = _quarantine_remove(action, cfg, runner=runner)
        return ok, error, {"path": str(path), "strategy": "guarded-quarantine-delete"}
    return False, "unknown cache action", {}


# ---------------------------------------------------------------------------
# Logs


def log_roots() -> list[Path]:
    roots = [
        config.t3_base_dir() / "userdata" / "logs",
        Path.home() / ".local" / "share" / "opencode" / "log",
    ]
    result = []
    seen = set()
    for root in roots:
        try:
            key = str(root.absolute())
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            result.append(root)
    return result


def _walk_logs(root: Path) -> list[Path]:
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return []
    result = []
    for current, dirs, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        dirs[:] = [name for name in dirs if not (current_path / name).is_symlink()]
        for name in files:
            candidate = current_path / name
            try:
                info = candidate.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                result.append(candidate)
    return result


def log_inventory(cfg: dict, runner=None, *, now=None) -> dict:
    now_ts = (now or utcnow()).timestamp()
    roots = log_roots()
    files = []
    total = 0
    protected_total = 0
    errors = []
    for root in roots:
        try:
            paths = _walk_logs(root)
        except OSError as exc:
            errors.append(f"{root}: {exc}")
            continue
        for path in paths:
            try:
                info = path.lstat()
            except OSError as exc:
                errors.append(f"{path}: {exc}")
                continue
            excluded = path_excluded(path, cfg)
            total += info.st_size
            if excluded:
                protected_total += info.st_size
                files.append(
                    {
                        "path": str(path),
                        "name": path.name,
                        "root": str(root),
                        "relative": str(path.relative_to(root)),
                        "size_bytes": info.st_size,
                        "mtime": iso(parse_timestamp_or_mtime(info.st_mtime)),
                        "mtime_ns": info.st_mtime_ns,
                        "instance_token": f"file:{path}:{info.st_dev}:{info.st_ino}",
                        "age_hours": (now_ts - info.st_mtime) / 3600.0,
                        "protected": True,
                        "protected_reasons": [excluded],
                    }
                )
                continue
            rotated = bool(ROTATED_LOG.search(path.name)) or path.name.endswith(".gz")
            active = path.name in ACTIVE_LOG_NAMES and not rotated
            if active:
                protected_total += info.st_size
            files.append(
                {
                    "path": str(path),
                    "name": path.name,
                    "root": str(root),
                    "relative": str(path.relative_to(root)),
                    "size_bytes": info.st_size,
                    "mtime": iso(parse_timestamp_or_mtime(info.st_mtime)),
                    "mtime_ns": info.st_mtime_ns,
                    "instance_token": f"file:{path}:{info.st_dev}:{info.st_ino}",
                    "age_hours": (now_ts - info.st_mtime) / 3600.0,
                    "rotated": rotated,
                    "compressed": path.name.endswith(".gz"),
                    "active": active,
                    "protected": bool(active),
                    "protected_reasons": (
                        ["active log file is never compressed or removed"]
                        if active
                        else []
                    ),
                }
            )
    scan_targets = [item["path"] for item in files if not item.get("protected")]
    scan = path_activity(scan_targets, exclude_pids={os.getpid()})
    active_by_target: dict[str, list[int]] = {}
    for match in scan.get("active", []):
        active_by_target.setdefault(match["target"], []).append(match["pid"])
    for item in files:
        if item.get("protected"):
            continue
        reasons = list(item.get("protected_reasons") or [])
        key = str(Path(item["path"]).absolute())
        if not scan.get("known", False):
            unknown = "log process activity could not be verified: " + (
                scan.get("error") or "process table unavailable"
            )
            reasons.append(unknown)
            item["activity_unknown"] = True
        elif key in active_by_target:
            pids = sorted(set(active_by_target[key]))
            reasons.append(
                "log file is in use by active process(es) "
                + ", ".join(str(pid) for pid in pids[:5])
            )
            item["in_use"] = True
        if reasons:
            item["protected"] = True
            item["protected_reasons"] = reasons
            item.setdefault("active", False)
        else:
            item["in_use"] = False
    if not scan.get("known", False):
        errors.append(
            "log process activity could not be verified: "
            + (scan.get("error") or "process table unavailable")
        )
    protected_total = sum(item["size_bytes"] for item in files if item.get("protected"))
    return {
        "ok": not errors,
        "roots": [str(root) for root in roots],
        "files": sorted(files, key=lambda item: item["size_bytes"], reverse=True),
        "total_bytes": total,
        "total_kib": total // KIB,
        "total_human": human_kib(total / KIB),
        "protected_bytes": protected_total,
        "managed_bytes": total - protected_total,
        "managed_kib": (total - protected_total) // KIB,
        "managed_human": human_kib((total - protected_total) / KIB),
        "max_total_mib": cfg.get("dedicated", {}).get("log_max_total_mib", 256),
        "activity_verified": bool(scan.get("known", False)),
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": False,
    }


def parse_timestamp_or_mtime(mtime: float):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(mtime, timezone.utc)


def plan_log_actions(
    log_data: dict, cfg: dict, *, critical: bool = False, now=None
) -> list[dict]:
    compress_hours = int(cfg.get("dedicated", {}).get("log_compress_after_hours", 24))
    retention_hours = (
        int(cfg.get("dedicated", {}).get("retention_minutes", {}).get("logs", 10080))
        / 60.0
    )
    if critical:
        critical_hours = (
            cfg.get("dedicated", {})
            .get("critical_retention_minutes", {})
            .get("logs", 1440)
            / 60.0
        )
        retention_hours = min(retention_hours, critical_hours)
    max_bytes = int(cfg.get("dedicated", {}).get("log_max_total_mib", 256)) * MIB
    actions = []
    files = log_data.get("files", [])

    def action_for(item, action_type, reason, estimate=None):
        path = str(item["path"])
        item_action = {
            "kind": "log",
            "id": path,
            "name": item.get("name"),
            "path": path,
            "root": str(item["root"]),
            "stage": "logs",
            "command": (
                f"remove log {path}"
                if action_type == "delete"
                else f"compress log {path}"
            ),
            "instance_token": item.get("instance_token"),
            "source_mtime": item.get("mtime"),
            "source_mtime_ns": item.get("mtime_ns"),
            "source_size_bytes": item.get("size_bytes"),
            "record_kind": "log",
            "record_id": path,
            "action": action_type,
            "size_bytes": item.get("size_bytes", 0),
            "reclaimable_estimate_bytes": (
                item.get("size_bytes", 0) if estimate is None else estimate
            ),
            "reason": reason,
        }
        return item_action

    # Delete expired rotated/compressed logs first.
    for item in files:
        if item.get("protected") or not item.get("rotated"):
            continue
        age_hours = item.get("age_hours", 0)
        if age_hours < retention_hours:
            continue
        if item.get("compressed"):
            reason = (
                f"compressed rotated log older than {retention_hours:.1f}h retention"
            )
        else:
            reason = f"rotated log older than {retention_hours:.1f}h retention"
        actions.append(action_for(item, "delete", reason))
    # Compress old rotated logs that are not yet scheduled for deletion.
    planned_paths = {str(action["path"]) for action in actions}
    if cfg.get("host_mode") == "dedicated":
        for item in files:
            if item.get("protected") or not item.get("rotated"):
                continue
            if item.get("compressed") or str(item["path"]) in planned_paths:
                continue
            if item.get("age_hours", 0) >= compress_hours:
                actions.append(
                    action_for(
                        item,
                        "compress",
                        f"rotate/compress rotated log older than {compress_hours}h",
                        estimate=max(0, item.get("size_bytes", 0) // 2),
                    )
                )
                planned_paths.add(str(item["path"]))
    # Budget: remove oldest remaining rotated/compressed files when total
    # exceeds max total. Never remove active files.
    # Count only bytes expected to remain after already-planned deletions so
    # budget enforcement does not delete unrelated logs unnecessarily.
    planned_deletions = {
        str(action["path"]) for action in actions if action.get("action") == "delete"
    }
    # Excluded and active (protected) files are outside cleanup policy; their
    # bytes are reported separately and must not force deletion of unrelated
    # logs in a futile attempt to meet a budget they cannot affect.
    remaining = sum(
        item.get("size_bytes", 0)
        for item in files
        if not item.get("protected") and str(item.get("path")) not in planned_deletions
    )
    if remaining > max_bytes:
        candidates = [
            item
            for item in files
            if item.get("rotated")
            and not item.get("protected")
            and str(item["path"]) not in planned_paths
        ]
        for item in sorted(
            candidates, key=lambda row: row.get("age_hours", 0), reverse=True
        ):
            path = str(item["path"])
            planned_paths.add(path)
            actions.append(
                action_for(
                    item,
                    "delete",
                    f"log total exceeds {max_bytes // MIB} MiB budget",
                )
            )
            remaining -= item.get("size_bytes", 0)
            if remaining <= max_bytes:
                break
    return actions


def log_budget_remaining(
    log_data: dict, actions: list[dict], cfg: dict
) -> tuple[int, int]:
    """Return projected remaining managed bytes and the configured budget.

    Protected/excluded logs are outside policy and do not count against the
    managed budget; they remain visible in ``protected_bytes``.
    """
    max_bytes = int(cfg.get("dedicated", {}).get("log_max_total_mib", 256)) * MIB
    deletions = {
        str(action.get("path"))
        for action in actions
        if action.get("action") == "delete"
    }
    compression = {
        str(action.get("path")): int(action.get("reclaimable_estimate_bytes", 0))
        for action in actions
        if action.get("action") == "compress"
    }
    remaining = 0
    for item in log_data.get("files", []):
        if item.get("protected"):
            continue
        path = str(item.get("path"))
        if path in deletions:
            continue
        size = int(item.get("size_bytes", 0))
        if path in compression:
            size = max(0, size - compression[path])
        remaining += size
    return remaining, max_bytes


def execute_log_action(action: dict, cfg: dict) -> tuple[bool, str, dict]:
    path = Path(action["path"])
    root = Path(action["root"])
    action_type = action.get("action")
    if action_type == "delete":
        ok, error = _quarantine_remove(action, cfg)
        return ok, error, {"path": str(path), "strategy": "guarded-quarantine-delete"}
    if action_type == "compress":
        ok, error, before, after = _compress_log(path, root, cfg, action)
        return (
            ok,
            error,
            {
                "path": str(path),
                "bytes_before": before,
                "bytes_after": after,
                "strategy": "locked-verified-compression",
            },
        )
    return False, "unknown log action", {}


# ---------------------------------------------------------------------------
# T3 runtime versions


def _semver_key(name: str):
    parts = []
    for piece in re.split(r"[^0-9]+", name):
        if piece.isdigit():
            parts.append((0, int(piece)))
        elif piece:
            parts.append((1, piece))
    return tuple(parts)


def _proc_runtime_versions(root: Path, proc_root: Path = Path("/proc")) -> set[str]:
    versions = set()
    root_resolved = root.resolve()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return versions
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            exe = os.readlink(entry / "exe")
        except OSError:
            exe = ""
        candidates = [exe]
        try:
            cmdline = (entry / "cmdline").read_bytes().split(b"\0")
            candidates.extend(
                part.decode("utf-8", "ignore") for part in cmdline if part
            )
        except OSError:
            pass
        for candidate in candidates:
            if not candidate:
                continue
            try:
                path = Path(candidate)
                resolved = path.resolve() if path.is_absolute() else path
                if is_within(resolved, root_resolved):
                    rel = resolved.relative_to(root_resolved)
                    if rel.parts:
                        versions.add(rel.parts[0])
            except (OSError, RuntimeError, ValueError):
                continue
    return versions


def runtime_inventory(
    cfg: dict,
    runner=None,
    *,
    proc_root: Path | None = None,
    now=None,
    runtime_root: Path | None = None,
) -> dict:
    root = Path(runtime_root) if runtime_root else config.t3_runtime_dir()
    now_ts = (now or utcnow()).timestamp()
    errors = []
    entries = []
    if not root.exists():
        return {
            "ok": True,
            "root": str(root),
            "entries": [],
            "current_versions": [],
            "kept_versions": [],
            "total_bytes": 0,
            "total_human": "0 KiB",
            "protected_versions": [],
            "candidate_versions": [],
        }
    if root.is_symlink() or not root.is_dir():
        return {
            "ok": False,
            "root": str(root),
            "entries": [],
            "current_versions": [],
            "kept_versions": [],
            "error": f"runtime root is not a real directory: {root}",
        }
    current = _proc_runtime_versions(
        root, proc_root if proc_root is not None else PROC_ROOT
    )
    runtime_state = config.t3_base_dir() / "userdata" / "server-runtime.json"
    try:
        raw_state = load_json(runtime_state, missing_ok=True)
        if isinstance(raw_state, dict):
            version = raw_state.get("serverVersion")
            if isinstance(version, str) and version and (root / version).is_dir():
                current.add(version)
    except MaintenanceError as exc:
        errors.append(f"could not read server runtime metadata: {exc}")
    try:
        version_dirs = sorted(
            (
                child
                for child in root.iterdir()
                # Installers stage, lock and prune beside the versions. Counting
                # one of those as a version could displace the real rollback.
                if child.is_dir()
                and not child.is_symlink()
                and not child.name.startswith(".")
                and ".staging-" not in child.name
                and not child.name.endswith(".lock")
            ),
            key=lambda child: child.name,
        )
    except OSError as exc:
        return {
            "ok": False,
            "root": str(root),
            "entries": [],
            "current_versions": sorted(current),
            "kept_versions": [],
            "error": f"could not list runtime versions: {exc}",
        }
    version_activity = path_activity(
        [str(child) for child in version_dirs],
        proc_root=proc_root,
        exclude_pids={os.getpid()},
    )
    active_versions: dict[str, list[int]] = {}
    for match in version_activity.get("active", []):
        active_versions.setdefault(match["target"], []).append(match["pid"])
    if not version_activity.get("known", False):
        errors.append(
            "runtime process activity could not be verified: "
            + (version_activity.get("error") or "process table unavailable")
        )
    keep = max(2, int(cfg.get("dedicated", {}).get("runtime_versions_keep", 2)))
    names = [child.name for child in version_dirs]
    kept = set(current)
    for name in sorted(names, key=_semver_key, reverse=True):
        if len(kept) >= keep and name not in kept:
            continue
        if name not in kept:
            kept.add(name)
        if len(kept) >= keep:
            break
    if len(names) <= keep:
        kept.update(names)
    # A stray process can name an old version and fill the quota. The version
    # just below each one in use stays regardless, as its rollback.
    for name in current:
        older = [n for n in names if _semver_key(n) < _semver_key(name)]
        if older:
            kept.add(max(older, key=_semver_key))
    if not current:
        # Fail closed: without evidence of the current runtime, retain every
        # version instead of guessing which one is safe to delete.
        kept.update(names)
        errors.append(
            "current T3 runtime version could not be determined; all versions protected"
        )
    retention_minutes = int(
        cfg.get("dedicated", {})
        .get("retention_minutes", {})
        .get("runtime_versions", 20160)
    )
    total = 0
    for child in version_dirs:
        try:
            kib = _du_kib(child, runner)
            info = child.lstat()
        except (OSError, MaintenanceError) as exc:
            errors.append(str(exc))
            continue
        size_bytes = kib * KIB
        total += size_bytes
        age_minutes = (now_ts - info.st_mtime) / 60.0
        reasons = []
        excluded = path_excluded(child, cfg)
        if excluded:
            reasons.append(excluded)
        if not current:
            reasons.append("current runtime version is not verified")
        elif child.name in current:
            reasons.append("current running T3 runtime version")
        elif child.name in kept:
            reasons.append("retained rollback runtime version")
        if not version_activity.get("known", False):
            reasons.append(
                "runtime process activity could not be verified: "
                + (version_activity.get("error") or "process table unavailable")
            )
        elif str(child.absolute()) in active_versions:
            pids = sorted(set(active_versions[str(child.absolute())]))
            reasons.append(
                "runtime version is in use by active process(es) "
                + ", ".join(str(pid) for pid in pids[:5])
            )
        if age_minutes < retention_minutes:
            reasons.append(
                f"runtime version age {age_minutes:.1f}m is below {retention_minutes}m retention"
            )
        eligible = not reasons
        runtime_token = f"dir:{child}:{info.st_dev}:{info.st_ino}"
        entries.append(
            {
                "version": child.name,
                "path": str(child),
                "instance_token": runtime_token,
                "source_mtime_ns": info.st_mtime_ns,
                "source_ctime_ns": info.st_ctime_ns,
                "source_size_bytes": info.st_size,
                "size_bytes": size_bytes,
                "size_kib": kib,
                "age_minutes": age_minutes,
                "current": child.name in current,
                "kept_rollback": child.name in kept and child.name not in current,
                "protected_reasons": reasons,
                "cleanup_eligible": eligible,
                "protection_status": "managed" if eligible else "protected",
            }
        )
    return {
        "ok": not errors,
        "root": str(root),
        "entries": entries,
        "current_versions": sorted(current),
        "kept_versions": sorted(kept),
        "total_bytes": total,
        "total_kib": total // KIB,
        "total_human": human_kib(total / KIB),
        "protected_versions": [
            e["version"] for e in entries if not e["cleanup_eligible"]
        ],
        "candidate_versions": [e["version"] for e in entries if e["cleanup_eligible"]],
        "retention_minutes": retention_minutes,
        "error": "; ".join(errors[:3]) if errors else None,
    }


def plan_runtime_actions(
    runtime_data: dict, cfg: dict, *, critical: bool = False
) -> list[dict]:
    if critical:
        critical_minutes = (
            cfg.get("dedicated", {})
            .get("critical_retention_minutes", {})
            .get("runtime_versions", 1440)
        )
        # eligibility was computed with normal retention; re-evaluate age only
        # for versions already unprotected except for retention.
        actions = []
        for entry in runtime_data.get("entries", []):
            reasons = entry.get("protected_reasons", [])
            hard = [
                reason
                for reason in reasons
                if not reason.startswith("runtime version age ")
            ]
            if hard:
                continue
            if entry.get("age_minutes", 0) < critical_minutes:
                continue
            actions.append(_runtime_action(entry, critical=True))
        return actions
    return [
        _runtime_action(entry)
        for entry in runtime_data.get("entries", [])
        if entry.get("cleanup_eligible")
    ]


def _runtime_action(entry: dict, *, critical: bool = False) -> dict:
    return {
        "kind": "runtime",
        "id": entry["version"],
        "name": entry["version"],
        "path": str(entry["path"]),
        "root": str(Path(entry["path"]).parent),
        "stage": "runtime-versions",
        "command": f"remove runtime version {entry['version']}",
        "instance_token": entry.get("instance_token"),
        "source_mtime_ns": entry.get("source_mtime_ns"),
        "source_ctime_ns": entry.get("source_ctime_ns"),
        "source_size_bytes": entry.get("source_size_bytes"),
        "record_kind": "runtime",
        "record_id": entry["version"],
        "action": "delete",
        "size_bytes": entry.get("size_bytes", 0),
        "reclaimable_estimate_bytes": entry.get("size_bytes", 0),
        "reason": (
            "critical-pressure runtime version reclamation"
            if critical
            else "old T3 runtime version beyond current + rollback retention"
        ),
    }


def execute_runtime_action(
    action: dict, cfg: dict, runner=None
) -> tuple[bool, str, dict]:
    path = Path(action["path"])
    ok, error = _quarantine_remove(action, cfg, runner=runner)
    return ok, error, {"path": str(path), "strategy": "guarded-quarantine-delete"}


# ---------------------------------------------------------------------------
# Playwright browsers


def _normalize_browser_name(name: str) -> str:
    return name.replace("_", "-")


def _manifest_revisions(path: Path) -> set[str]:
    raw = load_json(path, missing_ok=True)
    if not isinstance(raw, dict):
        raise MaintenanceError(f"Playwright manifest is not an object: {path}")
    revisions = set()
    browsers = raw.get("browsers")
    if not isinstance(browsers, list):
        raise MaintenanceError(
            f"Playwright manifest browsers list is malformed: {path}"
        )
    for item in browsers:
        if not isinstance(item, dict):
            raise MaintenanceError(f"Playwright manifest entry is malformed: {path}")
        name = item.get("name")
        revision = item.get("revision")
        if not isinstance(name, str) or not name.strip():
            raise MaintenanceError(f"Playwright manifest entry lacks a name: {path}")
        if (
            not isinstance(revision, (str, int))
            or isinstance(revision, bool)
            or not str(revision).strip()
        ):
            raise MaintenanceError(
                f"Playwright manifest entry lacks a revision: {path}"
            )
        revisions.add(f"{_normalize_browser_name(name)}:{revision}")
    return revisions


def browser_references(
    cfg: dict,
    *,
    runtime_root: Path | None = None,
    worktree_paths: list[str] | None = None,
) -> dict:
    manifests = []
    revisions = set()
    unresolved_links = []
    runtime_root = Path(runtime_root) if runtime_root else config.t3_runtime_dir()

    def collect_manifest(manifest: Path) -> None:
        if manifest.is_symlink():
            unresolved_links.append(
                {
                    "path": str(manifest),
                    "reason": "symlinked Playwright manifest is unverified",
                }
            )
            return
        if not manifest.is_file():
            return
        try:
            found = _manifest_revisions(manifest)
        except MaintenanceError as exc:
            unresolved_links.append({"path": str(manifest), "reason": str(exc)})
            return
        if not found:
            unresolved_links.append(
                {
                    "path": str(manifest),
                    "reason": "manifest has no readable browser revisions",
                }
            )
            return
        revisions.update(found)
        manifests.append({"path": str(manifest), "revisions": sorted(found)})

    if runtime_root.exists() and runtime_root.is_dir():
        for version_dir in sorted(runtime_root.iterdir()):
            if not version_dir.is_dir() or version_dir.is_symlink():
                continue
            manifest = (
                version_dir / "node_modules" / "playwright-core" / "browsers.json"
            )
            collect_manifest(manifest)
    for root in [
        config.project_root(),
        *(
            Path(path)
            for path in (worktree_paths or [])
            if isinstance(path, str) and path.startswith("/")
        ),
    ]:
        if not root.exists():
            continue
        if root.is_symlink():
            unresolved_links.append(
                {
                    "path": str(root),
                    "reason": "symlinked project root for Playwright references is unverified",
                }
            )
            continue
        manifest = root / "node_modules" / "playwright-core" / "browsers.json"
        collect_manifest(manifest)
    browser_root = Path(
        os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")
        )
    )
    links_dir = browser_root / ".links"
    link_entries = []
    if links_dir.exists() or links_dir.is_symlink():
        if links_dir.is_symlink() or not links_dir.is_dir():
            unresolved_links.append(
                {
                    "link": str(links_dir),
                    "reason": "Playwright .links metadata path is not a real directory",
                }
            )
        else:
            try:
                link_entries = sorted(links_dir.iterdir())
            except OSError as exc:
                unresolved_links.append(
                    {
                        "link": str(links_dir),
                        "reason": f"could not read Playwright .links metadata: {exc}",
                    }
                )
                link_entries = []
    if link_entries:
        for entry in link_entries:
            if entry.is_symlink():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "symlinked Playwright link metadata is unverified",
                    }
                )
                continue
            if not entry.is_file():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "non-regular Playwright link metadata is unverified",
                    }
                )
                continue
            try:
                target_text = entry.read_text(encoding="utf-8").strip()
            except OSError:
                unresolved_links.append(
                    {"link": str(entry), "reason": "unreadable link metadata"}
                )
                continue
            target = Path(target_text) if target_text.startswith("/") else None
            if target is None:
                unresolved_links.append(
                    {"link": str(entry), "reason": "malformed link target"}
                )
                continue
            if target.is_symlink():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "symlinked Playwright link target is unverified",
                    }
                )
                continue
            manifest = target / "browsers.json"
            nested = target / "node_modules" / "playwright-core" / "browsers.json"
            if not (manifest.is_file() and not manifest.is_symlink()) and (
                nested.is_file() and not nested.is_symlink()
            ):
                manifest = nested
            if manifest.is_symlink():
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "reason": "symlinked Playwright manifest is unverified",
                    }
                )
            elif manifest.is_file():
                try:
                    found = _manifest_revisions(manifest)
                except MaintenanceError as exc:
                    unresolved_links.append({"link": str(entry), "reason": str(exc)})
                else:
                    if found:
                        revisions.update(found)
                        manifests.append(
                            {"path": str(manifest), "revisions": sorted(found)}
                        )
                    else:
                        unresolved_links.append(
                            {
                                "link": str(entry),
                                "reason": "manifest has no readable revisions",
                            }
                        )
            else:
                # Try resolving through the project's node_modules or mark the
                # reference unresolved so deletion fails closed.
                unresolved_links.append(
                    {
                        "link": str(entry),
                        "target": target_text,
                        "reason": "referenced playwright-core browsers.json is missing",
                    }
                )
    return {
        "manifests": manifests,
        "revisions": sorted(revisions),
        "unresolved_links": unresolved_links,
    }


def playwright_inventory(
    cfg: dict,
    runner=None,
    *,
    runtime_root: Path | None = None,
    worktree_paths: list[str] | None = None,
    now=None,
) -> dict:
    root = Path(
        os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")
        )
    )
    refs = browser_references(
        cfg, runtime_root=runtime_root, worktree_paths=worktree_paths
    )
    if not root.exists():
        return {
            "ok": True,
            "root": str(root),
            "browsers": [],
            "references": refs,
            "custom_installations": _custom_browser_installations(cfg, runner),
            "report_only": False,
        }
    if root.is_symlink() or not root.is_dir():
        return {
            "ok": False,
            "root": str(root),
            "error": f"browser root is not a real directory: {root}",
            "browsers": [],
            "references": refs,
        }
    now_ts = (now or utcnow()).timestamp()
    retention_minutes = int(
        cfg.get("dedicated", {}).get("retention_minutes", {}).get("browsers", 43200)
    )
    try:
        children = sorted(root.iterdir(), key=lambda entry: entry.name)
    except OSError as exc:
        return {
            "ok": False,
            "root": str(root),
            "error": f"could not list browser root: {exc}",
            "browsers": [],
            "references": refs,
        }
    browsers = []
    errors = []
    revision_set = set(refs["revisions"])
    unresolved = bool(refs["unresolved_links"])
    candidate_children = [
        child
        for child in children
        if child.name != ".links" and not child.is_symlink() and child.is_dir()
    ]
    browser_activity = path_activity(
        [str(child) for child in candidate_children],
        exclude_pids={os.getpid()},
    )
    active_browsers: dict[str, list[int]] = {}
    for match in browser_activity.get("active", []):
        active_browsers.setdefault(match["target"], []).append(match["pid"])
    if not browser_activity.get("known", False):
        errors.append(
            "browser process activity could not be verified: "
            + (browser_activity.get("error") or "process table unavailable")
        )
    for child in children:
        if child.name == ".links" or child.is_symlink() or not child.is_dir():
            continue
        try:
            kib = _du_kib(child, runner)
            info = child.lstat()
        except (OSError, MaintenanceError) as exc:
            errors.append(str(exc))
            continue
        parts = child.name.rsplit("-", 1)
        revision = parts[-1] if len(parts) == 2 and parts[-1].isdigit() else None
        browser_name = _normalize_browser_name(parts[0]) if revision else child.name
        key = f"{browser_name}:{revision}" if revision else None
        age_minutes = (now_ts - info.st_mtime) / 60.0
        reasons = []
        if key and key in revision_set:
            reasons.append(
                f"browser revision {key} is referenced by a Playwright manifest"
            )
        if unresolved:
            reasons.append(
                "unresolved Playwright .links reference protects all browsers"
            )
        if key is None:
            reasons.append("browser directory does not have a readable revision")
        if not browser_activity.get("known", False):
            reasons.append(
                "browser process activity could not be verified: "
                + (browser_activity.get("error") or "process table unavailable")
            )
        elif str(child.absolute()) in active_browsers:
            pids = sorted(set(active_browsers[str(child.absolute())]))
            reasons.append(
                "browser installation is in use by active process(es) "
                + ", ".join(str(pid) for pid in pids[:5])
            )
        if age_minutes < retention_minutes:
            reasons.append(
                f"browser age {age_minutes:.1f}m is below {retention_minutes}m retention"
            )
        excluded = path_excluded(child, cfg) or exclusion_match(
            "browser", child.name, child.name, cfg
        )
        if excluded:
            reasons.append(excluded)
        eligible = not reasons
        browser_token = f"dir:{child}:{info.st_dev}:{info.st_ino}"
        browsers.append(
            {
                "name": child.name,
                "browser": browser_name,
                "version": revision,
                "path": str(child),
                "instance_token": browser_token,
                "source_mtime_ns": info.st_mtime_ns,
                "source_ctime_ns": info.st_ctime_ns,
                "source_size_bytes": info.st_size,
                "size_kib": kib,
                "size_bytes": kib * KIB,
                "size_human": human_kib(kib),
                "age_minutes": age_minutes,
                "referenced": bool(key and key in revision_set),
                "duplicate": False,
                "obsolete_candidate": eligible,
                "protected_reasons": reasons,
                "cleanup_eligible": eligible,
                "protection_status": "managed" if eligible else "protected",
                "reference_analysis": (
                    "verified required by Playwright manifest"
                    if key and key in revision_set
                    else (
                        "unresolved reference fails closed"
                        if unresolved
                        else (
                            "no manifest reference; retained by age/retention"
                            if not eligible
                            else "no trusted manifest reference"
                        )
                    )
                ),
            }
        )
    # Mark duplicate installs of the same browser+revision (if multiple roots
    # are ever discovered by future extensions, exact names here are unique).
    names = {}
    for item in browsers:
        names.setdefault((item["browser"], item["version"]), []).append(item)
    for group in names.values():
        if len(group) > 1:
            for item in group:
                item["duplicate"] = True
    return {
        "ok": not errors,
        "root": str(root),
        "browsers": sorted(browsers, key=lambda item: item["size_kib"], reverse=True),
        "total_kib": sum(item["size_kib"] for item in browsers),
        "references": refs,
        "unresolved_references": unresolved,
        "custom_installations": _custom_browser_installations(cfg, runner),
        "retention_minutes": retention_minutes,
        "error": "; ".join(errors[:3]) if errors else None,
        "report_only": False,
        "deletion": "dedicated mode removes only unreferenced obsolete Playwright browser directories past retention",
    }


def _custom_browser_installations(cfg: dict, runner=None) -> list[dict]:
    results = []
    project = config.project_root()
    candidates = [
        project / "tools" / "chrome-headless-shell",
        project / "tools" / "chromium",
        Path.home() / ".cache" / "t3code" / "browser",
    ]
    for path in candidates:
        if not path.exists() or path.is_symlink():
            continue
        try:
            kib = _du_kib(path, runner)
        except MaintenanceError as exc:
            results.append({"path": str(path), "error": str(exc)})
            continue
        results.append(
            {
                "path": str(path),
                "size_kib": kib,
                "size_human": human_kib(kib),
                "report_only": True,
                "protection": "T3/custom browser installations are never deleted automatically",
            }
        )
    return results


def plan_browser_actions(
    browser_data: dict, cfg: dict, *, critical: bool = False
) -> list[dict]:
    actions = []
    critical_minutes = int(
        cfg.get("dedicated", {})
        .get("critical_retention_minutes", {})
        .get("browsers", 1440)
    )
    for entry in browser_data.get("browsers", []):
        if entry.get("cleanup_eligible"):
            actions.append(_browser_action(entry))
        elif critical:
            hard = [
                reason
                for reason in entry.get("protected_reasons", [])
                if not reason.startswith("browser age ")
            ]
            if not hard and entry.get("age_minutes", 0) >= critical_minutes:
                actions.append(_browser_action(entry, critical=True))
    return actions


def _browser_action(entry: dict, *, critical: bool = False) -> dict:
    root = Path(entry["path"]).parent
    return {
        "kind": "browser",
        "id": entry["name"],
        "name": entry["name"],
        "path": str(entry["path"]),
        "root": str(root),
        "stage": "browser-caches",
        "command": f"remove browser {entry['name']}",
        "instance_token": entry.get("instance_token"),
        "source_mtime_ns": entry.get("source_mtime_ns"),
        "source_ctime_ns": entry.get("source_ctime_ns"),
        "source_size_bytes": entry.get("source_size_bytes"),
        "record_kind": "browser",
        "record_id": entry["name"],
        "action": "delete",
        "size_bytes": entry.get("size_bytes", 0),
        "reclaimable_estimate_bytes": entry.get("size_bytes", 0),
        "reason": (
            "critical-pressure unreferenced browser reclamation"
            if critical
            else "unreferenced obsolete Playwright browser past retention"
        ),
    }


def execute_browser_action(
    action: dict, cfg: dict, runner=None
) -> tuple[bool, str, dict]:
    path = Path(action["path"])
    ok, error = _quarantine_remove(action, cfg, runner=runner)
    return ok, error, {"path": str(path), "strategy": "guarded-quarantine-delete"}


# ---------------------------------------------------------------------------
# Inventory observations for non-Docker resources


def host_observations(cache_data, log_data, runtime_data, browser_data) -> list[dict]:
    observations = []
    for entry in cache_data.get("entries", []):
        path = entry.get("path") or ""
        if not entry.get("key") or not path:
            continue
        size_kib = entry.get("size_kib")
        observations.append(
            {
                "kind": "cache",
                "id": entry["key"],
                "name": entry.get("resource") or entry["key"],
                "category": "package-caches",
                "instance_token": entry.get("instance_token") or f"path:{path}",
                "last_activity_at": None,
                "size_bytes": size_kib * KIB if type(size_kib) is int else None,
                "reclaimable_estimate_bytes": (
                    _cache_estimate(
                        entry["key"],
                        size_kib,
                        int(entry.get("budget_mib") or 0) * 1024,
                    )
                    if type(size_kib) is int and entry.get("cleanup_eligible")
                    else None
                ),
                "recreatable": True,
                "references": [path],
                "protection_status": "managed"
                if entry.get("cleanup_eligible")
                else "protected",
                "protected_reasons": []
                if entry.get("cleanup_eligible")
                else (
                    entry.get("protected_reasons")
                    or (
                        ["persistent data/installations are protected"]
                        if entry.get("persistent")
                        else []
                    )
                    or list(entry.get("cleanup_reasons") or [])
                ),
                "cleanup_eligible": bool(entry.get("cleanup_eligible")),
                "cleanup_reason": (
                    "cache over budget or past retention"
                    if entry.get("cleanup_eligible")
                    else (
                        "; ".join(entry.get("cleanup_reasons") or [])
                        or "cache is report-only"
                    )
                ),
                "details": {
                    "key": entry.get("key"),
                    "path": path,
                    "budget_mib": entry.get("budget_mib"),
                    "persistent": entry.get("persistent"),
                    "cleanup_strategy": entry.get("cleanup_strategy"),
                    "budget_enforcement": entry.get("budget_enforcement"),
                },
            }
        )
    for root in log_data.get("roots", []):
        for item in log_data.get("files", []):
            if item.get("root") != root:
                continue
            observations.append(
                {
                    "kind": "log",
                    "id": item["path"],
                    "name": item.get("name"),
                    "category": "logs",
                    "instance_token": item.get("instance_token")
                    or f"file:{item['path']}",
                    "last_activity_at": item.get("mtime"),
                    "size_bytes": item.get("size_bytes"),
                    "reclaimable_estimate_bytes": item.get("size_bytes"),
                    "recreatable": True,
                    "references": [item["path"]],
                    "protection_status": "protected"
                    if item.get("protected")
                    else "managed",
                    "protected_reasons": item.get("protected_reasons", []),
                    "cleanup_eligible": False,
                    "cleanup_reason": (
                        "active log file is protected"
                        if item.get("protected")
                        else "rotated log eligible when past compression/retention policy"
                    ),
                    "details": {
                        "rotated": item.get("rotated"),
                        "compressed": item.get("compressed"),
                        "root": item.get("root"),
                    },
                }
            )
    for entry in runtime_data.get("entries", []):
        observations.append(
            {
                "kind": "runtime",
                "id": entry["version"],
                "name": entry["version"],
                "category": "t3-runtime",
                "instance_token": entry.get("instance_token") or f"dir:{entry['path']}",
                "created_at": None,
                "last_activity_at": None,
                "size_bytes": entry.get("size_bytes"),
                "reclaimable_estimate_bytes": entry.get("size_bytes"),
                "recreatable": True,
                "references": [entry["path"]],
                "protection_status": entry.get("protection_status"),
                "protected_reasons": entry.get("protected_reasons", []),
                "cleanup_eligible": entry.get("cleanup_eligible"),
                "cleanup_reason": (
                    "old runtime version beyond current + rollback retention"
                    if entry.get("cleanup_eligible")
                    else "; ".join(entry.get("protected_reasons", []))
                ),
                "details": {
                    "path": entry["path"],
                    "current": entry.get("current"),
                    "kept_rollback": entry.get("kept_rollback"),
                },
            }
        )
    for entry in browser_data.get("browsers", []):
        key = entry["name"]
        observations.append(
            {
                "kind": "browser",
                "id": key,
                "name": entry.get("browser"),
                "category": "playwright-browsers",
                "instance_token": entry.get("instance_token")
                or f"dir:{entry.get('path')}",
                "size_bytes": entry.get("size_bytes"),
                "reclaimable_estimate_bytes": entry.get("size_bytes"),
                "recreatable": True,
                "references": [entry.get("path")],
                "protection_status": entry.get("protection_status"),
                "protected_reasons": entry.get("protected_reasons", []),
                "cleanup_eligible": entry.get("cleanup_eligible"),
                "cleanup_reason": (
                    "unreferenced obsolete browser past retention"
                    if entry.get("cleanup_eligible")
                    else "; ".join(entry.get("protected_reasons", []))
                ),
                "details": {
                    "path": entry.get("path"),
                    "version": entry.get("version"),
                    "browser": entry.get("browser"),
                },
            }
        )
    return observations
