"""Read-only metadata snapshot of installed T3 Code state.

Only thread lifecycle metadata and worktree paths are read. Conversation
messages, titles and credentials are never copied or reported.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

from . import config
from .util import TERMINAL_RUN_STATES, MaintenanceError, parse_timestamp, utcnow

REQUIRED_TABLES = {
    "orchestration_v2_projection_threads": {
        "thread_id",
        "updated_at",
        "archived_at",
        "deleted_at",
        "payload_json",
    },
    "orchestration_v2_projection_runs": {"thread_id", "ordinal", "status"},
    "orchestration_v2_projection_provider_sessions": {"thread_id", "status"},
    "orchestration_v2_projection_provider_threads": {
        "thread_id",
        "status",
        "payload_json",
    },
    "orchestration_v2_projection_runtime_requests": {"thread_id", "status"},
}

# Provider-thread states that prove execution has stopped. Anything else
# (active, running, starting or an unrecognised value) fails closed.
QUIESCENT_PROVIDER_STATES = {
    "closed",
    "completed",
    "error",
    "errored",
    "failed",
    "idle",
    "not_loaded",
    "ready",
    "stopped",
}


@dataclass
class ThreadState:
    id: str
    updated_at: object = None
    deleted_at: object = None
    archived: bool = False
    settled_at: object = None
    settled_override: str | None = None
    unsettled_at: object = None
    snoozed_until: object = None
    worktree_path: str | None = None
    latest_run_status: str = ""
    provider_status: str | None = None
    session_running: bool = False
    pending_request: bool = False
    pending_background: bool = False
    latest_run_completed_at: object = None
    created_at: object = None
    archived_at: object = None
    project_id: str | None = None
    # The task this one works for, when it is a subagent.
    parent_id: str | None = None
    # T3 state that gives a settled thread's folder a future use.
    workspace_hold: str | None = None

    @property
    def provider_active(self) -> bool:
        # Known quiescent provider-thread states. Anything else (active,
        # running, starting or an unrecognised value) cannot prove execution
        # has stopped, so it fails closed.
        if self.provider_status is None:
            return False
        return self.provider_status not in QUIESCENT_PROVIDER_STATES

    @property
    def live_activity(self) -> bool:
        run_active = bool(self.latest_run_status) and (
            self.latest_run_status.lower() not in TERMINAL_RUN_STATES
        )
        return (
            run_active
            or self.session_running
            or self.pending_request
            or self.pending_background
            or self.provider_active
        )


@dataclass
class T3Snapshot:
    available: bool = False
    complete: bool = False
    database: str = ""
    threads: dict[str, ThreadState] = field(default_factory=dict)
    worktree_threads: dict[str, list[str]] = field(default_factory=dict)
    active_thread_ids: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    # project_id -> workspace root, for projects that are not deleted.
    projects: dict[str, str] = field(default_factory=dict)
    recent_protection_hours: int = 24
    retired_task_grace_hours: int = 24

    @property
    def verified(self) -> bool:
        return self.available and self.complete

    def is_active(self, thread: ThreadState, now=None) -> bool:
        if thread.live_activity:
            return True
        if thread.deleted_at is not None:
            return False
        if thread.updated_at is not None:
            recent = now or utcnow()
            if recent - thread.updated_at < timedelta(
                hours=self.recent_protection_hours
            ):
                return True
        # Archived threads can be restored; absent an explicit deletion they
        # remain resumable and protect their resources.
        return not thread.archived

    def task_retired(self, task_id: str) -> tuple[bool, str]:
        if not self.verified:
            return False, "T3 state is unavailable or incomplete"
        thread = self.threads.get(task_id)
        if thread is None:
            return False, "task is not present in T3 state"
        now = utcnow()
        if self.is_active(thread, now):
            return False, "task is active or resumable"
        if thread.deleted_at is None:
            return False, "task has no verified deletion time"
        if now - thread.deleted_at < timedelta(hours=self.retired_task_grace_hours):
            return False, "task was deleted recently"
        return True, "task is deleted and past the retirement grace period"

    def task_settled(self, task_id: str) -> tuple[bool, str]:
        """Prove T3 itself considers a conversation genuinely settled.

        Settlement is a first-class T3 lifecycle state, not inactivity or an
        archived marker. It is authoritative only when the settled override and
        settle timestamp agree, the latest run is terminal, no execution,
        provider session, runtime request or background work remains, and the
        settle is older than the protection grace. Anything ambiguous fails
        closed.
        """
        if not self.verified:
            return False, "T3 state is unavailable or incomplete"
        thread = self.threads.get(task_id)
        if thread is None:
            return False, "task is not present in T3 state"
        if thread.deleted_at is not None:
            return False, "task is deleted; use the retirement proof"
        if thread.settled_override != "settled":
            return False, "task is not settled in T3"
        if thread.settled_at is None:
            return False, "task has no verified settlement time"
        now = utcnow()
        if thread.settled_at > now + timedelta(minutes=5):
            return False, "task settlement time is in the future"
        if thread.unsettled_at is not None and thread.unsettled_at > thread.settled_at:
            return False, "task was unsettled after its settlement time"
        if thread.snoozed_until is not None and thread.snoozed_until > now:
            return False, "task is snoozed and can resume"
        if thread.live_activity:
            return False, "task still has live activity"
        if thread.pending_background:
            return False, "task still has pending background work"
        status = (thread.latest_run_status or "").lower()
        if not status or status not in TERMINAL_RUN_STATES:
            return False, "task has no verified terminal run state"
        if thread.updated_at is None:
            return False, "task has no verified update time"
        if now - thread.settled_at < timedelta(hours=self.retired_task_grace_hours):
            return False, "task was settled too recently"
        return True, "task is settled with no live activity"

    def workspace_released(
        self, task_id: str, grace_minutes: int, now=None
    ) -> tuple[bool, str]:
        """Prove T3 is finished with a thread's folder for now.

        Only T3's own settled, archived or deleted state counts. Inactivity
        and a finished run never do. The thread stays resumable, so this
        authorises removal of reproducible files and nothing else.
        """
        if not self.verified:
            return False, "T3 state is unavailable or incomplete"
        thread = self.threads.get(task_id)
        if thread is None:
            return False, "task is not present in T3 state"
        now = now or utcnow()
        if thread.live_activity:
            return False, "task still has live activity"
        if thread.workspace_hold:
            return False, thread.workspace_hold
        moments = [thread.updated_at, thread.latest_run_completed_at]
        if thread.deleted_at is not None:
            moments.append(thread.deleted_at)
        elif thread.archived:
            pass
        else:
            if thread.settled_override != "settled" or thread.settled_at is None:
                return False, "task is not settled in T3"
            if (
                thread.unsettled_at is not None
                and thread.unsettled_at > thread.settled_at
            ):
                return False, "task was unsettled after its settlement time"
            if thread.snoozed_until is not None and thread.snoozed_until > now:
                return False, "task is snoozed and can resume"
            moments.append(thread.settled_at)
        if thread.updated_at is None:
            return False, "task has no verified update time"
        latest = max(moment for moment in moments if moment is not None)
        if latest > now + timedelta(minutes=5):
            return False, "task has a timestamp in the future"
        if now - latest < timedelta(minutes=grace_minutes):
            return False, "task settled too recently"
        return True, "task is settled, archived or deleted with no live activity"

    def task_completed(self, task_id: str, since=None) -> tuple[bool, str]:
        """Prove a task finished while preserving its thread history.

        Completing a run is not deletion authorisation by itself; this is used
        only by the explicit, auditable, revocable release command. When
        ``since`` is supplied, any T3 update after that time invalidates the
        release so a resumed conversation reprotects its resources.
        """
        if not self.verified:
            return False, "T3 state is unavailable or incomplete"
        thread = self.threads.get(task_id)
        if thread is None:
            return False, "task is not present in T3 state"
        # Completion is deliberately weaker than settlement: a normal coding
        # task stays resumable after its final run. It may explicitly release
        # a disposable resource without deleting its thread or worktree.
        # Cleanup still re-proves this immediately before any deletion.
        if thread.live_activity:
            return False, "task still has live activity"
        status = (thread.latest_run_status or "").lower()
        if not status or status not in TERMINAL_RUN_STATES:
            return False, "task has no terminal run state"
        if thread.updated_at is None:
            return False, "task has no verified update time"
        if since is not None:
            released_at = parse_timestamp(since) if isinstance(since, str) else since
            if released_at is None:
                return False, "release time is not a verified timestamp"
            if thread.updated_at > released_at:
                return False, "task has activity after the release"
        return True, "task has a terminal run and preserved history"

    def classification(self) -> dict:
        """Explain the active-thread count by lifecycle category."""
        counts = {
            "total": len(self.threads),
            "active": len(self.active_thread_ids),
            "running": 0,
            "deleted": 0,
            "archived": 0,
            "recently_updated": 0,
            "resumable": 0,
        }
        now = utcnow()
        for thread in self.threads.values():
            if thread.live_activity:
                counts["running"] += 1
            elif thread.deleted_at is not None:
                counts["deleted"] += 1
            elif thread.archived:
                counts["archived"] += 1
            elif thread.updated_at is not None and now - thread.updated_at < timedelta(
                hours=self.recent_protection_hours
            ):
                counts["recently_updated"] += 1
            else:
                counts["resumable"] += 1
        return counts

    def task_completed_for_cleanup(
        self, task_id: str, grace_minutes: int, now=None
    ) -> tuple[bool, str]:
        """Prove a task completed and is past the dedicated cleanup grace.

        This is stronger than mere inactivity: the latest run must be terminal,
        no live execution/provider/background/request evidence may exist, the
        thread must not be snoozed, and a reopen after settlement requires a
        newer terminal run before completion can be trusted again. The grace is
        measured from the latest verified completion/activity timestamp so a
        resumed conversation reprotects its resources immediately.
        """
        if not self.verified:
            return False, "T3 state is unavailable or incomplete"
        thread = self.threads.get(task_id)
        if thread is None:
            return False, "task is not present in T3 state"
        now = now or utcnow()
        if thread.live_activity:
            return False, "task still has live activity"
        status = (thread.latest_run_status or "").lower()
        if not status or status not in TERMINAL_RUN_STATES:
            return False, "task has no verified terminal run state"
        if thread.updated_at is None:
            return False, "task has no verified update time"
        if thread.updated_at > now + timedelta(minutes=5):
            return False, "task update time is in the future"
        if thread.latest_run_completed_at is not None and (
            thread.latest_run_completed_at > now + timedelta(minutes=5)
        ):
            return False, "task run completion time is in the future"
        if thread.snoozed_until is not None and thread.snoozed_until > now:
            return False, "task is snoozed and can resume"
        if thread.settled_override == "active":
            return False, "task settlement override is active"
        reopened = thread.unsettled_at is not None and (
            thread.settled_at is None or thread.unsettled_at > thread.settled_at
        )
        if reopened:
            if (
                thread.latest_run_completed_at is None
                or thread.latest_run_completed_at < thread.unsettled_at
            ):
                return False, "task was reopened after settlement"
        moments = [thread.updated_at]
        if thread.deleted_at is not None:
            moments.append(thread.deleted_at)
        if thread.settled_at is not None and not reopened:
            moments.append(thread.settled_at)
        if thread.latest_run_completed_at is not None:
            moments.append(thread.latest_run_completed_at)
        completed_at = max(moments)
        if now - completed_at < timedelta(minutes=max(0, int(grace_minutes))):
            return False, "task completed too recently"
        if thread.deleted_at is not None:
            return True, "task is deleted with a terminal run and no live activity"
        if thread.settled_at is not None and not reopened:
            return True, "task is settled with a terminal run and no live activity"
        return True, "task has a terminal run and no live activity"

    def has_live_activity(self) -> bool:
        return any(thread.live_activity for thread in self.threads.values())

    def is_idle(self) -> bool:
        """True only when verified state proves no task is currently executing."""
        return self.verified and not self.has_live_activity()

    def worktree_paths(self) -> set[str]:
        return {
            thread.worktree_path
            for thread in self.threads.values()
            if thread.worktree_path
        }


def _load_workspace_context(conn: sqlite3.Connection, threads: dict) -> dict:
    """Read optional tables that older T3 versions do not have."""
    if {"thread_id", "settled_at"} <= _table_columns(conn, "pending_settle_scripts"):
        for row in conn.execute("SELECT thread_id FROM pending_settle_scripts"):
            if row["thread_id"] in threads:
                threads[row["thread_id"]].workspace_hold = "a settle script is queued"
    if {"thread_id", "enabled"} <= _table_columns(conn, "scheduled_tasks"):
        for row in conn.execute(
            "SELECT thread_id FROM scheduled_tasks "
            "WHERE enabled != 0 AND thread_id IS NOT NULL"
        ):
            if row["thread_id"] in threads:
                threads[row["thread_id"]].workspace_hold = "task has a scheduled run"
    projects = {}
    if {"project_id", "workspace_root", "deleted_at"} <= _table_columns(
        conn, "projection_projects"
    ):
        for row in conn.execute(
            "SELECT project_id, workspace_root FROM projection_projects "
            "WHERE deleted_at IS NULL"
        ):
            projects[row["project_id"]] = row["workspace_root"]
    return projects


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def load_t3_snapshot(path: Path | None = None, cfg: dict | None = None) -> T3Snapshot:
    target = Path(path) if path else config.state_db_path()
    snapshot = T3Snapshot(
        database=str(target),
        recent_protection_hours=int((cfg or {}).get("recent_protection_hours", 24)),
        retired_task_grace_hours=int((cfg or {}).get("retired_task_grace_hours", 24)),
    )
    if not target.exists():
        snapshot.warnings.append(f"T3 state database not found at {target}")
        return snapshot
    try:
        uri = f"{target.absolute().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error as exc:
        snapshot.warnings.append(f"could not open T3 state database read-only: {exc}")
        return snapshot
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        for table, required in REQUIRED_TABLES.items():
            columns = _table_columns(conn, table)
            if not columns:
                raise ValueError(f"required T3 table {table} is missing")
            missing = required - columns
            if missing:
                raise ValueError(
                    f"T3 table {table} is missing columns: "
                    + ", ".join(sorted(missing))
                )
        threads = {}
        project_expr = (
            "project_id"
            if "project_id"
            in _table_columns(conn, "orchestration_v2_projection_threads")
            else "NULL"
        )
        for row in conn.execute(
            f"SELECT thread_id, {project_expr} AS project_id, "
            "updated_at, archived_at, deleted_at, "
            "json_extract(payload_json, '$.createdAt') AS created_at, "
            "json_extract(payload_json, '$.worktreePath') AS worktree_path, "
            "json_extract(payload_json, '$.archivedAt') AS payload_archived, "
            "json_extract(payload_json, '$.deletedAt') AS payload_deleted, "
            "json_extract(payload_json, '$.settledAt') AS settled_at, "
            "json_extract(payload_json, '$.settledOverride') AS settled_override, "
            "json_extract(payload_json, '$.unsettledAt') AS unsettled_at, "
            "json_extract(payload_json, '$.snoozedUntil') AS snoozed_until, "
            "CASE json_extract(payload_json, '$.lineage.relationshipToParent') "
            "WHEN 'subagent' THEN "
            "json_extract(payload_json, '$.lineage.parentThreadId') END AS parent_id "
            "FROM orchestration_v2_projection_threads"
        ):
            updated = parse_timestamp(row["updated_at"])
            deleted = parse_timestamp(row["deleted_at"])
            worktree_path = row["worktree_path"]
            if worktree_path is not None and not isinstance(worktree_path, str):
                raise ValueError("thread worktreePath must be a string or null")
            # The indexed columns are canonical. A payload that disagrees may be
            # stale or written out of order; picking either side could authorize
            # cleanup for a restored thread, so fail the snapshot closed.
            deleted_payload = parse_timestamp(row["payload_deleted"])
            archived_column = parse_timestamp(row["archived_at"])
            archived_payload = parse_timestamp(row["payload_archived"])
            if deleted != deleted_payload:
                raise ValueError(
                    f"thread {row['thread_id']} deletion state disagrees between "
                    "column and payload"
                )
            if archived_column != archived_payload:
                raise ValueError(
                    f"thread {row['thread_id']} archive state disagrees between "
                    "column and payload"
                )
            settled_override = row["settled_override"]
            if settled_override not in (None, "settled", "active"):
                raise ValueError(
                    f"thread {row['thread_id']} has an unknown settlement override"
                )
            threads[row["thread_id"]] = ThreadState(
                id=row["thread_id"],
                updated_at=updated,
                deleted_at=deleted,
                archived=archived_column is not None,
                settled_at=parse_timestamp(row["settled_at"]),
                settled_override=settled_override,
                unsettled_at=parse_timestamp(row["unsettled_at"]),
                snoozed_until=parse_timestamp(row["snoozed_until"]),
                worktree_path=worktree_path or None,
                created_at=parse_timestamp(row["created_at"]),
                archived_at=archived_column,
                project_id=row["project_id"],
                parent_id=row["parent_id"],
            )
        run_columns = _table_columns(conn, "orchestration_v2_projection_runs")
        completed_expr = "completed_at" if "completed_at" in run_columns else "NULL"
        # Keep only the latest ordinal per thread in Python. A tied ordinal
        # without identical lifecycle evidence is not a trustworthy projection.
        latest = {}
        for row in conn.execute(
            f"SELECT thread_id, ordinal, status, {completed_expr} AS completed_at "
            "FROM orchestration_v2_projection_runs"
        ):
            ordinal = int(row["ordinal"] or 0)
            current = latest.get(row["thread_id"])
            if current is None or ordinal > current[0]:
                latest[row["thread_id"]] = (
                    ordinal,
                    row["status"] or "",
                    row["completed_at"],
                    False,
                )
            elif (
                ordinal == current[0]
                and (row["status"] or "", row["completed_at"]) != current[1:3]
            ):
                latest[row["thread_id"]] = (*current[:3], True)
        for thread_id, (_ordinal, status, completed_at, ambiguous) in latest.items():
            if thread_id in threads:
                if ambiguous:
                    raise ValueError(
                        f"thread {thread_id} has conflicting latest run ordinals"
                    )
                threads[thread_id].latest_run_status = status
                threads[thread_id].latest_run_completed_at = parse_timestamp(
                    completed_at
                )
        session_columns = _table_columns(
            conn, "orchestration_v2_projection_provider_sessions"
        )
        session_updated = "updated_at" if "updated_at" in session_columns else "NULL"
        for row in conn.execute(
            f"SELECT thread_id, status, {session_updated} AS updated_at "
            "FROM orchestration_v2_projection_provider_sessions"
        ):
            thread = threads.get(row["thread_id"])
            status = str(row["status"] or "").lower()
            if thread is None or status in {"stopped", "error", "errored", "failed"}:
                continue
            # T3 leaves a released session's row at "ready" and trusts only its
            # in-memory state. A ready row that predates the settlement is that
            # leftover: resuming a thread clears its settlement first.
            touched = parse_timestamp(row["updated_at"])
            ended = [
                thread.settled_at if thread.settled_override == "settled" else None,
                thread.archived_at,
                thread.deleted_at,
            ]
            if (
                status == "ready"
                and touched is not None
                and any(moment is not None and touched <= moment for moment in ended)
            ):
                continue
            thread.session_running = True
        for row in conn.execute(
            "SELECT thread_id, status, "
            "json_type(payload_json, '$.pendingBackgroundTasks') AS bg_type, "
            "json_array_length(payload_json, '$.pendingBackgroundTasks') AS bg_count "
            "FROM orchestration_v2_projection_provider_threads"
        ):
            thread = threads.get(row["thread_id"])
            if thread is None:
                continue
            # A conversation can have more than one provider thread. Aggregate
            # conservatively: one live-looking status keeps the conversation
            # live, and it can never be overwritten by a quiescent row. An empty
            # status is unknown, not proof that execution stopped.
            status = str(row["status"] or "").strip().lower() or "unknown"
            if status not in QUIESCENT_PROVIDER_STATES:
                thread.provider_status = status
            elif thread.provider_status is None:
                thread.provider_status = status
            bg_type = row["bg_type"]
            if bg_type not in (None, "array"):
                raise ValueError(
                    f"thread {row['thread_id']} provider background work is malformed"
                )
            if (row["bg_count"] or 0) > 0:
                thread.pending_background = True
        for row in conn.execute(
            "SELECT thread_id FROM orchestration_v2_projection_runtime_requests "
            "WHERE status = 'pending'"
        ):
            thread = threads.get(row["thread_id"])
            if thread is not None:
                thread.pending_request = True
        projects = _load_workspace_context(conn, threads)
    except (sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        snapshot.warnings.append(f"could not read complete T3 state: {exc}")
        return snapshot
    finally:
        conn.close()

    snapshot.available = True
    snapshot.complete = True
    snapshot.threads = threads
    snapshot.projects = projects
    for thread in threads.values():
        if snapshot.is_active(thread):
            snapshot.active_thread_ids.add(thread.id)
        if thread.worktree_path:
            snapshot.worktree_threads.setdefault(thread.worktree_path, []).append(
                thread.id
            )
    return snapshot


def safe_snapshot(path: Path | None = None, cfg: dict | None = None) -> T3Snapshot:
    try:
        return load_t3_snapshot(path, cfg)
    except (OSError, MaintenanceError) as exc:
        return T3Snapshot(
            database=str(path or config.state_db_path()),
            warnings=[f"could not inspect T3 state: {exc}"],
        )
