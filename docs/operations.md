# Operations

## First installation

```sh
git clone https://github.com/Skulldorom/t3-maintenance.git
cd t3-maintenance
sudo ./install.sh
sudo t3-maintenance status
sudo t3-maintenance audit
```

The default configuration is monitoring-only: automatic cleanup is off, all
automatic stages are off and `lifecycle_dry_run` is on.

## Enabling stages safely

Validate the plan before enabling anything:

```sh
sudo t3-maintenance cleanup --dry-run
sudo t3-maintenance resources
```

Enable one stage at a time. Start with the native uv cache:

```json
{
  "automatic_cleanup": true,
  "automatic_stages": {
    "owned-containers": false,
    "owned-networks": false,
    "owned-images": false,
    "docker-build-cache": false,
    "uv-cache": true
  }
}
```

For Docker ownership stages:

1. adopt or label one known disposable resource;
2. run `cleanup --dry-run` and confirm it is planned, not protected;
3. keep `lifecycle_dry_run=true` and observe the reports for at least one
   retention period;
4. only then set `lifecycle_dry_run=false` and enable the stage.

The timer runs `monitor`, which invokes automatic cleanup only when pressure is
active and `automatic_cleanup=true`.

## Automatic settlement authorization

You do not need to release each resource. When T3 Code records a conversation as
settled and it has been settled longer than `retired_task_grace_hours`, cleanup
automatically considers every resource tagged to that task. Settlement is only
trusted when T3's own state proves it: `settledOverride=settled`, a verified
`settledAt`, a terminal latest run, no live run/provider session/provider thread,
no pending runtime request, no pending background work, no newer `unsettledAt`
and no active snooze.

This means:

- an active, resumable, snoozed or unsettled conversation keeps its resources
  protected;
- pending background work also protects a deleted conversation; deletion alone
  is not evidence that the work finished;
- resuming a conversation reprotects its resources on the next run, even if a
  release was previously active;
- once the conversation is genuinely settled again, resources may become
  eligible again without a new manual release;
- a protected role or `disposable=false` still wins over settlement;
- `cleanup --dry-run` lists exactly what settlement would authorize.

If a task is completed but should be cleaned up before T3 settles it, use the
explicit `release` override below. Release is optional; settlement is the normal
path.

## Upgrading from v1

```sh
cd /path/to/trusted/checkout
git fetch --tags
git checkout <reviewed-commit-or-release>
sudo ./install.sh
```

The v1 baseline is available for inspection as tag `v0.1.0`
(`git show v0.1.0:t3-maintenance.py`). Do not check out v0.1.0 and then run its
installer if you intend to upgrade; run the v2 installer from the v2 checkout.

The installer backs up the live installation first, then migrates the v1 config.
Shutdown is verified, activation and a health check must pass, and any failure
restores the prior files and timer/service state automatically. The backup path
is reported if manual recovery is needed.
Expected migration notes:

- `docker-images` becomes `owned-images`;
- legacy `docker-build-cache` is disabled;
- thresholds, `automatic_cleanup` and `uv-cache` are preserved;
- `lifecycle_dry_run=true` and `min_free_gib=3.0` are added.

Review `/opt/t3-maintenance/config.json` after upgrading. If you want a
conservative live profile, leave only `uv-cache` enabled and keep ownership
stages disabled until validated.

## Rollback

```sh
sudo ./rollback.sh
```

The latest pre-install backup is restored. To choose:

```sh
ls /opt/t3-maintenance/backups
sudo ./rollback.sh --backup <timestamp>-preinstall
```

Backups are pruned to the five most recent entries. `rollback.sh`,
`installer.py` and the backup directories live under `/opt/t3-maintenance`, so
permanent rollback does not depend on the checkout that performed the install.

## Release a completed task's resource early (optional)

Settlement already authorizes cleanup automatically. Use `release` only when a
task is finished but not yet settled, and its thread history and worktree should
be preserved, but a specific disposable resource is no longer needed. A completed
task with no live activity can be adopted and released without archiving,
deleting or settling the thread. Release authorizes cleanup of that exact
resource only:

```sh
sudo t3-maintenance adopt --kind container --name <exact-name> \
  --task-id <completed-task-id> --role test --apply
sudo t3-maintenance release --kind container --name <exact-name> \
  --task-id <completed-task-id> --reason "task completed; keep history" --dry-run
sudo t3-maintenance release --kind container --id <full-immutable-id> \
  --task-id <completed-task-id> --reason "task completed; keep history" --apply
```

Release requires an adopted registry record, an exact resource identity, a
terminal non-live task and a non-empty reason. The task may still be resumable
and need not be archived or deleted. Release itself deletes nothing: it
authorizes cleanup of only that resource after its retention period and a fresh
task, registry and daemon revalidation. It never deletes the conversation,
worktree or any other resource. While a release is active the resource cannot
be re-adopted, and it is removed from cleanup consideration if the task resumes
or the release is revoked. Inspect the ledger with
`t3-maintenance resources`. Revoke a mistake before cleanup:

```sh
sudo t3-maintenance release --revoke <release-id> --by operator --apply
```

Unreleased, unsettled resources require either a verified deletion timestamp or
authoritative settlement, plus the retirement grace period. Release is the
explicit, resource-scoped alternative for a completed task whose conversation is
not settled yet. A release stops authorizing cleanup if the task resumes; it
becomes irrelevant once the task settles, because settlement authorizes cleanup
on its own.

## Uninstall

```sh
sudo ./uninstall.sh
```

Removes the timer, service, launcher and known maintenance files. Unknown files
are reported and left in place. T3 Code and Docker resources are untouched.

## Monitoring

```sh
systemctl status t3-maintenance.timer
systemctl list-timers t3-maintenance.timer
journalctl -u t3-maintenance.service --since '1 hour ago'
```

`monitor` is quiet when healthy. It prints JSON when there are warnings, a
critical condition, an inventory failure or a cleanup result. Exit code `1`
means critical pressure, a Docker inventory failure or a failed cleanup.

Critical warnings are rate-limited by `critical_cooldown_minutes`; the pressure
condition is still evaluated every run.

## Reports

- `/opt/t3-maintenance/state/reports/audit.json`
- `/opt/t3-maintenance/state/reports/cleanup.json`

Both are written atomically. Each cleanup report records thresholds, the disk
state before and after, pressure, planned/executed/protected/failed actions,
ownership decisions, reclaimed space, recovery result and warnings.

Useful fields:

| Field | Meaning |
| --- | --- |
| `result` | `ok`, `partial`, `blocked`, `skipped`, `disabled` or `dry-run`. |
| `command_result` | Whether issued commands succeeded. |
| `trigger_pressure` | Why cleanup was triggered (cleanup threshold or minimum free space). |
| `recovery_target` | Whether the target threshold and minimum free space are satisfied. |
| `recovery_result` | `target-met`, `insufficient`, `measurement-error` or `not-attempted`. |
| `reclaimed_kib` | Positive available-space delta on shared filesystems, or 0 when either measurement was incomplete. |
| `reclaimed_complete` | Whether both disk measurements were complete; `false` means no recovery number is claimed. |
| `ownership_decisions` | Why each owned resource was or was not eligible. |
| `failed` | Revalidation, recheck or command failures; Docker sweep blocking is called out. |

## Common failures

### Owned resources are always protected

Check, in order:

1. the resource has valid labels or an `adopt` record;
2. the record's task exists in T3 state;
3. the task is either deleted past `retired_task_grace_hours`, genuinely settled
   past the grace period, or the exact resource was released after a terminal,
   non-live run; archived, old or merely inactive threads are not enough;
4. for settlement, there is no live run/provider session/provider thread, pending
   runtime request, pending background work, newer `unsettledAt` or active
   snooze, and the latest run is terminal;
5. the resource is disposable and its role is not protected;
6. its retention period has elapsed;
7. no container references an image or attaches to a network;
8. the registry record is bound to the currently verified daemon and its
   instance fingerprint matches the live resource.

Run `t3-maintenance resources` and `t3-maintenance audit` for the exact reason.

### Docker endpoint not verified

```sh
docker context show
docker context inspect
docker info --format '{{.DockerRootDir}}'
```

Ensure the socket path is listed in `docker.allowed_endpoints`. Do not set both
`DOCKER_HOST` and `DOCKER_CONTEXT`.

### Docker runs metadata-only

`Docker daemon locality is unverified` means the socket is readable but the peer
could not be proven to be the native local `dockerd`. Reads and reports still
work; Docker mutations are refused. Common causes:

- a TCP/SSH proxy or forwarded socket in front of the daemon;
- a rootless or user-namespaced daemon outside the service's mount namespace;
- a containerized daemon whose root filesystem is not the host root;
- a replaced `dockerd` binary that no longer matches `/proc/<pid>/exe` (restart
  the daemon after a package upgrade).

Systemd socket activation is supported: verification resolves the listening
socket inode to the process that holds it.

### Registry corrupt

The registry is never overwritten when it cannot be loaded. Restore it from a
backup or inspect it by hand:

```sh
sudo cp /opt/t3-maintenance/backups/<id>/files/state/ownership.json \
  /opt/t3-maintenance/state/ownership.json
sudo chmod 600 /opt/t3-maintenance/state/ownership.json
```

### T3 state unavailable

Confirm the state database exists and the expected projection tables are
present. Until then, owned-resource deletion remains blocked by design. Report
inventory and uv-cache cleanup can still run.

### Disk target never reached

A cleanup can legitimately remove everything eligible and still not reach the
target. The report says `recovery_result: insufficient` and lists which
percentage or minimum-free requirement failed. The tool does not prune volumes,
worktrees or unowned resources to compensate.

## Local validation checklist

Before enabling a new stage on a live host:

```sh
sudo t3-maintenance audit
sudo t3-maintenance resources
sudo t3-maintenance cleanup --dry-run
systemctl is-active t3-maintenance.timer
systemctl is-active t3code
df -Pk /
```

Record disk before/after, the exact reviewed commit, the enabled stages and the
retention values. Keep ownership stages dry-run until the dry-run plans match
expectations across a full retention period.
