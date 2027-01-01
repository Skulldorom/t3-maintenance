"""Check an installed dependency directory against its lockfile.

A lockfile beside ``node_modules`` or ``.venv`` does not show that the
directory holds nothing else. People patch packages, drop files in and install
extras. npm and uv trees are checked here. ``content`` covers the trees whose
lockfile and timestamps prove too little: pnpm, Yarn and mixed npm installs.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import re
import stat
from pathlib import Path

NPM_LOCKS = ("package-lock.json", "npm-shrinkwrap.json")
# Files of one package are written together. Later writes are local changes.
EDIT_SLACK_SECONDS = 120
# uv creates its activation scripts at once.
SCAFFOLD_SLACK_SECONDS = 2
# npm records no file hashes. A tree written by one run is the only proof that
# no package was replaced by hand and then covered up by a later install.
NPM_RUN_SECONDS = 900
NPM_CACHES = re.compile(r"^\.(bin|cache|vite|vite-temp|vitest|prisma)$")
CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"
VITEST_FILE = re.compile(
    r"[0-9a-f]{40}|CACHEDIR\.TAG|_metadata\.json|_manifest-[\w.-]+-[0-9a-f]{8}\.json"
)
UNHASHED = {
    "RECORD",
    "INSTALLER",
    "REQUESTED",
    "direct_url.json",
    "uv_cache.json",
    "uv_build.json",
}
SCAFFOLD = re.compile(
    r"^(pyvenv\.cfg|\.gitignore|\.lock|CACHEDIR\.TAG"
    r"|bin/([aA]ctivate[^/]*|deactivate[^/]*|pydoc\.bat|python[0-9.]*)"
    r"|lib/python[0-9.]+/site-packages/_virtualenv\.(py|pth))$"
)
LOCKED = re.compile(
    r'^\[\[package\]\]\nname = "([^"]+)"(?:\nversion = "([^"]+)")?', re.MULTILINE
)


def is_cache(folder: Path) -> bool:
    """Whether a tool wrote everything in this folder and can write it again.

    A project may give Vite or Vitest another cache folder. A name or a cache
    tag proves nothing about the other files, so the folder must have exactly
    the layout of one of those tools.
    """
    if NPM_CACHES.match(folder.name):
        return True
    try:
        if folder.name.startswith(".vitest-"):
            return _vitest_cache(folder)
        return folder.name.startswith(".vite-") and _vite_cache(folder)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def _vitest_cache(folder: Path) -> bool:
    tag = folder / "CACHEDIR.TAG"
    return (
        not tag.is_symlink()
        and tag.read_bytes()[: len(CACHE_TAG)] == CACHE_TAG
        and all(
            VITEST_FILE.fullmatch(item.name)
            and item.is_file()
            and not item.is_symlink()
            for item in folder.iterdir()
        )
    )


def _vite_cache(folder: Path) -> bool:
    deps = folder / "deps"
    if [item.name for item in folder.iterdir()] != ["deps"] or deps.is_symlink():
        return False
    index = json.loads((deps / "_metadata.json").read_text("utf-8"))
    if not {"hash", "browserHash"} <= set(index):
        return False
    names = {
        row["file"] for key in ("optimized", "chunks") for row in index[key].values()
    }
    names |= {f"{name}.map" for name in names} | {"_metadata.json", "package.json"}
    return all(
        item.name in names and item.is_file() and not item.is_symlink()
        for item in deps.iterdir()
    )


def npm_problem(artifact: Path, lock: Path) -> str | None:
    """Why ``npm ci`` might not recreate this directory."""
    try:
        installed = json.loads((artifact / ".package-lock.json").read_text("utf-8"))
        installed = installed["packages"]
        locked = json.loads(lock.read_text("utf-8"))["packages"]
        for key, item in installed.items():
            if item.get("extraneous") or key not in locked:
                return f"{key} is installed but not in the lockfile"
            for field in ("version", "resolved", "integrity", "link"):
                if item.get(field) != locked[key].get(field):
                    return f"{key} differs from the lockfile {field}"
            if str(item.get("resolved")).startswith("file:") and not item.get("link"):
                return f"{key} was installed from a local file"

        def place(key: str) -> Path:
            # The directory may have been renamed, so drop its usual name.
            return artifact / key[len("node_modules/") :]

        for key, item in installed.items():
            if (
                key.startswith("node_modules/")
                and place(key).is_symlink()
                and not item.get("link")
            ):
                return f"{key} is linked to a local folder"
        # Linked packages are source folders, not installed copies.
        folders = [
            key
            for key in installed
            if key.startswith("node_modules/") and not place(key).is_symlink()
        ]
        for folder in ["", *folders]:
            modules = artifact if not folder else place(folder) / "node_modules"
            if not modules.is_dir():
                continue
            prefix = f"{folder}/node_modules/" if folder else "node_modules/"
            commands = modules / ".bin"
            if commands.is_dir() and not commands.is_symlink():
                for entry in commands.iterdir():
                    if not entry.is_symlink():
                        return f"{prefix}.bin/{entry.name} was not installed by npm"
            for name in _npm_entries(modules):
                if prefix + name not in installed:
                    return f"{prefix}{name} was not installed by npm"
        oldest = finished = (artifact / ".package-lock.json").stat().st_ctime
        for key in folders:
            times = _file_times(place(key))
            changed = _changed(times)
            if changed:
                return f"{changed} in {key} was changed after installation"
            for _modified, written, _name in times:
                oldest = min(oldest, written)
                # npm writes its marker last. Anything later is a patch, such as
                # "npm ci && cp fix.js node_modules/x".
                if written > finished:
                    return f"{key} was changed after installation"
        if finished - oldest > NPM_RUN_SECONDS:
            return "packages were installed at different times"
    except FileNotFoundError:
        return "no completed npm installation was recorded"
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        RecursionError,
    ) as exc:
        return f"the npm installation could not be verified: {exc}"
    return None


def _npm_entries(artifact: Path):
    with os.scandir(artifact) as entries:
        for entry in entries:
            if entry.name == ".package-lock.json":
                continue
            directory = entry.is_dir(follow_symlinks=False)
            if directory and is_cache(Path(entry.path)):
                continue
            if directory and entry.name.startswith("@"):
                yield from (f"{entry.name}/{name}" for name in os.listdir(entry.path))
            else:
                yield entry.name


def _file_times(package: Path) -> list[tuple[float, float, str]]:
    """Modification and change time of every file that belongs to a package."""
    times = []
    for base, directories, files in os.walk(package, onerror=_raise):
        if base == str(package):
            # Nested dependencies are packages of their own.
            directories[:] = [name for name in directories if name != "node_modules"]
        for name in files:
            info = os.lstat(os.path.join(base, name))
            if stat.S_ISREG(info.st_mode):
                times.append((info.st_mtime, info.st_ctime, name))
    return times


def _changed(times: list[tuple[float, float, str]], slack=None) -> str | None:
    """A file written later than the others. An old timestamp cannot hide it."""
    for column in (0, 1):
        if times:
            first = min(row[column] for row in times)
            last = max(times, key=lambda row: row[column])
            if last[column] - first > (slack or EDIT_SLACK_SECONDS):
                return last[2]
    return None


def _raise(error: OSError) -> None:
    raise error


def manager(lock: Path) -> str:
    """The package manager a lockfile belongs to."""
    return {
        "pnpm-lock.yaml": "pnpm",
        "yarn.lock": "yarn",
        "uv.lock": "uv",
        "requirements.txt": "pip",
    }.get(lock.name, "npm")


def completed(artifact: Path, tool: str) -> bool:
    """Whether this package manager finished installing this tree."""
    markers = {
        "npm": (".package-lock.json",),
        "pnpm": (".modules.yaml",),
        "yarn": (".yarn-integrity", ".yarn-state.yml"),
    }[tool]
    return any((artifact / name).is_file() for name in markers)


def _normal(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def uv_packages(environment: Path) -> dict[str, str]:
    """Installed distributions and versions, from their metadata directories."""
    found = {}
    for info in environment.glob("lib/python*/site-packages/*.dist-info"):
        name, _, version = info.name[: -len(".dist-info")].partition("-")
        found[_normal(name)] = version
    return found


# Options that fetch packages from somewhere a plain reinstall would not look.
# Options also include other files, which could name such a place.
OTHER_SOURCE = re.compile(r"^\s*-", re.MULTILINE)
SYSTEM_PACKAGES = re.compile(
    r"^include-system-site-packages\s*=\s*true", re.MULTILINE | re.IGNORECASE
)


def uv_problem(environment: Path, lock: Path) -> str | None:
    """Why ``uv`` might not recreate this environment.

    Without a ``uv.lock`` the installed versions are recorded before removal
    and installed again exactly, so only their origin matters.
    """
    try:
        text = lock.read_text("utf-8")
        pinned = lock.name == "uv.lock"
        if not pinned and OTHER_SOURCE.search(text):
            return "the requirements use options or other files"
        settings = (environment / "pyvenv.cfg").read_text("utf-8", "replace")
        if SYSTEM_PACKAGES.search(settings):
            return "the environment also uses the system's packages"
        locked: dict[str, set] = {}
        for name, version in LOCKED.findall(text):
            locked.setdefault(_normal(name), set()).add(version)
        known: dict[str, str] = {}
        records = list(environment.glob("lib/python*/site-packages/*.dist-info"))
        if not records:
            return "no completed uv installation was recorded"
        for info in records:
            name, _, version = info.name[: -len(".dist-info")].partition("-")
            versions = locked.get(_normal(name))
            # A package built from the project itself may have no fixed version.
            if not pinned:
                if "+" in version:
                    return f"{name} {version} is a local build"
            elif versions is None or not versions & {version, ""}:
                return f"{name} {version} is installed but not in the lockfile"
            origin = _local_origin(info, text if pinned else "")
            if origin:
                return f"{name} was installed from {origin}"
            site = info.parent
            with (info / "RECORD").open(encoding="utf-8", newline="") as handle:
                for path, digest, *_rest in csv.reader(handle):
                    known[os.path.normpath(site / path)] = digest
        scaffold = []
        for base, _directories, files in os.walk(environment, onerror=_raise):
            for name in files:
                path = os.path.join(base, name)
                relative = os.path.relpath(path, environment)
                if name.endswith(".pyc") or os.path.islink(path):
                    continue
                if SCAFFOLD.match(relative) and path not in known:
                    info = os.lstat(path)
                    if relative != ".lock":
                        scaffold.append((info.st_mtime, info.st_ctime, relative))
                    elif info.st_size:
                        return ".lock is not empty"
                    continue
                if path not in known:
                    return f"{relative} was not installed by a package"
                digest = known[path]
                if not digest:
                    if name in UNHASHED:
                        continue
                    return f"{relative} has no recorded hash"
                if not _matches(path, digest):
                    return f"{relative} was changed after installation"
        changed = _changed(scaffold, SCAFFOLD_SLACK_SECONDS)
        if changed:
            return f"{changed} was changed after the environment was created"
    except (OSError, ValueError, KeyError, AttributeError, RecursionError) as exc:
        return f"the uv environment could not be verified: {exc}"
    return None


def _local_origin(info: Path, lock: str) -> str | None:
    """A source the lockfile cannot fetch again, such as a local fork."""
    try:
        origin = json.loads((info / "direct_url.json").read_text("utf-8"))
    except FileNotFoundError:
        return None
    url = str(origin.get("url"))
    if (origin.get("dir_info") or {}).get("editable"):
        name = _normal(info.name.partition("-")[0])
        for block in lock.split("[[package]]")[1:]:
            entry = re.match(r'\s*name = "([^"]+)"', block)
            if entry and _normal(entry[1]) == name and "{ editable = " in block:
                return None
        return url
    return None if not url.startswith("file:") and url in lock else url


def _matches(path: str, digest: str) -> bool:
    algorithm, _, expected = digest.partition("=")
    value = hashlib.new(algorithm)
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            value.update(block)
    actual = base64.urlsafe_b64encode(value.digest()).rstrip(b"=").decode()
    return actual == expected.rstrip("=")
