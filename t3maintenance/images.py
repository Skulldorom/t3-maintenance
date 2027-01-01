"""Say what each local Docker image is for, and retire the ones nobody needs.

An image built on this host exists nowhere else, and Docker records no author.
T3 Code does: the conversation that ran the build holds the command. That shows
which task made an image and whether the task is finished. Whether the image
can be built again is for a person to judge, so retiring one is a command and
never a stage.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from . import config
from .docker import label_protection
from .inventory import exclusion_match
from .t3state import T3Snapshot, load_t3_snapshot
from .util import (
    MaintenanceError,
    atomic_write_json,
    failure,
    iso,
    load_json,
    parse_timestamp,
    run,
)

# The name a command gives to an image: "-t NAME", "docker tag OLD NAME" or
# "docker commit CONTAINER NAME". A name that only appears nearby proves nothing.
_WORD = r"""["']?{word}["']?(?=[\s;|&)"'\\]|$)"""
NAMED = (
    r"\b(?:docker|podman)\b[^\n;|&]*\bbuild\b(?:\\\n|[^\n;|&])*"
    r"\s(?:-t|--tag)[\s=]*" + _WORD,
    r"\b(?:docker|podman)\s+(?:image\s+)?tag\s+\S+\s+" + _WORD,
    r"\b(?:docker|podman)\s+(?:container\s+)?commit\b[^\n;|&]*\s" + _WORD,
)
ITEMS = "orchestration_v2_projection_turn_items"
THREADS = "orchestration_v2_projection_threads"


def _docker(runner, *args: str) -> str:
    proc = runner(["docker", *args], timeout=60)
    if proc.returncode != 0:
        raise MaintenanceError(f"docker {args[0]} failed: {failure(proc)}")
    return proc.stdout


def _images(runner) -> list[dict]:
    ids = sorted(set(_docker(runner, "image", "ls", "-q", "--no-trunc").split()))
    if not ids:
        return []
    used: dict[str, list[str]] = {}
    containers = _docker(runner, "ps", "-aq", "--no-trunc").split()
    if containers:
        for row in json.loads(_docker(runner, "container", "inspect", *containers)):
            used.setdefault(row["Image"], []).append(row["Name"].lstrip("/"))
    return [
        {
            "id": row["Id"],
            "tags": sorted(row.get("RepoTags") or []),
            "size_bytes": row.get("Size"),
            "created": row.get("Created"),
            "labels": (row.get("Config") or {}).get("Labels") or {},
            "containers": sorted(used.get(row["Id"], [])),
        }
        for row in json.loads(_docker(runner, "image", "inspect", *ids))
    ]


def builders(
    tags: list[str], database: Path | None = None
) -> dict[str, tuple[set[str], set[str]]]:
    """The tasks that made each image name, and all tasks that mention it.

    Commands can hold credentials, so only the task ids leave this function.
    """
    path = Path(database or config.state_db_path())
    found: dict[str, tuple[set, set]] = {tag: (set(), set()) for tag in tags}
    try:
        conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise MaintenanceError(f"T3 history could not be opened: {exc}") from exc
    try:
        conn.execute("PRAGMA query_only = ON")
        for tag in tags:
            name, _, label = tag.rpartition(":")
            # A build may leave out ":latest".
            word = re.escape(name) + (
                "(:latest)?" if label == "latest" else ":" + re.escape(label)
            )
            exact = re.compile(rf"(?<![\w./-]){word}(?![\w.:-])")
            named = [re.compile(item.replace("{word}", word)) for item in NAMED]
            for thread, command in conn.execute(
                f"SELECT thread_id, json_extract(payload_json, '$.input') FROM {ITEMS} "
                "WHERE instr(payload_json, ?) AND "
                "json_extract(payload_json, '$.type') = 'command_execution'",
                (name,),
            ):
                text = command if isinstance(command, str) else json.dumps(command)
                if exact.search(text):
                    found[tag][1].add(thread)
                    if any(item.search(text) for item in named):
                        found[tag][0].add(thread)
    except sqlite3.Error as exc:
        raise MaintenanceError(f"T3 history could not be read: {exc}") from exc
    finally:
        conn.close()
    return found


def _task(snapshot: T3Snapshot, thread: str, grace: int) -> dict:
    finished, reason = snapshot.workspace_released(thread, grace)
    return {"task_id": thread, "finished": finished, "reason": reason}


def report(cfg: dict, runner=None, *, snapshot: T3Snapshot | None = None) -> dict:
    runner = runner or run
    snapshot = snapshot or load_t3_snapshot(cfg=cfg)
    rows = _images(runner)
    made = builders(sorted({tag for row in rows for tag in row["tags"]}))
    grace = cfg["workspaces"]["settled_grace_minutes"]
    for row in rows:
        makers, mentions = (
            sorted({task for tag in row["tags"] for task in made[tag][part]})
            for part in (0, 1)
        )
        row["named_by"] = [_task(snapshot, task, grace) for task in makers]
        row["mentioned_by"] = [_task(snapshot, task, grace) for task in mentions]
        row["reason"] = (
            _protection(row, cfg) or _obstacle(row) or _others(row, snapshot, grace)
        )
        row["retirable"] = row["reason"] is None
        # Labels can hold credentials.
        del row["labels"]
    return {
        "images": sorted(rows, key=lambda row: -(row["size_bytes"] or 0)),
        "note": "sizes include layers shared with other images",
    }


def _protection(row: dict, cfg: dict) -> str | None:
    for tag in row["tags"] or [None]:
        if excluded := exclusion_match("image", row["id"], tag, cfg):
            return excluded
    return label_protection(row["labels"], cfg)


def _obstacle(row: dict) -> str | None:
    if row["containers"]:
        return "used by container " + ", ".join(row["containers"][:3])
    if not row["named_by"]:
        return "no recorded task built or named this image"
    for task in row["mentioned_by"]:
        if not task["finished"]:
            return f"task {task['task_id']}: {task['reason']}"
    return None


def _others(row: dict, snapshot: T3Snapshot, grace: int) -> str | None:
    """Commands in scripts leave no name behind, so any open task may be the maker."""
    created = parse_timestamp(row["created"])
    if created is None:
        return "the image has no creation time"
    makers = [snapshot.threads[task["task_id"]].created_at for task in row["named_by"]]
    if not all(makers) or created < min(makers):
        return "the image is older than the task that named it"
    for task, thread in sorted(snapshot.threads.items()):
        if thread.created_at is not None and thread.created_at > created:
            continue
        if not snapshot.workspace_released(task, grace)[0]:
            return f"task {task} was open when this image was made and still is"
    return None


def retire(cfg: dict, name: str, runner=None, *, apply: bool) -> dict:
    """Remove one image by its exact tag, keeping a note of who made it."""
    runner = runner or run
    found = [row for row in report(cfg, runner)["images"] if name in row["tags"]]
    if len(found) != 1:
        raise MaintenanceError(f"no image is tagged {name}")
    row = found[0]
    if row["reason"]:
        raise MaintenanceError(f"{name} is kept: {row['reason']}")
    result = {"image": row, "tag": name, "applied": apply}
    if not apply:
        return result
    path = config.state_dir() / "retired-images.json"
    notes = load_json(path, missing_ok=True) or []
    atomic_write_json(path, [*notes, {**row, "tag": name, "at": iso()}][-500:])
    # Without --force Docker itself refuses while a container uses the image.
    _docker(runner, "image", "rm", "--no-prune", name)
    return result
