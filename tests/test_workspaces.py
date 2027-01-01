"""Lifecycle reclamation with real Git checkouts, processes and T3 state."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_maintenance import BaseCase, make_disk, proc

from t3maintenance import (
    caches,
    config,
    content,
    engine,
    host,
    installs,
    resources,
    retirement,
    storage,
    telemetry,
    workspaces,
)
from t3maintenance.t3state import load_t3_snapshot
from t3maintenance.util import iso, process_exited, utcnow

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
LOCK = json.dumps({"packages": {"": {}, "node_modules/dep": {"version": "1.0.0"}}})
INSTALLED = json.dumps({"packages": {"node_modules/dep": {"version": "1.0.0"}}})


def add_distribution(environment, name, version, files):
    """Install a wheel the way uv does, with a hashed RECORD."""
    site = environment / "lib" / "python3.12" / "site-packages"
    info = site / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    rows = []
    for path, text in files.items():
        (site / path).parent.mkdir(parents=True, exist_ok=True)
        (site / path).write_text(text)
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest())
        rows.append(f"{path},sha256={digest.decode().rstrip('=')},{len(text)}")
    (info / "INSTALLER").write_text("uv")
    rows += [f"{info.name}/INSTALLER,,", f"{info.name}/RECORD,,"]
    (info / "RECORD").write_text("\n".join(rows) + "\n")
    return site


# The utility runs as root. Without root another user's process is unreadable,
# and every removal is refused, as it should be.
PROCESSES_READABLE = host._ActivityScanner(host.PROC_ROOT).known


class WorkspaceCase(BaseCase):
    def setUp(self):
        super().setUp()
        if not PROCESSES_READABLE:
            if os.environ.get("T3_MAINT_REQUIRE_PROCESS_TABLE") == "1":
                self.fail("the process table is not readable")
            self.skipTest("needs a readable process table; run as root")
        # Nothing here may reach the network or depend on the host's load.
        for target, name, value in (
            (content, "download", mock.Mock(side_effect=OSError("offline"))),
            (resources, "shortage", mock.Mock(return_value=None)),
            (caches, "resolve_tool", lambda name: name),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.mounts = []
        self.docker_ok = True
        self.context = f"unix://{self.runner.socket}"
        self.hook = None
        self.root = self.tmp / "t3" / "worktrees"
        self.root.mkdir(parents=True)
        self.database = self.tmp / "t3" / "userdata" / "statev2.sqlite"
        with sqlite3.connect(self.database) as db:
            db.executescript(
                """
                ALTER TABLE orchestration_v2_projection_provider_sessions
                  ADD COLUMN updated_at TEXT;
                CREATE TABLE projection_projects (
                  project_id TEXT, workspace_root TEXT, deleted_at TEXT);
                CREATE TABLE pending_settle_scripts (thread_id TEXT, settled_at TEXT);
                CREATE TABLE scheduled_tasks (
                  task_id TEXT, thread_id TEXT, enabled INTEGER);
                """
            )
        db.close()
        self.cfg = self.write_config(
            host_mode="dedicated",
            automatic_cleanup=True,
            lifecycle_dry_run=False,
            automatic_stages={"workspace-artifacts": True},
        )

    def sql(self, statement, *values):
        db = sqlite3.connect(self.database)
        db.execute(statement, values)
        db.commit()
        db.close()

    def run_command(self, args, timeout=60, env=None, cwd=None):
        args = list(args)
        if self.hook:
            self.hook(args)
        if args[0] == "docker" and env:
            self.assertEqual(env["DOCKER_HOST"], f"unix://{self.runner.socket}")
        if args[:3] == ["docker", "context", "inspect"]:
            return proc(args, 0, self.context)
        if args[:2] == ["docker", "info"]:
            info = {"ID": "test-daemon", "Name": "test", "DockerRootDir": "/docker"}
            return proc(args, 0, json.dumps(info))
        if args[:2] == ["docker", "ps"]:
            return proc(args, 0 if self.docker_ok else 1, "c1\n" if self.mounts else "")
        if args[:3] == ["docker", "container", "inspect"]:
            rows = [{"Mounts": [{"Source": str(path)} for path in self.mounts]}]
            return proc(args, 0, json.dumps(rows))
        if args[0] != "git":
            return proc(args, 127, "", "not available in tests")
        return subprocess.run(
            args, text=True, capture_output=True, cwd=cwd, env={**os.environ, **GIT_ENV}
        )

    def git(self, path, *args):
        result = self.run_command(["git", "-C", str(path), *args])
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def checkout(self, path, hours_old=100):
        """A committed Node project with installed dependencies."""
        path.mkdir(parents=True)
        self.git(path, "init", "-q")
        (path / ".gitignore").write_text(
            "node_modules\ndist\nout\n.next\n.venv\n__pycache__\n.env\n"
        )
        (path / "package.json").write_text('{"scripts": {"build": "true"}}')
        (path / "package-lock.json").write_text(LOCK)
        (path / "app.js").write_text("source")
        self.git(path, "add", ".")
        self.git(path, "commit", "-qm", "init")
        self.install(path)
        self.age(path, hours_old)
        return path

    def install(self, path):
        package = path / "node_modules" / "dep"
        package.mkdir(parents=True)
        (package / "package.json").write_text("{}")
        (package / "index.js").write_text("x" * 20000)
        (path / "node_modules" / ".package-lock.json").write_text(INSTALLED)

    def age(self, path, hours):
        stamp = time.time() - hours * 3600
        # Bottom up, so npm's marker stays newer than the packages.
        for base, dirs, files in os.walk(path, topdown=False):
            for name in dirs + files:
                os.utime(Path(base) / name, (stamp, stamp), follow_symlinks=False)

    def thread(self, name, path, *, settled=48, created=200, project="p", **extra):
        now = utcnow()
        payload = {
            "worktreePath": str(path) if path else None,
            "createdAt": iso(now - timedelta(hours=created)),
        }
        updated = iso(now - timedelta(hours=settled or 0))
        if settled is not None:
            payload.update(settledOverride="settled", settledAt=updated)
        payload.update(extra)
        self.sql(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            name,
            project,
            updated,
            payload.get("archivedAt"),
            payload.get("deletedAt"),
            json.dumps(payload),
        )
        self.turn(name, "completed" if settled is not None else "running")

    def turn(self, name, status, ordinal=1):
        self.sql(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?)",
            f"{name}-{ordinal}",
            name,
            ordinal,
            status,
        )

    def resume(self, name):
        """What T3 writes when a settled conversation receives a message."""
        self.sql(
            "UPDATE orchestration_v2_projection_threads SET updated_at = ?, "
            "payload_json = json_set(payload_json, '$.settledOverride', 'active', "
            "'$.settledAt', NULL) WHERE thread_id = ?",
            iso(),
            name,
        )
        self.turn(name, "running", 2)

    def sweep(self, apply=True):
        return workspaces.sweep(self.cfg, self.run_command, apply=apply)

    def assertKept(self, path, reason):
        report = self.sweep()
        self.assertTrue(path.exists(), report)
        self.assertEqual(report["removed"], [])
        text = " ".join(row["reason"] for row in report["protected"])
        self.assertIn(reason, text)
        return report


class EvictionTests(WorkspaceCase):
    def test_settled_workspace_loses_only_reproducible_files(self):
        path = self.checkout(self.root / "repo" / "task")
        (path / ".next").mkdir()
        (path / ".next" / "bundle.js").write_text("built")
        (path / "app.js").write_text("uncommitted edit")
        (path / "notes.md").write_text("untracked work")
        (path / ".env").write_text("TOKEN=x")
        self.thread("a", path)
        head = self.git(path, "rev-parse", "HEAD")
        before = self.git(path, "status", "--porcelain")
        preview = self.sweep(apply=False)
        self.assertEqual(len(preview["eligible"]), 2)
        self.assertTrue((path / "node_modules").exists())
        report = self.sweep()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["removed"]), 2)
        self.assertGreater(report["removed_bytes_estimate"], 20000)
        self.assertFalse((path / "node_modules").exists())
        self.assertFalse((path / ".next").exists())
        self.assertEqual((path / "app.js").read_text(), "uncommitted edit")
        self.assertEqual((path / "notes.md").read_text(), "untracked work")
        self.assertEqual((path / ".env").read_text(), "TOKEN=x")
        self.assertEqual(self.git(path, "rev-parse", "HEAD"), head)
        self.assertEqual(self.git(path, "status", "--porcelain"), before)
        self.assertEqual(list(workspaces.quarantine_dir().iterdir()), [])
        self.assertEqual(self.sweep()["removed"], [])

    def test_scratch_folder_holding_repositories_is_reclaimed(self):
        folder = self.scratch / "2027-01-01-task"
        path = self.checkout(folder / "repo")
        self.thread("a", folder)
        self.assertEqual(len(self.sweep()["removed"]), 1)
        self.assertTrue((path / "app.js").exists())

    def test_unfinished_threads_protect_their_workspace(self):
        now = utcnow()
        later = iso(now + timedelta(hours=5))
        cases = {
            "unsettled": ({"settled": None}, "live activity"),
            "recent": ({"settled": 0.1}, "too recently"),
            "snoozed": ({"snoozedUntil": later}, "snoozed"),
            "reopened": ({"unsettledAt": iso(now)}, "unsettled"),
            "idle": ({"settledOverride": None}, "not settled"),
        }
        for name, (options, reason) in cases.items():
            with self.subTest(name):
                path = self.checkout(self.root / "repo" / name)
                self.thread(name, path, **options)
                report = self.sweep()
                rows = [r for r in report["protected"] if name in r["path"]]
                self.assertIn(reason, rows[0]["reason"])
                self.assertTrue((path / "node_modules").exists())

    def test_finished_run_without_settlement_is_not_permission(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("a", path, settledOverride=None, settledAt=None)
        self.assertKept(path / "node_modules", "not settled")

    def test_queued_settle_script_and_schedule_protect(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("a", path)
        self.sql("INSERT INTO pending_settle_scripts VALUES ('a', 'x')")
        self.assertKept(path / "node_modules", "settle script")
        self.sql("DELETE FROM pending_settle_scripts")
        self.sql("INSERT INTO scheduled_tasks VALUES ('s', 'a', 1)")
        self.assertKept(path / "node_modules", "scheduled")
        self.sql("UPDATE scheduled_tasks SET enabled = 0")
        self.assertEqual(len(self.sweep()["removed"]), 1)

    def test_one_unsettled_sharer_protects_a_shared_workspace(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("parent", path, settled=None)
        self.thread("subagent", path)
        self.assertKept(path / "node_modules", "live activity")

    def test_stale_ready_session_does_not_protect_forever(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("a", path)
        insert = (
            "INSERT INTO orchestration_v2_projection_provider_sessions VALUES (?,?,?,?)"
        )
        self.sql(insert, "s1", "a", "ready", iso(utcnow() - timedelta(hours=60)))
        self.assertFalse(load_t3_snapshot().threads["a"].session_running)
        self.sql(insert, "s2", "a", "ready", iso())
        self.assertKept(path / "node_modules", "live activity")

    def test_missing_t3_state_fails_closed(self):
        path = self.checkout(self.root / "repo" / "task")
        self.database.unlink()
        self.assertKept(path / "node_modules", "unavailable")

    def test_repository_configuration_cannot_run_programs(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("a", path)
        marker = self.tmp / "ran"
        script = self.tmp / "hook"
        script.write_text(f"#!/bin/sh\ntouch {marker}\n")
        script.chmod(0o755)
        for key in ("core.fsmonitor", "diff.external", "core.pager"):
            self.git(path, "config", key, str(script))
        marker.unlink(missing_ok=True)
        self.assertEqual(len(self.sweep()["removed"]), 1)
        self.assertFalse(marker.exists())


class OwnerlessTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.repo = self.checkout(self.tmp / "projects" / "repo")
        self.sql(
            "INSERT INTO projection_projects VALUES ('p', ?, NULL)", str(self.repo)
        )
        self.path = self.root / "repo" / "by-hand"
        self.git(self.repo, "worktree", "add", "-q", str(self.path))
        self.install(self.path)
        self.age(self.path, 100)
        self.admin = self.repo / ".git" / "worktrees" / "by-hand"
        self.age(self.admin, 100)

    def test_idle_ownerless_worktree_is_reclaimed_and_kept_registered(self):
        report = self.sweep()
        self.assertEqual(len(report["removed"]), 1, report)
        self.assertIn(str(self.path), self.git(self.repo, "worktree", "list"))
        self.assertTrue((self.repo / "node_modules").exists())

    def test_sweeping_is_not_activity(self):
        before = (self.admin / "index").stat().st_mtime_ns
        self.sweep(apply=False)
        self.assertEqual((self.admin / "index").stat().st_mtime_ns, before)

    def test_recent_commit_counts_as_activity(self):
        os.utime(self.admin / "HEAD")
        self.assertKept(self.path / "node_modules", "changed recently")

    def test_open_task_that_may_have_made_it_protects_it(self):
        self.thread("open", None, settled=0, created=150, settledOverride=None)
        self.assertKept(self.path / "node_modules", "may have created")

    def test_newer_running_task_protects_its_project_only(self):
        self.thread("busy", None, settled=None, created=1, project="p")
        self.assertKept(self.path / "node_modules", "unsettled task may be using")
        other = self.tmp / "projects" / "other"
        other.mkdir()
        self.sql("INSERT INTO projection_projects VALUES ('q', ?, NULL)", str(other))
        self.sql("UPDATE orchestration_v2_projection_threads SET project_id = 'q'")
        self.assertEqual(len(self.sweep()["removed"]), 1)

    def test_project_checkouts_need_an_explicit_choice(self):
        self.age(self.repo, 100)
        self.cfg["workspaces"]["project_checkouts"] = True
        self.assertEqual(len(self.sweep()["removed"]), 2)

    def test_dependencies_linked_from_another_checkout_are_kept(self):
        other = self.root / "repo" / "linked"
        self.git(self.repo, "worktree", "add", "-q", str(other))
        (other / "node_modules").symlink_to(self.path / "node_modules")
        self.assertKept(self.path / "node_modules", "links to this")


class ReproducibilityTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.path = self.checkout(self.root / "repo" / "task")
        self.modules = self.path / "node_modules"
        self.thread("a", self.path)

    def test_missing_lockfile(self):
        (self.path / "package-lock.json").unlink()
        self.assertKept(self.modules, "no lockfile or requirements")

    def test_uncommitted_lockfile_or_manifest(self):
        (self.path / "package.json").write_text('{"dependencies": {"new": "1"}}')
        self.assertKept(self.modules, "uncommitted changes")

    def test_untracked_lockfile(self):
        self.git(self.path, "rm", "-q", "--cached", "package-lock.json")
        self.assertKept(self.modules, "not committed")

    def test_tracked_or_unignored_artifacts(self):
        (self.path / ".gitignore").write_text("")
        self.assertKept(self.modules, "not ignored")
        (self.path / ".gitignore").write_text("node_modules\n")
        self.git(self.path, "add", "-f", "node_modules/dep/index.js")
        self.assertKept(self.modules, "tracked by Git")

    def test_hand_edited_dependency(self):
        with mock.patch.object(installs, "EDIT_SLACK_SECONDS", 0.05):
            time.sleep(0.1)
            edited = self.modules / "dep" / "index.js"
            edited.write_text("local patch")
            self.assertKept(self.modules, "changed after installation")
            # Neither a later install nor an old timestamp hides the edit.
            os.utime(edited, (1, 1))
            (self.modules / ".package-lock.json").write_text(INSTALLED)
            self.assertKept(self.modules, "changed after installation")

    def test_package_or_file_the_lockfile_does_not_know(self):
        (self.modules / "copied").mkdir()
        self.assertKept(self.modules, "was not installed by npm")
        (self.modules / "copied").rmdir()
        (self.modules / ".env").write_text("TOKEN=x")
        self.assertKept(self.modules, "was not installed by npm")
        (self.modules / ".env").unlink()
        extra = json.loads(INSTALLED)
        extra["packages"]["node_modules/extra"] = {"version": "1"}
        (self.modules / ".package-lock.json").write_text(json.dumps(extra))
        self.assertKept(self.modules, "not in the lockfile")

    def test_nested_and_replaced_npm_packages(self):
        nested = self.modules / "dep" / "node_modules" / "mywork"
        nested.mkdir(parents=True)
        (nested / "only-copy.js").write_text("work")
        self.assertKept(self.modules, "was not installed by npm")
        shutil.rmtree(nested.parent)
        local = json.loads(INSTALLED)
        local["packages"]["node_modules/dep"]["resolved"] = "file:../fork.tgz"
        (self.modules / ".package-lock.json").write_text(json.dumps(local))
        self.assertKept(self.modules, "differs from the lockfile resolved")

        # A patched copy of a whole package, with or without a later install.
        (self.modules / ".package-lock.json").write_text(INSTALLED)
        time.sleep(0.1)
        shutil.rmtree(self.modules / "dep")
        (self.modules / "dep").mkdir()
        (self.modules / "dep" / "package.json").write_text("{}")
        self.assertKept(self.modules, "changed after installation")
        with mock.patch.object(installs, "NPM_RUN_SECONDS", 0.05):
            time.sleep(0.1)
            (self.modules / ".package-lock.json").write_text(INSTALLED)
            self.assertKept(self.modules, "installed at different times")

    def test_patch_made_right_after_the_install(self):
        self.install_again()
        self.assertEqual(len(self.sweep(apply=False)["eligible"]), 1)
        time.sleep(0.02)
        (self.modules / "dep" / "index.js").write_text("fix")
        self.assertKept(self.modules, "changed after installation")

    def install_again(self):
        shutil.rmtree(self.modules)
        self.install(self.path)

    def test_package_linked_over_a_locked_version(self):
        fork = self.tmp / "fork"
        fork.mkdir()
        shutil.rmtree(self.modules / "dep")
        (self.modules / "dep").symlink_to(fork)
        self.assertKept(self.modules, "linked to a local folder")

    def test_linked_npm_workspace_source_is_not_an_edit(self):
        source = self.path / "packages" / "lib"
        source.mkdir(parents=True)
        (source / "index.js").write_text("source")
        (self.modules / "lib").symlink_to(source)
        os.utime(source / "index.js", (1, 1))
        (source / "new.js").write_text("newer")
        for name, text in (
            (self.path / "package-lock.json", LOCK),
            (self.modules / ".package-lock.json", INSTALLED),
        ):
            data = json.loads(text)
            data["packages"]["node_modules/lib"] = {
                "resolved": "packages/lib",
                "link": True,
            }
            name.write_text(json.dumps(data))
        self.git(self.path, "add", ".")
        self.git(self.path, "commit", "-qm", "workspace")
        self.assertEqual(len(self.sweep()["removed"]), 1)
        self.assertEqual((source / "index.js").read_text(), "source")

    def test_tool_cache_inside_dependencies_is_not_an_edit(self):
        cache = self.modules / ".cache"
        cache.mkdir()
        (cache / "entry").write_text("new")
        self.assertEqual(len(self.sweep(apply=False)["eligible"]), 1)
        (cache / "data.sqlite").write_text("data")
        self.assertKept(self.modules, "credential or data")

    def test_nested_repository_and_special_files(self):
        (self.modules / "dep" / ".git").mkdir()
        self.assertKept(self.modules, "Git repository")
        (self.modules / "dep" / ".git").rmdir()
        os.mkfifo(self.modules / "dep" / "pipe")
        self.assertKept(self.modules, "socket, pipe")

    def test_unfinished_installation(self):
        (self.modules / ".package-lock.json").unlink()
        self.assertKept(self.modules, "no completed npm installation")

    def test_build_output_needs_a_build_script_and_no_data_files(self):
        shutil.rmtree(self.modules)
        output = self.path / "dist"
        output.mkdir()
        (output / "orders.sqlite").write_text("data")
        self.assertKept(output, "may hold original work")
        self.cfg["workspaces"]["build_outputs"] = ["dist"]
        self.assertKept(output, "credential or data")
        (output / "orders.sqlite").unlink()
        (self.path / "package.json").write_text("{}")
        self.assertKept(output, "no build script")

    def test_exclusions_and_protected_paths(self):
        self.cfg["exclusions"]["paths"] = [str(self.path)]
        self.assertKept(self.modules, "excluded")
        self.cfg["exclusions"]["paths"] = []
        self.cfg["protected_paths"] = [str(self.path)]
        self.assertKept(self.modules, "protected path")

    def test_hard_links_to_a_package_store_are_not_counted_as_freed(self):
        store = self.tmp / "store"
        os.link(self.modules / "dep" / "index.js", store)
        time.sleep(0.02)
        (self.modules / ".package-lock.json").write_text(INSTALLED)
        _reason, freed = workspaces.inspect_tree(self.modules)
        self.assertLess(freed, 20000)
        self.assertEqual(len(self.sweep()["removed"]), 1)
        self.assertEqual(store.stat().st_nlink, 1)

    def python_environment(self):
        shutil.rmtree(self.modules)
        environment = self.path / ".venv"
        environment.mkdir()
        (environment / "pyvenv.cfg").write_bytes(b"version_info = 3.12.4\nx = \xff\n")
        (self.path / "pyproject.toml").write_text("[project]")
        (self.path / "uv.lock").write_text(
            'version = 1\n\n[[package]]\nname = "my-dep"\nversion = "1.0"\n'
        )
        self.git(self.path, "add", ".")
        self.git(self.path, "commit", "-qm", "python")
        return environment

    def test_python_environment_is_verified_by_hash(self):
        environment = self.python_environment()
        self.assertKept(environment, "no completed uv installation")
        site = add_distribution(environment, "my_dep", "1.0", {"my_dep.py": "a = 1"})
        (site / "my_dep.py").write_text("a = 2")
        os.utime(site / "my_dep.py", (1, 1))
        self.assertKept(environment, "was changed after installation")
        (site / "my_dep.py").write_text("a = 1")
        (environment / ".env").write_text("TOKEN=x")
        self.assertKept(environment, "was not installed by a package")
        (environment / ".env").unlink()
        info = site / "my_dep-1.0.dist-info"
        (info / "direct_url.json").write_text(
            '{"url": "file:///root/fork", "dir_info": {}}'
        )
        self.assertKept(environment, "was installed from file:///root/fork")
        (info / "direct_url.json").write_text(
            '{"url": "file:///root/fork", "dir_info": {"editable": true}}'
        )
        self.assertKept(environment, "was installed from file:///root/fork")
        (info / "direct_url.json").unlink()
        (environment / "bin").mkdir()
        with mock.patch.object(installs, "SCAFFOLD_SLACK_SECONDS", 0.05):
            time.sleep(0.1)
            (environment / "bin" / "activate").write_text("export TOKEN=x")
            self.assertKept(environment, "changed after the environment was created")
        (environment / "bin" / "activate").unlink()
        extra = add_distribution(environment, "other", "2.0", {"other.py": ""})
        self.assertKept(environment, "not in the lockfile")
        shutil.rmtree(extra / "other-2.0.dist-info")
        (extra / "other.py").unlink()
        self.assertEqual(len(self.sweep()["removed"]), 1)
        record = json.loads(workspaces.records_path().read_text())[0]
        self.assertEqual((record["python"], record["packages"]), ("3.12", ["my-dep"]))

        # uv skips extras by default. That must not be reported as restored.
        calls = []

        def sync(args, timeout=60, env=None, cwd=None):
            if args[0] == "uv":
                calls.append(args)
            if "--all-extras" in args:
                add_distribution(environment, "my_dep", "1.0", {"my_dep.py": "a = 1"})
            return proc(args)

        report = workspaces.restore(self.path, sync, apply=True)
        self.assertEqual(report["dependencies"][0]["result"], "restored")
        self.assertEqual(calls[0], ["uv", "sync", "--frozen", "--python", "3.12"])
        self.assertEqual(len(calls), 2)

    def test_other_environment_names_and_lockfiles_are_kept(self):
        other = self.path / "venv"
        other.mkdir()
        (self.path / ".gitignore").write_text("venv\nnode_modules\n")
        self.cfg["exclusions"]["paths"] = [str(self.modules)]
        self.assertKept(other, "no lockfile or requirements")

    def test_original_work_in_an_ignored_build_directory(self):
        self.cfg["exclusions"]["paths"] = [str(self.modules)]
        output = self.path / "out"
        output.mkdir()
        (output / "analysis.md").write_text("only copy")
        self.assertKept(output, "may hold original work")


class ConcurrencyTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.path = self.checkout(self.root / "repo" / "task")
        self.modules = self.path / "node_modules"
        self.thread("a", self.path)

    def process(self, code, cwd="/"):
        child = subprocess.Popen(
            [sys.executable, "-c", code], cwd=cwd, stdout=subprocess.PIPE
        )
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        return child

    def test_process_working_in_the_checkout(self):
        code = "import time; print(flush=True); time.sleep(60)"
        self.process(code, cwd=self.path)
        self.assertKept(self.modules, "in use by process")

    def test_process_holding_a_dependency_open(self):
        name = self.modules / "dep" / "index.js"
        self.process(
            f"import time; f = open({str(name)!r}); print(flush=True); time.sleep(60)"
        )
        self.assertKept(self.modules, "in use by process")

    def test_unreadable_process_table_fails_closed(self):
        with mock.patch.object(host, "PROC_ROOT", self.tmp / "absent"):
            self.assertKept(self.modules, "could not be verified")

    def test_zombie_process_does_not_block_cleanup(self):
        # Linux denies listing a zombie's descriptors until it is reaped.
        zombie = subprocess.Popen([sys.executable, "-c", ""])
        self.addCleanup(zombie.wait)
        entry = Path("/proc") / str(zombie.pid)
        while b") Z " not in (entry / "stat").read_bytes():
            time.sleep(0.02)
        self.assertTrue(process_exited(entry))
        self.assertFalse(process_exited(Path("/proc/self")))
        self.assertTrue(host._ActivityScanner(host.PROC_ROOT).known)
        self.assertEqual(len(self.sweep()["removed"]), 1)

    def test_zombie_leader_with_running_threads_still_counts(self):
        entry = self.tmp / "proc" / "77"
        for thread in ("77", "78"):
            (entry / "task" / thread).mkdir(parents=True)
        (entry / "stat").write_text("77 (a) Z 1 1")
        self.assertFalse(process_exited(entry))

    def test_mounts_are_never_read_from_another_docker_host(self):
        for other in ("ssh://build.example", "unix:///tmp/forwarded.sock"):
            self.context = other
            self.assertKept(self.path / "node_modules", "could not be verified")

    def test_container_mount_and_docker_failure(self):
        self.mounts = [self.path / "app.js"]
        self.assertKept(self.modules, "mounted by a container")
        self.mounts = []
        self.docker_ok = False
        self.assertKept(self.modules, "could not be verified")

    def after_rename(self, action):
        """Run an action in the window between the rename and the final check."""
        original = workspaces._move
        done = []

        def move(source, destination):
            original(source, destination)
            if not done:
                done.append(True)
                action()

        return mock.patch.object(workspaces, "_move", side_effect=move)

    def test_task_resumed_during_the_sweep_gets_its_files_back(self):
        inode = self.modules.stat().st_ino
        with self.after_rename(lambda: self.resume("a")):
            report = self.assertKept(self.modules, "live activity")
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.modules.stat().st_ino, inode)
        self.assertEqual(list(workspaces.quarantine_dir().iterdir()), [])

    def test_process_started_during_the_sweep_gets_its_files_back(self):
        name = self.modules / "dep" / "index.js"
        code = "import sys,time; f=open(sys.argv[1]); print(flush=True); time.sleep(60)"
        original = workspaces._move
        started = []

        def move(source, destination):
            if not started:
                child = subprocess.Popen(
                    [sys.executable, "-c", code, str(name)], stdout=subprocess.PIPE
                )
                child.stdout.readline()
                started.append(child)
            original(source, destination)

        try:
            with mock.patch.object(workspaces, "_move", side_effect=move):
                self.assertKept(self.modules, "in use by process")
        finally:
            for child in started:
                child.kill()
                child.wait()
                child.stdout.close()

    def test_installation_started_during_the_sweep_is_never_overwritten(self):
        def reinstall():
            self.modules.mkdir()
            (self.modules / "fresh").write_text("new install")

        with self.after_rename(reinstall):
            report = self.sweep()
        self.assertIn("will be retried", report["errors"][0])
        self.assertEqual((self.modules / "fresh").read_text(), "new install")
        # The superseded copy is removed next time; the new one is untouched.
        report = self.sweep()
        self.assertEqual(list(workspaces.quarantine_dir().iterdir()), [])
        self.assertEqual((self.modules / "fresh").read_text(), "new install")

    def test_copy_with_local_work_is_never_deleted_by_recovery(self):
        def write_and_reinstall():
            moved = next(workspaces.quarantine_dir().iterdir())
            (moved / "only-copy.txt").write_text("work")
            self.modules.mkdir()

        with self.after_rename(write_and_reinstall):
            self.assertIn("will be retried", self.sweep()["errors"][0])
        for _ in range(2):
            self.assertIn("was not installed by npm", self.sweep()["errors"][0])
        kept = next(workspaces.quarantine_dir().iterdir())
        self.assertEqual((kept / "only-copy.txt").read_text(), "work")

    def test_crash_before_commit_returns_the_directory(self):
        with self.after_rename(mock.Mock(side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                self.sweep()
        self.assertFalse(self.modules.exists())
        self.resume("a")
        report = self.sweep()
        self.assertIn("returned", report["recovered"][0])
        self.assertTrue((self.modules / "dep" / "index.js").exists())

    def test_crash_during_deletion_finishes_later(self):
        with mock.patch.object(workspaces.shutil, "rmtree", side_effect=OSError("io")):
            self.assertIn("will be retried", self.sweep()["errors"][0])
        self.assertIn("finished removing", self.sweep()["recovered"][0])
        self.assertEqual(list(workspaces.quarantine_dir().iterdir()), [])
        self.assertTrue((self.path / "app.js").exists())

    def test_foreign_quarantine_entries_are_reported_not_deleted(self):
        self.sweep()
        for name in ("keep-me", workspaces._quarantine_name("c.", Path("/etc"))):
            (workspaces.quarantine_dir() / name).mkdir()
        report = self.sweep()
        self.assertEqual(len(report["errors"]), 2)
        self.assertEqual(len(list(workspaces.quarantine_dir().iterdir())), 2)

    def test_full_disk_still_reclaims_and_reports_the_lost_record(self):
        with mock.patch.object(
            workspaces, "atomic_write_json", side_effect=OSError(28, "No space left")
        ):
            report = self.sweep()
        self.assertEqual(len(report["removed"]), 1)
        self.assertIn("could not record", report["errors"][0])

    def test_edits_made_during_the_sweep_are_noticed(self):
        late = self.modules / "dep" / "late.js"
        with (
            mock.patch.object(installs, "EDIT_SLACK_SECONDS", 0.05),
            self.after_rename(
                lambda: (
                    time.sleep(0.1),
                    next(workspaces.quarantine_dir().iterdir())
                    .joinpath("dep", "late.js")
                    .write_text("work"),
                )
            ),
        ):
            self.assertKept(self.modules, "changed after installation")
        self.assertEqual(late.read_text(), "work")

    def test_global_failures_are_errors_not_silence(self):
        self.docker_ok = False
        self.assertIn("could not be verified", self.sweep()["errors"][0])
        self.docker_ok = True
        self.sql(
            "ALTER TABLE orchestration_v2_projection_threads RENAME COLUMN "
            "archived_at TO renamed_at"
        )
        self.assertIn("T3 state is unavailable", self.sweep()["errors"][0])

    def test_local_thread_without_a_worktree_protects_the_project_folder(self):
        self.sql(
            "INSERT INTO projection_projects VALUES ('local', ?, NULL)", str(self.path)
        )
        self.thread("idle", None, settled=1, project="local", settledOverride=None)
        self.assertKept(self.modules, "not settled")
        self.sql("DELETE FROM projection_projects")
        self.assertKept(self.modules, "no known folder")

    def test_workspace_linked_from_another_install_is_kept(self):
        other = self.checkout(self.root / "repo" / "app")
        self.thread("open", other, settled=None)
        link = other / "node_modules" / "lib"
        link.symlink_to(self.path)
        report = self.assertKept(self.modules, "links to this")
        self.assertEqual(report["errors"], [])

    def test_archived_thread_with_a_leftover_session(self):
        self.sql("DELETE FROM orchestration_v2_projection_threads")
        stamp = iso(utcnow() - timedelta(hours=40))
        self.thread("old", self.path, settledOverride=None, archivedAt=stamp)
        self.sql(
            "INSERT INTO orchestration_v2_projection_provider_sessions VALUES "
            "('s', 'old', 'ready', ?)",
            iso(utcnow() - timedelta(hours=60)),
        )
        self.assertEqual(len(self.sweep()["removed"]), 1)

    def test_turning_the_stage_off_returns_an_interrupted_removal(self):
        with self.after_rename(mock.Mock(side_effect=KeyboardInterrupt)):
            with self.assertRaises(KeyboardInterrupt):
                self.sweep()
        self.cfg["automatic_cleanup"] = False
        with mock.patch("builtins.print"):
            engine.monitor(self.cfg, self.run_command)
        self.assertTrue((self.modules / "dep" / "index.js").exists())
        # A removal that had started is finished only by an enabled stage.
        started = workspaces.quarantine_dir() / workspaces._quarantine_name(
            "c.", self.path / "gone" / "node_modules"
        )
        started.mkdir()
        self.cfg["automatic_cleanup"] = True
        self.cfg["automatic_stages"] = {
            **dict.fromkeys(self.cfg["automatic_stages"], False),
            "runtime-versions": True,
        }
        with mock.patch("builtins.print"):
            engine.monitor(self.cfg, self.run_command)
        self.assertTrue(started.exists())

    def test_link_to_everything_protects_nothing_in_particular(self):
        other = self.root / "repo" / "other"
        other.mkdir()
        (other / "everything").symlink_to("/")
        self.assertEqual(len(self.sweep()["removed"]), 1)

    def test_maintenance_state_on_another_filesystem_is_an_error(self):
        original = Path.lstat

        def lstat(path):
            info = original(path)
            if path == workspaces.quarantine_dir():
                fields = {n: getattr(info, n) for n in dir(info) if n[:3] == "st_"}
                return SimpleNamespace(**{**fields, "st_dev": info.st_dev + 1})
            return info

        with mock.patch.object(Path, "lstat", lstat):
            report = self.sweep()
        self.assertIn("another filesystem", report["errors"][0])
        self.assertTrue(self.modules.exists())

    def test_restore_reports_what_really_happened(self):
        shutil.rmtree(self.modules)

        def nothing(args, timeout=60, env=None, cwd=None):
            return proc(args)

        def partial(args, timeout=60, env=None, cwd=None):
            (self.modules / "dep").mkdir(parents=True)
            return proc(args, 1, "", "network")

        # No record exists here, as after a full disk.
        report = workspaces.restore(self.path, nothing, apply=True)
        self.assertEqual(report["dependencies"][0]["result"], "failed")
        report = workspaces.restore(self.path, partial, apply=True)
        self.assertFalse(report["ok"])
        # Whoever made this incomplete directory may still be working on it.
        calls = mock.Mock(side_effect=nothing)
        report = workspaces.restore(self.path, calls, apply=True)
        self.assertIn("incomplete", report["dependencies"][0]["error"])
        calls.assert_not_called()
        shutil.rmtree(self.modules)
        deep = self.checkout(self.path / "apps" / "web")
        shutil.rmtree(deep / "node_modules")
        report = workspaces.restore(self.path, nothing, apply=False)
        self.assertEqual(len(report["dependencies"]), 2)
        self.assertFalse(
            workspaces.restore(self.tmp / "gone", nothing, apply=True)["ok"]
        )

    def test_restore_retries_a_failed_browser_install(self):
        core = self.modules / "playwright-core"
        core.mkdir()
        (core / "package.json").write_text("{}")
        for name, text in (
            (self.path / "package-lock.json", LOCK),
            (self.modules / ".package-lock.json", INSTALLED),
        ):
            data = json.loads(text)
            data["packages"]["node_modules/playwright-core"] = {"version": "1"}
            name.write_text(json.dumps(data))
        self.git(self.path, "commit", "-qam", "playwright")
        self.assertEqual(len(self.sweep()["removed"]), 1)
        calls = []

        def install(args, timeout=60, env=None, cwd=None):
            calls.append(args[0])
            if args[0] == "npm":
                self.install(self.path)
                return proc(args)
            return proc(args, 1, "", "network")

        for _ in range(2):
            self.assertFalse(workspaces.restore(self.path, install, apply=True)["ok"])
        self.assertEqual(calls, ["npm", "npx", "npx"])

    def test_restore_uses_the_recorded_lockfile_command(self):
        self.sweep()
        calls = []

        def install(args, timeout=60, env=None, cwd=None):
            calls.append((args, cwd))
            self.install(self.path)
            return proc(args)

        plan = workspaces.restore(self.path, install, apply=False)
        self.assertEqual(plan["dependencies"][0]["result"], "planned")
        self.assertEqual(calls, [])
        report = workspaces.restore(self.path, install, apply=True)
        self.assertEqual(calls, [(["npm", "ci"], str(self.path))])
        self.assertEqual(report["dependencies"][0]["result"], "restored")
        again = workspaces.restore(self.path, install, apply=True)
        self.assertEqual(again["dependencies"][0]["result"], "already present")


class RetirementTests(WorkspaceCase):
    def runtime(self, version, days=60):
        path = config.t3_runtime_dir() / version
        path.mkdir(parents=True)
        (path / "t3").write_text("binary")
        (path / ".install-complete").write_text(version + "\n")
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))
        return path

    def test_keeps_running_rollback_and_launcher_versions(self):
        paths = {v: self.runtime(v) for v in ("0.1.9", "0.1.14", "0.1.16", "0.1.17")}
        # An installer's staging directory must not count as the rollback.
        staging = self.runtime("0.1.18.staging-abc")
        state = self.tmp / "t3" / "userdata" / "server-runtime.json"
        state.write_text('{"serverVersion": "0.1.17"}')
        with mock.patch.object(retirement, "_launcher_version", return_value="0.1.9"):
            report = retirement.runtimes(self.cfg, apply=True)
            self.assertIn("being installed", report["errors"][0])
            self.assertTrue(paths["0.1.14"].exists())
            shutil.rmtree(staging)
            lock = Path(str(paths["0.1.14"]) + ".lock")
            lock.mkdir()
            report = retirement.runtimes(self.cfg, apply=True)
            self.assertIn("in progress", report["errors"][0])
            # The same lock left by our own crash is recognised and cleared.
            (lock / retirement.OWNER).touch()
            report = retirement.runtimes(self.cfg, apply=True)
        self.assertEqual([row["version"] for row in report["removed"]], ["0.1.14"])
        self.assertEqual(
            sorted(path.name for path in config.t3_runtime_dir().iterdir()),
            ["0.1.16", "0.1.17", "0.1.9"],
        )

    def test_stray_process_cannot_displace_the_rollback(self):
        for version in ("0.1.10", "0.1.15", "0.1.16", "0.1.17"):
            self.runtime(version)
        state = self.tmp / "t3" / "userdata" / "server-runtime.json"
        state.write_text('{"serverVersion": "0.1.17"}')
        with (
            mock.patch.object(host, "_proc_runtime_versions", return_value={"0.1.10"}),
            mock.patch.object(retirement, "_launcher_version", return_value="0.1.17"),
        ):
            report = retirement.runtimes(self.cfg, apply=True)
        self.assertEqual([row["version"] for row in report["removed"]], ["0.1.15"])

    def test_unknown_launcher_protects_every_runtime(self):
        for version in ("0.1.14", "0.1.16", "0.1.17"):
            self.runtime(version)
        state = self.tmp / "t3" / "userdata" / "server-runtime.json"
        state.write_text('{"serverVersion": "0.1.17"}')
        with mock.patch.object(retirement, "_launcher_version", return_value=None):
            self.assertEqual(retirement.runtimes(self.cfg, apply=True)["removed"], [])

    def test_browsers_go_only_after_the_last_package_and_a_delay(self):
        root = self.home / ".cache" / "ms-playwright"
        browser = root / "chromium-1260"
        browser.mkdir(parents=True)
        (root / ".links").mkdir()
        package = self.tmp / "playwright-core"
        package.mkdir()
        (package / "package.json").write_text("{}")
        (root / ".links" / "a").write_text(str(package))
        self.age(browser.parent, 500)
        report = retirement.browsers(self.cfg, apply=True)
        self.assertIn("registered by", report["protected"][0]["reason"])
        shutil.rmtree(package)
        report = retirement.browsers(self.cfg, apply=True)
        self.assertIn("unused for less", report["protected"][0]["reason"])
        state = self.state / "browser-retirement.json"
        state.write_text(
            json.dumps({"unreferenced_since": iso(utcnow() - timedelta(hours=100))})
        )
        (root / "__dirlock").mkdir()
        report = retirement.browsers(self.cfg, apply=True)
        self.assertIn("in progress", report["errors"][0])
        (root / "__dirlock").rmdir()
        report = retirement.browsers(self.cfg, apply=True)
        self.assertEqual(len(report["removed"]), 1, report)
        self.assertEqual([p.name for p in root.iterdir()], [".links"])


class LifecycleMonitorTests(WorkspaceCase):
    def tick(self, disk):
        empty = {
            "category_bytes": dict.fromkeys(telemetry.roots(), 0),
            "workspace_artifact_bytes": 0,
            "artifact_bytes": {},
            "scan_errors": 0,
        }
        disks = [disk, make_disk(30)]
        with (
            mock.patch.object(
                engine.storage,
                "disk_state",
                side_effect=lambda **_: disks.pop(0) if disks[1:] else disks[0],
            ),
            mock.patch.object(telemetry, "allocation_sample", return_value=empty),
            mock.patch("builtins.print") as output,
        ):
            code = engine.monitor(self.cfg, self.run_command)
        return code, [json.loads(call.args[0]) for call in output.call_args_list]

    def test_settled_work_is_reclaimed_without_disk_pressure(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("a", path)
        code, rows = self.tick(make_disk(31))
        self.assertEqual(code, 0, rows)
        self.assertFalse((path / "node_modules").exists())
        self.assertEqual(rows[0]["lifecycle"]["removed"], {"workspace-artifacts": 1})
        self.assertIn("net_available_delta_kib", rows[0]["lifecycle"])

    def test_disabled_stage_and_dry_run_never_remove(self):
        path = self.checkout(self.root / "repo" / "task")
        self.thread("a", path)
        for change in (
            {"lifecycle_dry_run": True},
            {"automatic_cleanup": False},
            {
                "automatic_stages": {
                    **self.cfg["automatic_stages"],
                    workspaces.STAGE: False,
                }
            },
        ):
            with self.subTest(change):
                saved, self.cfg = self.cfg, {**self.cfg, **change}
                self.tick(make_disk(31))
                self.cfg = saved
                self.assertTrue((path / "node_modules").exists())

    def test_used_space_levels(self):
        gib = 1024**2
        policy = {"idle_used_gib": 10, "normal_used_gib": 15, "critical_used_gib": 20}
        cfg = self.write_config(monitoring=policy)
        cfg["_capacity_policy"] = True
        for used, level in (
            (9, "idle"),
            (14, "normal"),
            (17, "elevated"),
            (21, "critical"),
        ):
            disk = make_disk(50, 8 * gib)
            for item in disk["filesystems"]:
                item.update(path="/", used_kib=used * gib)
            status = engine.storage.pressure_status(disk, cfg)
            self.assertEqual(status["level"], level)
            self.assertEqual(status["active"], used > 15)
            self.assertEqual(status["critical"], used > 20)
            self.assertEqual(
                engine.storage.target_status(disk, cfg)["percent_ok"], used <= 15
            )
        with self.assertRaises(config.MaintenanceError):
            self.write_config(monitoring={"idle_used_gib": 10})
        with self.assertRaises(config.MaintenanceError):
            self.write_config(monitoring={**policy, "capacity_policy": False})
        with self.assertRaises(config.MaintenanceError):
            self.write_config(monitoring={"goal_used_gib": -1})
        with self.assertRaises(config.MaintenanceError):
            self.write_config(workspaces={"build_outputs": ["src"]})

    def test_the_goal_is_reported_and_never_acted_on(self):
        gib = 1024**2
        disk = make_disk(50, 8 * gib)
        for item in disk["filesystems"]:
            item.update(path="/", used_kib=12 * gib)
        levels = {"idle_used_gib": 14, "normal_used_gib": 19, "critical_used_gib": 21}
        plain = storage.monitor_policy(self.write_config(monitoring=levels))
        self.assertIsNone(storage.goal_status(disk, plain))
        cfg = storage.monitor_policy(
            self.write_config(monitoring={**levels, "goal_used_gib": 10})
        )
        goal = storage.goal_status(disk, cfg)
        self.assertEqual(
            (goal["reached"], goal["above_goal_human"]), (False, "2.0 GiB")
        )
        for check in (
            storage.pressure_status,
            storage.target_status,
            storage.recovery_deficit,
        ):
            self.assertEqual(check(disk, cfg), check(disk, plain))
        self.assertFalse(storage.pressure_status(disk, cfg)["active"])
        self.assertTrue(storage.target_status(disk, cfg)["reached"])

    def test_reports_use_the_thresholds_the_monitor_acts_on(self):
        cfg = self.write_config()
        for report in (engine.status_report, engine.audit_report):
            with mock.patch.object(storage, "disk_state", return_value=make_disk(75)):
                shown = report(cfg, self.runner)
            self.assertEqual(shown["thresholds"]["cleanup"], 85)
            self.assertFalse(shown["pressure"]["active"])
            self.assertTrue(shown["target"]["reached"])
        self.assertEqual(cfg["cleanup_threshold"], 70)
        manual = self.write_config(monitoring={"capacity_policy": False})
        with mock.patch.object(storage, "disk_state", return_value=make_disk(75)):
            shown = engine.status_report(manual, self.runner)
        self.assertTrue(shown["pressure"]["active"])

    def test_storage_classes_cover_all_used_space(self):
        sizes = dict.fromkeys(telemetry.roots(), 0)
        sizes.update({"worktrees": 100, "download-caches": 20, "system": 50})
        sample = {
            "category_bytes": sizes,
            "artifact_bytes": {"/a": 30, "/b": 40, "/c": 5},
        }
        rows = [{"path": "/a", "state": "active"}, {"path": "/b", "state": "eligible"}]
        classes = telemetry.storage_classes(sample, rows, 200)
        self.assertEqual(sum(classes.values()), 200)
        self.assertEqual(classes["active_workload"], 30)
        self.assertEqual(classes["reclaimable"], 40)
        self.assertEqual(classes["protected_inactive"], 5)
        self.assertEqual(classes["unattributed"], 30)
