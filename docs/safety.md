# Safety model

## Non-negotiable rules

These rules are enforced in code, not documentation alone:

1. Never run `docker system prune`.
2. Never run `docker image prune --all`, `docker volume prune` or any
   unowned/broad Docker pruning.
3. In shared mode, never remove a Docker volume and never stop or restart a
   container.
4. Never pass `--force` to `docker rm`, `docker image rm` or
   `docker network rm`. The only `--force` in the codebase is BuildKit's
   non-interactive confirmation on the explicitly enabled/verified BuildKit cache
   stage. Dedicated container stop is graceful (`docker stop --time`), never
   forced.
5. Never mutate a remote Docker endpoint.
6. Never delete T3 session databases, conversation history, credentials, active
   or resumable worktrees, uncommitted work, active scratch folders, persistent
   OpenCode data, UV Python/tool installations, required runtime versions,
   persistent/unclassified volumes, or unknown/unverified active-task resources.
7. Never weak-safeguard shared-host behavior or auto-enable dedicated mode
   through migration.
8. Never continue destructive cleanup after a failed or incomplete disk
   measurement, incomplete inventory category, failed daemon revalidation or
   corrupted registry/inventory.
9. Never treat "command succeeded" as "space was recovered".
10. Never delete a resource when Docker, ownership, task state, references or
    instance identity is uncertain.
11. Never mutate Docker when the socket peer cannot be proven to be the native
    local `dockerd`; fall back to metadata-only reads.
12. Never continue a Docker sweep after a daemon/state revalidation failure.
13. Never treat an archived, old or inactive thread alone as deletion
    authorization, and never infer settlement or completion from inactivity or
    age alone.
14. Never treat a release as permission to delete a conversation or worktree.
    Release deletes nothing; it authorizes cleanup of only the exact released
    resource, subject to retention and fresh revalidation.
15. Never let a settled/completed conversation authorize deletion of a resource
    it does not reliably own/associate with, or of a protected/reserved resource.
16. Never let a stale settlement, completion, release, inventory record or
    registry decision survive a resume, incomplete scan or recreated resource.
    Every destructive step re-reads authoritative state and re-inspects the
    exact instance.
17. Never consider a volume disposable merely because it is unreferenced.
    Explicit protection always wins, including for anonymous volumes: shared,
    persistent, pinned, restart-policy, protected-role, malformed-label,
    unclassified and excluded protections block volume removal even when a
    disposable container attached to it is removed.
18. Dedicated host actions never delete active logs, protected/excluded paths,
    symlinks or paths outside their verified managed root; target metadata,
    same-UID `/proc` activity and references are re-checked immediately before
    mutation. Compression failure or integrity-check failure never deletes the
    source log.
19. Wrapper-injected task-id/provenance labels are attribution evidence, never
    deletion authorization. Named volumes require an explicit disposable/test
    role or adoption; provenance alone cannot authorize named-volume removal.
20. Never continue destructive Docker actions after a post-mutation check shows
    a task resumed or an idle-host reconciliation became active.

## Host-mode boundary

- **Shared mode** (default): v2 behavior. Only explicitly labelled or adopted
  Docker resources can be removed; volumes, containers are never stopped,
  caches/browsers/logs/runtimes are report-only, and `uv cache prune` remains
  the only inherited cache mutation.
- **Dedicated mode**: explicit `host_mode: "dedicated"` opt-in plus individual
  stage flags. It adds task-aware classification well beyond manual ownership
  labels, but does not remove any shared safeguard. Both modes keep local-only
  Docker verification, exact-ID mutation, locking, audit/reporting, disk
  measurement and fail-closed behavior.
- Migration from v1/v2 keeps `host_mode="shared"` and all dedicated stages
  `false`.

## Dedicated protections

Dedicated cleanup protects resources that are:

- associated with an active, recent, resumable, snoozed, reopened or
  non-terminal task (no verified terminal run / no completion proof);
- running less than the abandoned-running activity grace;
- stopped less than disposable retention;
- labelled shared, `survive-completion`, pinned, `disposable=false`, malformed
  safety label or protected role (`db`, `database`, `postgres`, `data`,
  `persistent`, `keep`, `state`, `volume`, `cache`, `protected`);
- containers with restart policies, persistent/unclassified named volume mounts,
  non-local volume drivers, or bind mounts outside a verified task
  worktree/scratch;
- networks with attachments or built-in names;
- images referenced by containers;
- volumes still referenced by any container (unless a pending disposable volume
  is verified again after its disposable referencing containers are removed);
- unassociated resources while any task has live activity or T3 state is
  unverified;
- wrapper-labelled named volumes without an explicit disposable/test role or
  adoption;
- images whose freshest of config creation and daemon `LastTagTime` is below
  image retention (prevents freshly built BuildKit images inheriting an old
  base-image `Created` timestamp);
- selected by configured `exclusions` or disabled `capabilities`;
- referenced by any Playwright manifest or when any `.links` metadata is
  unresolved/malformed/symlinked/unreadable;
- current T3 runtime version, retained rollback versions, or all versions when
  current version cannot be verified;
- active log files or excluded/protected logs/caches/runtime/browser paths.

Only on a verified idle host (no live task activity) may explicitly disposable
unassociated containers reconcile, and unassociated unused non-builtin
networks/unreferenced old images reconcile under dedicated retention. Even then,
malformed/protected labels, references or uncertainty protect the resource.

## Fail-closed matrix

| Uncertainty | Result |
| --- | --- |
| `DOCKER_HOST` and `DOCKER_CONTEXT` both set | Docker verification fails. |
| Endpoint is TCP, SSH or an unlisted socket | Docker verification fails. |
| Socket peer is a proxy or not the native `dockerd` | Metadata-only; no Docker mutation. |
| Stale dockerd holds same socket path but connected peer differs | Metadata-only; only connected peer or PID 1 socket activation owner is trusted. |
| Multiple listening inodes advertised for socket path | Metadata-only; accepted listener ambiguous. |
| Peer in different mount/root namespace | Metadata-only; no Docker mutation. |
| `docker info` fails or daemon identity/root dir malformed | Docker verification fails. |
| Daemon identity/locality changes between verification and mutation | Remaining Docker actions blocked for the sweep. |
| Docker inspect output malformed/short | Inventory fails; no mutation. |
| Registry JSON corrupt, duplicate-keyed or schema-mismatched | Load fails; ownership-sensitive deletion blocked. |
| Registry key and immutable ID disagree | Load fails; deletion blocked. |
| Registry ID is short prefix/arbitrary string | Load/command rejected. |
| Registry record belongs to another daemon | Conflict; resource protected. |
| Registry record has no daemon binding | Untrusted for cleanup; release/re-adopt. |
| Persisted inventory unreadable/corrupt/unsupported schema | Dedicated lifecycle cleanup blocked; inventory never overwritten. |
| Image freshness uses `Created` only with old base timestamp | `LastTagTime` also checked; fresh tag/build protected. |
| Inventory scan incomplete for a category | Absent records preserved as unknown; no inferred deletion. |
| Instance token missing or changed (recreated resource) | Protected; no stale authorization/history reuse. |
| Malformed/shared/survive/pin/protected-role labels | Resource protected. |
| Anonymous volume has explicit/persistent/shared/pinned/restart protection | Volume and container protected; explicit protection always wins. |
| Wrapper attribution unresolved (no env/unique OpenCode mapping) | Original command passes through with no labels; resource fails closed until verified mount/adoption/idle-host proof. |
| Conflicting task-id/provenance labels in command or Compose service | Wrapper exits non-zero instead of guessing attribution. |
| Compose `config --format json` fails/malformed | Wrapper refuses to inject partial attribution and exits non-zero. |
| Unlabelled Docker event or ambiguous provider-session mapping | No attribution recorded; fail closed. |
| Task unknown/active/recent/resumable/snoozed/reopened | Resource protected. |
| Deleted task still has pending background/runtime/provider work | Treated as live; resource protected. |
| T3 database missing, schema incomplete or payload/column conflict | Snapshot unverified; lifecycle/ownership deletion blocked. |
| Container start/stop/creation time unknown | Running/stopped resource protected. |
| Volume unreferenced but not explicitly/historically proven disposable | Protected; unreferenced is not disposable. |
| Volume named/persistent/unclassified/non-local driver | Protected. |
| Playwright reference unresolved/malformed/symlinked | All browser installations protected. |
| Current T3 runtime unknown | All runtime versions protected. |
| Runtime/browser/log/cache path symlink, outside managed root, excluded or protected | Mutation refused; resource reported protected/failed safely. |
| Target mtime/size/instance changed since planning | Protected/skipped; no mutation. |
| BuildKit builder driver/endpoint not verified local daemon | BuildKit pruning blocked. |
| `df` fails or internally inconsistent | Cleanup blocked before mutation. |
| Disk recheck fails before/after action | Action failed/run stops; never claims target reached. |
| Incomplete pre/post disk measurement | No recovery number claimed; run blocked. |
| Log/cache budget overage remains after safe actions | Reported blocker, not bypassed by deleting active/protected data. |
| `/proc` activity unknown or active/open/downloading entry | Entry protected/skipped; fail closed on uncertainty (root scans all UIDs; unprivileged runs inspect same UID; EPERM/EACCES-protected processes are skipped and counted, documented limitation). |
| Log compression/verification/lock failure | Partial target removed; source log preserved and reported. |
| Cache/log entry token/mtime/size/activity changes before action | Action refused; no deletion. |
| Task resume detected after Docker mutation | Remaining destructive Docker actions blocked, including dependent volume cleanup. |

## Race handling

Inventory is a snapshot, so every destructive action performs ordered
just-in-time revalidation.

For dedicated Docker resources immediately before mutation:

1. disk/recovery target is re-measured (cleanup stops once target met);
2. local daemon identity/locality is re-proven;
3. fresh Docker inventory is taken;
4. the T3 snapshot and ownership registry are re-read;
5. the exact resource instance is re-classified with fresh T3 state and
   previous inventory history; instance token must match the planned token;
6. running containers are stopped gracefully with `--time` (never forced), then
   re-inspected and re-assessed; a stop failure or still-running state blocks
   removal;
7. `_final_docker_authorization()` refreshes T3 state immediately before the
   stop/removal call; `_post_docker_mutation_recheck()` blocks remaining
   destructive Docker actions if a task resumes or an idle host becomes active;
8. daemon identity/locality is re-proven again;
9. only then is the exact identity removed without `--force`. Volume removal
   re-reads T3, registry and Docker references immediately before acting.

For dedicated host resources immediately before mutation:

1. disk/recovery target is re-measured;
2. action kind, target path/root and safe containment are rechecked;
3. symlink ancestors/leaf and protected/excluded paths are rechecked;
4. instance token, mtime, size and cache entry size are rechecked;
5. `/proc` activity and fresh cache/log/runtime/browser references are
   recomputed from T3, process and manifest evidence; unknown inspection fails
   closed (root inspects all UIDs, unprivileged runs their own UID;
   EPERM/EACCES-protected processes are skipped and counted);
6. cache deletion uses guarded quarantine rename where applicable and rechecks
   activity/inode after rename, restoring on pre-delete failure;
7. log compression uses a non-blocking lock, `O_NOFOLLOW`/`fstat`, CRC+size
   round-trip verification and directory fsync before source unlink; a partial
   target is removed and source preserved on any failure;
8. only then is the exact entry removed/compressed.

For shared owned Docker resources the v2 ordered recheck remains: exact resource
re-inspection, fresh T3 state, registry/ownership, protection, daemon
identity/locality, disk target, then exact-ID removal.

One revalidation/resource-recheck failure blocks all remaining Docker and
BuildKit actions for that sweep. Independent host stages can still report their
own failures/skips. Between recheck and removal there is an unavoidable tiny
window because maintenance has no atomic synchronization with T3 or agent
processes; the Docker daemon refuses unsafe removals, failures are reported,
never retried with force. A task resume in the final read-to-stop window can
receive the graceful stop, but post-stop fresh validation prevents removal and
blocks remaining Docker actions; volume cleanup re-reads T3/registry/Docker
before deciding. Operators should treat this as a bounded guarantee, not
mutual exclusion; keep dry-run/grace periods conservative.

The ownership registry has the same protection: every read-modify-write
(adoption, release, revocation) and command that reads it runs under the single
maintenance lock. Inventory/report writes are atomic and private.

## Disk measurement and pressure

`df -Pk -- <path>` is parsed strictly. Percentage must agree with `used/total`
within tolerance; invalid/inconsistent values are rejected. All monitored
filesystems (`/`, project root, home) must be measurable. Any failure marks
measurement incomplete and blocks destructive cleanup.

The recovery target requires both:

- every monitored filesystem at or below `target_threshold`;
- every monitored filesystem with at least `min_free_gib` free.

Reclaimed space is the positive available-space delta per shared filesystem. It
is a measurement, not a promise; concurrent activity can affect it. If either
pre/post measurement is incomplete, `reclaimed_complete` is `false` and no
recovery number is claimed. Cleanup starts under pressure at
`cleanup_threshold` or below `min_free_gib`, maintains hysteresis until target,
and in dedicated mode may perform maintenance-only sweeps below pressure without
claiming recovery needed. Critical pressure may shorten retention only for
already-disposable resources and escalate safe cache reclamation as configured.

## Docker endpoint verification

Accepted endpoints are local Unix sockets only:

1. if `DOCKER_HOST` is set, use it;
2. otherwise inspect selected Docker context;
3. reject non-`unix:///` endpoints;
4. resolve socket path and require it in `docker.allowed_endpoints`;
5. run `docker info` and require valid absolute `DockerRootDir`, `ID` and daemon
   name;
6. prove locality: socket peer and process holding listening socket inode must
   include a root-owned, non-group/other-writable native `dockerd` in same mount
   and root namespaces.

Setting both `DOCKER_HOST` and `DOCKER_CONTEXT` is rejected as ambiguous. Every
Docker call runs with `DOCKER_HOST` set to the verified endpoint and
`DOCKER_CONTEXT` removed, so a later context switch cannot redirect removal. The
daemon identity is re-read before every mutation; changed `ID`, name or root
directory blocks the sweep.

If locality cannot be proven, the session is **metadata-only**: `docker info`
and read-only inventories/reports remain available, while every Docker and
BuildKit mutation is refused. This is conservative for proxies, forwarded
sockets, rootless daemons and containerized daemons.

## Settlement, completion and release authorization

Settlement is the primary shared-mode automatic authorization. A conversation
T3 reports as settled, with no live activity and past retirement grace,
authorizes cleanup of its own disposable resources. It fails closed on unknown
override, missing timestamp, newer `unsettledAt`, snooze or live evidence.
Inactivity, age and archiving are never settlement.

Dedicated completed-task cleanup uses a separate completion proof: terminal
latest run, no live execution/provider/background/request, not snoozed or
reopened without newer terminal run, and past completed-task grace. The owning
task must remain resolved/associated; resources are never deleted merely because
they are old.

`release` remains an explicit, resource-scoped override for a completed,
non-live task. It validates exact identity, registry adoption, task match,
daemon binding, instance fingerprint, fresh T3 state and non-empty reason. It
removes the ownership record, writes an auditable ledger entry and is revocable
before cleanup. Release authorizes cleanup of only that exact resource after
retention/fresh revalidation; it never deletes or authorizes deletion of the
conversation, worktree or other resources. If the task resumes, release no
longer authorizes deletion. Released resources without daemon binding or with
conflicting labels/records are report-only and re-adoption is refused until
revoked.

## BuildKit gate

BuildKit cache pruning requires:

- `docker-build-cache` stage enabled and `allow_host_buildkit_prune=true` in
  shared mode (dedicated mode uses the configured BuildKit retention/budget);
- a verified local Docker daemon;
- a successful fresh Docker inventory;
- verified T3 snapshot and loadable ownership registry (dedicated inventory must
  load successfully);
- `capabilities.buildkit` enabled;
- `buildx inspect` showing local `docker` driver and only endpoints resolving to
  the verified daemon;
- BuildKit support for `--filter` and `--max-used-space`.

Any failure disables the stage. Broad `docker system prune` is never used.

## Privacy and installer safety

The utility reads only lifecycle metadata from T3 state. It never selects
message bodies, conversation titles, prompts, credentials or provider secrets.
Reports contain resource IDs, names, sizes, reasons and timestamps. Ownership
state, inventory and reports live in a `0700` directory with `0600` files.

The installer never downloads or executes a remote script. Installation is
transactional: shutdown is verified, activation/health check must pass, prior
files/wrappers/service state is restored on failure. It installs attribution
wrappers under `<base>/agent-bin` only when safe (refuses symlink/non-marker
overwrites and never modifies PATH or the T3 service environment); uninstall
and rollback remove/restore only marker-owned wrapper files and merge backups
without clobbering unrelated files. `rollback.sh`, `installer.py` and backups
live under the installation base. Uninstall refuses symlinked or unexpected
destinations and leaves unknown files untouched. CI runs secret-pattern scans
and tests assert runtime files are ignored.

## Operational guardrails

- New destructive stages default to disabled.
- `lifecycle_dry_run=true` blocks every destructive stage except inherited
  `uv-cache`, including manual runs.
- Dedicated mode requires explicit host-mode opt-in; migration never enables it.
- Host-wide BuildKit pruning requires both stage flag and
  `allow_host_buildkit_prune=true` in shared mode.
- A single `flock`-based lock prevents concurrent runs and covers registry reads,
  adoption, release and revocation; provenance event ledger updates use their
  own lock and symlink-safe atomic file.
- Attribution wrappers are installed but PATH changes remain manual and are
  reported as `path_modified: false`; `attribution` shows wrapper/active status.
- Shared mode remains conservative even if wrappers are active: wrapper labels
  carry task-id/provenance, not shared-mode ownership/authorization labels.
