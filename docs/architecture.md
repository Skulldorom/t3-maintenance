# Architecture

## Goals

`t3-maintenance` is deliberately small. It is not a general host cleaner. It
answers one question: *may this specific Docker resource be removed because its
owning T3 Code task is finished with it?*

Everything else is inventory.

## Modules

| Module | Responsibility |
| --- | --- |
| `t3maintenance/util.py` | JSON, timestamps, atomic writes, subprocess runner. |
| `t3maintenance/config.py` | Schema validation, conservative defaults, v1 migration. |
| `t3maintenance/storage.py` | `df` measurement, pressure, target and reclaimed-space calculations. |
| `t3maintenance/registry.py` | Atomic ownership registry, daemon binding, release ledger and strict IDs. |
| `t3maintenance/t3state.py` | Read-only T3 SQLite snapshot, retirement/settlement/completion proofs and thread classification. |
| `t3maintenance/docker.py` | Endpoint and daemon-peer verification, inventory, ownership decisions, exact-ID mutations and builder checks. |
| `t3maintenance/caches.py` | Cache, Playwright and global-package reporting. |
| `t3maintenance/worktrees.py` | Worktree, scratch and build-output reporting. |
| `t3maintenance/adoption.py` | Explicit adoption, audited release and revocation. |
| `t3maintenance/reporting.py` | Private state, atomic reports, lock and alert cooldown. |
| `t3maintenance/engine.py` | Status, audit, planning, revalidation, execution and monitoring. |
| `t3maintenance/cli.py` | Command-line surface. |
| `installer.py` | Transactional install, upgrade, rollback and uninstall. |

`t3-maintenance.py` is a thin executable wrapper that adds the checkout or
installation directory to `sys.path` and calls the CLI. The systemd units call
the wrapper through `/usr/local/bin/t3-maintenance`.

## Data flow

```
config.json ──> validate/migrate ──┐
                                   ├──> engine.cleanup()
T3 state (read-only) ──> snapshot ─┤        │
ownership.json ──> registry ───────┤        ├──> plan actions
Docker (local socket) ──> inventory┘        │
                                            ├──> re-inspect exact resource
                                            ├──> re-read T3 state
                                            ├──> re-read registry/release
                                            ├──> re-evaluate protection
                                            ├──> re-verify daemon identity/peer
                                            ├──> recheck disk/recovery target
                                            ├──> exact-ID removal
                                            └──> measure, persist report
```

Planning is separated from execution. A complete plan is built before any
mutation, which makes `--dry-run` a true simulation and gives the persisted
report a stable record of what was considered, protected and skipped. One
daemon/state revalidation failure during execution blocks every remaining Docker
and BuildKit action for that sweep.

## Ownership resolution

For each Docker resource:

1. **Registry lookup** by `kind:id`.
2. **Label lookup** using `io.t3code.managed`, `.owner`, `.resource`, `.task-id`,
   `.disposable` and optional `.role`.
3. **Reconciliation**:
   - registry only: owned by registry;
   - labels only: owned by labels;
   - both: task and role must agree;
   - malformed or conflicting: protected, reason recorded;
   - neither: unowned, protected, never selected.

A registry record stores the immutable ID, the live name (for operators), the
owning task, the role, the owner, adoption time, the disposable flag, the
verified Docker `daemon_id` and an immutable instance fingerprint
(`instance_token`). Saving is atomic, mode `0600`, and refuses to overwrite a
registry that failed to load. IDs are validated strictly by kind; short prefixes
and tag-based image references are rejected. A record adopted from a different
daemon is a conflict, not ownership. The instance fingerprint (resource
`Created` time plus, for images, the daemon's local `LastTagTime`) distinguishes a
recreated content-identical image from the adopted one; a mismatch protects the
resource and requires explicit re-adoption. Legacy image records without a
fingerprint fail closed until re-adopted; containers and networks keep their
random immutable IDs.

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
choosing a side.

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

Settlement fails closed on unknown override values, malformed payloads, a
future timestamp or an unreadable database. It never authorizes unrelated or
unowned resources; it only unlocks the same ownership, protection and retention
checks used for a retired task.

Archived-but-not-deleted threads are not retired because they can be restored,
and they are not settled unless T3 explicitly records settlement. Unknown task
IDs are never retired or settled. The snapshot also exposes a classification
breakdown (running, deleted, archived, recently updated, resumable) so an active
count can be explained rather than treated as a deletion list.

`release` uses a separate completion proof: the task has a terminal latest run
and no live activity. It does not require archiving, deletion or settlement, so
an ordinary completed coding task can release a specific disposable resource.
That proof authorizes cleanup of only the released resource and stops working if
the task resumes. Deletion of unreleased resources still requires retirement or
authoritative settlement. The cleanup recheck requires the task to remain
non-live and the daemon binding, instance fingerprint and labels to stay
consistent.

## State directory

```
/opt/t3-maintenance/
├── config.json
├── installed.json
├── maintenance.lock
├── state/
│   ├── ownership.json
│   ├── alerts.json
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
Reports never include conversation content.

## Migration from v1

A config without `config_version` and limited to the v1 keys is migrated:

| v1 | v2 |
| --- | --- |
| thresholds and `automatic_cleanup` | preserved |
| `automatic_stages.uv-cache` | preserved |
| `automatic_stages.docker-images` | mapped to `owned-images` |
| `automatic_stages.docker-build-cache` | disabled, with a note |
| — | `lifecycle_dry_run=true`, `min_free_gib=3.0` |

The original file is backed up before rewriting. The migration never broadens
permissions and never enables a host-wide destructive stage.
