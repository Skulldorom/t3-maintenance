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

## Fail-closed matrix

| Uncertainty | Result |
| --- | --- |
| `DOCKER_HOST` and `DOCKER_CONTEXT` both set | Docker verification fails. |
| Endpoint is TCP, SSH or an unlisted socket | Docker verification fails. |
| `docker info` fails or root dir is malformed | Docker verification fails. |
| Docker inspect output is malformed or short | Inventory fails; no mutation. |
| Registry JSON is corrupt, duplicate-keyed or schema-mismatched | Load fails; ownership-sensitive deletion blocked. |
| Registry key and immutable ID disagree | Load fails; deletion blocked. |
| T3 database missing or schema incomplete | Snapshot unverified; owned resources protected. |
| Thread payload malformed | Snapshot unverified; fail closed. |
| Task unknown, active, recent or not deleted long enough | Resource protected. |
| Container running or stop time unknown | Resource protected. |
| Network attached to a container or built-in | Resource protected. |
| Image referenced by a container | Resource protected. |
| `df` fails or is internally inconsistent | Cleanup blocked before mutation. |
| Disk recheck fails before an action | Action marked failed; run stops. |
| Post-action measurement fails | Never reports target reached. |

## Race handling

Inventory is a snapshot, so every action performs a just-in-time recheck:

- containers are re-inspected and re-evaluated for running state, stop time,
  ownership and task retirement;
- networks are re-inspected for attachments and ownership;
- images are re-inspected together with current containers for references.

Between the recheck and the removal there is still a tiny unavoidable window.
The Docker daemon itself provides the final guard:

- `docker rm` refuses to remove a running container;
- `docker network rm` refuses to remove a network with active endpoints;
- `docker image rm` refuses to remove an image used by a container;
- no `--force` is passed to `rm`; the opt-in host BuildKit cache stage is the
  only place BuildKit's non-interactive confirmation flag is used.

A failure in that window is reported as a failed action, not retried with force.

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
the report says so.

## Docker endpoint verification

Accepted endpoints are local Unix sockets only:

1. if `DOCKER_HOST` is set, use it;
2. otherwise inspect the selected Docker context;
3. reject non-`unix:///` endpoints;
4. resolve the socket path and require it in `docker.allowed_endpoints`;
5. run `docker info` and require a valid absolute `DockerRootDir`.

Setting both `DOCKER_HOST` and `DOCKER_CONTEXT` is rejected as ambiguous.
Every mutation then runs with `DOCKER_HOST` set to the verified endpoint and
`DOCKER_CONTEXT` removed, so a later context switch cannot redirect a removal.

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
- A single `flock`-based lock prevents concurrent runs.
- Installation is idempotent and backs up before replacing files.
- Uninstall refuses symlinked or unexpected destinations and leaves unknown
  files untouched.
