# t3-maintenance

Temporary T3 Code disk maintenance utility. Disposable until upstream T3 Code
resource lifecycle support (PR #46700) is released.

## Commands

```sh
t3-maintenance status
t3-maintenance audit
t3-maintenance cleanup --dry-run
t3-maintenance cleanup
t3-maintenance cleanup --force            # explicit manual override below threshold
t3-maintenance cleanup --automatic        # internal: only reviewed automatic stages
```

The systemd timer runs `t3-maintenance monitor` every five minutes. It is quiet
while disk usage is below the cleanup threshold. Threshold warnings, critical
warnings, inventory failures and automatic cleanup results are written to
journald.

## Configuration

`/opt/t3-maintenance/config.json`:

```json
{
  "cleanup_threshold": 75,
  "critical_threshold": 85,
  "target_threshold": 60,
  "automatic_cleanup": false,
  "automatic_stages": {
    "docker-build-cache": false,
    "docker-images": false,
    "uv-cache": false
  }
}
```

Thresholds must satisfy `target_threshold < cleanup_threshold < critical_threshold`.
Automatic cleanup is off unless both `automatic_cleanup` is true and at least
one automatic stage is true.

## Cleanup stages

| Stage | Command | Mode |
|---|---|---|
| Docker build cache | `docker builder prune --force` | automatic or manual |
| Unused Docker images | `docker image prune --all --force` | automatic or manual |
| uv cache | `uv cache prune` | automatic or manual |
| npm download cache | `npm cache clean --force` | manual only, never executed |
| npx cache | `rm -rf "$HOME/.npm/_npx"` | manual only, never executed |

## Safety

- Native Docker GC only: `docker builder prune` and `docker image prune --all`.
  No volumes, containers, Docker storage directories, or containerd paths.
- Native Docker/uv cleanup commands only. npm and npx cache commands are reported
  for manual execution, not run by the utility. No arbitrary path deletion.
- Scratch directories, worktrees, project repositories, Playwright browsers and
  the protected scratch conversation are never deleted.
- Docker inventory failure, uv/npm inventory failure, malformed `df` output and
  lock contention fail closed.
- npm and npx caches are never cleaned by the utility. No supported npm command
  can prove that a concurrent install will not start, so both are reported as
  manual-only. This is intentional fail-closed behavior.
- Disk usage is measured across `/`, the project filesystem and the Docker root
  filesystem. Measurement failures are reported. It is rechecked after every
  stage. Cleanup stops at the target.
- Reclaimed space sums per-filesystem `df` availability increases. It excludes
  failed stages and may include concurrent activity.
- Uninstallation refuses to remove protected bases such as `/`, `/var/lib/docker`,
  the project root or the scratch root.

Set `T3_MAINT_PROJECT_ROOT` and `T3_MAINT_SCRATCH_ROOT` for nonstandard
installations. `T3_MAINT_PROTECTED_CONVERSATION` can additionally protect
an absolute path outside those roots. Do not commit live configuration.

## Install / remove

```sh
/opt/t3-maintenance/install.sh
/opt/t3-maintenance/uninstall.sh
```

Installation is idempotent and preserves an existing config. Uninstallation
refuses to run while a cleanup holds the lock, and removes only the timer,
service, CLI entry point and `/opt/t3-maintenance`.

## Enable an automatic stage

Only after review. Each command enables one stage. The global switch must also
be enabled.

```sh
python3 - <<'PY'
import json
p = "/opt/t3-maintenance/config.json"
c = json.load(open(p))
c["automatic_cleanup"] = True
c["automatic_stages"]["docker-build-cache"] = True
json.dump(c, open(p, "w"), indent=2)
PY
```

Replace `docker-build-cache` with `docker-images` or `uv-cache` for the other
supported automatic stages. Do not add `npm-cache` or `npx-cache`; they are not
automatic-safe.

## Tests

```sh
python3 -m unittest discover -s tests
```

Baseline: 33 tests passed on Linux, including temporary-directory installer
checks and mocked cleanup commands. This baseline preserves the historical
manual cleanup behavior, including host-wide Docker pruning. Review dry-run
output and do not enable those stages on a shared daemon.
