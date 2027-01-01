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
completed-task containers, disposable test volumes, unreferenced anonymous
volumes, temporary networks, unused images, BuildKit/cache budgets, logs, T3
runtime versions and unreferenced Playwright browser installations. Dedicated mode is never enabled by migration:
it requires an explicit `host_mode: "dedicated"` opt-in and per-stage flags.

Broad Docker pruning (`docker system prune`, `docker image prune --all`,
`docker volume prune`) is never run. Docker never removes a resource with
`--force` in shared mode or for dedicated container/network/volume/image
removal. A running container can be stopped gracefully only in dedicated mode
after completion, activity-age and disposable/resource proof. Host-wide BuildKit
pruning stays off unless explicitly configured.

Version 1 is preserved as tag [`v0.1.0`](https://github.com/Skulldorom/t3-maintenance/tree/v0.1.0).

## What changed in 0.8.0

- **Commands for another Docker host** are recognised. The wrapper asks Docker
  where `--host`, `--context`, `DOCKER_HOST`, `DOCKER_CONTEXT` or the current
  context lead, and notices forwarded sockets and other Buildx builders. Such
  commands run unchanged and prove nothing about who made local resources.
  Cleanup already ran only on the verified local daemon. The check for container
  mounts now does too.
- **Health and goals are separate.** `status` and `audit` show the thresholds the
  monitor acts on. `monitoring.goal_used_gib` reports the distance to an
  optimisation goal and never raises an alert.
- An approval lists each resource once.

## What changed in 0.7.0

- **Finished tasks leave nothing in Docker.** The `task-docker` stage removes the
  containers, networks, volumes, images and build cache of settled tasks, whatever
  the disk usage. Off by default. Earlier versions needed disk pressure and an
  explicit disposable mark, and did not know whose Compose projects and images
  were, so those stayed for good.
- **`t3-maintenance docker`** shows whose each resource is. `--keep` marks one
  persistent, `--approve` lets go of one whose task is not certain. It replaces
  `t3-maintenance images`, which was never released.
- **The Docker wrapper** also notes the names that a command makes and uses, and
  whether it still runs.

## What changed in 0.6.0

- **The utility can no longer strain its host.** The service and every command
  you type run under memory, CPU, I/O and process limits. Heavy optional work
  waits while the host is short of memory or disk. SIGTERM ends a run between
  steps. Files on tmpfs are reported as the memory they occupy.
- **More installs can be reclaimed.** pnpm and Yarn trees, npm trees changed by
  later installs qualify once their contents are proven to be published packages.
  This check contacts `registry.npmjs.org`, so it is off until you set
  `workspaces.compare_with_registry`. `requirements.txt` environments qualify too.
- **Dependencies can return by themselves** when a settled task continues. Set
  `workspaces.restore_on_resume` to turn this on.
- **`redundant-tools`** removes agent program builds nothing starts, and lists uv
  Pythons with their users. Duplicates come back with tool updates, so it is a
  stage. Off by default.
- **`package-caches`** now empties the uv cache of downloadable wheels when it is
  over budget. Before, it only removed unused entries.

See [storage management](docs/storage-management.md) and
[host safeguards](docs/storage-management.md#host-safeguards).

## What changed in 0.5.0

Storage is managed through the whole task lifecycle, not only when the disk is
nearly full. New stages are off until you enable them.

- **Finished work gives its space back.** `workspace-artifacts` removes npm and
  uv dependencies and tool output once every task using a workspace has settled,
  whatever the disk usage. Source, uncommitted files, Git data and conversations
  stay. `t3-maintenance restore WORKSPACE --apply` reinstalls.
- **Old T3 runtimes and unused Playwright browsers can be retired** under their
  installers' own locks. If `runtime-versions` or `browser-caches` is already
  `true` in your configuration, it only reported before and now removes files.
- **Targets in GiB used**, with idle, normal, elevated and critical levels, a
  breakdown of used space by purpose, and alerts for unexplained growth.
- **An unreaped zombie process no longer stops all cleanup.** Linux hides a
  zombie's open files even from root, and every activity check failed closed.
- **The monitor** backs off, reports measured space instead of claimed space, and
  can alert an off-host collector.

See [storage management](docs/storage-management.md) and
[Upgrading to 0.5.0](docs/operations.md#upgrading-a-dedicated-host-to-050).

## What changed in 0.4.0

Automatic recovery on dedicated hosts. Nothing new runs until you enable it.

- **Anonymous volumes no longer need a task.** The new `anonymous-volumes` stage
  removes volumes that Docker itself marks as anonymous and that no container,
  running or stopped, has referenced for 60 minutes (15 under critical
  pressure). Active T3 tasks do not block it. Named volumes are never touched.
- **Package caches are cleaned with their own commands.** `package-caches` now
  covers npm, npx, pip and APT (budget enforced) and uv and pnpm (pruned, so the
  budget can be missed). Active installs are left alone. Corepack, the T3 compile
  cache and OpenCode have no safe native command, so their budgets are advisory.
- **BuildKit helps under critical pressure.** Cache below its budget used to be
  kept even on a full disk. Critical cleanup now steps the budget down to half, a
  quarter and zero, and stops as soon as the disk targets are met.
- **Clearer reports.** `status`, `audit`, `resources` and `cleanup` share one
  eligibility decision and add `anonymous_volumes`, `cache_budgets`,
  `build_cache` and `remaining_protected`. Cleanup adds `recovery`, and
  `unresolved_pressure` when a critical disk could not be fixed.
- **`t3-maintenance stages`** shows, previews and changes the stage flags.
- **Better attribution.** Codex and Claude Code session IDs now resolve to their
  T3 task, as OpenCode's already did. The event ledger links anonymous volumes to
  the container that used them. Neither ever authorizes deletion.

Thresholds, budgets and the config version are unchanged. See
[Upgrading to 0.4.0](docs/operations.md#upgrading-a-dedicated-host-to-040).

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
- **Optional Docker attribution.** The PATH wrapper annotates supported local
  Docker create commands only. It does not create volumes, rewrite Compose or
  touch Buildx commands. Attribution never declares resources disposable.
- **Bounded concurrency.** No T3 hook or lock coordinates cleanup with a
  resumed task. Running-container shutdown is separately gated and off by
  default. Host files are only cleaned by a package manager's own command.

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
  are protected. In the `disposable-volumes` stage, test volumes require a
  completed task (or verified same-instance inventory history / idle-host
  proof), no remaining references and fresh revalidation. Volumes pending
  removal of their referencing containers are reported protected until those
  containers are removed and the volume is re-verified.
- **Staged pressure recovery.** Stopped test containers and proven disposable
  volumes, networks and images are eligible after grace and retention. Local
  BuildKit cache has a 2 GiB budget. Pressure cannot override protections.
- **Host inventory.** Package caches, logs, browsers and runtime versions are
  inventoried.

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
    "anonymous-volumes": false,
    "disposable-volumes": false,
    "package-caches": false,
    "logs": false,
    "runtime-versions": false,
    "browser-caches": false,
    "redundant-tools": false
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
      "anonymous_volumes": 60,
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
      "anonymous_volumes": 15,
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
(`anonymous-volumes`, `abandoned-containers`, `unused-networks`, `disposable-volumes`,
`unused-images`, `package-caches`, `logs`, `runtime-versions`, `browser-caches`)
require `host_mode="dedicated"` and default to `false`.

`docker-build-cache` in shared mode is host-wide BuildKit pruning and
additionally requires `allow_host_buildkit_prune=true`. In dedicated mode it
uses the configured BuildKit retention and `dedicated.buildkit_budget_mib`
(default 2048 MiB) only through the verified local builder gate. Under critical
pressure it then lowers the budget in steps, down to zero, until the disk targets
are met; set `critical_escalate_safe_caches=false` to keep the budget. BuildKit
never removes cache that a running build holds. Broad Docker pruning and
named-volume pruning are never used.

`anonymous-volumes` needs only its stage flag.
`allow_unsynchronized_volume_removal` still governs the other volume stage.

Change stage flags with a validated command instead of editing JSON. It keeps the
previous file beside the config:

```sh
sudo t3-maintenance stages                                      # show
sudo t3-maintenance stages --enable anonymous-volumes           # preview
sudo t3-maintenance stages --enable anonymous-volumes --apply   # write
```

#### Cache budgets

| Cache | Command | Budget |
| --- | --- | --- |
| npm | `npm cache clean --force` | enforced |
| npx | `npm cache npx rm KEY`, oldest idle installs first | enforced |
| pip | `pip cache purge` | enforced |
| APT | `apt-get clean` | enforced |
| uv | `uv cache prune`, with `--ci` when over budget | partial: unreferenced entries and downloadable wheels go |
| pnpm | `pnpm store prune` | partial: only unreferenced packages go |
| Corepack, T3 compile, OpenCode | none | advisory: reported only |

Do not use this stage with `UV_LINK_MODE=symlink`: such environments are links into
the uv cache and break when it is pruned. The default mode is safe.

An enforced cache is emptied once it exceeds its budget. A cache is skipped, with
the reason in `cache_budgets`, while its package manager is running, when the
tool is not installed, or when it is excluded. Files are never deleted directly
as a fallback. npx budgets need an npm with `npm cache npx rm`.

`dedicated` configures retention/budgets (completed-task grace 30m, disposable
stopped containers 1h, volumes/networks 1h, images 24h, BuildKit 24h, cache
retention 168h, report-only log budget 256 MiB, runtime current + rollback
inventory, browser retention). `capabilities` can disable a stage, and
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

The installer places wrappers under `/opt/t3-maintenance/agent-bin` without
changing service or agent PATH. From the actual task shell, prepend the directory
and check `command -v docker` and `t3-maintenance attribution`. The wrapper takes
`T3CODE_THREAD_ID`, or a unique read-only mapping of `OPENCODE_SESSION_ID`,
`CODEX_THREAD_ID` or `CLAUDE_CODE_SESSION_ID` from T3 state. Unqualified local `docker run/create`, `container run/create`,
`network create` and `volume create` can receive task and provenance labels after
allowlist and native Unix peer verification. Compose projects and image builds are
noted instead of labelled. Explicit contexts, custom CLI
configs, remote and uncertain endpoints and label files
pass through. Named volumes are never pre-created or relabelled.

For a test-only invocation in dedicated mode, set `T3_MAINT_DISPOSABLE_TASK`
to the resolved task ID. A supported container create then declares its
writable layer and eligible anonymous test volumes disposable. Keep the setting
scoped to that invocation or a known test script. Never set it service-wide.
It does not cover named volumes, networks or images. For those, use intentional
labels or exact adoption. Compose can declare intent directly in its normal
project files. See [Operations](docs/operations.md) for setup and rollback.

## Commands

```sh
sudo t3-maintenance status                 # compact JSON status
sudo t3-maintenance attribution            # wrapper PATH status, ledger and manual guidance
sudo t3-maintenance audit                  # full inventory; persists a private report
sudo t3-maintenance resources              # ownership registry and Docker decisions
sudo t3-maintenance stages                 # show or change automatic stages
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

Dedicated mode combines independent evidence: ownership, attribution,
completion, disposal intent, reconstructability and current authorization.
A task label or worktree bind mount establishes association only. Neither it,
host idleness nor an unreferenced state proves data can be discarded. Explicit
protection always wins. Named volumes require explicit disposal intent; volumes
with other referrers, custom driver options or uncertain backing stay protected.
Unknown workloads, including databases without restart policies and locally
built images without explicit disposal intent, stay protected.

Stopped test containers, unused disposable networks/images, and detached proven
volumes are eligible after a terminal run, no live activity, completion grace
(default 30m), and applicable retention (1h for stopped containers, volumes and
networks; 24h for images). With the `anonymous-volumes` stage, a volume that
Docker marks as anonymous needs no task or intent, only 60 minutes observed
without any container reference. Without it, anonymous volumes can inherit intent only from a
verified disposable container, with fresh reference and identity checks.
That path requires `dedicated.allow_unsynchronized_volume_removal`, off
by default because Docker cannot delete a volume by immutable ID. Do not reuse
disposable volume names while that policy is enabled.
`dedicated.allow_unsynchronized_container_stop` defaults to `false`. When
explicitly enabled, Docker may stop a verified test container after activity
grace, then re-evaluate before any removal. Docker may send SIGKILL after the
stop timeout; maintenance never issues forced removal or a blind restart.

Cache cleanup without a native command, log deletion/compression, runtime and browser removal
are report-only. Process and file identity observations cannot exclude a late
writer or launcher. Persistent files, T3 state, worktrees, scratch and arbitrary
temporary directories are never deletion targets.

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
folders themselves, persistent OpenCode data, UV Python/tool installations,
named or persistent Docker volumes without disposal intent, and globally
installed packages. Dependency and build directories inside finished
workspaces are removed only by the opt-in `workspace-artifacts` stage; see
[storage management](docs/storage-management.md). A disabled capability or
exclusion also makes a category report-only.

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
  `docker system prune`, `docker image prune`, `docker volume prune` or a remote
  endpoint. Docker's only `--force` is BuildKit's non-interactive confirmation on
  the explicitly enabled/verified BuildKit cache stage. `--all` is passed only to
  that stage, for its final zero-budget step under critical pressure. Dedicated container stop is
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
  explicit stage enablement for automation (plus `allow_host_buildkit_prune=true`
  in shared mode). The default builder uses an isolated CLI config.
- Registry reads and every read-modify-write (adopt, release, revoke) happen
  while holding the single maintenance `flock`. Commands that read the registry
  also hold the lock, so a concurrent adoption or release cannot be missed.
- Disk pressure that triggers cleanup and the recovery target are evaluated
  separately and re-measured before each operation. A failed or incomplete
  measurement stops the run.
- A corrupted ownership registry, corrupted persisted inventory or unavailable
  T3 state blocks lifecycle/ownership-sensitive deletion in the affected sweep.
  Incomplete category scans are recorded as unknown and never imply deletion.
- Host files are cleaned only by package managers' native commands. Quarantine remnants from
  interrupted or earlier maintenance are reported and never scavenged.
- Protected/excluded paths, secrets, T3 state databases, conversation history,
  credentials, active worktrees/scratch and persistent data volumes are never
  deletion targets. A named volume is never disposable merely because it is
  unreferenced.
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
- Volume sizes come from `docker system df` and are informational. They never
  decide removal.
- An unused anonymous volume is removed even if someone wanted its contents. Use a
  named volume for anything worth keeping, or list the volume in `exclusions`.
- Most package managers take no shared lock. An install that starts in the moment
  between the last check and the native command can fail and need a retry.
- Dedicated task association relies on verified labels, mounts/worktrees and
  volume attachments. A misconfigured shared bind mount or unknown task fails
  closed. Unassociated resources are only reconciled on a proven idle host and
  only with explicit disposable proof. Automatic wrapper attribution
  requires the wrapper directory to be ahead of `/usr/bin` on PATH; resources
  created outside that environment, or whose worktree evidence is gone, need
  manual adoption/classification or stay protected.
- No atomic synchronization exists between maintenance and T3/agents or other
  processes. Resume races are bounded by fresh authorization, graceful
  stop/reassessment and post-mutation blocking, not eliminated; a resume in the
  final read-to-stop interval can observe a graceful stop. Host `/proc` activity
  inspection covers all UIDs when running as root and same-UID processes when
  unprivileged; unprivileged runs cannot inspect other-UID activity, which
  remains a documented limitation.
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
`tests/test_docker_integration.py` suite runs workloads against private Docker
and containerd daemons with temporary sockets and storage, in a private network
namespace. It exports locally available Redis/PostgreSQL fixture images from
the host image store read-only. CI also runs the suite in a private mount
namespace. Use the same isolation for local integration runs:

```sh
sudo unshare --mount --propagation private -- env T3_MAINT_REQUIRE_REAL_DOCKER=1 \
  python3 -m unittest discover -s tests -p test_docker_integration.py -v
```

See [`docs/architecture.md`](docs/architecture.md),
[`docs/safety.md`](docs/safety.md) and [`docs/operations.md`](docs/operations.md)
for details.

## License

MIT. See [LICENSE](LICENSE).

See the [storage management and rollout guide](docs/storage-management.md) for the automatic pressure policy, collector setup and deployment checks.
