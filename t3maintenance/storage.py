"""Fail-closed disk measurement and cleanup target evaluation."""

from __future__ import annotations

from pathlib import Path

from . import config
from .util import MaintenanceError, failure, human_kib, run

GIB_KIB = 1024 * 1024


def disk_usage(path=None, runner=None) -> dict:
    runner = runner or run
    target = str(path or Path("/"))
    proc = runner(["df", "-Pk", "--", target])
    if proc.returncode != 0:
        raise MaintenanceError(f"df failed for {target}: {failure(proc)}")
    rows = [row for row in proc.stdout.splitlines() if row.strip()]
    if len(rows) < 2:
        raise MaintenanceError(f"df returned no data row for {target}")
    fields = rows[-1].split()
    if len(fields) < 6:
        raise MaintenanceError(f"df returned malformed data for {target}")
    try:
        total = int(fields[1])
        used = int(fields[2])
        available = int(fields[3])
        percent = int(fields[4].rstrip("%"))
    except (ValueError, IndexError) as exc:
        raise MaintenanceError(f"df returned malformed data for {target}: {exc}")
    if total <= 0 or used < 0 or available < 0 or not 0 <= percent <= 100:
        raise MaintenanceError(f"df returned invalid usage values for {target}")
    if used > total or available > total or used + available > total:
        raise MaintenanceError(f"df returned inconsistent usage values for {target}")
    # df reports both "used" and "capacity". Capacity is based on blocks not
    # available to unprivileged users, so it can be a few points above used/total
    # on filesystems with reserved space. Reject only values outside the full
    # plausible range, which still catches wrapped or misparsed rows.
    expected_low = used * 100.0 / total
    expected_high = max(expected_low, (total - available) * 100.0 / total)
    if percent < expected_low - 2.0 or percent > expected_high + 2.0:
        raise MaintenanceError(f"df percent does not match used/total for {target}")
    return {
        "path": target,
        "filesystem": fields[0],
        "total_kib": total,
        "used_kib": used,
        "available_kib": available,
        "percent": percent,
        "total_human": human_kib(total),
        "used_human": human_kib(used),
        "available_human": human_kib(available),
    }


def monitored_paths() -> list[Path]:
    return [Path("/"), config.project_root(), Path.home()]


def disk_state(runner=None, extra_paths=None) -> dict:
    """Measure every monitored filesystem. Any failure makes cleanup unsafe."""
    runner = runner or run
    paths = monitored_paths() + [Path(path) for path in (extra_paths or [])]
    warnings = []
    states = []
    errors = []
    seen = set()
    for path in paths:
        try:
            state = disk_usage(path, runner)
        except MaintenanceError as exc:
            errors.append(f"{path}: {exc}")
            continue
        if state["filesystem"] in seen:
            continue
        seen.add(state["filesystem"])
        states.append(state)
    if not states:
        raise MaintenanceError("no filesystem could be measured")
    worst = max(states, key=lambda item: item["percent"])
    result = dict(worst)
    result["filesystems"] = states
    result["measurement_errors"] = errors + warnings
    result["complete"] = not result["measurement_errors"] and bool(states)
    return result


def min_free_kib(cfg: dict) -> int:
    return int(round(float(cfg["min_free_gib"]) * GIB_KIB))


def free_floor(item: dict, cfg: dict, *, recovery: bool = False) -> int:
    minimum = min_free_kib(cfg)
    if not cfg.get("_capacity_policy"):
        return minimum
    total = item.get("total_kib", 0)
    if not total:
        return minimum
    trigger = min(minimum, total // 5)
    if not recovery:
        return trigger
    return trigger + min(GIB_KIB // 2, total // 50)


def monitor_policy(cfg: dict) -> dict:
    """The configuration with the thresholds that the monitor acts on.

    Manual cleanup keeps the configured percentages. Automatic recovery needs a
    target it can reach, with a gap between trigger and recovery.
    """
    if not cfg["monitoring"]["capacity_policy"]:
        return cfg
    return {
        **cfg,
        "cleanup_threshold": 85,
        "critical_threshold": 90,
        "target_threshold": 82,
        "_capacity_policy": True,
    }


def goal_status(disk: dict, cfg: dict) -> dict | None:
    """How far used space is from the optimisation goal. Never a reason to act."""
    goal = cfg["monitoring"]["goal_used_gib"]
    for item in disk.get("filesystems") or []:
        if goal and item.get("path") == "/":
            above = max(0, item["used_kib"] - goal * GIB_KIB)
            return {
                "goal_used_gib": goal,
                "used_human": human_kib(item["used_kib"]),
                "above_goal_human": human_kib(above),
                "reached": not above,
                "note": "for information; it causes no cleanup and no alert",
            }
    return None


def used_level(disk: dict, cfg: dict) -> str | None:
    """Compare used space on the root filesystem with the configured levels."""
    policy = cfg.get("monitoring", {})
    if not policy.get("normal_used_gib"):
        return None
    for item in disk.get("filesystems") or []:
        if item.get("path") == "/":
            used = item["used_kib"] / GIB_KIB
            if used > policy["critical_used_gib"]:
                return "critical"
            if used > policy["normal_used_gib"]:
                return "elevated"
            return "normal" if used > policy["idle_used_gib"] else "idle"
    return None


def target_status(disk: dict, cfg: dict) -> dict:
    """Percent and minimum-free requirements must both be met, and measured."""
    items = disk.get("filesystems") or []
    required = max(
        (free_floor(item, cfg, recovery=True) for item in items),
        default=min_free_kib(cfg),
    )
    percent_failures = [
        f"{item.get('path') or item.get('filesystem')} at {item.get('percent')}%"
        for item in items
        if item.get("percent", 100) > cfg["target_threshold"]
    ]
    free_failures = [
        f"{item.get('path') or item.get('filesystem')} has {item.get('available_human')}"
        for item in items
        if item.get("available_kib", 0) < free_floor(item, cfg, recovery=True)
    ]
    level = used_level(disk, cfg) if cfg.get("_capacity_policy") else None
    if level in {"elevated", "critical"}:
        percent_failures.append(f"used space is {level}")
    complete = bool(disk.get("complete", True)) and bool(items)
    return {
        "reached": complete and not percent_failures and not free_failures,
        "complete": complete,
        "percent_ok": bool(items) and not percent_failures,
        "min_free_ok": bool(items) and not free_failures,
        "percent_failures": percent_failures,
        "min_free_failures": free_failures,
        "required_free_kib": required,
        "required_free_human": human_kib(required),
    }


def recovery_deficit(disk: dict, cfg: dict) -> dict:
    """KiB that must still be freed, per filesystem, to meet both targets.

    Matches ``df``: capacity is used / (used + available), rounded up, so space
    reserved for root never counts as reclaimable.
    """
    rows = []
    for item in disk.get("filesystems") or []:
        used = item.get("used_kib")
        available = item.get("available_kib")
        if type(used) is not int or type(available) is not int:
            continue
        allowed = (used + available) * cfg["target_threshold"] // 100
        for_percent = max(0, used - allowed)
        if (
            item.get("path") == "/"
            and cfg.get("_capacity_policy")
            and cfg.get("monitoring", {}).get("normal_used_gib")
        ):
            normal = cfg["monitoring"]["normal_used_gib"] * GIB_KIB
            for_percent = max(for_percent, used - normal)
        for_free = max(0, free_floor(item, cfg, recovery=True) - available)
        rows.append(
            {
                "path": item.get("path"),
                "filesystem": item.get("filesystem"),
                "for_percent_kib": for_percent,
                "for_min_free_kib": for_free,
                "needed_kib": max(for_percent, for_free),
            }
        )
    needed = max((row["needed_kib"] for row in rows), default=0)
    return {
        "filesystems": rows,
        "needed_kib": needed,
        "needed_human": human_kib(needed),
    }


def pressure_status(disk: dict, cfg: dict) -> dict:
    items = disk.get("filesystems") or []
    percent_pressure = [
        item for item in items if item.get("percent", 0) >= cfg["cleanup_threshold"]
    ]
    free_pressure = [
        item for item in items if item.get("available_kib", 0) < free_floor(item, cfg)
    ]
    complete = bool(disk.get("complete", True)) and bool(items)
    reasons = []
    for item in percent_pressure:
        reasons.append(
            f"{item.get('path')} at {item.get('percent')}% meets the cleanup threshold "
            f"{cfg['cleanup_threshold']}%"
        )
    for item in free_pressure:
        reasons.append(
            f"{item.get('path')} has {item.get('available_human')}, below the "
            f"{human_kib(free_floor(item, cfg))} minimum free space"
        )
    level = used_level(disk, cfg) if cfg.get("_capacity_policy") else None
    if level in {"elevated", "critical"}:
        reasons.append(f"used space is {level}")
    return {
        "active": complete and bool(reasons),
        "complete": complete,
        "reasons": reasons,
        "percent_pressure": bool(percent_pressure),
        "min_free_pressure": bool(free_pressure),
        "level": level,
        "critical": complete
        and (
            level == "critical"
            or any(
                item.get("percent", 0) >= cfg["critical_threshold"]
                or (
                    cfg.get("_capacity_policy")
                    and item.get("available_kib", 0)
                    < min(2 * GIB_KIB, free_floor(item, cfg) // 2)
                )
                for item in items
            )
        ),
    }


def filesystem_available(state: dict) -> dict:
    items = state.get("filesystems") or [state]
    return {
        item["filesystem"]: item["available_kib"]
        for item in items
        if "filesystem" in item and "available_kib" in item
    }


def available_deltas(before: dict, after: dict) -> dict[str, int]:
    before_fs = filesystem_available(before)
    after_fs = filesystem_available(after)
    return {
        filesystem: after_fs[filesystem] - before_fs[filesystem]
        for filesystem in sorted(set(before_fs) & set(after_fs))
    }


def reclaimed_kib(before: dict, after: dict) -> int:
    """Signed change across matching filesystems, inclusive of other writers."""
    return sum(available_deltas(before, after).values())


def summary(disk: dict) -> dict:
    return {
        "percent": disk.get("percent"),
        "available": disk.get("available_human"),
        "available_kib": disk.get("available_kib"),
        "used": disk.get("used_human"),
        "total": disk.get("total_human"),
        "filesystem": disk.get("filesystem"),
        "filesystems": disk.get("filesystems", []),
        "measurement_errors": disk.get("measurement_errors", []),
        "complete": disk.get("complete", False),
    }
