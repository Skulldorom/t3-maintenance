# Architecture

## Goals

`t3-maintenance` is a safety-first resource lifecycle companion for a
self-hosted T3 Code installation. Shared mode answers one question: *may this
specific, explicitly owned Docker resource be removed because its owning T3 Code
task is finished with it?* Dedicated-host mode extends the same evidence and
guard pipeline to an explicit, single-tenant lifecycle for completed-task
containers, verified disposable test volumes, temporary networks, unused images,
BuildKit/package caches, logs, T3 runtime versions and unreferenced Playwright
browsers.

The shared-host default is never weakened by dedicated mode. Dedicated mode is
an explicit operator opt-in (`host_mode: "dedicated"`) with per-stage flags;
migration never enables it. Every destructive decision fails closed on uncertain
ownership, task activity, references, instance identity, inventory state, disk
measurement or daemon locality.

## Modules

| Module | Responsibility |
| --- | --- |
| `t3maintenance/util.py` | JSON, timestamps, atomic writes, symlink-safe paths, subprocess runner. |
| `t3maintenance/config.py` | Schema v3 validation/defaults, explicit v1/v2 migration, dedicated settings, capabilities, exclusions. |
| `t3maintenance/storage.py` | `df` measurement, pressure, target and reclaimed-space calculations. |
| `t3maintenance/registry.py` | Atomic ownership registry, daemon binding, release ledger and strict IDs. |
| `t3maintenance/t3state.py` | Read-only T3 SQLite snapshot, retirement/settlement/completion proofs, idle detection and thread classification. |
| `t3maintenance/inventory.py` | Private persistent resource inventory, instance-token tracking, observation merge, incomplete-scan handling, outcomes and exclusions. |
| `t3maintenance/docker.py` | Endpoint/daemon-peer verification, inventory metadata, ownership decisions, exact-ID mutations, graceful stop and builder checks. |
| `t3maintenance/lifecycle.py` | Dedicated task-aware container/volume/network/image classification, protection reasons, volume history and task-proof evaluation. |
| `t3maintenance/host.py` | Cache/log/runtime/browser inventory, native cache commands and package-manager activity checks, and offline quarantine recovery. |
| `t3maintenance/caches.py` | Shared-mode cache, Playwright and global-package reporting. |
| `t3maintenance/worktrees.py` | Worktree, scratch and build-output reporting. |
| `t3maintenance/adoption.py` | Explicit adoption, audited release and revocation. |
| `t3maintenance/provenance.py` | Transparent Docker/Compose attribution wrappers, label/Compose override generation, optional sanitized event ledger and status. |
| `t3maintenance/reporting.py` | Private state, atomic reports, lock, alert cooldown, maintenance state and service health. |
| `t3maintenance/workspaces.py` | Reclaims reproducible files of finished workspaces and restores them. |
| `t3maintenance/installs.py` | Checks npm and uv installs against their lockfile. |
| `t3maintenance/content.py` | Compares an installed package tree with the public npm registry. |
| `t3maintenance/duplicates.py` | Removes unused builds and copies of agent tools; lists uv Pythons. |
| `t3maintenance/taskdocker.py` | Ties Docker resources to tasks and removes what finished tasks left. |
| `t3maintenance/dockercli.py` | Reads Docker command lines: what they make and what they only use. |
| `t3maintenance/resources.py` | Limits, load checks and orderly stopping. |
| `t3maintenance/retirement.py` | Retires unused T3 runtimes and Playwright browsers under their installers' locks. |
| `t3maintenance/engine.py` | Status, audit, planning, validation, staged execution, concurrency rechecks, reporting and monitoring. |
| `t3maintenance/cli.py` | Command-line surface, including `attribution`. |
| `installer.py` | Transactional install, upgrade, rollback, uninstall, attribution wrapper install/restore and config-driven timer units. |

`t3-maintenance.py` is a thin executable wrapper that adds the checkout or
installation directory to `sys.path` and calls the CLI. The systemd units call
the wrapper through `/usr/local/bin/t3-maintenance`.

## Configuration and migration

Configuration schema is version 3:

- `host_mode`: `"shared"` (default) or `"dedicated"`.
- Thresholds: cleanup 70%, critical 85%, target 60%, minimum free 3 GiB.
- `maintenance_interval_minutes`: default 5; generates the systemd timer
  interval unless `T3_MAINT_INTERVAL` overrides it at install time.
- `automatic_stages`: legacy shared stages plus dedicated lifecycle stages.
  Dedicated stages require `host_mode="dedicated"` and default to disabled.
- `dedicated`: retention/critical-retention minutes, BuildKit budget (2048 MiB),
  per-cache budgets, cache retention, log budget/compression, runtime keep count
  (minimum 2: current + rollback), stop timeout and critical cache escalation.
- `capabilities`: per-domain enable/disable switches.
- `exclusions`: container/volume/image/network name or ID patterns and path
  exclusions.
- Existing ownership, daemon allowlist, protected paths and cooldown settings.

Explicit migration preserves v2 settings and enables nothing new: v1/v2 configs
become v3 with `host_mode="shared"`, legacy stages preserved (with the existing
v1 `docker-images` -> `owned-images` and BuildKit opt-in rules), and every
dedicated stage left `false`. The original config is backed up before the
installer rewrites it. Plain JSON without `config_version` but with v2-only keys
is validated as v3 with conservative defaults.

`lifecycle_dry_run=true` blocks every destructive stage except the inherited
`uv-cache` stage, including manual runs. In dedicated mode it also blocks
dedicated Docker and host filesystem actions.

## Data flow

```
config.json ──> validate/migrate ──┐
                                   ├──> status/audit/cleanup/monitor
T3 state (read-only) ──> snapshot ─┤        │
ownership.json ──> registry ───────┤        ├──> scan each category once
inventory.json ──> prior tracking ─┤        ├──> classify/protect resources
Docker (local socket) ──> inventory┘        ├──> build complete plan
                                            ├──> persist/report inventory
                                            ├──> revalidate exact target
                                            ├──> fresh T3/registry/refs/daemon
                                            ├──> execute minimal mutation
                                            └──> measure, persist report/state
```

Planning is separated from execution. A complete plan is built before any
mutation, making `--dry-run` a true non-mutating simulation and giving the
persisted report a stable record of what was considered, protected and skipped.
Dry runs do not mutate the persistent inventory; automatic/real cleanup persists
it. One daemon/state revalidation failure during execution blocks every
remaining Docker action for that sweep.

## Dedicated lifecycle and inventory

Shared mode retains v2 classification and ownership rules. Dedicated mode adds a
task-aware classifier alongside them:

- Attribution is independent of disposal. Explicit disposable labels, an
  approved registry record or a matching command-scoped task declaration
  establish intent. Worktree/volume associations, host idleness and wrapper
  provenance alone do not. Running-container stops require separate opt-in.
- A verified terminal run, no live execution and applicable grace are required.
  Attachments, protected roles, unknown metadata and conflicts prevent deletion.
- The `anonymous-volumes` stage decides on Docker's own metadata and an observed
  unreferenced period, without task evidence. `docker_observations` stores
  `unreferenced_since` and `last_user` in the record's `details`, which 0.3.0
  ignores. `docker events` since the previous scan restarts the clock for volumes
  that were used in between.
- Other volumes are classified separately and never removed merely because they
  are unreferenced. Persistent/unclassified named volumes, non-local drivers,
  restart-policy workloads, protected roles/labels and shared/survive/pinned
  resources protect both container and volume. In this stage anonymous volumes qualify
  only through a verified disposable test container; unreferenced volumes require
  explicit disposable proof or same-instance previously verified inventory
  history. Volumes pending removal of referencing containers are verified again
  after container removal before `docker volume rm`.
- Explicit protection always wins, including for anonymous volumes: shared,
  persistent, pinned, restart-policy, non-local-driver, protected-role,
  malformed-label, unclassified and excluded resources protect both the
  container and volume even when attached to a disposable container.
- Image freshness uses the most recent of config `Created` and daemon
  `Metadata.LastTagTime`. BuildKit can inherit an old base image `Created`
  timestamp; `LastTagTime` prevents a freshly built/tagged image from bypassing
  image retention.
- Resolution or association conflicts, malformed safety labels, unknown mounts,
  unknown creation/stop/start times and missing instance tokens fail closed with
  recorded reasons. Assessments carry structured `protected_reason_categories`
  (for example `task_activity`, `task_unverified`, `task_association`,
  `explicit_protection`, `policy`, `reference`, `retention`, `identity`,
  `incomplete_scan`) in addition to human-readable reasons.

The persistent inventory (`state/inventory.json`, schema 1, private mode `0600`)
tracks resource kind/ID/name/category, instance tokens, first/last seen,
last-missing time, created/last-activity timestamps and source, sizes/reclaimable
estimates, task association source/evidence, shared/survive-completion/
recreatable/reference flags, protection status/reasons, cleanup eligibility,
cleanup reason, details and recent action outcomes. Observation merges preserve
history across restarts; changed instance tokens start a new history so a
recreated resource cannot inherit prior authorization. A complete category scan
marks absent records as missing; an incomplete/failed category scan leaves
previous records untouched. A corrupt/unreadable/unsupported-schema inventory
blocks dedicated lifecycle cleanup rather than being overwritten.

## Automatic Docker attribution architecture

`provenance.py` resolves a task from the command environment or a unique read-only
SQLite session mapping. It handles only known native Docker creation forms.
Attribution is bound to an allowlisted Unix host argument after verifying the
local native daemon, and verified again before `exec`. Unsupported CLI globals,
remote sockets and label files pass through unchanged. For Compose and builds the
wrapper only notes the task, under the lock described in `storage-management.md`.
No auxiliary resource or temporary Compose file is created. A task-scoped
`T3_MAINT_DISPOSABLE_TASK` can set the disposal label for container creation
only. Producer-side labels and adoption remain the paths for other resources.

## Host resource lifecycle

npm/npx, pnpm, pip, Corepack, APT, OpenCode storage/caches, T3 compilation caches,
logs, runtime versions and Playwright/Chromium are inventory only. A process
scan, inode fingerprint, or non-blocking file lock cannot coordinate
noncooperating writers, bind mounts, late opens, downloads, or upgrades. Use
owner-native tools according to their locking contracts. Automated maintenance
uses only each package manager's native command. Neither worktrees nor scratch nor general
system temp directories are deletion targets.

The offline quarantine helper accepts only single-link regular files, pins the
parent and source descriptors, writes a durable recovery sidecar, and uses
Linux `renameat2(RENAME_NOREPLACE)` for both move and restore. It has no
fallback to overwrite rename. Interruption or a collision leaves artifacts for
manual recovery; unknown orphans are never scavenged. Non-native automated
stages never call the helper.

## Staged pressure orchestration

Dedicated stage order prioritizes safe reclamation:

1. unreferenced anonymous volumes, which need no task evidence
2. abandoned containers
3. unused networks
4. disposable volumes (including pending-after-container candidates)
5. unused images
6. BuildKit cache, stepping below its budget only under critical pressure
7. package caches
8. logs
9. browser caches
10. runtime versions
11. legacy shared-only stages, if enabled, reported as skipped in dedicated mode

Under pressure, cleanup measures `df`, plans all eligible actions, re-measures
before each mutation, stops once percent and minimum-free targets are met, and
measures actual recovery after each action. It does not stop at the trigger
threshold (hysteresis); only the recovery target or exhausted eligibility ends
the sweep. Critical pressure can escalate safe cache reclamation and shorten
retention only for already-disposable resources. Protected/active/unclassified
resources remain protected and their blockers/reasons are reported. Below
pressure, dedicated maintenance-only sweeps run enabled stages without requiring
a recovery target.

## Bounded concurrency and resume races

`engine.CONCURRENCY_MODEL` documents the guarantee in reports under
`concurrency`. Maintenance cannot atomically lock T3 state or agent processes,
so it bounds races with ordered checks:

- Before stopping/removing a Docker resource, `_final_docker_authorization()`
  refreshes the T3 snapshot immediately before the stop/removal call and
  revalidates task completion/activity proof plus registry/daemon/resource
  identity.
- Only when explicitly opted in, a running disposable container is stopped with
  `docker stop --time` (no force), re-inspected and re-assessed; a stop failure
  or still-running state blocks removal.
- After a successful Docker mutation,
  `_post_docker_mutation_recheck()` checks whether the task resumed or an
  idle-host reconciliation became active. If so, all remaining destructive
  Docker actions for that sweep are blocked, including a dependent volume
  removal.
- Volume removal re-reads T3, registry and Docker inventory immediately before
  acting and refuses if the task resumed, the host is no longer idle for
  idle-host authorization, or the volume instance token changed.
- Critical pressure shortens only already-disposable retention; it never skips
  completion/activity/identity/reference proof.

Residual limitation: a resume that occurs in the final read-to-stop/remove
interval is not atomic. A task can receive a graceful stop in that window, but
fresh post-stop T3 assessment prevents removal of its container and blocks
remaining Docker actions. An already issued removal itself cannot be recalled;
operators should keep maintenance dry-run until plans and grace periods are
reviewed. These guarantees are covered by deterministic race tests and real
isolated Docker resume/recreate integration tests.

## Isolated real-Docker integration suite

`tests/test_docker_integration.py` runs only on Linux as root with native
`dockerd`/`docker` and locally available `redis:7-alpine` and/or
`postgres:16-alpine` images; otherwise tests skip cleanly. `setUpClass` uses the
host Docker CLI read-only (`image inspect/save`) to export base images into a
temporary directory. Each test starts a private `dockerd` with temporary
`--data-root`, `--exec-root`, `--pidfile`, `unix://` socket, `--bridge=none`,
disabled iptables/ip6tables/ip-masq and an isolated `DOCKER_HOST`; it never
touches `/var/run/docker.sock` for mutations or unrelated host resources.

The suite uses real `DockerSession.verify()` locality proof, real T3 SQLite
projection fixtures, wrapper scripts and injected disk measurements. It covers:
raw Docker and Compose PostgreSQL/Redis workloads with anonymous/named test
volumes; completed-but-resumable conversations and grace expiry; defaults
protecting fresh resources; graceful stops and post-container volume cleanup;
persistent PostgreSQL/restart/shared/unknown/pinned/excluded resources staying
intact; concurrent tasks; unlabelled worktree-mount attribution; manual
adoption; resume before stop, after stop and after container removal; recreated
container/volume identity; remote endpoint rejection and incomplete discovery;
critical pressure retention; wrapper-built image attribution/buildx gating; and
shared-host conservative behavior.

## Ownership resolution (shared model)

For each Docker resource:

1. **Registry lookup** by `kind:id`.
2. **Label lookup** using `io.t3code.managed`, `.owner`, `.resource`, `.task-id`,
   `.disposable` and optional `.role`.
3. **Reconciliation**:
   - registry only: owned by registry;
   - labels only: owned by labels;
   - both: task and role must agree;
   - malformed or conflicting: protected, reason recorded;
   - neither: unowned, protected, never selected in shared mode.

A registry record stores the immutable ID, live name, owning task, role, owner,
adoption time, disposable flag, verified Docker `daemon_id` and an immutable
instance fingerprint (`instance_token`). Saving is atomic, mode `0600`, and
refuses to overwrite a registry that failed to load. IDs are validated strictly
by kind; short prefixes and tag-based image references are rejected. A record
adopted from a different daemon is a conflict, not ownership. The instance
fingerprint (resource `Created` time plus, for images, daemon local
`LastTagTime`) distinguishes a recreated content-identical image from the adopted
one; a mismatch protects the resource and requires explicit re-adoption. Legacy
image records without a fingerprint fail closed until re-adopted; containers and
networks keep their random immutable IDs.

Release and revocation live in a separate `releases` map. A release removes the
ownership record, preserves the prior record in the ledger and never deletes the
Docker resource itself. The active ledger entry authorizes cleanup of that exact
resource only, after retention and fresh revalidation; revocation restores the
prior record. All registry read-modify-write operations run under the maintenance
lock.

## T3 state snapshot

The snapshot opens the state database with `mode=ro` and `PRAGMA query_only=ON`.
It requires the projection tables used by the installed version. A missing table
or column makes the snapshot incomplete rather than guessed. The indexed
`archived_at` and `deleted_at` columns are canonical; when the JSON payload
carries a different value the snapshot is incomplete and fails closed instead of
choosing a side. Latest run status and completion time are read for completion
proofs; settlement override/timestamps, snooze, unsettled time, provider
sessions/threads, runtime requests and background-work counts determine live
activity.

A task is retired when:

- the thread exists;
- no run is non-terminal, no provider session is running and no runtime request
  is pending;
- the thread is not recent and not resumable;
- an explicit deletion timestamp exists and is older than the grace period.

A conversation is settled when T3's own lifecycle state proves it:

- `settledOverride` is `settled` with a verified `settledAt`;
- `unsettledAt` is not newer than `settledAt` and the conversation is not
  snoozed;
- no run is non-terminal, no provider session/thread is live and no runtime
  request or background work is pending;
- the latest run is terminal;
- the settlement is older than the retirement grace period.

Dedicated completed-task proof requires a terminal latest run, no live
activity/provider/background/request, not snoozed, not reopened after settlement
without a newer terminal run, and grace elapsed from the latest verified
completion/update/deletion/settlement time. Idle-host reconciliation is allowed
only when every observed thread has no live activity and the snapshot is verified
and complete. Archived threads are not treated as deleted/settled unless T3
explicitly records those states. Unknown task IDs never authorize cleanup.

`release` uses a separate completion proof: the task has a terminal latest run
and no live activity. It does not require archiving, deletion or settlement, so
an ordinary completed coding task can release a specific disposable resource.
That proof authorizes cleanup of only the released resource and stops working if
the task resumes. Deletion of unreleased shared-mode resources still requires
retirement or authoritative settlement. Cleanup rechecks require the task to
remain non-live and the daemon binding, instance fingerprint and labels to stay
consistent.

## State directory

```
/opt/t3-maintenance/
├── config.json
├── installed.json
├── maintenance.lock
├── state/
│   ├── ownership.json
│   ├── inventory.json
│   ├── maintenance.json
│   ├── alerts.json
│   ├── warnings.json
│   └── reports/
│       ├── audit.json
│       └── cleanup.json
└── backups/
    └── <timestamp>-preinstall/
        ├── files/...
        ├── systemd/...
        ├── bin/...
        └── manifest.json
```

The state directory is created with mode `0700`; JSON files are mode `0600`.
`maintenance.json` records last attempt and last successful maintenance (with
dry runs never overwriting last success). Inventory keeps ten outcomes per
record and caps absent history at 5,000 records; present records are retained.
Reports never include conversation
content.

## Revalidation and race handling

Every destructive action performs just-in-time revalidation:

- Dedicated Docker resources: refresh T3 snapshot and registry, fresh Docker
  inventory, re-classify the exact immutable/name identity, compare instance
  token, re-check task completion/idle status/references, gracefully stop
  running descendants first if required, re-assess the stopped container, then
  re-prove daemon identity/locality before exact-ID removal. A failure blocks
  all remaining Docker actions in the sweep.
- Native cache commands: rebuild the only allowed command from verified parts, pin
  the inspected absolute cache path, and verify the directory instance, protection
  rules and package-manager activity immediately before invoking the tool.
  The `workspace-artifacts`, `runtime-versions` and `browser-caches` stages
  follow the rename, recheck and delete protocol in
  [storage management](storage-management.md). Other host filesystem stages
  are report-only.
- Shared owned Docker actions: preserve the ordered recheck of exact resource,
  T3 state, registry/ownership, protection, daemon locality and disk target.

Between recheck and mutation there is a small unavoidable window; the daemon
itself refuses unsafe removals (running container, attached network, referenced
image), and no `--force` is used for removal.
