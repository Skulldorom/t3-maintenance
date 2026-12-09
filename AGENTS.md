# Agent instructions: disposable Docker resources

These instructions are for coding agents that create temporary Docker resources
and want `t3-maintenance` to clean them up without touching their T3 Code
conversation or worktree.

## Create only explicitly disposable resources

Use a stable task ID, a non-protected role, and `disposable=true`:

```sh
docker run -d --name "$NAME" \
  --label io.t3code.managed=true \
  --label io.t3code.owner=t3code \
  --label io.t3code.resource=container \
  --label io.t3code.task-id="$T3_TASK_ID" \
  --label io.t3code.disposable=true \
  --label io.t3code.role=test \
  "$IMAGE"
```

For a network or image, set `io.t3code.resource` to `network` or `image`.
Volumes are report-only and are never removed automatically. Never label a
database, cache, source archive or other data-bearing resource as disposable.

## Adopt when you create it; release only for early cleanup

Adoption is explicit and ties the resource to the exact conversation:

```sh
sudo t3-maintenance adopt --kind container --name "$NAME" \
  --task-id "$T3_TASK_ID" --role test --apply
```

You usually do **not** need to release anything. When T3 Code records your
conversation as genuinely settled (a terminal run with no live provider session,
pending request or background work, settled past the grace period), cleanup
automatically considers every disposable resource owned by that task. Inactivity,
age and archiving are not settlement; they do not authorize cleanup.

An active or resumable conversation keeps its resources protected. If it resumes,
previously eligible resources are reprotected automatically.

Use `release` only when the task is finished but not settled yet and one specific
resource must be cleaned up early. Release authorizes cleanup of that one
resource only:

```sh
sudo t3-maintenance release --kind container --name "$NAME" \
  --task-id "$T3_TASK_ID" --reason "task complete; temporary test container" --apply
```

Release does not delete the conversation, worktree or any other resource. If the
work continues, revoke the release before cleanup:

```sh
sudo t3-maintenance release --revoke <release-id> --by "$USER" --apply
```

## Safety rules

- Never remove another task's resource; the task ID must match exactly.
- Never use broad `docker system prune`, `docker image prune -a` or `docker
  volume prune` as a substitute for ownership labels.
- Never stop or remove a running container to make cleanup succeed.
- Never delete a volume, worktree, scratch directory or T3 state database.
- Never rely on inactivity or age as evidence that a conversation is done.
- Mark intentional keeps with a protected role (for example `role=keep`) or
  `disposable=false`; that beats both settlement and release.
- If T3 state, the ownership registry or daemon locality cannot be verified,
  leave the resource in place and report the failure.
- Cleanup only removes resources whose settlement/retirement, retention,
  attachment, running-state, reference and role checks all pass.

## Verify

```sh
sudo t3-maintenance resources
sudo t3-maintenance cleanup --dry-run
```

A dry run is read-only and is not evidence that deletion works. Positive
deletion evidence comes from the controlled integration tests in the repository.
