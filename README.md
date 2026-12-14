# t3-maintenance

[![CI](https://github.com/Skulldorom/t3-maintenance/actions/workflows/ci.yml/badge.svg)](https://github.com/Skulldorom/t3-maintenance/actions/workflows/ci.yml)

A small, safety-first resource lifecycle companion for a self-hosted
[T3 Code](https://github.com/pingdotgg/t3code) installation.

> **Unofficial.** This project is not maintained by the T3 Code authors. It is a
> temporary companion for installations that need predictable disk maintenance
> before upstream resource lifecycle support
> ([pingdotgg/t3code#46700](https://github.com/pingdotgg/t3code/pull/46700)) is
> released.

Version 3 keeps the conservative, ownership-aware shared-host default from v2
and adds an explicit, opt-in `dedicated` host mode for single-tenant T3 Code
hosts. Shared mode still removes Docker resources only when ownership is
explicit, the owning task is retired or genuinely settled, and every safety
check passes; volumes, worktrees, scratch folders, Playwright browsers,
package caches and globally installed packages remain **report-only**.
Dedicated mode adds a task-aware, persistent inventory and staged lifecycle for
completed-task containers, disposable test volumes, temporary networks, unused
images, BuildKit/cache budgets, logs, T3 runtime versions and unreferenced
Playwright browser installations. Dedicated mode is never enabled by migration:
it requires an explicit `host_mode: "dedicated"` opt-in and per-stage flags.

Broad Docker pruning (`docker system prune`, `docker image prune --all`,
`docker volume prune`) is never run. Docker never removes a resource with
`--force` in shared mode or for dedicated container/network/volume/image
removal. A running container can be stopped gracefully only in dedicated mode
after completion, activity-age and disposable/resource proof. Host-wide BuildKit
pruning stays off unless explicitly configured.

Version 1 is preserved as tag [`v0.1.0`](https://github.com/Skulldorom/t3-maintenance/tree/v0.1.0).

## What changed in v3

- **Explicit dedicated-host mode.** `host_mode` defaults to `"shared"`. v1/v2
  configs migrate to v3 with `host_mode="shared"`, the legacy stages preserved
  and every new dedicated stage disabled.
- **Persistent resource inventory.** `state/inventory.json` tracks first/last
  seen, instance tokens, task association/evidence, ownership hints, shared and
  survival flags, reclaimable estimates, protection reasons and recent action
  outcomes across restarts and incomplete scans. Missing scans are recorded as
  unknown rather than treated as deletions.
- **Task-aware Docker lifecycle.** Dedicated mode classifies containers,
  networks, images and volumes from labels, registry records, T3 worktree and
  scratch mounts and volume attachments. It tracks completed-task grace,
  stopped/running activity, shared/survive-completion/pinned/protected-role
  protections and image/network/volume references. Image freshness considers
  the daemon's `LastTagTime` as well as config creation time, because BuildKit
  can retain the base image's old `Created` timestamp. Resources without
  reliable task association fail closed while tasks are active; verified
  idle-host reconciliation still requires explicit disposable proof.
- **Automatic attribution wrappers.** The installer writes transparent
  `docker`/`docker-compose` wrappers under `<base>/agent-bin` that inject
  task-id/provenance labels from `T3CODE_THREAD_ID` or a unique read-only
  OpenCode-session mapping in T3 state. Raw Docker runs pre-create missing named
  volumes with those labels (existing volumes are never relabeled); Compose runs
  merge a generated override over the resolved config. Labels remain evidence,
  never blind deletion permission, and named volumes still require an explicit
  disposable/test role or adoption. PATH is never modified automatically; the
  operator activates wrappers explicitly and can inspect status with
  `t3-maintenance attribution`.
- **Bounded concurrency safety.** Dedicated Docker actions refresh T3 state
  immediately before stopping/removing and re-block remaining destructive
  Docker actions if a task resumes or an idle host becomes active after a
  mutation. Host cache/log/runtime/browser actions inspect `/proc` activity,
  revalidate metadata and references, lock/compress logs safely with integrity
  verification, and preserve source files on failed compression. The residual
  non-atomic race is documented below.
- **Explicit protection fixes.** Anonymous-volume protection can no longer be
  bypassed by a disposable container: explicit, shared, persistent, pinned,
  restart-policy and unclassified protections always win. Reports and inventory
  include structured `protected_reason_categories` alongside human reasons.
- **Isolated real-Docker integration coverage.** The test suite includes a
  real private `dockerd` integration harness (temporary socket/data/exec roots,
  never the host daemon for mutations) that reproduces abandoned agent-created
  PostgreSQL/Redis raw-Docker and Compose workloads, volumes, images, resumable
  conversations, races and fail-closed cases. It skips cleanly when local Docker
  images/prerequisites are unavailable.
- **Verified disposable volumes only.** Named persistent/unclassified volumes
  are protected. Anonymous or explicitly disposable test volumes require a
  completed task (or verified same-instance inventory history / idle-host
  proof), no remaining references and fresh revalidation. Volumes pending
  removal of their referencing containers are reported protected until those
  containers are removed and the volume is re-verified.
- **Graceful abandoned-container handling.** A running disposable container
  belonging to a completed task can be stopped gracefully with
  `docker stop --time <timeout>` only after its activity is past grace, then
  re-assessed before `docker rm`. There is no forced removal; a stop failure
  blocks remaining Docker actions.
- **Staged pressure orchestration.** Dedicated cleanup orders safe stages:
  abandoned containers, unused networks, pending/disposable volumes, unused
  images, BuildKit cache, package caches, logs, browser installations and old
  runtime versions. It measures actual `df` recovery before/after actions, stops
  once both percent and minimum-free targets are met, and shortens retention
  only for already-disposable resources under critical pressure.
- **Budgets and host maintenance.** BuildKit has a 2 GiB default budget; package
  caches have per-cache budgets and entry-by-entry age/budget cleanup (only uv
  uses its native `uv cache prune`); logs are rotated/compressed and expired
  with a total budget; T3 runtime versions retain the active version plus
  rollback; unreferenced Playwright browser revisions are removed only when no
  manifest or `.links` reference remains. Persistent OpenCode data and UV
  Python/tool installations are always protected.
- **Richer status, audit and cleanup reporting.** Reports include host mode,
  disk/pressure/target, inventory totals and managed/unmanaged/protected counts,
  protected reasons, reclaimable estimates by category, active-task
  protections, budgets, planned actions, unreachable reasons, last successful
  maintenance, service/timer health, capabilities and exclusions. JSON remains
  compatible for existing fields; dry runs are non-destructive.
- **Config-driven timer interval.** `maintenance_interval_minutes` (default 5)
  controls the installed systemd timer; `T3_MAINT_INTERVAL` can override it at
  install time.
- **Explicit protection controls.** `capabilities`, `exclusions` (names/patterns
  for containers, volumes, images, networks and paths), `protected_paths` and
  per-resource protected roles/`disposable=false`/shared/survive-completion/pin
  labels all fail closed.

## What changed in v2

- **Ownership registry** with immutable Docker IDs and explicit `adopt`.
- **Label compatibility** with T3 Code's `io.t3code.*` labels.
- **Read-only T3 state snapshot** used only to decide whether a task is retired
  or genuinely settled.
- **Settlement-aware cleanup authorization.** When T3 records a conversation as
  settled (`settledOverride=settled` with a verified `settledAt`), its owned
  disposable resources become eligible automatically after the retirement grace
  period. No per-resource release is needed. Inactivity, age or archiving alone
  never counts as settlement, and an unsettled or resumed conversation keeps its
  resources protected.
- **Repeatable inventories** for Docker, caches, worktrees, scratch, Playwright
  and global packages.
- **Conservative migration** of v1 configuration. Legacy host-wide
  `docker image prune --all` intent becomes ownership-aware `owned-images`;
  host-wide BuildKit pruning stays disabled until explicitly opted in.
- **Dry-run by default for new destructive stages.** `lifecycle_dry_run=true`
  blocks every new destructive stage even when a manual cleanup is requested.
- **Honest reporting.** Reclaimed space is an available-space delta, not a sum
  of estimated resource sizes. Incomplete measurements never produce a
  "recovered" result.
- **Verified daemon locality.** Linux peer credentials plus the listening
  socket's owning process, executable and mount/root namespace must prove the
  native local `dockerd`. Proxied, forwarded, rootless or unverifiable daemons
  fall back to metadata-only reads and cannot mutate Docker resources.
- **Ordered just-in-time revalidation before every Docker mutation.** The exact
  resource instance is inspected, T3 state and the ownership registry are
  re-read, protection is re-evaluated, the daemon identity/locality is re-proven,
  disk and recovery target are rechecked, and only then is the exact ID removed.
  A replaced or recreated resource fails closed instead of inheriting stale
  authorization.
- **Auditable, revocable release.** Settlement authorizes cleanup automatically,
  but an operator can still explicitly release a specific adopted resource from a
  completed task without deleting the resource or T3 history. An active release
  protects the resource from label-based ownership and re-adoption until it is
  revoked, and it stops authorizing cleanup if the task resumes.
- **Transactional installation.** Shutdown is verified, activation and a health
  check must pass, and the prior files and service state are restored on any
  failure. The installed `rollback.sh` and backups make recovery independent of
  the checkout used for installation.

## Requirements

- Linux with systemd and Python 3.9+.
- A local Docker daemon reachable through a Unix socket.
- T3 Code installed on the same host if you want ownership checks to prove that
  a task is retired.
- Root for installation, upgrade, rollback and uninstall.

The runtime uses only the Python standard library. Docker, cache and git
operations use documented command-line interfaces and never a shell string.

## Install or upgrade

Run from a trusted checkout. No remote script is downloaded or executed.

```sh
git clone https://github.com/Skulldorom/t3-maintenance.git
cd t3-maintenance
sudo ./install.sh
```

The installer:

1. validates the destination and the installed configuration;
2. backs up the current installation, state and systemd units under
   `/opt/t3-maintenance/backups/`;
3. stops the timer and service and verifies both are inactive;
4. installs the package and rewrites the units;
5. installs attribution wrappers under `<base>/agent-bin` if they can be
   created safely (PATH and the T3 service environment are not modified);
6. starts and enables the timer, then runs an installed-entrypoint health check;
7. on any failure, restores the prior files, wrappers and recorded timer/service
   state, and reports where the backup was preserved.

It is idempotent. An existing `config.json`, ownership registry and report
history are preserved.

Custom layout:

```sh
sudo env \
  T3_MAINT_BASE=/opt/t3-maintenance \
  T3_MAINT_BIN=/usr/local/bin \
  T3_MAINT_SYSTEMD_DIR=/etc/systemd/system \
  T3_MAINT_INTERVAL=5min \
  ./install.sh
```

`T3_MAINT_INTERVAL` accepts values such as `300s`, `5min` or `1h` and
overrides the unit interval for that install. Without it, the installer uses
`maintenance_interval_minutes` from the validated config (default `5` minutes,
range 1-1440). Re-run the installer after changing the config interval so the
unit is regenerated.

### Roll back

```sh
sudo ./rollback.sh                 # most recent pre-install backup
sudo ./rollback.sh --backup <id>   # a specific backup directory name
```

A rollback restores the previous package, configuration, state, units and
launcher from `backups/<id>/`, restores the timer/service state recorded in the
backup manifest, and health-checks the restored entrypoint. `rollback.sh` and
`installer.py` are installed under `/opt/t3-maintenance`, so rollback does not
depend on the checkout that performed the installation. Keep the backup
directory if the original checkout disappears.

Installation is transactional. If activation or the health check fails, the
installer restores the prior files and service state automatically and leaves
the backup in place for a manual retry.

### Uninstall

```sh
sudo ./uninstall.sh
```

Uninstall stops and removes the maintenance timer, service, launcher and known
maintenance files, including the installed package, `config.json`, `state/` and
`backups/`. Unrecognized files in the installation directory are left untouched
and reported. T3 Code data, worktrees, scratch folders and Docker resources are
never modified. Back up anything you need from `state/` before uninstalling.

## Configuration

The installed configuration is `/opt/t3-maintenance/config.json`. Start from
[`config.example.json`](config.example.json). Unknown keys, duplicate JSON keys,
wrong types and unsafe paths are rejected.

```json
{
  "config_version": 3,
  "host_mode": "shared",
  "cleanup_threshold": 70,
  "critical_threshold": 85,
  "target_threshold": 60,
  "min_free_gib": 3.0,
  "maintenance_interval_minutes": 5,
  "automatic_cleanup": false,
  "lifecycle_dry_run": true,
  "automatic_stages": {
    "owned-containers": false,
    "owned-networks": false,
    "owned-images": false,
    "docker-build-cache": false,
    "uv-cache": false,
    "abandoned-containers": false,
    "unused-networks": false,
    "unused-images": false,
    "disposable-volumes": false,
    "package-caches": false,
    "logs": false,
    "runtime-versions": false,
    "browser-caches": false
  },
  "allow_host_buildkit_prune": false,
  "retention_hours": {
    "containers": 12,
    "networks": 12,
    "images": 24,
    "build_cache": 24
  },
  "build_cache_keep_mib": 512,
  "critical_cooldown_minutes": 60,
  "recent_protection_hours": 24,
  "retired_task_grace_hours": 24,
  "dedicated": {
    "retention_minutes": {
      "completed_task_grace": 30,
      "stopped_containers": 60,
      "volumes": 60,
      "networks": 60,
      "images": 1440,
      "build_cache": 1440,
      "logs": 10080,
      "runtime_versions": 20160,
      "browsers": 43200
    },
    "critical_retention_minutes": {
      "completed_task_grace": 5,
      "stopped_containers": 15,
      "volumes": 15,
      "networks": 15,
      "images": 360,
      "build_cache": 360,
      "logs": 1440,
      "runtime_versions": 1440,
      "browsers": 1440
    },
    "buildkit_budget_mib": 2048,
    "cache_budgets_mib": {
      "npm": 1024,
      "npx": 512,
      "pnpm": 512,
      "uv": 1024,
      "pip": 512,
      "corepack": 256,
      "apt": 256,
      "t3_compile": 256,
      "opencode": 256
    },
    "cache_retention_hours": 168,
    "log_max_total_mib": 256,
    "log_compress_after_hours": 24,
    "runtime_versions_keep": 2,
    "stop_timeout_seconds": 10,
    "critical_escalate_safe_caches": true
  },
  "capabilities": {
    "docker": true,
    "buildkit": true,
    "package_caches": true,
    "logs": true,
    "runtime_versions": true,
    "browser_caches": true
  },
  "exclusions": {
    "containers": [],
    "volumes": [],
    "images": [],
    "networks": [],
    "paths": []
  },
  "docker": {
    "allowed_endpoints": [
      "unix:///var/run/docker.sock",
      "unix:///run/docker.sock"
    ]
  },
  "ownership": {
    "label_prefix": "io.t3code",
    "owner": "t3code"
  },
  "protected_paths": []
}
```

Thresholds must satisfy
`target_threshold < cleanup_threshold < critical_threshold`. Defaults are 70%
cleanup, 85% critical, 60% target and 3 GiB minimum free.

Cleanup starts under pressure when disk usage is at or above `cleanup_threshold`
**or** free space is below `min_free_gib`. In dedicated mode, under-pressure
cleanup stops when both the percentage target and the minimum-free target are
met; critical pressure may also escalate safe cache reclamation and use
`dedicated.critical_retention_minutes` for already-disposable resources. Below
pressure, dedicated mode runs a maintenance-only sweep for enabled stages so
completed-task resources past grace, cache budgets, log rotation/expiry and
retained runtime versions are maintained without waiting for pressure.

`automatic_cleanup` is the master switch for the timer. `automatic_stages`
selects which reviewed stages may run automatically. `lifecycle_dry_run` blocks
every destructive stage except the inherited `uv-cache` stage, including manual
runs, until an operator explicitly disables it. All dedicated stages
(`abandoned-containers`, `unused-networks`, `disposable-volumes`,
`unused-images`, `package-caches`, `logs`, `runtime-versions`, `browser-caches`)
require `host_mode="dedicated"` and default to `false`.

`docker-build-cache` in shared mode is host-wide BuildKit pruning and
additionally requires `allow_host_buildkit_prune=true`. In dedicated mode it
uses the configured BuildKit retention and `dedicated.buildkit_budget_mib`
(default 2048 MiB) only through the verified local builder gate. Broad Docker
pruning and named-volume pruning are never used.

`dedicated` configures retention/budgets (completed-task grace 30m, disposable
stopped containers 1h, volumes/networks 1h, images 24h, BuildKit 24h, cache
retention 168h, log max 256 MiB with 24h compression, runtime keep current +
rollback, browser retention). `capabilities` can disable a stage, and
`exclusions` protects matching resources or paths from cleanup. Excluded or
protected logs/caches are reported separately and are not counted against
managed cleanup budgets.

### Migrating from v2

v2 configs validate as v3 automatically. Migration preserves v2 settings and
enables nothing new: `host_mode` stays `"shared"`, all dedicated stages stay
`false`, and thresholds/defaults not present in v2 are filled with the v3
defaults. The original config is backed up by the installer before rewriting.
Enabling dedicated mode is a deliberate operator edit after reviewing
`status`, `audit` and `cleanup --dry-run`.

## Task attribution wrappers (optional PATH activation)

T3 Code exports `T3CODE_THREAD_ID` to agent/terminal children. Some provider
runtimes, such as a shared OpenCode server, launch tools without that variable
but export `OPENCODE_SESSION_ID`; T3's read-only state database maps that native
session id uniquely back to a conversation. The installer creates two wrapper
files under `/opt/t3-maintenance/agent-bin/` (`docker` and `docker-compose`) but
does **not** modify PATH or the T3 service environment.

To activate attribution for task-created resources, prepend that directory to
`PATH` in the T3 Code service and/or agent/terminal environment before
`/usr/bin`, then verify:

```sh
sudo t3-maintenance attribution
```

The wrappers:

- inject `<label_prefix>.task-id` and `<label_prefix>.provenance`
  (`cli-wrapper` or `compose-wrapper`) on container/network/volume create and
  build actions; non-create commands pass through unchanged;
- pre-create a missing named volume with matching labels before raw
  `docker run/create` so the daemon uses that labelled volume; an existing
  volume is never modified or relabeled;
- for Compose `up/create/run`, resolve `docker compose config --format json`,
  generate a temporary override that adds the labels to services and managed
  (non-external) volumes/networks, preserve explicit/auto-discovered compose
  files and global options, then execute the real Docker CLI;
- pass the original command untouched when no task can be resolved or when
  attribution is ambiguous; conflicting existing task/provenance labels fail
  with a non-zero wrapper error instead of guessing;
- never delete anything. Labels are attribution evidence only. A named volume
  with only wrapper task/provenance labels remains protected until it carries
  an explicit disposable/test role or is adopted for a completed task.

An optional locked Docker event ledger (`state/provenance-events.json`) can be
populated from sanitized, wrapper-labelled Docker events by the provenance API.
It is audit evidence, not required for attribution, and raw unlabelled events
are skipped. If PATH activation is not possible, or a resource was created by an
external/non-T3 process or its worktree mount is gone, automatic attribution may
be impossible: use explicit `adopt` with the exact resource and completed task
(or mark an intentional keep with a protected role/`disposable=false`). A
container with no labels and no verified worktree/scratch mount is only treated
as disposable on a proven idle host when explicit disposable proof exists;
otherwise it stays protected.

## Commands

```sh
sudo t3-maintenance status                 # compact JSON status
sudo t3-maintenance attribution            # wrapper PATH status, ledger and manual guidance
sudo t3-maintenance audit                  # full inventory; persists a private report
sudo t3-maintenance resources              # ownership registry and Docker decisions
sudo t3-maintenance cleanup --dry-run      # plan only, no mutations
sudo t3-maintenance cleanup                # respects lifecycle_dry_run
sudo t3-maintenance cleanup --force        # ignore disk pressure, not safety checks
sudo t3-maintenance cleanup --automatic    # only configured automatic stages
sudo t3-maintenance monitor                # timer entry point; quiet when healthy
t3-maintenance version                     # package version
```

Ownership release is explicit and never deletes the resource:

```sh
t3-maintenance release --kind container --name old-test-container \
  --task-id <completed-task-id> --reason "task completed; keep history" --dry-run
t3-maintenance release --kind container --id <full-immutable-id> \
  --task-id <completed-task-id> --reason "task completed; keep history" --apply
t3-maintenance release --revoke <release-id> --by operator --apply
```

`status`, `audit`, `resources`, `cleanup`, `adopt` and `release` print JSON.
Reports are written atomically with mode `0600` under
`/opt/t3-maintenance/state/reports/`.

`status`, `audit` and `cleanup --dry-run` report host mode, disk/pressure/target
state, total inventory, managed/unmanaged/protected counts, protected reasons,
reclaimable estimates by category, active-task protections, budgets, planned
actions, unreachable reasons, last successful maintenance and timer/service
health. Dry runs plan exactly what would run without mutating Docker,
filesystems or persistent inventory. Existing JSON fields remain available;
new fields are additive.

Exit codes:

- `0`: success, dry run, or intentionally skipped;
- `1`: blocked/partial cleanup, Docker inventory failure, or critical pressure;
- `2`: invalid configuration, unsafe request, or internal maintenance error.

## Host modes

### Shared mode (default)

Shared mode is the conservative v2 model. Only Docker resources with explicit
`io.t3code.*` ownership labels or an explicit registry adoption are eligible,
and only after the owning task is retired or genuinely settled or the exact
resource was explicitly released. Volumes are always report-only. Package
caches except native `uv cache prune`, logs, browser installations and runtime
versions are report-only. No container is stopped.

### Dedicated mode (explicit opt-in)

Dedicated mode is intended for a single-tenant T3 Code host where the operator
accepts lifecycle management for abandoned test workloads and host caches. It
still reuses the shared ownership registry, release ledger, locking, audit,
daemon locality and fail-closed checks, and it never requires manual labels for
every Docker resource.

Resource association uses reliable evidence only:

- ownership labels (including transparent wrapper task-id/provenance labels) or
  an adopted registry record;
- task worktree/scratch bind mounts or compose `working_dir` matching verified
  T3 thread worktrees;
- volumes attached to a task-associated container;
- verified idle-host reconciliation for explicitly disposable unassociated
  containers/volumes, and for unused non-builtin networks/unreferenced images
  only when the host is proven idle.

Anything ambiguous (conflicting labels, malformed safety labels, multiple task
owners, missing T3 state, unknown mount, unverified instance identity) fails
closed and is reported with a reason. A shared, `survive-completion`, pinned,
protected-role or `disposable=false` resource is always protected. Named
persistent/unclassified volumes, restart-policy services, bind mounts outside a
verified task worktree/scratch and non-local volume drivers protect both the
container and volume. Worktrees and scratch folders are never deleted.

Task completion requires a verified terminal latest run with no live execution,
provider, runtime-request or background work, not snoozed/reopened after
settlement, and past `dedicated.retention_minutes.completed_task_grace` (30m by
default, measured from the latest verified completion/activity timestamp). A
running disposable container additionally requires its latest start/activity to
be past grace before a graceful `docker stop --time` and immediate re-check;
stopped containers require `stopped_containers` retention (1h).

Volumes are removed only when verification proves a disposable test volume and
all references are gone. An unreferenced volume is not automatically disposable:
it needs explicit disposable classification or previously verified same-instance
inventory history; anonymous volumes attached only to a verified disposable test
container can qualify. A volume still attached to containers becomes a pending
candidate only when those containers are planned/removed in the same sweep, and
is re-verified immediately before `docker volume rm`. Unclassified, persistent,
pinned, shared, survive-completion or non-local volumes and volumes used by
protected workloads are never removed. Disposable volumes older than retention
(1h) may be removed from their creation time; persistent database volumes remain
protected.

Host lifecycle stages maintain:

- **package caches**: per-cache budgets and retention with entry-by-entry cleanup
  for npm/npx/pnpm/pip/Corepack/APT/T3 compile/OpenCode caches; only uv uses its
  concurrency-safe native `uv cache prune`. Persistent OpenCode data and UV
  Python/tool installations are report-only.
- **logs**: active files are never removed/compressed; rotated files are
  compressed after the compression threshold, expired compressed/rotated files
  beyond retention are deleted, and managed rotated logs are pruned oldest-first
  to meet `log_max_total_mib`. Excluded/protected logs are excluded from managed
  budget pressure.
- **runtime versions**: current running/recorded T3 version plus at least one
  rollback version (`runtime_versions_keep`, minimum 2) are retained; older
  versions past retention may be removed. Unknown current version fails closed
  and protects all versions.
- **browser caches**: unreferenced Playwright browser revisions past retention
  may be removed. Any manifest reference from runtime versions, project roots or
  worktrees, or any unresolved/malformed/symlinked `.links` metadata protects all
  browsers. Custom/unrecognized installations are report-only.

Every filesystem mutation re-validates the target just before deletion:
symlink/ancestor checks, managed-root containment, protected/excluded path
checks, instance token and mtime/size/size re-check, and fresh reference
re-evaluation for runtime/browser resources. Cache/log cleanup inspects `/proc`
for same-UID activity, protects active/open/downloading/partial entries and
fails closed when activity cannot be determined; when maintenance runs
unprivileged, other-UID processes are outside the scanner's visibility, and
processes protected from `/proc` inspection by ptrace/LSM restrictions
(`EPERM`/`EACCES`) are counted as skipped; these are documented limitations
(root scans all UIDs). Log compression uses
`O_NOFOLLOW`/`fstat`, non-blocking `flock`, CRC+size round-trip decompression
verification, directory fsync before unlinking the source, and removes a partial
target while preserving the source on failure. One Docker revalidation failure
blocks all remaining Docker actions in the sweep.

## Ownership model

Shared mode eligibility. A Docker resource is eligible only if **all** of these
are true:

1. ownership comes from valid `io.t3code.*` labels or an explicit registry record;
2. the immutable ID is exact and stable (`sha256:` for images);
3. the resource is marked disposable;
4. the role is not a protected data role;
5. the owning task exists in T3 state and is one of: deleted past the grace
   period; genuinely settled by T3 past the grace period; or the exact resource
   was explicitly released after a terminal, non-live run;
6. retention, attachment, running-state and reference checks pass;
7. the exact resource instance still matches the inspected identity, and a
   just-in-time recheck immediately before the operation still passes;
8. the registry record, when present, is bound to the same verified Docker
   daemon and its immutable ID and instance fingerprint still match.

In shared mode, containers must be stopped for the configured retention
period, running containers are never stopped or removed, networks with attached
containers and built-in networks are protected, images referenced by any
container are protected, and volumes are always report-only. In dedicated mode
the additional task-aware classification and protections above apply instead of
explicit ownership being mandatory for every resource.

### Settled conversations

T3 Code records an authoritative lifecycle state for each conversation. A
conversation is treated as settled only when **all** of these hold:

- `settledOverride` is `settled` and `settledAt` exists;
- the settle time is in the past and older than `retired_task_grace_hours`;
- there is no `unsettledAt` newer than `settledAt`, and the conversation is not
  currently snoozed;
- the latest run is terminal (`completed`, `failed`, `cancelled`, `interrupted`
  or `rolled_back`);
- no runtime request is pending, no provider session is live, no provider thread
  is actively executing and no background work is pending.

When those hold, the conversation automatically authorizes cleanup of all of its
owned disposable resources. No per-resource `release` is required. Inactivity,
age, archived state or a low run count are **not** settlement and never authorize
cleanup by themselves. A missing column, unknown override value, malformed
payload or unreadable database fails closed.

Resuming a conversation clears settlement in T3. Cleanup then reprotects its
resources on the next run, even if a release was previously active; the release
stops authorizing cleanup until the conversation is genuinely settled again. Once
it is settled and past the grace period, resources may become eligible again
without a new manual release. Explicit keep decisions (a protected role or
`disposable=false`) always take precedence over both settlement and release.

### Adopting an existing resource

Adoption is explicit, never automatic. It requires an exact name or full
immutable ID, a T3 task ID that is either retired or completed, non-live, and a
role. A completed-but-resumable thread is accepted because adoption alone does
not authorize cleanup:

```sh
t3-maintenance adopt --kind container --name old-test-container \
  --task-id <retired-or-completed-task-id> --role test --dry-run

t3-maintenance adopt --kind container --id <full-immutable-id> \
  --task-id <retired-or-completed-task-id> --role test --apply
```

When the resource already carries ownership labels, the registry record adopts
the label role and disposable value so the two cannot contradict each other.

Conflicting labels, conflicting registry records, short IDs, tag-based image IDs
and active tasks are refused. Registry records are bound to the verified Docker
daemon (`daemon_id`); a record adopted from another daemon is a conflict, a
record without a daemon binding is untrusted for cleanup, and a registry entry
whose live resource disappeared is reported as stale and left untouched. An
unbound legacy record can be repaired by releasing it (release never deletes)
and adopting the resource again on the verified daemon.

### Releasing a completed task

`release` is separate from adoption. It requires an explicitly adopted registry
resource, an exact name or full immutable ID, the same task ID, a non-empty
reason and a verified terminal, non-live T3 task. A completed task does not have
to be archived or deleted first, so an ordinary coding task can release its
temporary Docker resources when it finishes. Releasing:

- authorizes cleanup of that exact resource only, after retention and a fresh
  task, registry and daemon revalidation;
- never deletes the T3 conversation, its worktree or any other resource;
- does not delete anything at release time;
- writes an auditable ledger entry with the prior record, actor and reason;
- is idempotent and can be revoked before cleanup to restore the record.

An active release remains subject to every other safeguard: disposable and
non-protected role, stopped/created not running, unattached network, unreferenced
image, retention, and revalidation that the task has not resumed. Archived, old
or inactive threads alone are still not deletion authorization. A release is an
optional override for a completed-but-unsettled task; once the task is genuinely
settled, settlement alone authorizes cleanup and the release is no longer needed.
Only the exact released resource, a genuinely settled conversation, or a task
deleted past the retirement grace period can be removed.

See [`AGENTS.md`](AGENTS.md) for a short create, label, adopt, release and
verify workflow that coding agents can follow.

## T3 Code integration

The tool opens the installed state database in read-only mode and reads only
lifecycle metadata: thread IDs, timestamps, archived/deleted markers, settlement
state, task runs, provider session and provider thread status, pending runtime
requests, background work and worktree paths. Conversation content, titles and
credentials are never selected or reported.

If the database is missing, incomplete, malformed or unreadable, ownership
checks fail closed and owned-resource deletion is blocked. Report-only
inventory continues.

Status and audit summaries explain the active-thread count by category:
running live activity, deleted, archived, recently updated and resumable. A
thread authorizes cleanup when it has a verified deletion timestamp past the
retirement grace period, or when T3 authoritatively reports it settled past the
grace period with no live activity; the other categories remain protected.

The state database location defaults to
`/opt/t3code/userdata/statev2.sqlite` and can be overridden with
`T3_MAINT_T3_BASE` or `T3_MAINT_PROJECT_ROOT`.

## Report-only inventory

In shared mode the following are measured and reported but never removed
automatically:

- Docker volumes, including anonymous volumes;
- git worktrees and T3 scratch folders;
- Playwright browser revisions;
- npm, npx, pip, pnpm, Corepack and APT caches;
- globally installed npm packages, including OpenCode platform binaries;
- build output and dependency directories inside worktrees.

`uv cache prune` is the only cache mutation in shared mode, using uv's native
cache lock.

In dedicated mode, stages opt in individually to the task-aware lifecycle.
Always report-only (never deleted) in dedicated mode: T3 worktrees and scratch
folders, persistent OpenCode data, UV Python/tool installations, unclassified or
persistent Docker volumes, globally installed packages/custom browser
installations, and build output/dependency directories inside worktrees. A
disabled capability or exclusion also makes a category report-only.

## Safety and races

- Docker is contacted only through a verified local Unix socket. `DOCKER_HOST`
  and `DOCKER_CONTEXT` ambiguity, non-local endpoints, unlisted sockets and
  failed `docker info` block Docker operations. Every Docker call is pinned to
  the endpoint verified for that run.
- Locality is proven on Linux with `SO_PEERCRED` plus resolution of the
  listening socket's owning process. The process must be a root-owned,
  non-group/other-writable native `dockerd` in the same mount and root
  namespaces. This also handles systemd socket activation. Anything else runs
  metadata-only: reads and reports continue, but no Docker or BuildKit mutation
  is allowed.
- All Docker reads parse structured JSON; malformed output fails closed.
  Immutable IDs are validated strictly: 64-hex container/network IDs,
  `sha256:` image IDs and exact volume names. Short prefixes and arbitrary
  strings are rejected in the registry and on the command line.
- Mutations use exact immutable IDs, never pass `--force` to `rm`, and never use
  `--all`, `prune -a`, `docker system prune`, `docker volume prune` or a remote
  endpoint. The only `--force` is BuildKit's non-interactive confirmation on the
  explicitly enabled/verified BuildKit cache stage. Dedicated container stop is
  graceful with `--time`, never forced; a failed stop blocks Docker removal.
- Immediately before each destructive Docker action, the daemon identity,
  ownership registry and T3 snapshot are re-read. The action's resource is then
  re-inspected. A failed revalidation or resource recheck blocks every remaining
  Docker and BuildKit action for that sweep. Independent stages such as
  `uv-cache` may still run.
- Dedicated Docker cleanup also performs a fresh T3 authorization immediately
  before stop/removal and a post-mutation recheck. If the task resumes or an
  idle-host reconciliation becomes non-idle after a mutation, remaining
  destructive Docker actions (including dependent volume cleanup) are blocked
  for that sweep. There is no atomic synchronization with T3/agents: a resume
  in the final read-to-stop window can receive the graceful stop; post-stop
  reassessment validates fresh T3 state before removal, and volume cleanup
  re-reads T3/registry/Docker before deciding.
- Host-wide BuildKit pruning additionally requires a verified local Docker
  driver builder whose endpoint is the verified daemon, a healthy registry and
  T3 snapshot, a successful fresh inventory and
  `allow_host_buildkit_prune=true`. Any missing safeguard disables the stage.
- Registry reads and every read-modify-write (adopt, release, revoke) happen
  while holding the single maintenance `flock`. Commands that read the registry
  also hold the lock, so a concurrent adoption or release cannot be missed.
- Disk pressure that triggers cleanup and the recovery target are evaluated
  separately and re-measured before each operation. A failed or incomplete
  measurement stops the run.
- A corrupted ownership registry, corrupted persisted inventory or unavailable
  T3 state blocks lifecycle/ownership-sensitive deletion in the affected sweep.
  Incomplete category scans are recorded as unknown and never imply deletion.
- Dedicated host mutations re-validate filesystem containment, symlinks,
  exclusions/protected paths, instance tokens and mtime/size metadata immediately
  before acting. Runtime and browser actions also re-read T3/process references
  and Playwright manifests. Any uncertainty protects the resource.
- Protected/excluded paths, secrets, T3 state databases, conversation history,
  credentials, active worktrees/scratch and persistent data volumes are never
  deletion targets. Volumes are not considered disposable merely because they
  are unreferenced.
- Any command failure is reported separately from "not enough space was
  recovered". The tool never claims success it cannot measure.

## Limitations

- T3 Code task retirement is inferred from the installed SQLite schema. A
  future schema change causes a closed failure, not silent deletion.
- Peer verification is Linux-specific. Rootless, user-namespaced, containerized
  or proxied Docker daemons may be readable but remain metadata-only until their
  locality can be proven. Systemd socket activation is supported.
- A registry `daemon_id` protects against reusing records after the socket points
  at another daemon. Moving `state/ownership.json` between hosts deliberately
  produces conflicts and requires explicit repair.
- There is an unavoidable tiny window between the final recheck and a Docker
  mutation. The daemon's own refusal rules are the last guard; failures are
  reported, never retried with force.
- BuildKit pruning is host-wide and therefore disabled by default; in dedicated
  mode it still requires the verified local builder gate and explicit stage.
- Volume sizes are not estimated; volume removal is decided by verified
  classification/references/retention, not size.
- Dedicated task association relies on verified labels, mounts/worktrees and
  volume attachments. A misconfigured shared bind mount or unknown task fails
  closed. Unassociated resources are only reconciled on a proven idle host and
  only with explicit disposable proof (except idle unused non-builtin
  networks/unreferenced images past retention). Automatic wrapper attribution
  requires the wrapper directory to be ahead of `/usr/bin` on PATH; resources
  created outside that environment, or whose worktree evidence is gone, need
  manual adoption/classification or stay protected.
- No atomic synchronization exists between maintenance and T3/agents or other
  processes. Resume races are bounded by fresh authorization, graceful
  stop/reassessment and post-mutation blocking, not eliminated; a resume in the
  final read-to-stop interval can observe a graceful stop. Host `/proc` activity
  inspection covers all UIDs when running as root and same-UID processes when
  unprivileged; unprivileged runs cannot inspect other-UID activity, and
  processes hardened against `/proc` inspection (`EPERM`/`EACCES`) are skipped
  and counted, which remains a documented limitation.
- Dedicated mode is not a general host cleaner. It does not manage system
  packages, arbitrary directories, user data, credentials, databases outside its
  classified lifecycle, or caches owned by other users.
- Caches owned by other users, hidden registries and non-Docker runtimes are out
  of scope.
- The `df` available-space delta can include unrelated concurrent activity.
- This project does not replace upstream lifecycle management. It is not a
  stable release.

## Troubleshooting

| Symptom | Meaning |
| --- | --- |
| `Docker endpoint ... is not in the configured local allowlist` | Add the local socket to `docker.allowed_endpoints`. |
| `ownership registry is unavailable or corrupt` | Restore `state/ownership.json` from a backup before cleanup. |
| `registry record was adopted from a different Docker daemon` | Do not reuse another daemon's registry; repair or re-adopt explicitly. |
| `Docker daemon locality is unverified` | The socket is proxied, rootless, containerized or in another namespace. Reads continue; mutations are metadata-only. |
| `T3 state unavailable; ownership-sensitive deletion is blocked` | Check the state database path and schema. |
| `lifecycle_dry_run blocks this destructive stage` | Intended default. Validate with dry runs first. |
| `disk measurements are incomplete` | Fix the failing `df` path before cleanup. |
| `another maintenance run holds the lock` | A timer or manual run is active. |

Inspect `journalctl -u t3-maintenance.service` and the private JSON reports in
`/opt/t3-maintenance/state/reports/`.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q t3maintenance installer.py t3-maintenance.py tests
ruff check .
ruff format --check .
shellcheck install.sh uninstall.sh rollback.sh
python3 scripts/scan_secrets.py
```

CI runs the suite on Python 3.9 through 3.13. Unit tests use temporary
directories, fake Docker/git/cache commands and isolated SQLite fixtures. The
`tests/test_docker_integration.py` suite additionally starts a private
`dockerd` on a temporary Unix socket/data/exec root, loads locally available
Redis/PostgreSQL images exported read-only from the host image store, and runs
real workload/reclamation/race scenarios against only that disposable daemon.
It skips cleanly when Linux/root/dockerd/images are unavailable and never
mutates the host Docker daemon's resources.

See [`docs/architecture.md`](docs/architecture.md),
[`docs/safety.md`](docs/safety.md) and [`docs/operations.md`](docs/operations.md)
for details.

## License

MIT. See [LICENSE](LICENSE).
