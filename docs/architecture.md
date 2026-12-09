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
| `t3maintenance/registry.py` | Atomic ownership registry keyed by `kind:immutable-id`. |
| `t3maintenance/t3state.py` | Read-only T3 SQLite snapshot and task-retirement decision. |
| `t3maintenance/docker.py` | Endpoint verification, Docker inventory, ownership decisions, exact-ID mutations. |
| `t3maintenance/caches.py` | Cache, Playwright and global-package reporting. |
| `t3maintenance/worktrees.py` | Worktree, scratch and build-output reporting. |
| `t3maintenance/adoption.py` | Explicit adoption of pre-existing resources. |
| `t3maintenance/reporting.py` | Private state, atomic reports, lock and alert cooldown. |
| `t3maintenance/engine.py` | Status, audit, planning, execution and monitoring. |
| `t3maintenance/cli.py` | Command-line surface. |
| `installer.py` | Install, upgrade, rollback and uninstall. |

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
                                            ├──> re-measure pressure
                                            ├──> re-inspect each resource
                                            ├──> exact-ID removal
                                            └──> measure, persist report
```

Planning is separated from execution. A complete plan is built before any
mutation, which makes `--dry-run` a true simulation and gives the persisted
report a stable record of what was considered, protected and skipped.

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
owning task, the role, the owner, adoption time and the disposable flag. Saving
is atomic, mode `0600`, and refuses to overwrite a registry that failed to load.

## T3 state snapshot

The snapshot opens the state database with `mode=ro` and `PRAGMA query_only=ON`.
It requires the four projection tables used by the installed version. A missing
table or column makes the snapshot incomplete rather than guessed.

A task is retired when:

- the thread exists;
- no run is non-terminal, no provider session is running and no runtime request
  is pending;
- the thread is not recent and not resumable;
- an explicit deletion timestamp exists and is older than the grace period.

Archived-but-not-deleted threads are not retired because they can be restored.
Unknown task IDs are never retired.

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
