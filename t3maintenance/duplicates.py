"""Remove copies of agent tools that nothing starts.

Three installers leave more behind than they use:

- Some npm packages ship one program per C library and CPU generation without
  saying which is which, so npm installs them all. OpenCode does this.
- Some write the same program to two places. Grok does this.
- ``uv`` downloads a Python for every version a command ever asked for and
  never removes one. These are only listed: an environment anywhere on the
  host may need one, and not every folder can be searched.

Each comes back with the tool's next update, so this runs as a lifecycle stage.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
from pathlib import Path

from . import caches, host, resources
from .inventory import path_excluded
from .util import MaintenanceError, failure, is_within, run

STAGE = "redundant-tools"
# Only large programs are worth a hash and a second name.
LINK_MINIMUM = 16 * 1024**2
# Parts of a package name that select a build, not a different tool.
VARIANT = re.compile(r"-(baseline|musl|gnu|glibc|modern|avx2)(?=-|$)")
HARMLESS = re.compile(r"^(package\.json|README[^/]*|LICEN[CS]E[^/]*)$", re.IGNORECASE)


def sweep(cfg: dict, runner=None, *, apply: bool) -> dict:
    runner = runner or run
    report = {"removed": [], "eligible": [], "protected": [], "errors": []}
    for step in (_platform_builds, _identical_programs, _pythons):
        try:
            if apply:
                resources.check_stop()
            step(cfg, runner, apply, report)
        except (MaintenanceError, OSError, ValueError) as exc:
            report["errors"].append(f"{step.__name__.strip('_')}: {exc}")
    return report


def _npm_root(runner) -> Path | None:
    root, _error = caches._command_path(runner, ["npm", "root", "-g"])
    return root if root and root.is_dir() and not root.is_symlink() else None


def _busy(cfg: dict, key: str, paths) -> str | None:
    """Why an installer or a running program may still need these files."""
    reasons = host.package_manager_activity(key)
    if reasons:
        return reasons[0]
    for path in paths:
        if excluded := path_excluded(path, cfg):
            return excluded
        if any(is_within(path, Path(item)) for item in cfg["protected_paths"]):
            return "configured protected path"
    scan = host.path_activity(
        paths, proc_root=host.PROC_ROOT, exclude_pids={os.getpid()}
    )
    if not scan["known"]:
        return f"process activity could not be verified: {scan['error']}"
    if scan["active"]:
        return f"in use by process {scan['active'][0]['pid']}"
    return None


def _note(report: dict, row: dict, reason: str | None, apply: bool, act) -> None:
    if reason:
        report["protected"].append({**row, "reason": reason})
    elif not apply:
        report["eligible"].append(row)
    else:
        problem = act()
        if problem:
            report["errors"].append(f"{row['path']}: {problem}")
        else:
            report["removed"].append(row)


def _packages(root: Path):
    for child in sorted(root.iterdir()):
        if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
            continue
        if child.name.startswith("@"):
            yield from (
                item
                for item in sorted(child.iterdir())
                if item.is_dir() and not item.is_symlink()
            )
        else:
            yield child


def _manifest(folder: Path) -> dict:
    try:
        value = json.loads((folder / "package.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _single_program(folder: Path) -> Path | None:
    """The one program in a package that holds nothing else."""
    programs = []
    for base, directories, files in os.walk(folder):
        if any(Path(base, name).is_symlink() for name in directories):
            return None
        for name in files:
            path = Path(base, name)
            if not stat.S_ISREG(path.lstat().st_mode):
                return None
            if base == str(folder) and HARMLESS.match(name):
                continue
            programs.append(path)
    return programs[0] if len(programs) == 1 else None


def unused_builds(package: Path) -> tuple[list[Path], str | None]:
    """Sibling builds of the program a package starts, and the command to undo.

    Applies only when the command is a hard link to exactly one of its platform
    packages. A launcher that chooses a build while it runs never qualifies.
    """
    manifest = _manifest(package)
    optional = manifest.get("optionalDependencies")
    commands = manifest.get("bin")
    if isinstance(commands, str):
        commands = {"command": commands}
    if not isinstance(optional, dict) or not isinstance(commands, dict):
        return [], None
    targets = {str(item) for item in commands.values()}
    if len(targets) != 1:
        return [], None
    started = package / targets.pop()
    if started.is_symlink() or not started.is_file():
        return [], None
    builds = {}
    for name in optional:
        folder = package / "node_modules" / name
        if folder.is_symlink() or not folder.is_dir():
            continue
        program = _single_program(folder)
        if program and _manifest(folder).get("name") == name:
            builds[name] = (folder, program)
    active = [name for name, row in builds.items() if os.path.samefile(row[1], started)]
    if len(active) != 1:
        return [], None
    family = VARIANT.sub("", active[0])
    unused = [
        folder
        for name, (folder, program) in sorted(builds.items())
        if name != active[0]
        and VARIANT.sub("", name) == family
        and program.name == builds[active[0]][1].name
    ]
    undo = f"npm install -g {manifest.get('name')}@{manifest.get('version')}"
    return unused, undo


def _platform_builds(cfg: dict, runner, apply: bool, report: dict) -> None:
    if platform.system() != "Linux":
        return
    root = _npm_root(runner)
    for package in _packages(root) if root else ():
        unused, undo = unused_builds(package)
        for folder in unused:
            row = {
                "path": str(folder),
                "bytes": _tree_bytes(folder),
                "reason": "another build of this program is the one in use",
                "undo": undo,
            }

            def act(folder=folder, package=package):
                # Read again: an update may have switched builds meanwhile.
                if folder not in unused_builds(package)[0]:
                    return "the installation changed"
                shutil.rmtree(folder)
                return None

            _note(report, row, _busy(cfg, "npm", [folder]), apply, act)


def _tree_bytes(folder: Path) -> int:
    return sum(
        os.lstat(os.path.join(base, name)).st_blocks * 512
        for base, _directories, files in os.walk(folder)
        for name in files
    )


def _hash(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            value.update(block)
    return value.hexdigest()


def _grok_copies(root: Path | None) -> tuple[Path, Path] | None:
    """The two files Grok's installer writes the same program to."""
    package = root / "@xai-official" / "grok" if root else None
    if package is None or package.is_symlink() or package.parent.is_symlink():
        return None
    version = _manifest(package).get("version")
    if not isinstance(version, str) or "/" in version:
        return None
    folder = Path.home() / ".grok" / "bin"
    pair = package / "bin" / "grok-native", folder / f"grok-{version}"
    if any(item.parent.resolve() != item.parent for item in pair):
        return None
    return pair if all(os.path.lexists(item) for item in pair) else None


def _identical_programs(cfg: dict, runner, apply: bool, report: dict) -> None:
    """Give the program Grok installs twice one copy. Both names keep working.

    Its installer replaces a program by writing a new file and renaming it, so
    an update separates the names again and cannot change the other one. That
    is not true of every tool, so no other pair is considered.
    """
    pair = _grok_copies(_npm_root(runner))
    if pair is None:
        return
    keep, path = pair
    first, second = keep.lstat(), path.lstat()
    if (
        first.st_ino == second.st_ino
        or second.st_size < LINK_MINIMUM
        or _attributes(keep) is None
        or _attributes(keep) != _attributes(path)
        or _hash(keep) != _hash(path)
    ):
        return
    row = {
        "path": str(path),
        # Other names of this copy keep its blocks.
        "bytes": second.st_blocks * 512 if second.st_nlink == 1 else 0,
        "reason": f"identical to {keep}; both names now share one copy",
        "undo": None,
    }
    _note(report, row, _busy(cfg, "npm", pair), apply, lambda: _link(keep, path))


def _attributes(path: Path) -> tuple | None:
    """Everything two names of one file must have in common, or None."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        return None
    extra = {
        name: os.getxattr(path, name, follow_symlinks=False)
        for name in os.listxattr(path, follow_symlinks=False)
    }
    return info.st_dev, info.st_size, info.st_mode, info.st_uid, info.st_gid, extra


def _state(path: Path) -> tuple:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _link(keep: Path, path: Path) -> str | None:
    draft = path.with_name(f".{path.name}.t3-maintenance")
    try:
        draft.unlink()
    except FileNotFoundError:
        pass
    before = _state(path)
    os.link(keep, draft, follow_symlinks=False)
    try:
        if (
            _hash(draft) != _hash(path)
            or _attributes(draft) != _attributes(path)
            or _state(path) != before
        ):
            return "the program changed"
        os.replace(draft, path)
    finally:
        # Renaming one link over another of the same file leaves both.
        if os.path.lexists(draft):
            draft.unlink()
    return None


def _python_users(cfg: dict, interpreters: dict[str, Path]) -> dict[str, str]:
    """Which managed interpreters an environment or a project still names."""
    from . import workspaces
    from .t3state import load_t3_snapshot

    snapshot = load_t3_snapshot(cfg=cfg)
    if not snapshot.verified:
        raise MaintenanceError("T3 state is unavailable or incomplete")
    environments: list[Path] = []
    pins: list[Path] = []
    roots = [*workspaces.managed_roots(), *map(Path, snapshot.projects.values())]
    for root in roots:
        if root.is_symlink() or not root.is_dir():
            continue
        for space in workspaces.examine(root):
            if space.errors:
                raise MaintenanceError(space.errors[0])
            environments += [
                item for item in space.artifacts if item.name in {".venv", "venv"}
            ]
        for base, directories, files in os.walk(root):
            directories[:] = [
                name
                for name in directories
                if name not in {*workspaces.ARTIFACT_NAMES, ".git"}
            ]
            pins += [Path(base, name) for name in files if name == ".python-version"]
            if "pyvenv.cfg" in files:
                environments.append(Path(base))
    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or home / ".cache")
    for folder in (data / "uv/tools", cache / "uv/archive-v0", data / "pipx/venvs"):
        if folder.is_dir():
            environments += [
                item for item in folder.iterdir() if (item / "pyvenv.cfg").is_file()
            ]
    used: dict[str, str] = {}
    for environment in environments:
        try:
            text = (environment / "pyvenv.cfg").read_text("utf-8", "replace")
        except FileNotFoundError:
            continue
        found = re.search(r"^home\s*=\s*(.+)$", text, re.MULTILINE)
        if not found:
            raise MaintenanceError(f"{environment} names no interpreter")
        folder = Path(os.path.realpath(found[1].strip()))
        for key, path in interpreters.items():
            if is_within(folder, path):
                used.setdefault(key, f"used by {environment}")
    for pin in pins:
        for wanted in pin.read_text("utf-8", "replace").split():
            number = re.search(r"\d+(\.\d+)*", wanted)
            for key in interpreters:
                version = key.split("-")[1]
                if number is None or (version + ".").startswith(number[0] + "."):
                    used.setdefault(key, f"requested by {pin}")
    return used


def _pythons(cfg: dict, runner, _apply: bool, report: dict) -> None:
    """List uv's Pythons and who uses them. Removing one is a person's choice."""
    tool = caches.resolve_tool("uv")
    if tool is None:
        return
    listing = caches.package_command(
        runner,
        [tool, "python", "list", "--only-installed", "--managed-python"]
        + ["--output-format", "json"],
        timeout=60,
    )
    if listing.returncode != 0:
        raise MaintenanceError(f"uv could not list its Pythons: {failure(listing)}")
    found = {}
    for item in json.loads(listing.stdout or "[]"):
        path = Path(os.path.realpath(item["path"])).parent.parent
        # An interpreter outside uv's own folder is not uv's to remove.
        if item["key"] == path.name:
            found[item["key"]] = path
    if len(found) < 2:
        return
    users = _python_users(cfg, found)
    for key, path in sorted(found.items()):
        row = {"path": str(path), "bytes": _tree_bytes(path)}
        reason = users.get(key) or (
            "no user found in T3's folders; if nothing else on this host needs it, "
            f"run: uv python uninstall {key}"
        )
        report["protected"].append({**row, "reason": reason})
