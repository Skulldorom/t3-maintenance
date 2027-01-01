"""Prove that an installed ``node_modules`` holds only published packages.

Lockfiles and timestamps cannot vouch for a tree that several installs wrote,
or that pnpm or Yarn wrote. Its content can: every file must be byte for byte
what the public registry publishes for that package and version. A changed,
added or private file fails the proof, and the tree is kept.

A proof downloads packages, so it is stored under a fingerprint of the tree.
The fingerprint covers every change time below the top directory. Renaming the
top directory keeps it valid; touching any file inside does not.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import http.client
import json
import os
import re
import stat
import tarfile
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from . import config, installs
from .util import (
    MaintenanceError,
    atomic_write_json,
    ensure_private_dir,
    is_within,
    iso,
    load_json,
)

REGISTRY = "https://registry.npmjs.org/"
NAME = re.compile(r"^(@[a-z0-9~\-][a-z0-9._~\-]*/)?[A-Za-z0-9~\-_][A-Za-z0-9._~\-]*$")
VERSION = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.+\-]*$")
# Bookkeeping that package managers write at the top of their trees.
BOOKKEEPING = {
    ".package-lock.json",
    ".modules.yaml",
    ".pnpm-workspace-state.json",
    ".pnpm-workspace-state-v1.json",
    ".yarn-integrity",
    ".yarn-state.yml",
}
# pnpm writes each command as a script: a fixed header, then a few lines that
# name the program. A header of an unknown pnpm version keeps the tree.
SHIM_HEADERS = {
    # pnpm 9, then 10 and 11, then 12
    "0daab45e91b8a919be4a0f49b26ed09cee6e2e5bf5f44c49259838f394bae82a",
    "36577d1ef20cd1286352d3842b55b3a14d786b2f0ac0128ab4c26c26d0e3026d",
    "2904b2071313937e5c25490af5d6cc8f698169b7ab88173f84d44dee68e51c20",
}
SHIM_START = re.compile(r'^(if \[ -[xz] "\$(basedir/node|NODE_PATH)"|if \[ -n "\$exe")')
_PATH = r"""("\$basedir(_abs|_win)?[^"`$]*"(/'[^']*')?)"""
_TEST = r"""(\[ -[nxz] "\$[\w/.]+" \]|command -v node(\.exe)? >/dev/null 2>&1)"""
SHIM_LINE = re.compile(
    rf"""(el)?if {_TEST}( && {_TEST})*; then|else|fi|exit \$\?|"""
    r"""\# cmd-shim-target=[^\s]*|"""
    rf"""\s*export NODE_PATH=({_PATH}(:{_PATH})*(:"\$NODE_PATH")?"""
    r"""|"[^"`$]*(:\$NODE_PATH)?")|"""
    rf"""\s*(exec )?((node(\.exe)?|{_PATH})\s+)?{_PATH}\s+"\$@"|"""
)
SHIM_LIMIT = 16 * 1024
TARBALL_LIMIT = 128 * 1024**2
UNPACKED_LIMIT = 1024 * 1024**2
DOWNLOADS = 4
KEPT_PROOFS = 200
MEMBER_LIMIT = 50_000
HEADER_LIMIT = 1024**2
# A tree that could not be compared waits this long, so others get their turn.
RETRY_SECONDS = 12 * 3600


class Unproven(Exception):
    """The tree holds something the registry cannot give back."""


def proofs_path() -> Path:
    return config.state_dir() / "content-proofs.json"


def _state(path: Path) -> dict:
    """These files only save work. A damaged one is as good as none."""
    try:
        value = load_json(path, missing_ok=True)
    except (MaintenanceError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def fingerprint(tree: Path) -> str:
    """Identify the exact state of everything below ``tree``."""
    digest = hashlib.sha256()
    pending = [(tree, "")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for child in children:
            info = child.stat(follow_symlinks=False)
            name = f"{prefix}/{child.name}"
            row = (name, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns)
            digest.update(repr(row).encode("utf-8", "surrogateescape"))
            if stat.S_ISDIR(info.st_mode):
                pending.append((Path(child.path), name))
    return digest.hexdigest()


def recorded(tree: Path) -> tuple[bool, str | None]:
    """Whether this exact tree was checked, and what the check found."""
    proofs = _state(proofs_path())
    if not proofs:
        return False, None
    row = proofs.get(fingerprint(tree))
    if not isinstance(row, dict) or "problem" not in row:
        return False, None
    return True, row["problem"]


def check(tree: Path, lock: Path, fetch=None) -> str | None:
    """Prove a tree once and remember the answer, good or bad.

    A network failure proves nothing and is raised, so a later pass tries again.
    """
    known, problem = recorded(tree)
    if known:
        return problem
    before = fingerprint(tree)
    try:
        prove(tree, fetch or download, lock)
    except Unproven as exc:
        problem = str(exc)
    except Exception as exc:
        raise MaintenanceError(f"contents could not be checked: {exc}") from exc
    if fingerprint(tree) != before:
        raise MaintenanceError("contents changed while they were checked")
    proofs = _state(proofs_path())
    proofs = {key: row for key, row in proofs.items() if isinstance(row, dict)}
    proofs[before] = {"problem": problem, "at": iso()}
    newest = sorted(
        proofs.items(), key=lambda item: str(item[1]["at"] if "at" in item[1] else "")
    )
    atomic_write_json(proofs_path(), dict(newest[-KEPT_PROOFS:]))
    return problem


def attempts_path() -> Path:
    return config.state_dir() / "content-attempts.json"


def next_trees(trees: list[Path], count: int) -> list[Path]:
    """The trees to compare now: those not tried lately, oldest attempt first."""
    tried = _state(attempts_path())
    now = time.time()
    due = [
        (last, str(tree))
        for tree in trees
        for last in [_number(tried.get(str(tree)))]
        if now - last >= RETRY_SECONDS or last > now
    ]
    return [Path(name) for _last, name in sorted(due)[:count]]


def _number(value) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def note_attempt(tree: Path) -> None:
    """Written before the work, so a run that dies cannot repeat it forever."""
    tried = _state(attempts_path())
    tried[str(tree)] = int(time.time())
    newest = sorted(tried.items(), key=lambda item: _number(item[1]))[-KEPT_PROOFS:]
    atomic_write_json(attempts_path(), dict(newest))


# Any setting that sends some package name to another registry.
OTHER_REGISTRY = re.compile(
    r"(registry|registries|npmRegistryServer|npmScopes)\b[\"']?(?=[=:\s])"
    r"(?!\s*[=:]?\s*[\"']?https://registry\.npmjs\.org/?[\"']?\s*$)",
    re.IGNORECASE | re.MULTILINE,
)
OTHER_SETTINGS = re.compile(
    r"(npm|pnpm|yarn)_.*(registry|registries|userconfig|globalconfig|rc_filename)",
    re.IGNORECASE,
)
SETTINGS = (".npmrc", ".yarnrc", ".yarnrc.yml", "pnpm-workspace.yaml")


LOCKED_HOST = re.compile(
    r"""(?:tarball|resolved|__archiveUrl)["']?[:=]?\s*["']?https?://([^/\s"']+)"""
    r"""|https?://([^/\s"']+)/\S*?\.tgz"""
)


def _only_public(tree: Path, lock: Path) -> None:
    """Refuse before any request when a package name may be private."""
    home = Path.home()
    files = [
        folder / name
        for folder in (tree.parent, *tree.parent.parents, home)
        for name in SETTINGS
    ]
    files += [Path("/etc/npmrc"), Path("/usr/etc/npmrc"), home / ".config/pnpm/rc"]
    for path in files:
        if path.is_file() and OTHER_REGISTRY.search(path.read_text("utf-8", "replace")):
            raise Unproven(f"{path} names another package registry")
    if any(OTHER_SETTINGS.match(key) for key in os.environ):
        raise Unproven("the environment names another package registry")
    # Yarn can encode the address of an archive.
    text = urllib.parse.unquote(lock.read_text("utf-8", "replace"))
    for host in {one or two for one, two in LOCKED_HOST.findall(text)}:
        if host not in {"registry.npmjs.org", "registry.yarnpkg.com"}:
            raise Unproven("the lockfile names another package registry")


def _known_names(tree: Path, lock: Path):
    """Tells whether the package manager, not a person, put a name in the tree."""
    try:
        rows = json.loads((tree / ".package-lock.json").read_text("utf-8"))["packages"]
    except FileNotFoundError:
        text = lock.read_text("utf-8", "replace")
        return lambda folder, name: re.search(
            # A version, not a repository, an address or a local folder.
            rf"(?<![\w@/.-]){re.escape(name)}@(npm:)?[\^~<>=*\d]",
            text,
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise Unproven("the installation record cannot be read") from exc

    def known(folder: Path, _name: str) -> bool:
        row = rows.get("node_modules/" + str(folder.relative_to(tree)))
        return isinstance(row, dict) and (
            bool(row.get("link"))
            or bool(row.get("inBundle"))
            or str(row.get("resolved")).startswith(REGISTRY)
        )

    return known


def prove(tree: Path, fetch, lock: Path) -> None:
    """Raise ``Unproven`` unless every file is a published package file."""
    _only_public(tree, lock)
    known = _known_names(tree, lock)
    packages: dict[tuple[str, str], list[Path]] = {}
    for folder in _packages(tree, known):
        if not known(folder, _identity(folder)[0]):
            raise Unproven(
                f"{folder.relative_to(tree)} was not installed from the registry"
            )
        packages.setdefault(_identity(folder), []).append(folder)
    if not packages:
        raise Unproven("no installed package was found")
    published: dict[str, set[str]] = {}
    unmatched: list[tuple[Path, str, str]] = []
    ensure_private_dir(config.state_dir())
    with concurrent.futures.ThreadPoolExecutor(DOWNLOADS) as pool:
        # A bounded window keeps few archives on disk at any moment.
        waiting = sorted(packages)
        running = {}
        try:
            while waiting or running:
                while waiting and len(running) < DOWNLOADS:
                    item = waiting.pop()
                    running[pool.submit(_published, item, fetch)] = item
                finished, _rest = concurrent.futures.wait(
                    running, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for job in finished:
                    item = running.pop(job)
                    files = job.result()
                    published.setdefault(item[0], set()).update(*files.values())
                    for folder in packages[item]:
                        unmatched += [
                            (folder, *row) for row in _differences(tree, folder, files)
                        ]
        finally:
            for job in running:
                job.cancel()
    # An install script may put a program from one of the package's own platform
    # packages in its place, as esbuild does. The registry has those bytes.
    for folder, name, digest in unmatched:
        optional = json.loads((folder / "package.json").read_text("utf-8-sig")).get(
            "optionalDependencies"
        )
        sources = optional if isinstance(optional, dict) else {}
        if not any(digest in published.get(source, ()) for source in sources):
            raise Unproven(f"{name} is not a file the registry publishes")


def _packages(tree: Path, known):
    """Every installed package folder, refusing anything unrecognised."""
    pending = [(tree, True)]
    while pending:
        modules, top = pending.pop()
        with os.scandir(modules) as entries:
            children = list(entries)
        for child in children:
            path = Path(child.path)
            where = path.relative_to(tree)
            if child.is_symlink():
                _check_link(tree, path, known)
                continue
            if not child.is_dir(follow_symlinks=False):
                if top and child.name in BOOKKEEPING:
                    continue
                raise Unproven(f"{where} was not installed by a package manager")
            if child.name == ".bin":
                _check_shims(tree, path)
            elif top and child.name == ".pnpm":
                pending.extend((folder, False) for folder in _virtual_store(tree, path))
            elif installs.is_cache(path):
                # Tool caches. The caller looks through them for data files.
                continue
            elif child.name.startswith("."):
                raise Unproven(f"{where} was not installed by a package manager")
            elif child.name.startswith("@"):
                for scoped in sorted(path.iterdir()):
                    if scoped.is_symlink():
                        _check_link(tree, scoped, known)
                        continue
                    if not scoped.is_dir():
                        raise Unproven(
                            f"{scoped.relative_to(tree)} was not installed by a "
                            "package manager"
                        )
                    yield scoped
                    if _real_directory(scoped / "node_modules"):
                        pending.append((scoped / "node_modules", False))
            else:
                yield path
                if _real_directory(path / "node_modules"):
                    pending.append((path / "node_modules", False))


def _check_link(tree: Path, link: Path, known) -> None:
    """pnpm links its packages together. Any other link may be handmade."""
    npm = (tree / ".package-lock.json").is_file()
    if not (known(link, link.name) if npm else is_within(link, tree)):
        raise Unproven(f"{link.relative_to(tree)} is linked to a local folder")


def _real_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _virtual_store(tree: Path, store: Path):
    """The ``node_modules`` folders inside pnpm's ``.pnpm`` directory."""
    for child in sorted(store.iterdir()):
        where = child.relative_to(tree)
        if child.is_symlink():
            continue
        if child.name == "lock.yaml" and child.is_file():
            continue
        if not child.is_dir():
            raise Unproven(f"{where} was not installed by a package manager")
        if child.name == "node_modules":
            yield child
            continue
        if [item.name for item in child.iterdir()] != ["node_modules"]:
            raise Unproven(f"{where} holds more than packages")
        if not _real_directory(child / "node_modules"):
            raise Unproven(f"{where} holds more than packages")
        yield child / "node_modules"


def _check_shims(tree: Path, folder: Path) -> None:
    for path in folder.iterdir():
        if path.is_symlink():
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > SHIM_LIMIT:
            raise Unproven(f"{path.relative_to(tree)} is not a command link")
        if not _generated(path.read_bytes()):
            raise Unproven(f"{path.relative_to(tree)} is not a command link")


def _generated(text: bytes) -> bool:
    """Whether a command script is exactly what pnpm writes."""
    try:
        lines = text.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        return False
    start = next((i for i, row in enumerate(lines) if SHIM_START.match(row)), None)
    if start is None:
        return False
    header = hashlib.sha256("\n".join(lines[:start]).encode()).hexdigest()
    return header in SHIM_HEADERS and all(map(SHIM_LINE.fullmatch, lines[start:]))


def _identity(folder: Path) -> tuple[str, str]:
    try:
        manifest = json.loads((folder / "package.json").read_text("utf-8-sig"))
        name, version = manifest["name"], manifest["version"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Unproven(f"{folder.name} has no readable package.json") from exc
    if (
        not isinstance(name, str)
        or not isinstance(version, str)
        or not NAME.match(name)
        or not VERSION.match(version)
        or ".." in name
    ):
        raise Unproven(f"{folder.name} has no usable name and version")
    return name, version


def _digest(stream) -> str:
    value = hashlib.sha256()
    for block in iter(lambda: stream.read(1 << 20), b""):
        value.update(block)
    return value.hexdigest()


class _Member(tarfile.TarInfo):
    """Refuses an extended header that tarfile would read whole into memory."""

    def _proc_member(self, archive):
        if self.type not in tarfile.REGULAR_TYPES and self.size > HEADER_LIMIT:
            raise Unproven("an archive has an oversized header")
        return super()._proc_member(archive)


def _published(item: tuple[str, str], fetch) -> dict[str, set[str]]:
    """Hashes of the files in one published package, by path.

    The address is built from the name and version, never read from the tree, so
    what arrives over the registry's own TLS connection is what it publishes.
    """
    name, version = item
    short = name.rpartition("/")[2]
    plain = version.partition("+")[0]
    url = f"{REGISTRY}{urllib.parse.quote(name, safe='@/')}/-/{short}-{plain}.tgz"
    files: dict[str, set[str]] = {}
    with tempfile.TemporaryFile(dir=config.state_dir()) as handle:
        fetch(url, handle, TARBALL_LIMIT)
        handle.seek(0)
        total = 0
        with tarfile.open(fileobj=handle, mode="r|*", tarinfo=_Member) as archive:
            for count, member in enumerate(archive):
                # tarfile keeps every entry it has read. None is needed again.
                archive.members = []
                if count > MEMBER_LIMIT:
                    raise Unproven(f"{name}@{version} has too many files to check")
                total += member.size
                if total > UNPACKED_LIMIT:
                    raise Unproven(f"{name}@{version} is too large to check")
                if not member.isfile():
                    continue
                # The first folder is usually "package", but any name is valid.
                inner = member.name.lstrip("./").partition("/")[2]
                data = archive.extractfile(member)
                if member.size <= 1024**2:
                    text = data.read()
                    found = {hashlib.sha256(text).hexdigest()}
                    # npm rewrites the line ends of command scripts.
                    if text.startswith(b"#!") and b"\r\n" in text:
                        first, _, rest = text.partition(b"\r\n")
                        found.add(hashlib.sha256(first + b"\n" + rest).hexdigest())
                        found.add(
                            hashlib.sha256(text.replace(b"\r\n", b"\n")).hexdigest()
                        )
                else:
                    found = {_digest(data)}
                files.setdefault(inner, set()).update(found)
    return files


def _differences(
    tree: Path, folder: Path, files: dict[str, set[str]]
) -> list[tuple[str, str]]:
    """Installed files that differ from the published ones, with their hashes."""
    found = []
    for base, directories, names in os.walk(folder, onerror=_raise):
        if base == str(folder):
            directories[:] = [name for name in directories if name != "node_modules"]
        links = [name for name in directories if os.path.islink(f"{base}/{name}")]
        for name in [*names, *links]:
            path = Path(base, name)
            info = path.lstat()
            where = str(path.relative_to(tree))
            if not stat.S_ISREG(info.st_mode):
                raise Unproven(f"{where} is not a regular file")
            with path.open("rb") as handle:
                digest = _digest(handle)
            if digest not in files.get(str(path.relative_to(folder)), ()):
                found.append((where, digest))
    return found


def _raise(error: OSError) -> None:
    raise error


_connections = threading.local()


def download(url: str, handle, limit: int) -> None:
    """Fetch a public registry URL. Sends no credential and no host detail."""
    if not url.startswith(REGISTRY):
        raise Unproven(f"{url} is not on the public registry")
    path = url[len(REGISTRY) - 1 :]
    for attempt in (1, 2):
        connection = getattr(_connections, "registry", None)
        fresh = connection is None
        if fresh:
            connection = http.client.HTTPSConnection(
                urllib.parse.urlsplit(REGISTRY).hostname, timeout=60
            )
            _connections.registry = connection
        try:
            connection.request("GET", path, headers={"User-Agent": "content-check"})
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            connection.close()
            _connections.registry = None
            if fresh or attempt == 2:
                raise OSError(f"the registry could not be reached: {exc}") from exc
            continue  # The server closed an idle connection.
        try:
            if response.status in {401, 403, 404}:
                raise Unproven(f"{path[1:]} is not published")
            if response.status != 200:
                raise OSError(f"the registry answered with status {response.status}")
            size = 0
            for block in iter(lambda: response.read(1 << 20), b""):
                size += len(block)
                if size > limit:
                    raise Unproven(f"{path[1:]} is too large to check")
                handle.write(block)
            expected = response.getheader("Content-Length")
            if expected is not None and int(expected) != size:
                raise OSError("the registry sent an incomplete file")
            return
        except http.client.HTTPException as exc:
            raise OSError(f"the registry sent an incomplete file: {exc}") from exc
        finally:
            if not response.isclosed() or response.will_close:
                connection.close()
                _connections.registry = None
