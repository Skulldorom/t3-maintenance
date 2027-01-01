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

## Reclaiming finished work

T3 removes the worktrees it created after their thread settles. It does not
remove a worktree with uncommitted changes, a worktree an agent made with
`git worktree add`, or a scratch folder that holds a repository. Dependencies
installed there stayed until the disk filled. Four stages close this gap.
They run every `monitoring.lifecycle_interval_minutes` whatever the disk usage,
need `host_mode: "dedicated"`, and are off by default.

| Stage | Removes | Keeps |
| --- | --- | --- |
| `task-docker` | Containers, networks, volumes, images and build cache of finished tasks; see [below](#docker-resources-of-finished-tasks) | Everything an open task made or uses, and everything marked persistent |
| `workspace-artifacts` | `node_modules`, `.venv`, `venv`, tool caches and tool output (`.next`, `.turbo`, `.vite`, `test-results`, `playwright-report`) in finished workspaces | Source, Git data, uncommitted and untracked files, the worktree itself |
| `runtime-versions` | T3 runtimes that are not running, launched by `t3`, or the newest rollback | Those three |
| `redundant-tools` | Builds of an npm-installed program that its command does not use, and the second copy of the program Grok installs twice (replaced by a hard link) | The build in use. uv Pythons are listed with their users and the command to remove them, never removed: an environment in a folder that is not searched may need one. |
| `browser-caches` | Playwright browsers after the last registered package has been gone for `workspaces.browser_unreferenced_hours` | Every browser while any registered package exists. Playwright collects its own old revisions. |

A workspace is finished only when **every** thread whose folder overlaps it is
settled, archived or deleted for `workspaces.settled_grace_minutes`, with no
run, live session, request, background task, queued settle script, enabled
schedule or active snooze. A completed run, an old timestamp or low activity is
not enough. A task that works directly in the project folder protects that
folder. When no thread names a folder, all of these must hold: its files and
Git metadata are unchanged for `workspaces.orphan_idle_hours`, no unsettled
task is old enough to have made it, and no unsettled task, running or idle,
belongs to the same project.

A directory is then removed only if Git ignores it and tracks nothing in it.
Dependencies must also be proven to match a committed, unmodified lockfile:

- **npm**: every installed package, version, source and hash is the one in
  `package-lock.json`, nothing else lies in any `node_modules`, and one `npm`
  run wrote the whole tree.
- **uv**: every distribution is in `uv.lock` and can be fetched again, and every
  file matches the hash its package recorded.
- **`requirements.txt`**: the same file hashes, no local build and no other
  package index. The exact installed versions are recorded before removal, and
  `restore` installs those. An environment whose record cannot be written stays.
- **pnpm, Yarn, and npm trees that fail the npm check**: see the next section.

`dist`, `build` and `out` can hold original work, so they are kept unless you
list them in `workspaces.build_outputs`. Nested repositories, mounts, sockets, container
mounts (read from this host's own Docker, whatever context is selected), files named like credentials or databases, links from other workspaces,
exclusions and protected paths all block removal. Anything that cannot be read
blocks it too. A failure that blocks every workspace, such as unreadable T3
state, makes the monitor fail instead of passing as "protected".

#### Main checkouts of projects

Only T3's own `worktrees` and `scratch` folders are examined at first. With
`workspaces.project_checkouts` the main folder of every T3 project is examined as
well, under the same rules, and only when no unfinished task of the project may
use it. To leave a project out, add its folder to `protected_paths`:

```json
"workspaces": { "project_checkouts": true },
"protected_paths": ["/root/projects/keep-this-one"]
```

Do not link one workspace's `node_modules` to another's. The link keeps both for
as long as it exists, and gives the wrong versions once the lockfiles differ.
Install in each workspace; the download cache makes that quick.

#### Comparing a tree with the registry

Lockfiles and timestamps cannot vouch for a tree that several installs wrote.
Its content can. Every file in every package must be byte for byte what
`registry.npmjs.org` publishes for that name and version. A patched, added or
private file, a hand-made link, or a package that is not published keeps the
tree. One exception: a program that an install script took from one of the
package's own `optionalDependencies`, as esbuild does.

This is off until you set `workspaces.compare_with_registry` to `true`, because
it sends package names and versions to the registry, as `npm install` does. No
request is made for a tree when npm, pnpm or Yarn settings, the environment or
the lockfile name any other registry, or when a package is not recorded as
installed from the public one. So private package names stay on the host.

Only a tree that passes every other check is compared, at most two per run, with
four downloads at a time, and never while disk pressure is active. The answer is
stored under a fingerprint of the tree that includes every file's change time,
so any later edit needs a new comparison. A tree that could not be compared is
tried again after 12 hours, without an alert.
`restore` then installs what the lockfile says, which can differ from a tree that
was out of date.

#### Removal

Removal has two phases because T3 offers no lock:

1. Read T3 state, processes and the workspace again, then rename the directory into `state/evicting`. This is atomic, works on a full
   disk, and never replaces anything.
2. Check its contents, then T3 state, processes and containers once more. If a
   task resumed or a file changed, rename the directory back. Otherwise delete
   it.

The renamed entry encodes its origin, so the next run finishes or undoes a
removal that a crash interrupted. If local work was found in a directory whose
place has since been taken by a new install, it stays in `state/evicting` and the
monitor reports it until you move it. A task that resumes after step 2 finds its
dependencies absent, as in a new checkout.

```sh
t3-maintenance lifecycle                  # preview every stage with reasons
t3-maintenance lifecycle --apply          # run the enabled stages now
t3-maintenance restore WORKSPACE          # show what would be installed
t3-maintenance restore WORKSPACE --apply  # run them
```

With `workspaces.restore_on_resume` set to `true`, the next timer run after a
settled task continues reinstalls what was removed from its folder, unless disk
pressure is active. T3 has no resume hook, so this can take one timer interval plus
the install. An npm tree is built aside and renamed into place only if nothing is
there, so an agent that installs first wins and never sees half a tree. uv holds
its own lock. Each install is tried once. Projects with workspaces or local
packages, projects with a package that has an install script, and pnpm, Yarn and
`requirements.txt` projects are reported once and left to the agent or to
`restore`. Folders that no thread owns are never
restored automatically. `restore` never changes an installation that exists, and
reports a failure when packages are still missing.

Before upgrading, check `automatic_stages`. Earlier versions accepted
`runtime-versions` and `browser-caches` but only reported. They now remove
files.

### Docker resources of finished tasks

On a dedicated host Docker serves agent tasks. The `task-docker` stage therefore
removes containers, networks, volumes and images when the tasks that made and used
them are finished, plus `docker.settled_grace_minutes` (60). It runs on every
lifecycle pass, whatever the disk usage. With all tasks settled, Docker is empty
except for what you marked persistent and what waits for your approval.

#### Whose is it?

**Making** something allows its removal. It needs one of these:

| Evidence | Applies to |
| --- | --- |
| Task label from the wrapper, or `adopt` | Containers, networks, volumes. A label that a container inherited from a committed image does not count. |
| A command the wrapper noted | What the command names and what appeared while it ran. For Compose, the project folder has to match too. A built image is known by its id. |
| The task's worktree | Containers with their Compose folder or bind mounts in it, made before the task settled |
| Made with its container | Networks and volumes that Docker created together with the container of a task. Remembered when the container is gone. |
| T3's history | What a recorded Docker command names as its own, such as `--name` or `-t`, if it appeared while that command ran |

**Using** something only protects it. An open task keeps whatever its containers
use and whatever its Docker commands mention by name, id or Compose project. A
volume you made yourself stays when the task that mounted it settles.

A task counts as finished by the same rule as for workspaces, together with its
parent task and its subagents, and only when it ran no Docker command during the
grace period.

#### What waits for you

`sudo t3-maintenance docker` lists every resource with its tasks and what will
happen. These wait under `needs_approval`, and the monitor reports
`docker-leftovers-need-approval`:

- resources nobody is known to have made;
- images from `docker commit`, `load` or `import`, which no build brings back, and
  built images that somebody gave another name;
- containers and volumes from before the stage was first enabled.

```sh
sudo t3-maintenance docker                                       # the list
sudo t3-maintenance docker --approve project:shop                # preview
sudo t3-maintenance docker --approve project:shop --apply        # next run removes it
sudo t3-maintenance docker --removed TASK_ID                     # what a task lost
```

An approval covers exactly the instances it listed. It never overrides an open
task that owns them, a use after the approval, or a persistent mark.

#### What stays

Label it `io.t3code.persistent=true`, in `docker run --label` or in the Compose
file. For something that exists already:

```sh
sudo t3-maintenance docker --keep volume:shop-data --reason "demo data" --apply
```

The mark holds for every Docker stage, and an image keeps it under a new tag. Marks
are stored in `task-docker.json` in the state directory. If that file is lost, the
stage stops instead of assuming that there were none.

`exclusions`, `protected_paths` and the older labels (`pinned`, `shared`,
`survive-completion`, `role=database`, `disposable=false`) work as well. One
persistent service keeps its whole Compose project. Volumes of other drivers or
with driver options, Swarm services and networks that are not bridges always stay.

#### How it avoids races

T3 offers no lock, but every Docker command of an agent passes the wrapper. It
writes a note with the names the command uses, never with other arguments, and the
note stays locked until the command ends. So a removal knows what runs right now,
and removes no image while a build runs.

A removal handles one stack at a time and reads Docker, T3 and the notes again for
each. After stopping containers it looks once more. If the task continued or
somebody used the stack, the containers are started again, and a failure to do so
is reported. A client that outlives its settled task, such as `compose up` in the
foreground, does not keep the stack. A container started with `--rm` cannot come back. A run that was
interrupted is put right by the next one.

A new command waits up to 10 seconds for a removal at work, then runs anyway. In
that rare case it can find that something has just gone, and has to be repeated.
Commands that bypass the wrapper, such as a library talking to the socket, are
covered by T3's state and history only.

A resumed task runs its usual command again: Compose recreates networks, volumes
and images. Data in removed volumes is gone, so mark it persistent if a later
task needs it. Build cache is emptied when no open task has built an image.

### Conversation history and agent logs

`conversation_history` in the breakdown of used space counts T3, Claude Code,
Codex and OpenCode state. It is never removed, and its growth is expected.
No supported way to shrink it without loss was found:

- Claude Code keeps plain transcripts, and its only setting deletes old ones.
- Codex can compress old sessions, but 0.180.0 marks that feature as under
  development and leaves it off.
- OpenCode and T3 keep SQLite databases without free pages to return. T3 rotates
  its own trace and provider logs.

### Host safeguards

`safeguards` bounds the utility and everything it starts:

| Setting | Default | Effect |
| --- | --- | --- |
| `memory_high_mib`, `memory_max_mib` | 1536, 2048 | Slowed above the first. Above the second the kernel ends the largest process, such as an installer, and the run goes on. No swap. |
| `cpu_quota_percent`, `tasks_max` | 200, 512 | At most two cores. |
| `min_available_memory_mib`, `min_free_disk_mib` | 2560, 1024 | Comparisons and reinstalls wait below this. |
| `max_memory_pressure_percent`, `max_io_pressure_percent` | 10, 40 | They also wait above this, over one minute. |
| `tmpfs_alert_percent` | 25 | Alert when files on tmpfs hold more of the memory. |

The service gets these as systemd settings when you run the installer, so run it
again after changing them. Commands you type restart themselves in a systemd
scope with the same limits. Removing files needs little memory and does not wait.
Downloads go to the state directory on disk, never to `/tmp`, which is often
tmpfs and then occupies memory. One lock allows one maintenance run at a time.

`systemctl stop t3-maintenance.service` ends a run between steps, within two
minutes. The next run finishes or undoes a removal that was cut short.

### Used-space targets

`idle_used_gib`, `normal_used_gib` and `critical_used_gib` under `monitoring`
classify the root filesystem by GiB used. Set all three or none. Use above
`normal_used_gib` counts as pressure and recovery aims to get back under it.

Derive them from what the host really keeps, not from what you would like. A
level below the retained footprint is pressure that no cleanup can end, and so an
alert that never ends. Add up what stays when nothing runs (system, T3 and its
rollback version, history, caches within budget), and leave room above it:

| Setting | Meaning | Example: 25 GiB root that retains about 12 GiB |
| --- | --- | --- |
| `idle_used_gib` | nothing is running, with some slack | 14 |
| `normal_used_gib` | room for the usual work; above it, recovery starts | 19 |
| `critical_used_gib` | little is left | 21 |
| `goal_used_gib` | what you would like to reach one day | 10 |

`goal_used_gib` is only shown, as `goal` in `status` and `audit`. It never
starts a cleanup or an alert. Zero leaves it out.

With `capacity_policy`, `status` and `audit` show the thresholds the monitor acts
on (cleanup 85%, critical 90%, recovery to 82%). `cleanup_threshold`,
`critical_threshold` and `target_threshold` apply to `cleanup` that you start
yourself.

Each allocation sample also divides used space into `essential_persistent`,
`active_workload`, `reclaimable`, `protected_inactive`, `shared_caches` and
`unattributed`. Growth of `unattributed` beyond `growth_alert_mib` raises
`unexplained-growth`.

### Limit /tmp

On many distributions `/tmp` is a tmpfs of half the memory. In a container that
can be half of the *host's* memory, more than the container has, so one large
file can exhaust it. Give it a fixed size:

```ini
# /etc/systemd/system/tmp.mount.d/50-size.conf
[Mount]
Options=mode=1777,strictatime,nosuid,nodev,size=2G,nr_inodes=1m
```

```sh
sudo systemctl daemon-reload
sudo mount -o remount,size=2G /tmp    # now, without losing files
findmnt -no SIZE,AVAIL,OPTIONS /tmp
```

A program that fills it gets "No space left on device" and the host goes on.
`/dev/shm` and `/run` have their own sizes. Put large files under `/var/tmp`.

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
T3 CLI has thread operations and an updater, but no supported lock that an
external process can hold across a task's start or resume. The lifecycle
stages below are designed for that limit. A budget breach is never permission
to delete.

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
