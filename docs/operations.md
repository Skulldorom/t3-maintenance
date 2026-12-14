# Operations

## First installation

```sh
git clone https://github.com/Skulldorom/t3-maintenance.git
cd t3-maintenance
sudo ./install.sh
sudo t3-maintenance status
sudo t3-maintenance audit
```

The default configuration is monitoring-only: `host_mode` is `shared`,
automatic cleanup is off, all automatic stages are off and
`lifecycle_dry_run` is on. The timer runs every `maintenance_interval_minutes`
(default 5); change the config value and re-run the installer to regenerate the
unit, or set `T3_MAINT_INTERVAL` for that install.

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

## Dedicated-host mode (explicit opt-in)

Use dedicated mode only for a single-tenant host where the operator accepts
managed lifecycle for completed test workloads and host caches. It adds
task-aware Docker cleanup, verified disposable test-volume removal, package/log/
runtime/browser lifecycle and staged pressure recovery. It never auto-enables
from migration and does not require manual labels on every resource, though
labels/registry adoption and attribution wrappers remain preferred evidence and
protection controls.

Enable deliberately:

1. Keep shared mode and run `audit`, `status`, `resources` and
   `cleanup --dry-run` to learn current inventory and reasons.
2. Back up the host/config if needed and review `config.example.json`.
3. Edit `config.json`: set `"host_mode": "dedicated"`, keep
   `"lifecycle_dry_run": true`, and enable only the stages you have reviewed:
   `abandoned-containers`, `unused-networks`, `disposable-volumes`,
   `unused-images`, `package-caches`, `logs`, `runtime-versions`,
   `browser-caches` (plus `docker-build-cache` if you want verified local
   BuildKit budget pruning). Set `"automatic_cleanup": true` only when you want
   the timer to run enabled stages (maintenance-only below pressure and staged
   recovery under pressure).
4. Review `t3-maintenance cleanup --dry-run` and `audit`. Confirm protected
   reasons (active/recent tasks, persistent volumes, restart policies, shared
   bind mounts, manifest references, current runtime, exclusions/capabilities).
5. Disable `lifecycle_dry_run` only after the plan matches expectations, then
   keep `automatic_cleanup` off for a manual reviewed run or enable it for the
   timer.

Recommended initial dedicated profile:

```json
{
  "host_mode": "dedicated",
  "lifecycle_dry_run": true,
  "automatic_cleanup": false,
  "automatic_stages": {
    "package-caches": true,
    "logs": true,
    "runtime-versions": true,
    "browser-caches": true,
    "abandoned-containers": true,
    "unused-networks": true,
    "disposable-volumes": true,
    "unused-images": true,
    "docker-build-cache": false
  }
}
```

Dedicated defaults: completed-task grace 30m, stopped containers 1h,
disposable volumes/networks 1h, unused images 24h, BuildKit 24h/2048 MiB,
package-cache retention 168h with per-cache budgets, logs 256 MiB total/24h
compression, runtime keeps current + rollback (`runtime_versions_keep` >= 2),
Playwright browser retention 30d. Critical-pressure retention values and
`critical_escalate_safe_caches` can shorten retention only for disposable
resources and safe cache entries.

Safety properties to verify in reports:

- volume removal is limited to verified disposable test volumes (explicit,
  anonymous attached only to disposable test containers, same-instance prior
  proof, or pending after those containers are removed); unclassified/persistent
  volumes, restart-policy database workloads and shared bind mounts stay
  protected. Explicit protection always wins, including for anonymous volumes;
- fresh BuildKit/tagged images remain protected by the freshest of config
  `Created` and daemon `LastTagTime`;
- running containers require completion + activity grace and are stopped
  gracefully before re-check/removal; stop failure blocks Docker removal;
- unassociated Docker resources fail closed while tasks are active and only
  reconcile on a verified idle host with explicit disposable proof (unused
  networks/unreferenced old images on proven idle host);
- worktrees, scratch folders, persistent OpenCode data, UV Python/tool installs
  and custom browser installs remain report-only;
- cache/log/runtime/browser targets revalidate path containment/symlinks,
  metadata tokens and references immediately before mutation.

Use `capabilities` to disable a lifecycle domain entirely and `exclusions`
(container/volume/image/network names/patterns and paths) for intentional
protections. Excluded/protected logs and caches do not count against managed
budgets and remain visible in reports.

## Automatic Docker attribution activation (recommended)

The installer writes transparent wrappers to `<base>/agent-bin/docker` and
`<base>/agent-bin/docker-compose`, but deliberately does not edit PATH or the
T3 Code service environment. To let task-created raw Docker and Compose
resources carry task-id/provenance labels from `T3CODE_THREAD_ID` (or a unique
read-only mapping of `OPENCODE_SESSION_ID` to a T3 conversation), prepend that
directory before `/usr/bin` in the T3 service and its agent/terminal children,
for example in a systemd drop-in or launcher environment:

```sh
# Example only: choose the environment file/service that launches T3 Code.
# PATH=/opt/t3-maintenance/agent-bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
sudo t3-maintenance attribution
```

Verify `attribution` reports both wrappers present, executable and marked, PATH
precedence active (wrapper `docker` is first on PATH), and `path_modified` is
`false` for the tool itself. The wrappers pass non-create commands through,
pre-create only missing named volumes with matching labels (never relabeling an
existing volume), generate a temporary Compose override from the resolved
`docker compose config --format json` while preserving explicit/auto-discovered
compose inputs, and refuse conflicting task/provenance labels. Unresolved
attribution leaves the original command untouched with no invented task labels.

Wrappers never authorize deletion by themselves: the lifecycle still requires a
verified completed task past grace, safe volumes/mounts/roles, no restart or
shared/persistent protections, retention and fresh revalidation. Named volumes
created through Compose/raw Docker get task/provenance labels only; they remain
protected unless they also carry an explicit disposable/test role or are adopted
for a completed task. An optional locked event ledger
(`state/provenance-events.json`) records sanitized wrapper-labelled Docker
event evidence; it is not required for normal attribution.

Limitations and manual adoption:

- Attribution cannot be proven when PATH activation is absent, the resource was
  created by an external/non-T3 process, worktree evidence disappeared, or
  multiple tasks/sessions are ambiguous. Such resources stay protected while
  tasks are active.
- For those cases, adopt the exact resource for a completed/retired task with a
  disposable test role (and adopt its named volume explicitly) before cleanup.
  Never adopt persistent databases or shared infrastructure as test resources.
- Use explicit protected roles/`disposable=false` for intentional keeps rather
  than relying on wrapper provenance.

```sh
sudo t3-maintenance adopt --kind container --name <exact-name> \
  --task-id <completed-task-id> --role test --apply
sudo t3-maintenance adopt --kind volume --name <exact-volume-name> \
  --task-id <completed-task-id> --role test --apply
```

## Race and concurrency expectations

Dedicated Docker cleanup refreshes T3 state before every stop/removal, stops
running containers gracefully and re-assesses them before removal, blocks all
remaining destructive Docker actions after a post-mutation resume detection,
and re-reads T3/registry/Docker before volume cleanup. There is no atomic
synchronization with T3 or agent processes: a resume in the final read-to-stop
window can receive the graceful stop, but post-stop validation prevents
removal; an already issued removal cannot be recalled. Keep retention/grace
conservative and use dry-run before enabling automatic cleanup.

Host cache/log/runtime/browser cleanup inspects `/proc` activity, revalidates
metadata and references and fails closed on unknown activity. The installed
root service inspects all UIDs; an unprivileged run inspects only its own UID,
making other-UID activity a documented limitation. If `/proc` access is denied
for a process in scope, affected cleanup stays blocked; do not disable the
activity check to force cleanup. Log compression verifies compressed data with
CRC and size checks after decompression,
locks/checks target metadata and preserves the source on failure; active logs
are never compressed or deleted. If safety cannot be established (for example
shared manual-only package-manager operations), the action remains report-only/
manual-only.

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

## Upgrading from v1 or v2

```sh
cd /path/to/trusted/checkout
git fetch --tags
git checkout <reviewed-commit-or-release>
sudo ./install.sh
```

The v1 baseline is available for inspection as tag `v0.1.0`
(`git show v0.1.0:t3-maintenance.py`). Do not check out v0.1.0 and then run its
installer if you intend to upgrade; run the new installer from the reviewed
checkout.

The installer backs up the live installation first, then migrates v1/v2 config
to schema v3. Shutdown is verified, activation and a health check must pass, and
any failure restores the prior files and timer/service state automatically. The
backup path is reported if manual recovery is needed. Expected migration notes:

- `host_mode` remains `"shared"`; enabling dedicated mode is never automatic;
- all new dedicated stages remain `false`;
- v2 settings are preserved (with conservative v3 defaults added for new keys);
- from v1, `docker-images` becomes `owned-images`, legacy host-wide
  `docker-build-cache` is disabled, thresholds/`automatic_cleanup`/`uv-cache`
  are preserved, `lifecycle_dry_run=true` and `min_free_gib=3.0` are added;
- schema v3 defaults fill new budget/retention/exclusion/capability settings.

Review `/opt/t3-maintenance/config.json` after upgrading. If you want a
conservative live profile, leave `host_mode="shared"` and only `uv-cache`
enabled until validated. Re-run the installer after changing
`maintenance_interval_minutes` so the timer unit is regenerated; installation
reports include the interval and host mode.

## Rollback

```sh
sudo ./rollback.sh
```

The latest pre-install backup is restored. To choose:

```sh
ls /opt/t3-maintenance/backups
sudo ./rollback.sh --backup <timestamp>-preinstall
```

Rollback restores previous package/config/state/units/launcher and attribution
wrappers recorded in the backup manifest; if the prior install had no
`agent-bin`, marker-owned wrapper files are removed, and unrelated files in that
directory are preserved. Removal refuses symlinked/non-marker destinations and
merges backups without clobbering unrelated files. Backups are pruned to the
five most recent entries. `rollback.sh`, `installer.py` and the backup
directories live under `/opt/t3-maintenance`, so permanent rollback does not
depend on the checkout that performed the install.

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

`monitor` is quiet when healthy in shared mode. It prints JSON when there are
warnings, a critical condition, an inventory failure or a cleanup result (in
dedicated mode with automatic cleanup enabled it reports the maintenance/cleanup
result each run). Exit code `1` means critical pressure, a Docker/inventory
failure or a failed/blocked/partial cleanup. In dedicated mode below pressure,
enabled stages run as maintenance-only (`recovery_result: not-required`) without
requiring a recovery target.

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
| `host_mode` | `shared` or `dedicated`. |
| `concurrency` | Reported `CONCURRENCY_MODEL` and residual race limitations. |
| `attribution` | Wrapper status/path precedence, provenance summary and manual attribution guidance. |
| `inventory` | Total/managed/unmanaged/protected records, scan completeness and warnings from `state/inventory.json`. |
| `lifecycle` | Per-kind Docker totals, eligible/pending/protected counts, reasons and inventory summary. |
| `reclaimable_by_category` | Estimated reclaimable bytes/human and eligible counts by category. |
| `active_task_protections` | Active tasks and their protected resource counts/reasons. |
| `planned_actions` | Inventory actions currently eligible (bounded list). |
| `unreachable_reasons` | Why recovery target was not met or why dry-run/monitor could not proceed. |
| `last_successful_maintenance` | Last successful maintenance timestamp (dry runs never overwrite it). |
| `service_health` | Read-only systemd timer/service active/enabled health and errors. |
| `budgets`, `exclusions`, `capabilities` | Effective policy reported for auditability. |
| `blockers` | Per-stage protected/skipped reasons, including over-budget or protected-log explanations. |

Persistent state files: `state/ownership.json` (adoption/release registry),
`state/inventory.json` (cross-restart resource tracking),
`state/maintenance.json` (last attempt/success) and optional
`state/provenance-events.json` (sanitized wrapper-labelled event evidence), all
private. A corrupted inventory or event ledger blocks/fails closed rather than
being overwritten; restore from backup or repair only while cleanup is not
active.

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

### Dedicated resources are protected

Use `status`/`audit` inventory reasons and `cleanup --dry-run` blockers. Common
causes: task still active/recent/resumable/snoozed, running container activity
below grace, stopped container/volume/network/image below retention, missing T3
state snapshot, unassociated resource while host has active tasks, persistent
or unclassified named volume, restart policy, shared bind mount outside task
worktree/scratch, shared/survive/pin/protected-role labels, configured
exclusion/capability, unresolved Playwright link/manifest, unknown/current T3
runtime, or incomplete/corrupt persisted inventory.

### Dedicated volume never selected

Unreferenced does not mean disposable. A named volume needs explicit disposable
labels/adoption or same-instance previously verified disposable history; an
anonymous volume qualifies only through a verified disposable test container.
Persistent/unclassified/non-local/restart-policy/shared volumes remain
protected. A volume still referenced by a disposable container is reported
protected/pending until the container stage removes it and the volume is
re-verified in the same sweep.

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
percentage or minimum-free requirement failed plus `unreachable_reasons` and
`blockers`. In shared mode it does not prune volumes/worktrees/unowned resources.
In dedicated mode it removes only verified lifecycle-eligible resources and
reports protected/unassociated/active reasons instead of bypassing safeguards.

## Isolated real-Docker integration validation

The repository test suite includes `tests/test_docker_integration.py`. On Linux
as root with `dockerd`/`docker` and locally available `redis:7-alpine` and
`postgres:16-alpine` images, it starts a private disposable `dockerd` on a
temporary Unix socket/data/exec root, verifies locality with the real verifier,
loads images read-only from the host image store, and reproduces abandoned
raw-Docker/Compose PostgreSQL/Redis test resources, persistent/restart/shared/
unknown/excluded protections, concurrent tasks, resume/identity races, remote/
incomplete discovery, critical pressure, wrapper build/BuildKit gating, manual
adoption and shared-mode conservatism. It never mutates the host Docker daemon
and skips cleanly when prerequisites are absent:

```sh
python3 -m unittest tests.test_docker_integration -v
```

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
