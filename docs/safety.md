# Safety model

## Non-negotiable rules

The implementation enforces these rules in code, not documentation alone:

1. Never run `docker system prune`.
2. Never run `docker image prune --all` or any unowned image pruning.
3. Never run `docker volume prune` or remove a volume.
4. Never pass `--force` to `docker rm`, `docker image rm` or
   `docker network rm`. The only `--force` in the codebase is BuildKit's
   non-interactive confirmation on the opt-in host-wide cache stage.
5. Never stop or restart a container.
6. Never mutate a remote Docker endpoint.
7. Never delete a worktree, scratch folder, Playwright browser, npm/npx/pip/pnpm
   cache or global package.
8. Never continue after a failed or incomplete disk measurement.
9. Never treat "command succeeded" as "space was recovered".
10. Never delete a resource when Docker, the registry or T3 state is uncertain.
11. Never mutate Docker when the socket peer cannot be proven to be the native
    local daemon; fall back to metadata-only reads.
12. Never continue a Docker sweep after a daemon/state revalidation failure.
13. Never treat an archived, old or inactive thread alone as deletion
    authorization, and never infer settlement from inactivity or age.
14. Never treat a release as permission to delete a conversation or worktree.
    Release itself deletes nothing; it authorizes cleanup of only the exact
    released resource, subject to retention and fresh revalidation.
15. Never let a settled conversation authorize deletion of a resource it does
    not own, or of a protected/reserved resource. Settlement authorizes only
    that conversation's own disposable resources.
16. Never let a stale settlement, release or registry decision survive a resume
    or a recreated resource. Every destructive step re-reads the authoritative
    state and re-inspects the exact instance.

## Fail-closed matrix

| Uncertainty | Result |
| --- | --- |
| `DOCKER_HOST` and `DOCKER_CONTEXT` both set | Docker verification fails. |
| Endpoint is TCP, SSH or an unlisted socket | Docker verification fails. |
| Socket peer is a proxy or not the native `dockerd` | Metadata-only; no Docker mutation. |
| A stale dockerd holds the same socket path but the connected peer is different | Metadata-only; only the connected peer or, for PID 1 socket activation, the single listening socket owner is trusted. |
| More than one listening inode is advertised for the Docker socket path | Metadata-only; the accepted listener is ambiguous. |
| Peer is in a different mount or root namespace | Metadata-only; no Docker mutation. |
| `docker info` fails, or root dir or daemon identity is malformed | Docker verification fails. |
| Daemon identity or socket locality changes between verification and mutation | Remaining Docker and BuildKit actions blocked for the sweep. |
| Docker inspect output is malformed or short | Inventory fails; no mutation. |
| Registry JSON is corrupt, duplicate-keyed or schema-mismatched | Load fails; ownership-sensitive deletion blocked. |
| Registry key and immutable ID disagree | Load fails; deletion blocked. |
| Registry ID is a short prefix or arbitrary string | Load or command rejected. |
| Registry record belongs to another daemon | Conflict; resource protected. |
| Registry record has no daemon binding | Untrusted for cleanup; release and re-adopt. |
| Lock path is outside the private installation root or has a symlinked ancestor | Lock acquisition refused. |
| Installer bin/systemd path has a symlinked ancestor before removal | Removal refused; target preserved. |
| Registry record has no live resource | Reported stale; never deleted automatically. |
| T3 database missing or schema incomplete | Snapshot unverified; owned resources protected. |
| Thread payload malformed | Snapshot unverified; fail closed. |
| Thread column and payload disagree on archive or deletion state | Snapshot unverified; fail closed. |
| Unknown or malformed settlement override | Snapshot unverified; fail closed. |
| Task unknown, active, recent, archived, or not deleted long enough | Resource protected. |
| Deleted task still has pending background work | Treated as live activity; resource protected even after the retirement grace period. |
| Conversation not settled, or settled with no verified timestamp | Resource protected unless the exact resource was explicitly released. |
| Conversation settled, but a live run, provider session/thread, pending runtime request or pending background work remains | Resource protected; settlement is not proven. |
| `unsettledAt` is newer than `settledAt`, or the conversation is snoozed | Resource protected. |
| Settlement is newer than the retirement grace period | Resource protected. |
| Registry record instance fingerprint does not match the live resource (for example a recreated content-identical image) | Resource protected; re-adopt explicitly. |
| Legacy image record has no instance fingerprint | Resource protected until explicitly re-adopted. |
| Container running or stop time unknown | Resource protected. |
| Network attached to a container or built-in | Resource protected. |
| Image referenced by a container | Resource protected. |
| BuildKit builder driver or endpoint is not the verified local daemon | Host BuildKit pruning blocked. |
| `df` fails or is internally inconsistent | Cleanup blocked before mutation. |
| Disk recheck fails before an action | Action marked failed; run stops. |
| Post-action measurement fails | Never reports target reached. |

## Race handling

Inventory is a snapshot, so every action performs an ordered just-in-time
revalidation. For Docker resources, immediately before the action:

1. the exact resource is re-inspected by immutable ID, proving it still exists,
   is the same instance (creation fingerprint) and, for containers, is still
   stopped;
2. the T3 snapshot is re-read from the authoritative database, so a resume,
   settlement change, deletion or new activity is seen;
3. the ownership registry is re-read from disk, so an adoption, release or
   revocation is seen, and ownership/protection is re-resolved against the fresh
   record and instance fingerprint;
4. protection is re-evaluated against the fresh resource, ownership and T3
   snapshot, including settlement, release, protected roles, retention,
   attachment, running state and image references;
5. the daemon identity is re-read and compared with the verified daemon, and the
   socket peer is re-proven to be the native local `dockerd`;
6. disk and the recovery target are rechecked;
7. only then is the exact immutable ID removed, without `--force`.

Steps 1-7 run with no lengthy work in between. One revalidation or
resource-recheck failure blocks all remaining Docker and BuildKit actions for
that sweep. Independent stages such as `uv-cache` may still run.

Between the recheck and the removal there is still a tiny unavoidable window.
The Docker daemon itself provides the final guard:

- `docker rm` refuses to remove a running container;
- `docker network rm` refuses to remove a network with active endpoints;
- `docker image rm` refuses to remove an image used by a container;
- no `--force` is passed to `rm`; the opt-in host BuildKit cache stage is the
  only place BuildKit's non-interactive confirmation flag is used.

A failure in that window is reported as a failed action, not retried with force.

The ownership registry has the same protection: every read-modify-write
(adoption, release and revocation) and every command that reads it runs while
holding the single maintenance lock.

## Disk measurement

`df -Pk -- <path>` is parsed strictly. The percentage must agree with
`used/total` within rounding tolerance. Values are rejected if total is
non-positive, used or available exceed total, or the row is malformed.

All monitored filesystems must be measurable. A failure on any monitored path
marks the state incomplete, and incomplete state blocks destructive cleanup.
This is intentionally stricter than "the root filesystem looked fine".

The target requires both:

- every monitored filesystem at or below `target_threshold`, and
- every monitored filesystem with at least `min_free_gib` free.

Reclaimed space is the positive available-space delta per shared filesystem.
It is a measurement, not a promise. Concurrent activity can make it inaccurate;
the report says so. If either the pre- or post-action measurement is incomplete,
`reclaimed_complete` is `false` and no recovery number is claimed.

## Docker endpoint verification

Accepted endpoints are local Unix sockets only:

1. if `DOCKER_HOST` is set, use it;
2. otherwise inspect the selected Docker context;
3. reject non-`unix:///` endpoints;
4. resolve the socket path and require it in `docker.allowed_endpoints`;
5. run `docker info` and require a valid absolute `DockerRootDir`, `ID` and
   daemon name;
6. prove locality: the socket peer, and the process holding the listening
   socket inode, must include a root-owned, non-group/other-writable native
   `dockerd` in the same mount and root namespaces.

Setting both `DOCKER_HOST` and `DOCKER_CONTEXT` is rejected as ambiguous.
Every Docker call then runs with `DOCKER_HOST` set to the verified endpoint and
`DOCKER_CONTEXT` removed, so a later context switch cannot redirect a removal.
The daemon identity is re-read before every mutation; a changed `ID`, name or
root directory blocks the sweep.

If locality cannot be proven, the session is **metadata-only**: `docker info`
and read-only inventories/reports remain available, while every Docker and
BuildKit mutation is refused. This is deliberately conservative for proxies,
forwarded sockets, rootless daemons and containerized daemons.

## Settlement and release authorization

Settlement is the primary automatic authorization. A conversation that T3
reports as settled, with no live run, provider session/thread, pending runtime
request or pending background work, and past the retirement grace period,
authorizes cleanup of its own disposable resources without any manual release.
The predicate fails closed on unknown override values, a missing timestamp, a
newer `unsettledAt`, snooze, or any live execution evidence. Inactivity, age and
archiving are never treated as settlement.

`release` remains an explicit, resource-scoped override for a completed,
non-live task, including a resumable thread that has not been archived, deleted
or settled. It validates exact resource identity, registry adoption, task match,
the daemon binding and instance fingerprint, fresh T3 state and a non-empty
reason. It removes the ownership record and writes an auditable ledger entry with
the prior record, and is revocable before cleanup. The release authorizes cleanup
of only that exact resource, after retention and a fresh revalidation; it never
deletes or authorizes deletion of the conversation, worktree or any other
resource. If the task resumes, the release no longer authorizes deletion, even
though the conversation may later become settled again. Released resources with
no daemon binding or a conflicting label/record are report-only, and re-adoption
is refused until the release is revoked.

## BuildKit gate

Host-wide BuildKit pruning requires all of:

- `allow_host_buildkit_prune=true` and the `docker-build-cache` stage enabled;
- a verified local Docker daemon;
- a successful fresh Docker inventory;
- a verified T3 snapshot and loadable ownership registry;
- `buildx inspect` showing the local `docker` driver and only endpoints that
  resolve to the verified daemon;
- BuildKit support for `--filter` and `--max-used-space`.

Any failure disables the stage. Broad `docker system prune` is never used.

## Privacy

The utility reads only lifecycle metadata from T3 state. It never selects
message bodies, conversation titles, prompts, credentials or provider secrets.
Reports contain resource IDs, names, sizes, reasons and timestamps. Ownership
state and reports live in a `0700` directory with `0600` files.

The installer never downloads or executes a remote script. The public
repository must not contain installation-specific paths, personal conversation
IDs, tokens or private repository names; CI runs a secret-pattern scan and the
tests assert that runtime files are ignored.

## Operational guardrails

- New destructive stages default to disabled.
- `lifecycle_dry_run=true` blocks every new destructive stage, including manual
  runs.
- Host-wide BuildKit pruning requires both a stage flag and
  `allow_host_buildkit_prune=true`.
- A single `flock`-based lock prevents concurrent runs and covers registry
  reads, adoption, release and revocation.
- Installation is transactional: shutdown is verified, activation and a health
  check must pass, and prior files plus the recorded service state are restored
  on failure.
- `rollback.sh`, `installer.py` and backups live under the installation base, so
  permanent rollback does not depend on the installation checkout.
- Uninstall refuses symlinked or unexpected destinations and leaves unknown
  files untouched.
