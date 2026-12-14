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
| `t3maintenance/host.py` | Dedicated cache budgets/entry cleanup, log rotation/compression/retention, runtime current+rollback retention, Playwright reference analysis and safe filesystem actions. |
| `t3maintenance/caches.py` | Shared-mode cache, Playwright and global-package reporting. |
| `t3maintenance/worktrees.py` | Worktree, scratch and build-output reporting. |
| `t3maintenance/adoption.py` | Explicit adoption, audited release and revocation. |
| `t3maintenance/provenance.py` | Transparent Docker/Compose attribution wrappers, label/Compose override generation, optional sanitized event ledger and status. |
| `t3maintenance/reporting.py` | Private state, atomic reports, lock, alert cooldown, maintenance state and service health. |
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

- Containers associate to a task through valid ownership labels/registry,
  wrapper-injected task-id/provenance labels, task worktree or task-scratch bind
  mounts, or compose `working_dir` matching a verified T3 worktree. A container
  can be inferred disposable from a verified task mount only when no persistent
  volume, restart policy, protected label or shared bind conflict exists.
  Wrapper provenance alone may infer disposable for task-associated
  containers/networks/images in dedicated mode, but never for named volumes;
  named volumes require an explicit disposable/test role or adoption.
- Task completion is proven from a verified T3 snapshot: latest run terminal, no
  live run/provider/session/runtime request/background work, not snoozed or
  reopened after settlement, and past the completed-task grace. Running
  disposable containers additionally require activity age past grace and then
  `docker stop --time` followed by re-inspection before removal.
- Unassociated containers fail closed while any task is active; on a verified
  idle host an explicitly disposable unassociated container may reconcile.
- Networks with attachments/built-ins fail closed; unassociated networks fail
  closed while tasks are active and may reconcile only on a verified idle host.
- Images referenced by containers fail closed; unassociated images fail closed
  while active and may reconcile on a verified idle host when old enough.
- Volumes are classified separately and never removed merely because they are
  unreferenced. Persistent/unclassified named volumes, non-local drivers,
  restart-policy workloads, protected roles/labels and shared/survive/pinned
  resources protect both container and volume. Anonymous volumes qualify only
  through a verified disposable test container; unreferenced volumes require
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

Without attribution support the only evidence for unlabelled resources is
worktree/scratch mounts, worktree `working_dir`, volume attachments and
verified idle-host reconciliation. To cover the common agent Docker/Compose
workflows, the installer writes transparent wrappers at
`<base>/agent-bin/docker` and `<base>/agent-bin/docker-compose`. It does not
change PATH or the T3 service environment; activation is an explicit operator
step (prepend the directory before `/usr/bin`). `t3-maintenance attribution`
reports wrapper existence/executability/symlink markers, PATH precedence,
whether the wrapper is active, discovered real Docker CLI and optional ledger
state.

Attribution resolution:

1. `T3CODE_THREAD_ID` is authoritative when present and safe (non-empty,
   bounded, no NUL/newlines).
2. Otherwise `OPENCODE_SESSION_ID` is checked read-only against T3
   `orchestration_v2_projection_provider_threads.payload_json`.
   `nativeThreadRef.nativeId` must match exactly one conversation that exists in
   the thread projection; ambiguity, missing/malformed state or unreadable
   database leaves the command unattributed.
3. No resolved task means the original command is passed through untouched with
   no invented labels.
4. Conflicting existing task-id/provenance labels fail closed with a wrapper
   error; valid matching labels are preserved.

The Docker wrapper identifies labelable create/build actions while preserving
global options and all non-target commands byte-for-byte. For container
creation with a resolved task, missing named volumes referenced by `-v`/`--mount`
are pre-created with `<prefix>.task-id`/`<prefix>.provenance` plus explicit
disposable/test labels from the command (never relabeling an existing volume).
Other volume/network/image creates and `docker build`/`docker buildx build`
receive injected labels.

The Compose wrapper runs the real `docker compose config --format json`
read-only, validates existing labels, generates a temporary YAML override that
labels services and managed (non-external) volumes/networks, preserves explicit
files and reproduces Compose auto-discovery (`compose.yaml`, override files,
`COMPOSE_FILE`, `--project-directory`) because appending `-f` disables default
discovery, then invokes Compose with the override and removes it after exit.
The real resolved config is validated by the integration suite.

Labels are evidence, not deletion authorization: lifecycle classification still
requires verified task completion/grace, safe mounts and roles, no persistent
volume/restart/shared/malformed/protected conditions, retention and fresh
revalidation. Named volumes carrying only wrapper provenance are protected.
An optional state event ledger (`provenance-events.json`) can ingest sanitized
wrapper-labelled Docker event records under a lock; it keeps bounded history
and never authorizes deletion. Unlabelled external events are skipped.

Attribution can be impossible when PATH activation is absent, the resource was
created outside T3/wrapper environments, worktree evidence disappeared, or
ownership is ambiguous. Such resources fail closed; the operator can
`adopt` exact resources for a completed/retired task (or apply explicit
protected labels/roles for intentional keeps).

## Host resource lifecycle

Dedicated host stages are disabled unless the stage flag is enabled:

- **Package caches**: shared inventory discovers npm/npx/pnpm/uv/pip/Corepack/
  APT/T3 compile/OpenCode cache locations. Dedicated cleanup enforces per-cache
  budgets and retention by deleting exact cache entries with instance/mtime/size
  guards. Only uv uses the native `uv cache prune` command (native cache lock).
  Persistent OpenCode data and UV Python/tool installations are report-only.
  Excluded paths stay protected without blocking unrelated cache cleanup.
- **Logs**: T3 and OpenCode log roots are walked without following symlinks.
  Active files are never compressed/removed. Rotated files are compressed after
  the compression threshold, expired rotated/compressed files are deleted past
  retention, and managed rotated logs are removed oldest-first to meet the total
  budget. Excluded/protected logs remain visible and protected but are excluded
  from managed budget pressure; a remaining managed overage is reported as a
  blocker.
- **T3 runtime versions**: current running/recorded runtime versions plus the
  newest rollback versions (`runtime_versions_keep`, minimum 2) are protected.
  Older versions past retention may be deleted. If the current version cannot
  be determined, every version is protected and the scan fails closed.
- **Playwright browsers**: references are collected from every T3 runtime
  version manifest, project/worktree manifests and `.links` metadata. Any
  unresolved, malformed, symlinked or unreadable link/manifest protects all
  browsers; duplicate/custom installations are reported. Only unreferenced
  browser revision directories past retention may be deleted.

Host concurrency and activity safety:

- `/proc` inspection scans processes for open files/current working
  directory, mappings, executable and command-line usage; cache, log, runtime
  and browser planning protects in-use entries. As root (the installed systemd
  service runs as root) all UIDs are inspected; unprivileged runs inspect their
  own UID and skip other-UID processes as a documented limitation. Processes
  returning `EPERM`/`EACCES` for `/proc` metadata (non-dumpable/LSM/ptrace
  restrictions) are counted as `skipped_inaccessible` and skipped. Unexpected
  metadata failures and unreadable process tables fail closed. Cache/log roots
  owned by other users remain protected by managed-root/ownership checks.
- Package-cache deletion revalidates entry token, mtime, size and fresh activity
  immediately before deletion; native `uv cache prune` keeps uv's lock. Manual-
  only shared npm/pnpm/pip actions remain report-only/manual-only where activity
  cannot be proven.
- Log compression/appends are guarded by a non-blocking lock, `O_NOFOLLOW`/`fstat`
  consistency checks, CRC+size round-trip decompression verification and
  directory fsync before source unlink. Partial targets are removed on failure
  and source logs are retained. Active/open/downloading or concurrently changing
  logs are skipped/protected rather than deleted.
- Cache/log/runtime/browser mutations use a guarded quarantine rename where
  applicable, recheck activity/inode after rename, and restore on pre-delete
  failure; runtime/browser actions re-read current process/manifest references
  and re-plan eligibility.

Every host mutation re-validates symlink-safe ancestors, managed-root
containment, protected/excluded paths, instance tokens, mtime/size and (for
caches) re-measured entry size immediately before acting. Cache and log roots
cannot be the managed root itself or broad protected roots.

## Staged pressure orchestration

Dedicated stage order prioritizes safe reclamation:

1. abandoned containers
2. unused networks
3. disposable volumes (including pending-after-container candidates)
4. unused images
5. BuildKit cache
6. package caches
7. logs
8. browser caches
9. runtime versions
10. legacy shared-only stages, if enabled, reported as skipped in dedicated mode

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
- A running disposable container is stopped gracefully with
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
dry runs never overwriting last success). Reports never include conversation
content.

## Revalidation and race handling

Every destructive action performs just-in-time revalidation:

- Dedicated Docker resources: refresh T3 snapshot and registry, fresh Docker
  inventory, re-classify the exact immutable/name identity, compare instance
  token, re-check task completion/idle status/references, gracefully stop
  running descendants first if required, re-assess the stopped container, then
  re-prove daemon identity/locality before exact-ID removal. A failure blocks
  all remaining Docker actions in the sweep.
- Dedicated host filesystem actions: re-check symlinks/ancestors/containment/
  exclusions, instance tokens and mtime/size, re-measure cache entries, re-read
  runtime/browser references and re-plan eligibility before deletion/compression.
- Shared owned Docker actions: preserve the ordered recheck of exact resource,
  T3 state, registry/ownership, protection, daemon locality and disk target.

Between recheck and mutation there is a small unavoidable window; the daemon
itself refuses unsafe removals (running container, attached network, referenced
image), and no `--force` is used for removal.
