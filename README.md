# t3-maintenance

[![CI](https://github.com/Skulldorom/t3-maintenance/actions/workflows/ci.yml/badge.svg)](https://github.com/Skulldorom/t3-maintenance/actions/workflows/ci.yml)

A small, safety-first resource lifecycle companion for a self-hosted
[T3 Code](https://github.com/pingdotgg/t3code) installation.

> **Unofficial.** This project is not maintained by the T3 Code authors. It is a
> temporary companion for installations that need predictable disk maintenance
> before upstream resource lifecycle support
> ([pingdotgg/t3code#46700](https://github.com/pingdotgg/t3code/pull/46700)) is
> released.

Version 2 is ownership-aware. It removes Docker resources only when ownership is
explicit, the owning T3 task is retired, and every safety check passes. Volumes,
worktrees, scratch folders, Playwright browsers, npm/npx/pip/pnpm caches and
globally installed packages are **report-only**. Broad Docker pruning is never
run by default; optional host-wide BuildKit cache pruning is off unless an
operator explicitly enables it. It never forces a resource removal and never
stops a running container.

Version 1 is preserved as tag [`v0.1.0`](https://github.com/Skulldorom/t3-maintenance/tree/v0.1.0).

## What changed in v2

- **Ownership registry** with immutable Docker IDs and explicit `adopt`.
- **Label compatibility** with T3 Code's `io.t3code.*` labels.
- **Read-only T3 state snapshot** used only to decide whether a task is retired.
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
3. stops the timer, installs the package and rewrites the units;
4. starts and enables the timer again.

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

`T3_MAINT_INTERVAL` accepts values such as `300s`, `5min` or `1h`. The default
is `5min`.

### Roll back

```sh
sudo ./rollback.sh                 # most recent pre-install backup
sudo ./rollback.sh --backup <id>   # a specific backup directory name
```

A rollback restores the previous package, configuration, state, units and
launcher from `backups/<id>/`.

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
  "config_version": 2,
  "cleanup_threshold": 75,
  "critical_threshold": 85,
  "target_threshold": 60,
  "min_free_gib": 3.0,
  "automatic_cleanup": false,
  "lifecycle_dry_run": true,
  "automatic_stages": {
    "owned-containers": false,
    "owned-networks": false,
    "owned-images": false,
    "docker-build-cache": false,
    "uv-cache": false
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
`target_threshold < cleanup_threshold < critical_threshold`.

Cleanup starts only when disk usage is at or above `cleanup_threshold` **or**
free space is below `min_free_gib`. It stops when both the percentage target and
the minimum-free target are met.

`automatic_cleanup` is the master switch for the timer. `automatic_stages`
selects which reviewed stages may run automatically. `lifecycle_dry_run` blocks
every new destructive stage (`owned-*` and host BuildKit pruning), including
manual runs, until an operator explicitly disables it. `uv-cache` remains the
only inherited stage that is not gated, because v1 already validated it.

`docker-build-cache` is host-wide BuildKit pruning and additionally requires
`allow_host_buildkit_prune=true`. It never removes named volumes.

## Commands

```sh
sudo t3-maintenance status                 # compact JSON status
sudo t3-maintenance audit                  # full inventory; persists a private report
sudo t3-maintenance resources              # ownership registry and Docker decisions
sudo t3-maintenance cleanup --dry-run      # plan only, no mutations
sudo t3-maintenance cleanup                # respects lifecycle_dry_run
sudo t3-maintenance cleanup --force        # ignore disk pressure, not safety checks
sudo t3-maintenance cleanup --automatic    # only configured automatic stages
sudo t3-maintenance monitor                # timer entry point; quiet when healthy
t3-maintenance version                     # package version
```

`status`, `audit`, `resources`, `cleanup` and `adopt` print JSON. Reports are
written atomically with mode `0600` under
`/opt/t3-maintenance/state/reports/`.

Exit codes:

- `0`: success, dry run, or intentionally skipped;
- `1`: blocked/partial cleanup, Docker inventory failure, or critical pressure;
- `2`: invalid configuration, unsafe request, or internal maintenance error.

## Ownership model

A Docker resource is eligible only if **all** of these are true:

1. ownership comes from valid `io.t3code.*` labels or an explicit registry record;
2. the immutable ID is exact and stable (`sha256:` for images);
3. the resource is marked disposable;
4. the role is not a protected data role;
5. the owning task exists in T3 state and is deleted past the grace period;
6. retention, attachment, running-state and reference checks pass;
7. a just-in-time recheck immediately before the operation still passes.

Containers must be stopped for the configured retention period. Running
containers are never stopped or removed. Networks with attached containers and
built-in networks are protected. Images referenced by any container are
protected. Volumes are always report-only.

### Adopting an existing resource

Adoption is explicit, never automatic. It requires an exact name or full
immutable ID, a T3 task ID that is already retired, and a role:

```sh
t3-maintenance adopt --kind container --name old-test-container \
  --task-id <retired-task-id> --role test --dry-run

t3-maintenance adopt --kind container --id <full-immutable-id> \
  --task-id <retired-task-id> --role test --apply
```

Conflicting labels, conflicting registry records, short IDs, tag-based image IDs
and active tasks are refused.

## T3 Code integration

The tool opens the installed state database in read-only mode and reads only
lifecycle metadata: thread IDs, timestamps, archived/deleted markers, task
runs, provider session status, pending runtime requests and worktree paths.
Conversation content, titles and credentials are never selected or reported.

If the database is missing, incomplete, malformed or unreadable, ownership
checks fail closed and owned-resource deletion is blocked. Report-only
inventory continues.

The state database location defaults to
`/opt/t3code/userdata/statev2.sqlite` and can be overridden with
`T3_MAINT_T3_BASE` or `T3_MAINT_PROJECT_ROOT`.

## Report-only inventory

The following are measured and reported but never removed automatically:

- Docker volumes, including anonymous volumes;
- git worktrees and T3 scratch folders;
- Playwright browser revisions;
- npm, npx, pip, pnpm, Corepack and APT caches;
- globally installed npm packages, including OpenCode platform binaries;
- build output and dependency directories inside worktrees.

`uv cache prune` is the only cache mutation, using uv's native cache lock.

## Safety and races

- Docker is contacted only through a verified local Unix socket. `DOCKER_HOST`
  and `DOCKER_CONTEXT` ambiguity, non-local endpoints, unlisted sockets and
  failed `docker info` block Docker operations. Every mutation pins
  `DOCKER_HOST` to the endpoint that was verified for that run.
- All Docker reads parse structured JSON; malformed output fails closed.
- Mutations use exact immutable IDs, never pass `--force` to `rm`, and never use
  `--all`, `prune -a` or a remote endpoint. The only `--force` is BuildKit's
  non-interactive confirmation on the opt-in host-wide cache stage.
- Every planned action is re-inspected immediately before it runs. A resource
  that started, gained an attachment, gained a container reference or changed
  ownership is protected.
- Disk pressure and the recovery target are re-measured before each operation.
  A failed or incomplete measurement stops the run.
- A single maintenance lock prevents concurrent cleanup. A corrupted ownership
  registry or unavailable T3 state blocks ownership-sensitive deletion.
- Any command failure is reported separately from "not enough space was
  recovered". The tool never claims success it cannot measure.

## Limitations

- T3 Code task retirement is inferred from the installed SQLite schema. A
  future schema change causes a closed failure, not silent deletion.
- BuildKit pruning is host-wide and therefore disabled by default.
- Volume sizes are not measured; mount-point probing is intentionally disabled.
- Caches owned by other users, hidden registries and non-Docker runtimes are out
  of scope.
- The `df` available-space delta can include unrelated concurrent activity.
- This project does not replace upstream lifecycle management.

## Troubleshooting

| Symptom | Meaning |
| --- | --- |
| `Docker endpoint ... is not in the configured local allowlist` | Add the local socket to `docker.allowed_endpoints`. |
| `ownership registry is unavailable or corrupt` | Restore `state/ownership.json` from a backup before cleanup. |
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
sh -n install.sh uninstall.sh rollback.sh
python3 scripts/scan_secrets.py
```

Tests use temporary directories, fake Docker/git/cache commands and isolated
SQLite fixtures. They never contact the live Docker daemon destructively.

See [`docs/architecture.md`](docs/architecture.md),
[`docs/safety.md`](docs/safety.md) and [`docs/operations.md`](docs/operations.md)
for details.

## License

MIT. See [LICENSE](LICENSE).
