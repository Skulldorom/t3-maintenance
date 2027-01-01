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
17. Never consider a named volume disposable merely because it is unreferenced.
    The one exception for unreferenced volumes is the opt-in `anonymous-volumes`
    stage on dedicated hosts, described below.
    Explicit protection always wins, including for anonymous volumes: shared,
    persistent, pinned, restart-policy, protected-role, malformed-label,
    unclassified and excluded protections block volume removal even when a
    disposable container attached to it is removed.
18. Host files are removed only by a package manager's own cache command, pinned
    to a reviewed cache path that cannot overlap protected/excluded paths. There
    is no direct-deletion fallback.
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
- volumes still referenced by any container, running or stopped (unless a pending disposable volume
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

An unassociated resource is eligible only with verified idle-host evidence
and explicit disposal intent. A local image, network or writable layer is not
marked disposable by age, provenance or idleness.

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
| Wrapper attribution unresolved (no env/unique provider-session mapping) | Original command passes through with no labels; resource fails closed until verified mount/adoption/idle-host proof. |
| Conflicting task-id/provenance labels in command or Compose service | Wrapper exits non-zero instead of guessing attribution. |
| Compose `config --format json` fails/malformed | Wrapper refuses to inject partial attribution and exits non-zero. |
| Unlabelled Docker event or ambiguous provider-session mapping | No attribution recorded; fail closed. |
| Task unknown/active/recent/resumable/snoozed/reopened | Resource protected. |
| Deleted task still has pending background/runtime/provider work | Treated as live; resource protected. |
| T3 database missing, schema incomplete or payload/column conflict | Snapshot unverified; lifecycle/ownership deletion blocked. |
| Container start/stop/creation time unknown | Running/stopped resource protected. |
| Named volume unreferenced but not explicitly/historically proven disposable | Protected; unreferenced is not disposable. |
| Volume looks generated but Docker's label, driver, scope or mountpoint disagrees | Protected as if named. |
| Any container has unreadable mount metadata | All anonymous volumes protected. |
| `docker events` fails or is malformed | All anonymous volumes protected. |
| Anonymous volume first seen, recreated, remounted or on another daemon | Retention clock starts again. |
| Package manager active, or the process table unreadable | That cache protected; others continue. |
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
| `/proc` activity unknown or active/open/downloading entry | Entry protected/skipped; fail closed on uncertainty (root scans all UIDs; unprivileged runs inspect same UID and document the limitation). |
| Cache/log entry token/mtime/size/activity changes before action | Action refused; no deletion. |
| Task resume detected after Docker mutation | Remaining destructive Docker actions blocked, including dependent volume cleanup. |

## Race handling

Maintenance holds its own lock; agents, T3, and direct Docker clients do not.
The final checks narrow rather than eliminate the mutation window. Recheck
current T3/registry/daemon/object evidence immediately before mutation, then
block remaining Docker work when a resume is detected. Never restart a workload
automatically to compensate. Stopped-container removal is not forced, and Docker
protects currently referenced volumes, in-use images and attached networks.
Docker has no compare-and-delete for volume names; a replacement racing the
final check or a same-second recreation with identical metadata cannot be ruled
out. Removal of task-owned and named test volumes is off unless `dedicated.allow_unsynchronized_volume_removal`
is enabled. Do not reuse disposable volume names during maintenance. Image content IDs are not unique installation identities;
fresh tag timestamps protect retags when the daemon provides them.

Running-container stop is independently gated by
`dedicated.allow_unsynchronized_container_stop=false` by default. A resume may
still race an opted-in stop, and Docker can kill a process after its timeout.
AutoRemove containers are never stopped by maintenance: Docker would bypass
the post-stop and volume checks.
BuildKit targets only the built-in Docker driver with a fresh CLI config pinned
to the verified local endpoint. BuildKit, not maintenance, decides which cache
records are in use; it is host-wide cache eviction, not per-task proof or a
promise that future rebuilds remain offline.

No filesystem mutation other than native package-cache commands is enabled.
A quarantine recovery never overwrites a replacement file, directory or symlink;
unsupported no-overwrite primitives fail closed. Unknown orphan data is retained.

## Residual risks of automatic recovery

These remain after every check. They are the price of the opt-in stages.

**Anonymous volumes**

- *Wanted data.* If someone removed a container and still wanted its anonymous
  volume, the data is gone after retention. Docker cannot tell this apart from
  leftovers. Use named volumes or `exclusions.volumes`.
- *Attach during removal.* Containers are listed last, directly before
  `docker volume rm`. If one attaches after that, the daemon refuses the removal,
  because it checks references itself and `--force` is never used. If the removal
  wins, `docker run -v <64-hex-name>:/path` creates a new, empty volume under that
  name. This needs someone to reuse an anonymous volume's ID by hand after an hour
  unused.
- *Same name, new volume.* Docker has no compare-and-delete for volumes. A
  generated name is random, so only deliberate recreation within that instant
  could collide.
- *Missed use.* The timer starts a read-only event collector. Short, overlapping
  queries extend a bounded checkpoint only while the unfiltered event history
  remains available. A filtered count cannot prove continuity because unrelated
  events also consume the daemon's 256 slots. The collector stores the latest
  volume activity and checks an overlapping event when one is available. A full
  or discontinuous window restarts retention unless a separate verified replay
  covers it. Daemon process changes, failed inventory and invalid cursors also
  restart retention.
- *Bind aliases.* The inventory compares both directions of path containment,
  resolves symlinks and checks existing directory identities. An unreadable
  bind source is conservatively treated as a possible reference. Docker volume
  events do not describe short-lived bind aliases. A bind that exists only
  between scans, alias changes after inspection, and unrelated nested mounts
  exposed through a recursive bind remain limitations. Docker itself only
  interlocks removal against its native volume references.
- *Host processes.* Open files are checked through `/proc`. A process that opens a
  volume's directory later is not excluded.

**Package caches**

- Cache probes and cleanup use absolute, verified package-manager commands.
  Executable and symlink ownership and directory permissions are checked before
  invoking a tool. Cleanup also compares the executable identity with the one
  captured during planning. Commands run from the filesystem root with a
  restricted environment and a trusted interpreter search path.
- npm, npx, pip and pnpm have no lock shared with running installs. The process
  table is checked when planning, before the action and directly before the
  command. An install that starts after that can fail and needs a retry. Project
  dependencies and credentials are outside these caches.
- Emptied caches are downloaded again. Offline rebuilds can fail until then.
- pnpm offers no flag naming the store, so its path is re-read before the command.

**BuildKit**

- Pruning is host-wide. The zero-budget step makes the next build start cold.
  Records held by a running build are skipped by BuildKit.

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

### Commands for another Docker host

A task can work on another host through `--host`, `--context`, `DOCKER_HOST`,
`DOCKER_CONTEXT`, `docker context use` or another `--config`. What it makes there
must neither be removed there nor pass for evidence about something here that has
the same name.

- Every removal goes to the verified local daemon, as above. With a remote or
  unproven endpoint selected, all Docker stages refuse to run.
- The wrapper asks Docker itself which daemon a command will reach. Unless that is
  an allowed socket of the native local daemon, the command runs unchanged, and
  the note says that it worked elsewhere, or that nobody could tell. It names
  nothing as made. What it uses still protects, in case it was local after all. A
  build in a selected Buildx builder counts the same way, since that can be on
  another host.
- When T3's history is read, a command that selects another daemon in any of these
  ways, or an unusual socket, makes nothing here. Neither does one whose note says
  that it worked elsewhere.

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
