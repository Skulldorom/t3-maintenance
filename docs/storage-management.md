# Storage management and rollout

## Incident and recovery

A 24.50 GiB ext4 root reached 97% utilization after workspace dependencies,
agent history, Docker images and system journals accumulated. The five-minute
timer ran. In one 24-hour sample all 249 runs exited unsuccessfully, even
though the commands inside them often succeeded. An empty BuildKit cache
received four prune commands while the latest before/after free-space reading
fell by 204 KiB. One agent task alone installed 941 MiB of project dependencies
in two checkouts. The filesystem and engine reported different kinds of
storage estimates, and detailed maintenance output dominated the journal.

Approved operational recovery was performed separately from this code change.
Before reducing journal retention, the maintenance journal and key disk
evidence were preserved in a private directory on the affected host.

| Operation | Available bytes before | Available bytes after | Signed change | Category measurement |
| --- | ---: | ---: | ---: | --- |
| Apply journald limits and restart journald | 782,491,648 | 1,578,221,568 | +795,729,920 | Journal 987.4 to 228.5 MiB |
| Rotate and vacuum archived journals | 1,578,221,568 | 1,583,140,864 | +4,919,296 | Journal 228.5 to 220.3 MiB. Vacuum itself reported zero archived bytes removed. |
| APT native cache clean | 1,612,697,600 | 1,733,640,192 | +120,942,592 | APT archive allocation fell 25,583,616 bytes. The native command also clears regenerable APT metadata caches; concurrent filesystem activity may contribute to the balance. |
| npm native download-cache clean | 1,739,939,840 | 2,399,653,888 | +659,714,048 | npm directory fell 659,791,872 bytes. The npx cache was left in place. |

Filesystem snapshots include concurrent writes and frees. The npm step first
deferred while npm processes were active. After checking activity again, it
moved only the download cache to a private path before invoking npm against
that path. Subsequent npm invocations use the normal cache path. Docker images,
volumes, workspace directories, and application databases were left in place.

## Automatic policy

- The existing timer samples space every five minutes. Healthy steady-state
  ticks avoid Docker, T3 state scans, and package-manager probes. The allocation
  sample and routine dedicated-host sweep default to three hours. A newly
  critical condition can make a sweep due sooner. Sweeps are serialized with
  manual maintenance. A long sweep can delay the next timer tick. The monitor
  sends a preflight heartbeat before a scheduled allocation scan.
- The default automatic policy triggers at 85% used or below a capacity-aware
  free-space floor. The floor is the smaller of `min_free_gib` and 20% of the
  filesystem. Recovery aims for 82% or less and adds up to 512 MiB of reserve.
  Critical pressure is 90% or below the smaller of 2 GiB and half the floor.
  On a roughly 25 GiB root with a configured 4 GiB floor, the absolute recovery
  target is about 4.5 GiB. Manual cleanup retains the existing configured
  thresholds. Set `monitoring.capacity_policy` to false to use those thresholds
  for automatic monitoring too.
- Under unresolved pressure the default retry starts at 30 minutes and backs
  off to four hours. A measured gain of 16 MiB or more resets the escalation.
  A clean sweep with no eligible actions reports unresolved pressure without
  failing the unit. Measurement, execution, or reporting errors still fail
  the unit. Empty or entirely in-use BuildKit caches are skipped again just
  before execution. Automatic BuildKit maintenance keeps an age filter,
  uses one bounded pass and never escalates to an all-cache prune.
- Allocation samples charge each inode once, skip other devices and symlinks,
  and label workspace artifacts and download caches independently. Workspace
  artifacts default to a 3 GiB advisory budget. Download caches default to a
  1.5 GiB aggregate budget alongside tool budgets. An over-budget cache group
  can bring forward the APT action on a dedicated host. APT's archive
  directory is pinned, its archive lock remains enabled, and its independent
  package lists and metadata cache paths are disabled for this action. Package-manager
  cache readers without a coordinating interlock are report-only in automatic
  runs, including UV consumers in symlink mode.
- Docker image unique bytes come from the engine and are separate from
  filesystem deltas. Shared layers may be freed only when their last reference
  goes away. For workspace and cache categories the physical sample gives
  allocated blocks, never an estimate of safe removal. Each detailed report
  slot is capped at 4 MiB and retains an outcome and counts on overflow.
- The monitor records a signed delta per filesystem, refuses to infer recovery
  if the filesystem set changes, and distinguishes timer state, recent
  execution, last sweep, last recovery, and ongoing pressure. Positive net
  space during a sweep still includes concurrent activity.

## Compose, builds and Docker logging

Compose project/service and OCI source/revision labels are recorded as
provenance. They do not authorize removal. Declare task ownership at creation
where the workflow can attest both the task ID and disposal intent. Use service
labels for disposable containers and **build labels** for disposable images.
An image example, using the default management prefix and a known test image:

```yaml
services:
  integration:
    image: registry.example.org/team/disposable-integration:task-tag
    build:
      context: .
      labels:
        io.t3code.managed: "true"
        io.t3code.owner: t3code
        io.t3code.resource: image
        io.t3code.task-id: "${T3CODE_THREAD_ID:?requires a T3 task}"
        io.t3code.role: test
        io.t3code.disposable: "true"
        org.opencontainers.image.source: "https://example.org/team/repo"
        org.opencontainers.image.revision: "${SOURCE_REVISION:?requires a revision}"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

The same labels can be supplied to a direct build with `docker build --label`.
The wrapper leaves arbitrary Compose arguments, contexts, builders and
destinations alone. Automatic image removal additionally requires dedicated
mode, the `unused-images` stage, a completed-task/disposal decision,
seven-day minimum retention, no references, and an immutable digest at an
explicitly approved `docker.recovery_registries` hostname. The registry
manifest has to be accessible immediately before the final T3 and daemon checks.
A manifest check does not download every blob, prove a local tag was published,
or make image removal atomic with a concurrent task resume. The daemon uses
exact IDs without force and rejects referenced images. Validate a pull in an
isolated engine before enabling automation at a new registry. Retain
local-only builds even when Docker presents them with a repository digest.

To set Docker daemon defaults for future containers, merge the following keys
into the existing daemon configuration and validate with
`dockerd --validate --config-file /etc/docker/daemon.json`. Use a scheduled
rollout. Existing containers obtain the new settings on recreation.

```json
{"log-driver": "json-file", "log-opts": {"max-size": "10m", "max-file": "3"}}
```

See [Docker logging configuration](https://docs.docker.com/engine/logging/configure/).
No Docker service configuration or container was changed in this incident.

## Lifecycle and protected state

Attribution groups T3, Claude, Codex, OpenCode, other provider stores,
workspaces, runtimes, browsers, caches and journals. It reads metadata,
not transcript or database contents, and reports size trends. The installed
T3 CLI has thread operations and an updater, but no supported lock held across
task start/resume and external workspace cleanup, or an updater handoff for
removing runtime versions. A check followed by a filesystem rename cannot
provide that guarantee. Workspace artifacts, active and dirty repositories,
browser revisions, and runtime candidates therefore remain report-only.
Keep the active runtime and a tested rollback; rehearse rollback against
copied userdata before retiring an older runtime. Use the installed version's
Playwright-native lifecycle only after checking every registered package and
manifest. A budget breach is never permission to delete.

Claude Code documents native transcript retention. Codex exposes
`archive`, `unarchive` and `resume`; archival should be tested for actual
space recovery before use. The installed OpenCode CLI exposes
`session export`, `session import` and `session delete`. An export/import
drill with representative test sessions should prove that T3 resume pointers,
attachments and history survive before configuring any deletion policy. T3's
own archive and settlement are thread states, not evidence of disk recovery.
No provider lifecycle runs by default, and the utility never writes directly
to these application databases.
[Claude Code settings](https://code.claude.com/docs/en/settings-reference) ·
[T3 thread lifecycle](https://github.com/pingdotgg/t3code/blob/main/docs/user/thread-sidebar.md) ·
[UV symlink-cache limitation](https://github.com/astral-sh/uv/issues/19542)

## Alerting, migration and rollback

The systemd unit keeps heartbeat, backoff and deduplication state in its
private `/run/t3-maintenance` directory. This survives oneshot exits, not a
reboot. Reports and inventory are separate. A full root filesystem can
prevent durable report writes; those failures surface in monitor diagnostics.
On the host audited here, no configured off-host receiver was verified.
For an approved HTTPS JSON receiver, add this to a post-review systemd
drop-in, and keep its URL in a root-owned 0600 credential file:

```ini
[Service]
LoadCredential=storage-alert-url:/etc/t3-maintenance/storage-alert-url
```

Unchanged conditions send heartbeats. Transitions, reminders and disk recovery
send structured events. The receiver should deduplicate by host and condition,
alert when heartbeats stop, and allow for the configured cleanup timeout
while a synchronous sweep is running. Tool errors stay in local diagnostics.
Credentials and delivery are optional; local logging continues when no
credential is provisioned. Alert state retries the current unsent transition.
The collector test path does not require real outside credentials.

The existing installer migrates configurations by merging the new
`monitoring` keys and `docker.recovery_registries` into schema 3 without
enabling disabled stages. Upgrading through the installer creates a preinstall
backup. Before installing, record the active config and service unit, run
tests in an isolated fixture, and review the installer validation and backup
path. Confirm the unit has the runtime directory and verify monitor-only
operation first with mutation stages disabled. Verify the exact image and
cache gates before enabling any stage. Treat the 256 MiB journald policy as a
separate approved host setting.

For code rollback, use the installer's versioned `rollback.sh --backup ID`,
and check the restored config, service, and timer. Treat the optional alert
credential drop-in as an operator setting and remove it separately if
reverting the alert rollout. The rollback cannot restore removed caches,
images, or journals.

After rollout, check the five-minute heartbeat, per-filesystem deltas and
bounded reports. In a disposable environment, simulate concurrent writes,
missing tools, denied report writes, an empty builder, an active build and a
task resume. Verify the off-host system sees backoff, unresolved pressure and
recovery, including recovery with another alert still open. Track the free
space floor and protected bytes for two weeks across real workload bursts.
A sustained deficit after eligible cleanup calls for additional capacity or a
separate storage mount.
