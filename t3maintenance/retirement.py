"""Retire unused T3 runtimes and Playwright browsers under their own locks.

Both installers publish a cross-process lock: the ``t3`` npm launcher creates
``<version>.lock`` beside a runtime, and Playwright creates ``__dirlock`` in
its browser directory. Holding the same lock excludes the installer, which a
process scan alone cannot do.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
from datetime import timedelta
from pathlib import Path

from . import config, host
from .inventory import path_excluded
from .util import (
    MaintenanceError,
    atomic_write_json,
    is_within,
    iso,
    load_json,
    parse_timestamp,
    utcnow,
)

# The name T3's own updater gives a runtime it is removing. It finishes an
# interrupted removal that uses it.
PRUNED = ".pruned-"
VERSION = re.compile(r"^\d+\.\d+\.\d+[0-9A-Za-z.\-]*$")
BROWSER = re.compile(r"^(chromium|firefox|webkit|ffmpeg|winldd|android)[a-z_\-]*-\d+$")


# The t3 launcher never expires its lock. Marking ours lets a later run clear it
# after a crash; only one maintenance process runs at a time.
OWNER = "t3-maintenance"
ABANDONED_SECONDS = 600


@contextlib.contextmanager
def _runtime_lock(path: Path):
    """The lock the ``t3`` launcher takes while it installs a version."""
    with contextlib.suppress(OSError):
        if [child.name for child in path.iterdir()] == [OWNER]:
            shutil.rmtree(path)
    # Marked first and renamed into place, so a crash cannot leave an unmarked
    # lock. Nothing would ever clear that one.
    draft = path.parent / f".{OWNER}.lock"
    shutil.rmtree(draft, ignore_errors=True)
    try:
        draft.mkdir()
        (draft / OWNER).touch()
        parent = host._open_directory_nofollow(path.parent)
        try:
            host._rename_noreplace(parent, draft.name, path.name)
        finally:
            os.close(parent)
    except FileExistsError:
        shutil.rmtree(draft, ignore_errors=True)
        raise MaintenanceError(f"an installation is in progress: {path}") from None
    except OSError as exc:
        raise MaintenanceError(f"could not take the installer lock: {exc}") from exc
    try:
        yield
    finally:
        shutil.rmtree(path)


@contextlib.contextmanager
def _browser_lock(path: Path):
    """Playwright's lock. Its holder refreshes the time every few seconds."""
    with contextlib.suppress(OSError):
        if utcnow().timestamp() - path.stat().st_mtime > ABANDONED_SECONDS:
            path.rmdir()
    try:
        path.mkdir()
    except FileExistsError:
        raise MaintenanceError(f"an installation is in progress: {path}") from None
    except OSError as exc:
        raise MaintenanceError(f"could not take the installer lock: {exc}") from exc
    try:
        yield
    finally:
        path.rmdir()


def _in_use(paths) -> str | None:
    scan = host.path_activity(
        paths, proc_root=host.PROC_ROOT, exclude_pids={os.getpid()}
    )
    if not scan["known"]:
        return f"process activity could not be verified: {scan['error']}"
    if scan["active"]:
        return "in use by process " + str(scan["active"][0]["pid"])
    return None


def _launcher_version() -> str | None:
    """The runtime the installed ``t3`` command starts next time."""
    command = shutil.which("t3")
    if not command:
        return None
    resolved = Path(os.path.realpath(command))
    root = Path(os.path.realpath(config.t3_runtime_dir()))
    if is_within(resolved, root):
        return resolved.relative_to(root).parts[0]
    try:
        package = json.loads((resolved.parent.parent / "package.json").read_text())
    except (OSError, ValueError):
        return None
    version = package.get("version") if isinstance(package, dict) else None
    return version if isinstance(version, str) else None


def runtimes(cfg: dict, *, apply: bool) -> dict:
    """Keep the running, launcher and rollback runtimes; retire older ones."""
    report = {"removed": [], "eligible": [], "protected": [], "errors": []}
    root = config.t3_runtime_dir()
    inventory = host.runtime_inventory(cfg)
    if inventory.get("error"):
        report["errors"].append(inventory["error"])
        return report
    if not inventory["entries"]:
        return report
    launcher = _launcher_version()
    if apply:
        for left in sorted(root.glob(PRUNED + "*")):
            try:
                if left.is_symlink() or _in_use([left]):
                    continue
                shutil.rmtree(left)
            except OSError as exc:
                report["errors"].append(f"could not finish removing {left}: {exc}")
    for entry in inventory["entries"]:
        name, path = entry["version"], Path(entry["path"])
        reasons = list(entry["protected_reasons"])
        if launcher is None:
            reasons.append("the version the t3 command starts could not be read")
        elif name == launcher:
            reasons.append("the t3 command starts this version")
        try:
            complete = (path / ".install-complete").read_text().strip() == name
        except OSError:
            complete = False
        if not VERSION.match(name) or not complete:
            reasons.append("not a completed T3 runtime")
        row = {"path": str(path), "version": name, "bytes": entry["size_bytes"]}
        if reasons:
            report["protected"].append({**row, "reason": reasons[0]})
        elif not apply:
            report["eligible"].append(row)
        else:
            _retire_runtime(root, path, row, report)
    return report


def _retire_runtime(root: Path, path: Path, row: dict, report: dict) -> None:
    pruned = root / (PRUNED + path.name)
    try:
        with _runtime_lock(root / f"{path.name}.lock"):
            if any(".staging-" in child.name for child in root.iterdir()):
                raise MaintenanceError("a runtime is being installed")
            if os.path.lexists(pruned):
                raise MaintenanceError(f"{pruned} is left from an earlier removal")
            path.rename(pruned)
            reason = _in_use([path, pruned])
            if reason:
                pruned.rename(path)
                report["protected"].append({**row, "reason": reason})
                return
        shutil.rmtree(pruned)
    except (OSError, MaintenanceError) as exc:
        report["errors"].append(f"runtime {path.name}: {exc}")
    else:
        report["removed"].append(row)


def _browser_root() -> Path:
    return Path.home() / ".cache" / "ms-playwright"


def _live_links(root: Path) -> list[str]:
    """Installed Playwright packages registered as users of this directory."""
    live = []
    links = root / ".links"
    for link in links.iterdir() if links.is_dir() else []:
        package = link.read_text().strip()
        if not package or os.path.lexists(Path(package) / "package.json"):
            live.append(package or str(link))
    return live


def browsers(cfg: dict, *, apply: bool) -> dict:
    """Retire browsers once no installed Playwright package has used them.

    While any registered package exists, Playwright's own collection removes
    the revisions that package does not need. Nothing collects them after the
    last package is gone, which is the case handled here.
    """
    report = {"removed": [], "eligible": [], "protected": [], "errors": []}
    root = _browser_root()
    if not root.is_dir() or root.is_symlink():
        return report
    state_path = config.state_dir() / "browser-retirement.json"
    retired = root / ".t3-maintenance-retired"
    try:
        if apply and retired.is_dir() and not retired.is_symlink():
            if reason := _in_use([retired]):
                raise MaintenanceError(f"{retired} is {reason}")
            shutil.rmtree(retired)
        revisions = sorted(
            child
            for child in root.iterdir()
            if BROWSER.match(child.name) and child.is_dir() and not child.is_symlink()
        )
        if not revisions:
            return report
        live = _live_links(root)
        state = load_json(state_path, missing_ok=True) or {}
        since = parse_timestamp(state.get("unreferenced_since"))
        if live:
            reason = f"registered by {live[0]}"
            if state and apply:
                atomic_write_json(state_path, {})
        else:
            hours = cfg["workspaces"]["browser_unreferenced_hours"]
            if since is None:
                since = utcnow()
                if apply:
                    atomic_write_json(state_path, {"unreferenced_since": iso(since)})
            recent = max(child.stat().st_mtime for child in revisions)
            age = utcnow() - since
            if age < timedelta(hours=hours) or (
                utcnow().timestamp() - recent < hours * 3600
            ):
                reason = f"unused for less than {hours} hours"
            else:
                reason = path_excluded(root, cfg) or _in_use([root])
    except (OSError, MaintenanceError, AttributeError) as exc:
        report["errors"].append(f"browser cache could not be read: {exc}")
        return report
    rows = [{"path": str(child)} for child in revisions]
    if reason:
        report["protected"] = [{**row, "reason": reason} for row in rows]
        return report
    if not apply:
        report["eligible"] = rows
        return report
    try:
        with _browser_lock(root / "__dirlock"):
            if _live_links(root):
                raise MaintenanceError("a Playwright package was just registered")
            retired.mkdir(exist_ok=True)
            for child in revisions:
                child.rename(retired / child.name)
            reason = _in_use([root])
            if reason:
                for child in revisions:
                    (retired / child.name).rename(child)
                retired.rmdir()
                report["protected"] = [{**row, "reason": reason} for row in rows]
                return report
        shutil.rmtree(retired)
    except (OSError, MaintenanceError) as exc:
        report["errors"].append(f"browser cache: {exc}")
    else:
        report["removed"] = rows
    return report
