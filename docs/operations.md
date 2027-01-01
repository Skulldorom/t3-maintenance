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

The timer runs `monitor`. With `automatic_cleanup=true`, dedicated hosts also
run enabled maintenance stages below the pressure threshold. Automatic cleanup
preserves running containers.

## Dedicated-host mode (explicit opt-in)

Start with the shared defaults and read `audit`, `resources` and
`cleanup --dry-run`. Back up the configuration before editing. Initial profile:

```json
{
  "host_mode": "dedicated",
  "lifecycle_dry_run": true,
  "automatic_cleanup": false,
  "automatic_stages": {
    "anonymous-volumes": true,
    "abandoned-containers": true,
    "disposable-volumes": true,
    "unused-networks": true,
    "unused-images": true,
    "docker-build-cache": true,
    "package-caches": true
  },
  "dedicated": {
    "allow_unsynchronized_container_stop": false,
    "allow_unsynchronized_volume_removal": false
  }
}
```

Run `sudo t3-maintenance cleanup --automatic --dry-run` after setting
`automatic_cleanup=true` in a reviewed setup, or use `cleanup --dry-run` for a
manual plan. Confirm task activity, persistent and excluded resources, daemon
identity, and BuildKit builder. Turn off `lifecycle_dry_run` only after review.
`package-caches` runs only package managers' own cleanup commands. Log, runtime, and browser stages
are inventory/report-only even when requested. Defaults: cleanup 70%, critical
85%, target 60%, min free 3 GiB, interval 5m, grace 30m, stopped containers,
volumes and networks 1h, images 24h, BuildKit 2 GiB (normal retention 24h).

## Upgrading a dedicated host to 0.8.0

Install as before. Nothing new has to be enabled. Look at two things:

- `status` and `audit` now show the thresholds the monitor acts on, and with
  `monitoring.goal_used_gib` the distance to an optimisation goal. Set the
  [used-space levels](storage-management.md#used-space-targets) to what the host
  really retains.
- Commands for another Docker host no longer count as evidence, see
  [safety](safety.md#commands-for-another-docker-host).

Before a rollback to 0.7.0, remove `monitoring.goal_used_gib` from `config.json`,
or let `rollback.sh` restore the older file.

## Resetting Docker's storage

Docker can keep a few hundred MiB in `/var/lib/docker` and `/var/lib/containerd`
after every container, image and volume is gone: databases that never shrink, and
layers whose lease a crashed or foreign daemon left behind. This is not garbage of
tasks, so T3 Maintenance reports it and never removes it. `sudo ctr -n moby leases
ls` shows what holds layers. Integration tests must start their own containerd, as
the ones in this repository do, or they leave such leases on the host.

Stopping Docker and letting it start with empty folders is the supported way to
take the space back. It deletes **everything** in Docker, so do it only when
`docker ps -a`, `docker images -a` and `docker volume ls` are empty and no task
uses Docker. `/var/lib/containerd` can also serve other programs, such as
Kubernetes: `sudo ctr namespaces ls` must list only `moby` and `moby_history`.

1. Stop `t3-maintenance.timer`. Hold both locks for as long as it takes, so that
   neither a cleanup nor a wrapped Docker command starts in between, with
   `cd /opt/t3-maintenance` and then
   `flock maintenance.lock flock state/task-docker.lock sh reset.sh`.
   A wrapped command waits ten seconds and then fails, as Docker is down.
2. Stop `docker.socket`, `docker` and `containerd`.
3. Move both folders aside on the same disk. Create `/var/lib/docker` again (mode
   710) and copy `engine-id` into it, so that records about this daemon stay valid.
4. Start `containerd` and `docker`, then run, build and remove something.
5. Delete the old folders only now, and start the timer.

## Upgrading a dedicated host to 0.7.0

Install as before, then:

```sh
sudo t3-maintenance docker                                # whose is what
sudo t3-maintenance docker --keep KIND:NAME --reason WHY --apply
sudo t3-maintenance stages --enable task-docker --apply
```

Mark what must survive **before** you enable the stage. Images that a finished task
built go on the first run. Containers and volumes from before that moment wait for
`--approve`.

Before a rollback to an older version, disable the stage and remove
`docker.settled_grace_minutes` and `task-docker` from `config.json`, or let
`rollback.sh` restore the older file.

## Upgrading a dedicated host to 0.6.0

Install as for 0.5.0, then preview and enable the new stage. Two settings stay
off until you choose them, described in
[storage management](storage-management.md): `workspaces.compare_with_registry`
and `workspaces.restore_on_resume`.

```sh
sudo ./install.sh
sudo t3-maintenance lifecycle
sudo t3-maintenance stages --enable redundant-tools --apply
```

Before a rollback to 0.5.0, run `stages --disable redundant-tools --apply` and
remove `safeguards`, `restore_on_resume`, `compare_with_registry` and
`redundant-tools` from `config.json`
if you keep the newer file; `rollback.sh` restores the older one itself.

## Upgrading a dedicated host to 0.5.0

The installer merges new settings with their defaults and takes a backup. It
enables nothing.

1. Check that `runtime-versions` and `browser-caches` are `false`, unless you
   want them to remove files now.
2. Install, then read the preview. It changes nothing and gives a reason for
   every directory it keeps.

   ```sh
   sudo ./install.sh
   t3-maintenance version          # 0.5.0
   sudo t3-maintenance lifecycle
   ```

3. Enable one stage, run it once by hand, and check a finished workspace.

   ```sh
   sudo t3-maintenance stages --enable workspace-artifacts --apply
   sudo t3-maintenance lifecycle --apply
   ```

4. Resume a finished task and let its agent reinstall, or run
   `t3-maintenance restore WORKSPACE --apply`.
5. Set the used-space levels described in
   [storage management](storage-management.md#used-space-targets).

To stop, run `stages --disable workspace-artifacts --apply`. The next timer run
returns any directory whose removal was interrupted. To go back to 0.4.0, run
`sudo /opt/t3-maintenance/rollback.sh`. First make sure
`/opt/t3-maintenance/state/evicting` is empty, because 0.4.0 does not know that
directory. Removed dependencies come back only by reinstalling them.

## Upgrading a dedicated host to 0.4.0

No reinstall is needed. The installer keeps `config.json`, the ownership registry
and the inventory, and takes a backup first. The new stage stays off until you
enable it.

```sh
cd /path/to/trusted/checkout
git fetch origin
git checkout <reviewed-commit>
sudo ./install.sh
t3-maintenance version                                   # 0.4.0

# Preview, then enable.
sudo t3-maintenance stages --enable anonymous-volumes --enable package-caches
sudo t3-maintenance stages --enable anonymous-volumes --enable package-caches --apply
sudo t3-maintenance cleanup --dry-run
```

The timer uses the new settings at its next run. These must already hold for
automatic cleanup: `host_mode` is `dedicated`, `automatic_cleanup` is `true` and
`lifecycle_dry_run` is `false`. `stages` prints all three.

The first sweep after the upgrade starts the clock for every unused anonymous
volume, however old it is. Expect the first removals 60 minutes later, or 15
minutes later if the disk stays critical.

The upgrade installs `t3-maintenance-events.service` alongside the timer. The
timer starts and stops the collector, which polls Docker every five seconds
while the anonymous-volume stage is enabled on a dedicated host. Check
`systemctl status t3-maintenance-events.service` and the `docker_events` section
of the cleanup report if retention keeps restarting. The collector writes a
bounded, private checkpoint under the maintenance state directory. It performs
no Docker writes. A lost or unreadable checkpoint falls back to verified daemon
history where available.

Before enabling, check for anonymous volumes you want to keep:

```sh
docker volume ls --filter dangling=true --filter label=com.docker.volume.anonymous
```

Exclude one by adding its name to `exclusions.volumes`. To turn the stages off
again use `stages --disable ... --apply`. `sudo /opt/t3-maintenance/rollback.sh`
restores 0.3.0 with its configuration.

## Anonymous volumes

Images such as PostgreSQL and Redis declare a `VOLUME`. Docker creates an
anonymous volume for every container started from them, and `docker rm` without
`-v` leaves it behind. Docker does not copy the container's labels to the volume,
so nothing links it to a task afterwards. That is why the stage does not ask for
a task.

A volume is removed only when all of this holds:

- Docker's `com.docker.volume.anonymous` label, a generated 64-hex name, the
  `local` driver without options, local scope and the standard mountpoint agree;
- it has no other labels (Testcontainers' labels are allowed), no protected role,
  no exclusion, and does not itself name an unfinished task;
- no container references it, including stopped ones and bind mounts of its
  directory, and no host process has a file open in it;
- maintenance has seen it unused for the whole retention period. Creation time is
  never used. The clock restarts when the volume is mounted, even briefly between
  two sweeps, when it is recreated, or when the daemon changes;
- every check passes again immediately before `docker volume rm NAME`.

`anonymous_volumes` in every report counts eligible, waiting, protected and
removed volumes with their sizes.

### Clean up at the source

Maintenance is a safety net. Test code should not leave volumes behind:

- `docker run --rm` and `docker rm -v` also remove anonymous volumes;
- `docker compose down -v` removes a test project's volumes, **including named
  ones**, so use it only for test projects;
- keep Testcontainers' Ryuk enabled (do not set `TESTCONTAINERS_RYUK_DISABLED`);
- mount a `tmpfs` over the image's declared volume for databases that never need
  to persist, for example `--tmpfs /var/lib/postgresql/data` for PostgreSQL 16.

### What attribution can and cannot see

| Created by | Labelled with the task |
| --- | --- |
| `docker run/create`, `network create`, `volume create` through the wrapper | yes |
| The same with a short option containing `l`, such as `-l` | no, passed through unchanged |
| `docker compose`, `docker build` | no |
| Testcontainers and other API clients | no, they use the socket directly |
| `/usr/bin/docker` by absolute path, or a PATH without the wrapper | no |
| Anonymous volumes from an image's `VOLUME` | no; reports show the last container |

## Attribution setup and verification

Prefer task-local activation first. In the actual task shell:

```sh
saved_path=$PATH
export PATH=/opt/t3-maintenance/agent-bin:$PATH
command -v docker
t3-maintenance attribution
# Restore after the test:
export PATH=$saved_path
```

`attribution` reports the caller's PATH. Running it via `sudo` does not prove
an agent's environment. Verify from actual provider tool subprocesses and
terminals. Absolute Docker paths, direct Engine API use, independently launched
providers, Compose and Buildx bypass injection. Do not activate PATH globally
until provider inheritance has been verified. The installed config is private
and peer verification needs access to root-owned daemon process metadata. The
root service/agent path was inspected; non-root attribution is not supported
when either check cannot be performed. The wrapper then passes through without
adding labels. Do not relax file or process protection to enable attribution. If the administrator later chooses a
systemd override, preserve the unit's existing PATH, prepend the wrapper path in
an isolated named drop-in, and review the change before daemon-reload or restart.
Rollback removes only that drop-in and restores the previous PATH at the next
approved restart. No installer step writes that drop-in or restarts T3.

For a test-only task command, substitute its verified T3 thread ID when direct
`T3CODE_THREAD_ID` is unavailable:

```sh
T3_MAINT_DISPOSABLE_TASK="$T3CODE_THREAD_ID" docker create --name my-test-redis redis:7-alpine
```

A matching value in dedicated mode authorizes classification of that
container's writable layer and eligible anonymous mounts, not a stop or an
immediate deletion. A stopped test resource is the safe default. For Compose,
put explicit task/disposable labels in a test-only Compose file or shared test
label template. For a named temporary volume, define its own labels at creation
or adopt the exact instance. Do not retrofit database or cache data as disposable.
Existing adopted volumes whose tokens predate the stronger volume fingerprint
must be re-adopted only after reviewing the current exact instance.

## Live compatibility evidence

Read-only inspection on the dedicated host found `t3code.service` running as
root under `/usr/bin/node`, with a separate Claude drop-in and no maintenance
wrapper directory on the running service or sampled agent PATHs. Sampled
OpenCode tools/shells had `OPENCODE_SESSION_ID` but not `T3CODE_THREAD_ID`;
three distinct sampled native IDs each mapped uniquely in
`/opt/t3code/userdata/statev2.sqlite`. T3 Code v0.1.16 sources describe direct
thread environment for terminal, ACP and Codex paths; live inheritance was not
verified across those providers. No supported public Docker lifecycle hook,
shared lease, or execution lock was found. Service startup/configuration were
inspected, not modified, and no live restart was performed.

## Quarantine recovery

Inspect `quarantine.entries` in `resources`, `audit`, or cleanup reports. Entries
are discovered at managed roots and one directory level below; deeper legacy
log directories may need a separate read-only search. The `.json` sidecar, when
present, gives original and quarantine paths and the previous identity. A sidecar
can also remain after restoration or a crash before the move. Older orphan
contents without metadata are never treated as disposable. Stop cooperating
writers before recovery, compare both paths, and preserve both versions. Never
use an overwrite rename to restore. If uncertain, copy the retained data to a
new reviewed recovery path and leave the original intact.

## Race and concurrency expectations

Dedicated Docker cleanup refreshes T3 state before every stop/removal, stops
running containers gracefully and re-assesses them before removal, blocks all
remaining destructive Docker actions after a post-mutation resume detection,
and re-reads T3/registry/Docker before volume cleanup. There is no atomic
synchronization with T3 or agent processes: a resume in the final read-to-stop
window can receive the graceful stop, but post-stop validation prevents
removal; an already issued removal cannot be recalled. Keep retention/grace
conservative and use dry-run before enabling automatic cleanup.

Logs, runtimes, browsers and caches without a native command are inventory only:
an activity scan cannot exclude a late writer. Native cache commands name the
inspected cache path explicitly (pnpm's is compared instead) and refuse
overlapping protected/excluded paths. uv and APT take their own lock. npm, npx,
pip and pnpm do not, so they run only when no such process is active; an install
that starts in that instant can fail and needs a retry. `disposable-volumes`
removal is separately opt-in because Docker removes by name
without compare-and-delete. Enable it only if test volume names are unique and
operators and agents will not reuse names during maintenance. Do not enable
running stops for workloads that must resume with their running state intact.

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
| `recovery` | Measured space recovered, space still needed per filesystem and whether each target is met. |
| `unresolved_pressure` | Present only when cleanup ran and critical or minimum-free pressure remains. |
| `anonymous_volumes` | Eligible, waiting, protected and removed anonymous volumes with sizes. |
| `cache_budgets` | Usage against budget per cache, whether the budget is enforced, partial or advisory, and why it was kept. |
| `remaining_protected` | What was kept, largest first, with reasons and a suggested action. |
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

An anonymous volume needs the `anonymous-volumes` stage; see
[Anonymous volumes](#anonymous-volumes). For every other volume, unreferenced does
not mean disposable. A named volume needs explicit disposable
labels or adoption. An anonymous volume can also qualify through a verified
disposable test container that mounted it anonymously, or daemon-bound history
for that same instance. Mounting an existing anonymous volume by name does
not inherit disposal intent. The separate removal opt-in must also be enabled.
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
`blockers`. `remaining_protected` lists the largest kept categories and what you
can do about each. In shared mode it does not prune volumes/worktrees/unowned resources.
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
adoption, shared-mode conservatism, recovery from orphaned anonymous volumes and
emptying the build cache while a build runs. It never mutates the host Docker daemon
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
