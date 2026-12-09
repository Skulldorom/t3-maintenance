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
explicit, the owning T3 task is retired or genuinely settled, and every safety
check passes. A conversation that T3 reports as settled automatically authorizes
cleanup of its own disposable resources; an active, resumable or unsettled
conversation keeps them protected. Volumes,
worktrees, scratch folders, Playwright browsers, npm/npx/pip/pnpm caches and
globally installed packages are **report-only**. Broad Docker pruning is never
run by default; optional host-wide BuildKit cache pruning is off unless an
operator explicitly enables it. It never forces a resource removal and never
stops a running container.

Version 1 is preserved as tag [`v0.1.0`](https://github.com/Skulldorom/t3-maintenance/tree/v0.1.0).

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
5. starts and enables the timer, then runs an installed-entrypoint health check;
6. on any failure, restores the prior files and the recorded timer/service state,
   and reports where the backup was preserved.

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
5. the owning task exists in T3 state and is one of: deleted past the grace
   period; genuinely settled by T3 past the grace period; or the exact resource
   was explicitly released after a terminal, non-live run;
6. retention, attachment, running-state and reference checks pass;
7. the exact resource instance still matches the inspected identity, and a
   just-in-time recheck immediately before the operation still passes;
8. the registry record, when present, is bound to the same verified Docker
   daemon and its immutable ID and instance fingerprint still match.

Containers must be stopped for the configured retention period. Running
containers are never stopped or removed. Networks with attached containers and
built-in networks are protected. Images referenced by any container are
protected. Volumes are always report-only.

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
  `--all`, `prune -a` or a remote endpoint. The only `--force` is BuildKit's
  non-interactive confirmation on the opt-in host-wide cache stage.
- Immediately before each destructive Docker action, the daemon identity,
  ownership registry and T3 snapshot are re-read. The action's resource is then
  re-inspected. A failed revalidation or resource recheck blocks every remaining
  Docker and BuildKit action for that sweep. Independent stages such as
  `uv-cache` may still run.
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
- A corrupted ownership registry or unavailable T3 state blocks
  ownership-sensitive deletion.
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
- BuildKit pruning is host-wide and therefore disabled by default.
- Volume sizes are not measured; mount-point probing is intentionally disabled.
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

CI runs the suite on Python 3.9 through 3.13. Tests use temporary directories,
fake Docker/git/cache commands and isolated SQLite fixtures. They never contact
the live Docker daemon destructively.

See [`docs/architecture.md`](docs/architecture.md),
[`docs/safety.md`](docs/safety.md) and [`docs/operations.md`](docs/operations.md)
for details.

## License

MIT. See [LICENSE](LICENSE).
