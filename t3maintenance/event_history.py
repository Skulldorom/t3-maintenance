"""Bounded Docker event history across maintenance sweeps."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import time
from datetime import datetime, timedelta, timezone

from . import config
from .docker import DockerSession, recent_events
from .util import (
    MaintenanceError,
    assert_no_symlink_ancestors,
    atomic_write_json,
    ensure_private_dir,
    iso,
    load_json,
    parse_timestamp,
    utcnow,
)

POLL_SECONDS = 5
MAX_VOLUMES = 4096
HORIZON = timedelta(hours=2)


def history_path():
    return config.state_dir() / "docker-event-history.json"


def _event_window(session, since, *, until=None, anchor=None):
    """Require a known event to survive across overlapping queries where available."""
    stamp = (
        parse_timestamp(anchor[0])
        if isinstance(anchor, list) and len(anchor) == 2
        else None
    )
    keep_anchor = bool(since and stamp and since - HORIZON <= stamp <= since)
    start = stamp if keep_anchor else since
    events = recent_events(session, start, until=until)
    fingerprints = [
        hashlib.sha256(line.encode()).hexdigest() for line in events["lines"]
    ]
    if keep_anchor and anchor[1] not in fingerprints:
        events["possibly_truncated"] = True
    latest = None
    if events["ok"] and fingerprints:
        nanos = json.loads(events["lines"][-1])["timeNano"]
        try:
            latest = [
                iso(datetime.fromtimestamp(nanos / 1e9, timezone.utc)),
                fingerprints[-1],
            ]
        except (OverflowError, OSError, ValueError):
            events.update(ok=False, error="Docker event timestamp is invalid")
    return events, latest or (anchor if keep_anchor else None)


def poll(session, previous=None, *, now=None):
    """Extend coverage only over a complete, unfiltered Docker event window."""
    end = now or utcnow()
    generation = session.event_generation()
    previous = previous or {}
    start = parse_timestamp(previous.get("through"))
    if (
        not generation
        or generation != previous.get("generation")
        or (start is None or not end - HORIZON < start < end)
    ):
        return {
            "generation": generation,
            "since": iso(end),
            "through": iso(end),
            "activity": {},
        }
    events, anchor = _event_window(
        session, start, until=end, anchor=previous.get("anchor")
    )
    if (
        not events["ok"]
        or events["possibly_truncated"]
        or session.event_generation() != generation
    ):
        return {
            "generation": generation,
            "since": iso(end),
            "through": iso(end),
            "activity": {},
        }
    since = max(parse_timestamp(previous["since"]), end - HORIZON)
    activity = dict(previous["activity"])
    for name, seconds in events["volume_activity"].items():
        activity[name] = max(seconds, activity.get(name, 0))
    activity = {
        name: stamp for name, stamp in activity.items() if stamp >= since.timestamp()
    }
    if len(activity) > MAX_VOLUMES:
        since, activity = end, {}
    return {
        "generation": generation,
        "since": iso(since),
        "through": iso(end),
        "activity": activity,
        "anchor": anchor,
    }


def _read_history():
    path = history_path()
    try:
        assert_no_symlink_ancestors(path)
        metadata = path.stat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or metadata.st_mode & 0o077
            or metadata.st_size > 1024 * 1024
        ):
            return {}
        record = load_json(path)
        return record if isinstance(record, dict) else {}
    except (MaintenanceError, OSError):
        return {}


def read_events(session, since):
    """Bridge a recent collector checkpoint to the present, or use the ring."""
    generation = session.event_generation()
    record = _read_history()
    start = parse_timestamp(record.get("since"))
    through = parse_timestamp(record.get("through"))
    activity = record.get("activity")
    use_history = (
        since is not None
        and generation
        and record.get("generation") == generation
        and start is not None
        and through is not None
        and start <= since <= through <= utcnow()
        and isinstance(activity, dict)
        and len(activity) <= MAX_VOLUMES
        and all(
            isinstance(name, str)
            and type(stamp) in (int, float)
            and math.isfinite(stamp)
            and start.timestamp() <= stamp <= through.timestamp()
            for name, stamp in activity.items()
        )
    )
    events, _ = _event_window(
        session,
        through if use_history else since,
        anchor=record.get("anchor") if use_history else None,
    )
    if use_history and events["ok"] and not events["possibly_truncated"]:
        for name, stamp in activity.items():
            if stamp >= since.timestamp():
                current = events["volume_activity"].get(name, 0)
                events["volume_activity"][name] = max(stamp, current)
        events["collector_coverage"] = True
    if not generation or session.event_generation() != generation:
        events.update(
            ok=False, error="Docker event daemon generation could not be verified"
        )
    return events


def collect_forever():
    """Run as a companion to the maintenance timer. Cleanup never writes here."""
    previous = None
    while True:
        cfg = config.load_config()
        if (
            cfg["host_mode"] == "dedicated"
            and cfg["automatic_stages"]["anonymous-volumes"]
        ):
            session = DockerSession(cfg)
            session.verify()
            previous = poll(session, previous)
            ensure_private_dir(config.state_dir())
            atomic_write_json(history_path(), previous)
        else:
            previous = None
        time.sleep(POLL_SECONDS)
