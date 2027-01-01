"""Keep maintenance from taking the host down with it.

The utility and everything it starts run inside one capped control group: the
systemd service, or a scope for commands an operator types. Work that can wait
also checks first that the host has memory, disk and I/O to spare.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
from pathlib import Path

from . import host
from .util import MaintenanceError

CONFINED = "T3_MAINT_CONFINED"
MIB = 1024**2
CGROUP_ROOT = Path("/sys/fs/cgroup")


def unit_limits(cfg: dict) -> list[tuple[str, str]]:
    """The systemd properties that bound the utility and its children."""
    limits = cfg["safeguards"]
    return [
        ("MemoryHigh", f"{limits['memory_high_mib']}M"),
        ("MemoryMax", f"{limits['memory_max_mib']}M"),
        ("MemorySwapMax", "0"),
        ("TasksMax", str(limits["tasks_max"])),
        ("CPUQuota", f"{limits['cpu_quota_percent']}%"),
        ("CPUWeight", "20"),
        ("IOWeight", "20"),
        # If memory runs out anyway, this work goes first and agents stay.
        ("OOMScoreAdjust", "500"),
        # Only the process that ran out ends. The run itself must go on.
        ("OOMPolicy", "continue"),
    ]


def scope_command(cfg: dict, command: list[str], systemd_run: str) -> list[str]:
    """Run an operator's command under the limits the service has."""
    # A scope wraps a running process, so execution settings do not apply to it.
    properties = [
        f"--property={name}={value}"
        for name, value in unit_limits(cfg)
        if name not in {"OOMScoreAdjust", "OOMPolicy"}
    ]
    return [systemd_run, "--scope", "--quiet", "--collect", *properties, "--", *command]


def confine(cfg: dict, argv: list[str]) -> None:
    """Restart an operator's command inside a capped scope, when possible."""
    if (
        os.environ.get(CONFINED)
        or os.environ.get("INVOCATION_ID")
        and _in_service()
        or os.geteuid() != 0
        or not Path("/run/systemd/system").is_dir()
    ):
        return
    systemd_run = shutil.which("systemd-run", path="/usr/bin:/bin")
    if not systemd_run:
        return
    with_limits = {**os.environ, CONFINED: "1"}
    try:
        Path("/proc/self/oom_score_adj").write_text("500")
    except OSError:
        pass
    os.execve(systemd_run, scope_command(cfg, argv, systemd_run), with_limits)


def _in_service() -> bool:
    try:
        return "t3-maintenance.service" in Path("/proc/self/cgroup").read_text()
    except OSError:
        return False


def _meminfo() -> dict[str, int]:
    rows = {}
    for line in (host.PROC_ROOT / "meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        rows[key] = int(value.split()[0]) * 1024
    return rows


def pressure(kind: str) -> float | None:
    """Share of the last minute in which some task waited, from the kernel."""
    for path in (CGROUP_ROOT / f"{kind}.pressure", host.PROC_ROOT / "pressure" / kind):
        try:
            found = re.search(r"^some .*?avg60=([0-9.]+)", path.read_text(), re.M)
        except OSError:
            continue
        if found:
            return float(found[1])
    return None


def tmpfs_usage() -> list[dict]:
    """Memory-backed filesystems. Their files occupy RAM, not disk."""
    found, seen = [], set()
    try:
        rows = (host.PROC_ROOT / "self/mountinfo").read_text().splitlines()
    except OSError:
        return found
    for row in rows:
        fields, _, tail = row.partition(" - ")
        if tail.split(" ", 1)[0] != "tmpfs":
            continue
        device, raw = fields.split()[2], fields.split()[4]
        path = re.sub(r"\\(\d{3})", lambda match: chr(int(match[1], 8)), raw)
        if device in seen:
            continue
        seen.add(device)
        try:
            info = os.statvfs(path)
        except OSError:
            continue
        found.append(
            {
                "path": path,
                "used_bytes": (info.f_blocks - info.f_bfree) * info.f_frsize,
                "size_bytes": info.f_blocks * info.f_frsize,
            }
        )
    return sorted(found, key=lambda item: -item["used_bytes"])


def report(cfg: dict) -> dict:
    """Memory, pressure and memory-backed files, for status and alerts."""
    try:
        memory = _meminfo()
        total, available = memory["MemTotal"], memory["MemAvailable"]
    except (OSError, ValueError, KeyError, IndexError) as exc:
        return {"known": False, "error": f"memory could not be read: {exc}"}
    mounts = tmpfs_usage()
    used = sum(item["used_bytes"] for item in mounts)
    limit = cfg["safeguards"]["tmpfs_alert_percent"]
    return {
        "known": True,
        "memory_total_bytes": total,
        "memory_available_bytes": available,
        "memory_pressure_percent": pressure("memory"),
        "io_pressure_percent": pressure("io"),
        "tmpfs_used_bytes": used,
        "tmpfs_high": used * 100 >= total * limit,
        # A full one of these would take all memory by itself.
        "tmpfs_larger_than_memory": [
            item["path"] for item in mounts if item["size_bytes"] > total
        ],
        "tmpfs": mounts[:5],
    }


def shortage(
    cfg: dict, *, disk_path: Path | None = None, needed: int = 0
) -> str | None:
    """Why optional heavy work should wait. Unknown counts as a shortage.

    ``needed`` is disk space the work itself may fill for a while.
    """
    limits = cfg["safeguards"]
    state = report(cfg)
    if not state["known"]:
        return state["error"]
    if state["memory_available_bytes"] < limits["min_available_memory_mib"] * MIB:
        return (
            f"only {state['memory_available_bytes'] // MIB} MiB of memory is "
            f"available; {limits['min_available_memory_mib']} MiB is required"
        )
    for kind in ("memory", "io"):
        value = state[f"{kind}_pressure_percent"]
        if value is not None and value > limits[f"max_{kind}_pressure_percent"]:
            return f"{kind} pressure is {value:.0f}%"
    if disk_path is not None:
        try:
            info = os.statvfs(disk_path)
        except OSError as exc:
            return f"free disk space could not be read: {exc}"
        free = info.f_bavail * info.f_frsize
        required = limits["min_free_disk_mib"] * MIB + needed
        if free < required:
            return (
                f"only {free // MIB} MiB of disk is free; "
                f"{required // MIB} MiB is required"
            )
    return None


_stopping = False


def handle_stop_signals() -> None:
    """Finish or undo the current step on SIGTERM, then stop.

    systemd signals child processes too, so a running installer ends and the
    step that waited for it fails normally. A second signal ends at once; the
    next run undoes whatever was half done.
    """

    def stop(number, _frame):
        global _stopping
        if _stopping:
            raise SystemExit(128 + number)
        _stopping = True

    signal.signal(signal.SIGTERM, stop)


def stopping() -> bool:
    return _stopping


def check_stop() -> None:
    if _stopping:
        raise MaintenanceError("stopped on request; the next run continues")
