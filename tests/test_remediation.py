"""Regression tests for audit remediation: attribution, races and safety."""

from __future__ import annotations

import copy
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from test_maintenance import (  # noqa: E402
    BaseCase,
    make_disk,
    proc,
    use_isolated_proc,
)

from t3maintenance import (  # noqa: E402
    config,
    engine,
    host,
    lifecycle,
    provenance,
)
from t3maintenance.docker import (  # noqa: E402
    Container,
    Image,
    Network,
    Ownership,
    Volume,
)
from t3maintenance.registry import Registry  # noqa: E402
from t3maintenance.t3state import T3Snapshot, ThreadState  # noqa: E402
from t3maintenance.util import MaintenanceError, iso, utcnow  # noqa: E402


class _DedicatedHelpers:
    def setUp(self):
        super().setUp()
        self.runner.npm_cache = self.home / ".npm"
        self.runner.uv_cache = self.home / "uv-cache"
        self.runner.pip_cache = self.home / "pip-cache"
        self.runner.pnpm_store = self.home / "pnpm-store"

    def dcfg(self, stages=(), **overrides):
        cfg = copy.deepcopy(config.DEFAULT_CONFIG)
        cfg["host_mode"] = "dedicated"
        cfg["docker"]["allowed_endpoints"] = [f"unix://{self.runner.socket}"]
        cfg["lifecycle_dry_run"] = False
        cfg["capabilities"]["buildkit"] = False
        for stage in stages:
            cfg["automatic_stages"][stage] = True
        for key, value in overrides.items():
            if key in {"dedicated", "capabilities"}:
                for nested, nested_value in value.items():
                    if isinstance(nested_value, dict) and isinstance(
                        cfg[key].get(nested), dict
                    ):
                        cfg[key][nested].update(nested_value)
                    else:
                        cfg[key][nested] = nested_value
            elif key in {"exclusions", "automatic_stages"} and isinstance(value, dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
        (self.base / "config.json").write_text(json.dumps(cfg))
        return config.load_config()

    def discard_labels(self, task, *, disposable="true", role="test", **extra):
        labels = {
            "io.t3code.task-id": task,
            "io.t3code.disposable": disposable,
            "io.t3code.role": role,
        }
        for key, value in extra.items():
            labels[key if "." in key else f"io.t3code.{key}"] = value
        return labels

    def completed_thread(self, task, *, age_hours=2.0, **overrides):
        now = utcnow()
        stamp = now - timedelta(hours=age_hours)
        values = {
            "id": task,
            "updated_at": stamp,
            "deleted_at": None,
            "archived": False,
            "latest_run_status": "completed",
            "latest_run_completed_at": stamp,
        }
        values.update(overrides)
        return ThreadState(**values)

    def active_thread(self, task, *, worktree_path=None):
        now = utcnow()
        return ThreadState(
            id=task,
            updated_at=now,
            deleted_at=None,
            archived=False,
            latest_run_status="running",
            session_running=True,
            worktree_path=worktree_path,
        )

    def make_snapshot(self, *threads):
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            database=str(self.tmp / "statev2.sqlite"),
            threads={thread.id: thread for thread in threads},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        for thread in threads:
            if snapshot.is_active(thread):
                snapshot.active_thread_ids.add(thread.id)
            if thread.worktree_path:
                snapshot.worktree_threads.setdefault(thread.worktree_path, []).append(
                    thread.id
                )
        return snapshot

    def cleanup_with(self, cfg, *, snapshot=None, ctx=None, disk=None, **kwargs):
        ctx = ctx or self.ctx(cfg, snapshot=snapshot)
        disk_value = disk or make_disk(80, 4 * 1024 * 1024)
        return engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=lambda: disk_value,
            **kwargs,
        )

    def context_with_loader(self, cfg, initial, loader):
        return engine.Context(
            cfg=cfg,
            runner=self.runner,
            session=self.session(cfg),
            registry=Registry.load(),
            snapshot=initial,
            registry_loader=lambda: Registry.load(self.state / "ownership.json"),
            snapshot_loader=loader,
        )


class HostActivityTests(_DedicatedHelpers, BaseCase):
    def setUp(self):
        super().setUp()
        use_isolated_proc(self)

    def _fake_proc(self, entries):
        root = self.tmp / "fake-proc"
        root.mkdir()
        for pid, spec in entries.items():
            proc_dir = root / str(pid)
            proc_dir.mkdir()
            fd_dir = proc_dir / "fd"
            fd_dir.mkdir()
            if spec.get("cwd"):
                (proc_dir / "cwd").symlink_to(spec["cwd"])
            if spec.get("exe"):
                (proc_dir / "exe").symlink_to(spec["exe"])
            for index, target in enumerate(spec.get("fds", [])):
                (fd_dir / str(index)).symlink_to(target)
            if spec.get("maps") is not None:
                (proc_dir / "maps").write_text(spec["maps"], encoding="utf-8")
            if spec.get("cmdline") is not None:
                (proc_dir / "cmdline").write_bytes(spec["cmdline"])
        return root

    def test_activity_scanner_detects_open_files_cwds_and_unknown_proc(self):
        target_dir = self.tmp / "target-dir"
        target_dir.mkdir()
        target_file = target_dir / "data.bin"
        target_file.write_text("data", encoding="utf-8")
        proc_root = self._fake_proc(
            {
                123: {"cwd": str(target_dir), "fds": [str(target_file)]},
                456: {"cmdline": b"/bin/tool\0--flag\n"},
            }
        )
        scan = host.path_activity([target_dir, target_file], proc_root=proc_root)
        self.assertTrue(scan["known"], scan)
        pids = {item["pid"] for item in scan["active"]}
        self.assertEqual(pids, {123})
        reasons = host._activity_reasons(scan, [target_file])
        self.assertTrue(any("active process" in reason for reason in reasons))
        missing = host.path_activity([target_file], proc_root=self.tmp / "no-proc")
        self.assertFalse(missing["known"])
        self.assertIn("could not be inspected", missing["error"])
        # A same-UID process whose metadata cannot be read fails closed.
        bad_root = self.tmp / "bad-proc"
        pid_dir = bad_root / "7"
        pid_dir.mkdir(parents=True)
        (pid_dir / "fd").mkdir()
        (pid_dir / "maps").mkdir()
        bad = host.path_activity([target_file], proc_root=bad_root)
        self.assertFalse(bad["known"], bad)
        protected, reasons = host.target_activity(target_file, proc_root=bad_root)
        self.assertTrue(protected)
        self.assertIn("process activity could not be verified", reasons[0])
        with mock.patch.object(
            host.os, "readlink", side_effect=PermissionError(13, "Permission denied")
        ):
            scan = host.path_activity([target_file], proc_root=proc_root)
        self.assertFalse(scan["known"], scan)
        self.assertIn("Permission denied", scan["error"])

    def test_action_activity_reasons_and_integrity_protection(self):
        cache = self.home / ".npm" / "_cacache"
        entry = cache / "entry"
        entry.mkdir(parents=True)
        payload = entry / "blob"
        payload.write_text("cache", encoding="utf-8")
        old = (utcnow() - timedelta(days=10)).timestamp()
        os.utime(entry, (old, old))
        os.utime(cache, (old, old))
        cfg = self.dcfg(["package-caches"], dedicated={"cache_budgets_mib": {"npm": 0}})
        self.runner.du[str(entry)] = 4096
        data = host.cache_inventory(cfg, self.runner)
        actions = host.plan_cache_actions(data, cfg, self.runner)
        self.assertEqual(len(actions), 1, actions)
        action = actions[0]
        self.assertEqual(
            host.action_integrity_problems(action, cfg, runner=self.runner), []
        )
        with mock.patch.object(
            host,
            "action_activity_reasons",
            return_value=["path is in use by active process(es) 999 via fd"],
        ):
            problems = host.action_integrity_problems(action, cfg, runner=self.runner)
        self.assertTrue(any("active process" in problem for problem in problems))
        with mock.patch.object(
            host, "target_activity", return_value=(True, ["unknown activity"])
        ):
            ok, error, _details = host.execute_cache_action(action, cfg, self.runner)
        self.assertFalse(ok)
        self.assertIn("unknown activity", error)
        self.assertTrue(entry.exists())
        # Command actions use the native lock and are not gated by activity.
        command_action = {
            "kind": "cache",
            "key": "uv",
            "action": "command",
            "path": str(self.home / "uv-cache"),
            "cache_path": str(self.home / "uv-cache"),
            "command": ["uv", "cache", "prune"],
        }
        self.assertEqual(host.action_activity_reasons(command_action), [])
        # Active logs always fail integrity even with same mtime/size.
        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        active = logs / "server.log"
        active.write_text("active", encoding="utf-8")
        info = active.lstat()
        problems = host.action_integrity_problems(
            {
                "kind": "log",
                "action": "delete",
                "path": str(active),
                "root": str(logs),
                "instance_token": f"file:{active}:{info.st_dev}:{info.st_ino}",
                "source_mtime_ns": info.st_mtime_ns,
                "source_size_bytes": info.st_size,
            },
            cfg,
            check_activity=False,
        )
        self.assertIn("active log file is never compressed or removed", problems)

    def test_quarantine_restores_target_when_activity_is_unknown_or_active(self):
        cache = self.home / ".npm" / "_cacache"
        entry = cache / "entry"
        entry.mkdir(parents=True)
        (entry / "blob").write_text("cache", encoding="utf-8")
        old = (utcnow() - timedelta(days=10)).timestamp()
        os.utime(entry, (old, old))
        os.utime(cache, (old, old))
        cfg = self.dcfg(["package-caches"], dedicated={"cache_budgets_mib": {"npm": 0}})
        self.runner.du[str(entry)] = 4096
        action = host.plan_cache_actions(
            host.cache_inventory(cfg, self.runner), cfg, self.runner
        )[0]
        with (
            mock.patch.object(host, "action_activity_reasons", return_value=[]),
            mock.patch.object(
                host,
                "path_activity",
                return_value={
                    "known": False,
                    "error": "permission denied",
                    "active": [],
                    "skipped_other_uid": 0,
                },
            ),
        ):
            ok, error, _details = host.execute_cache_action(action, cfg, self.runner)
        self.assertFalse(ok)
        self.assertIn("process activity could not be verified before removal", error)
        self.assertTrue(entry.exists())
        self.assertEqual([child.name for child in cache.iterdir()], ["entry"])
        with (
            mock.patch.object(host, "action_activity_reasons", return_value=[]),
            mock.patch.object(
                host,
                "path_activity",
                return_value={
                    "known": True,
                    "error": None,
                    "active": [
                        {
                            "target": str(entry.absolute()),
                            "pid": 4321,
                            "via": "fd",
                            "candidate": str(entry),
                        }
                    ],
                    "skipped_other_uid": 0,
                },
            ),
        ):
            ok, error, _details = host.execute_cache_action(action, cfg, self.runner)
        self.assertFalse(ok)
        self.assertIn("target became active before removal", error)
        self.assertTrue(entry.exists())

    def test_compress_log_verifies_data_and_preserves_source_on_any_failure(self):
        cfg = self.dcfg(["logs"])
        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        rotated = logs / "server.log.1"
        payload = b"log-data" * 500
        rotated.write_bytes(payload)
        old = (utcnow() - timedelta(hours=48)).timestamp()
        os.utime(rotated, (old, old))
        data = host.log_inventory(cfg, self.runner)
        action = next(
            item
            for item in host.plan_log_actions(data, cfg)
            if item.get("path") == str(rotated)
        )
        target = logs / "server.log.1.gz"
        with mock.patch.object(
            host,
            "target_activity",
            return_value=(True, ["log file is in use by active process"]),
        ):
            ok, error, _details = host.execute_log_action(action, cfg)
        self.assertFalse(ok)
        self.assertIn("in use by active process", error)
        self.assertTrue(rotated.exists())
        self.assertFalse(target.exists())
        # A failure while verifying the compressed output removes only the
        # verified partial target and leaves the source untouched.
        with mock.patch.object(host.gzip, "open", side_effect=EOFError("truncated")):
            result = host._compress_log(rotated, logs, cfg, action)
        self.assertFalse(result[0])
        self.assertIn("truncated", result[1])
        self.assertTrue(rotated.exists())
        self.assertFalse(target.exists())
        with mock.patch.object(host, "target_activity", return_value=(False, [])):
            ok, error, _details = host.execute_log_action(action, cfg)
        self.assertTrue(ok, error)
        self.assertFalse(rotated.exists())
        self.assertTrue(target.exists())
        self.assertEqual(gzip.decompress(target.read_bytes()), payload)
        # A locked source log is refused even when integrity checks pass.
        locked = logs / "server.log.2"
        locked.write_bytes(b"locked" * 20)
        os.utime(locked, (old, old))
        import fcntl

        fd = os.open(locked, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            data = host.log_inventory(cfg, self.runner)
            locked_action = next(
                item
                for item in host.plan_log_actions(data, cfg)
                if item.get("path") == str(locked)
            )
            with mock.patch.object(host, "target_activity", return_value=(False, [])):
                ok, error, _details = host.execute_log_action(locked_action, cfg)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        self.assertFalse(ok)
        self.assertIn("locked or active", error)
        self.assertTrue(locked.exists())
        self.assertFalse((logs / "server.log.2.gz").exists())

    def test_token_mtime_and_size_changes_protect_cache_log_runtime_and_browser(self):
        cfg = self.dcfg(
            [
                "package-caches",
                "logs",
                "runtime-versions",
                "browser-caches",
            ],
            dedicated={"cache_budgets_mib": {"npm": 0}},
        )
        cache = self.home / ".npm" / "_cacache"
        entry = cache / "entry"
        entry.mkdir(parents=True)
        blob = entry / "blob"
        blob.write_text("one", encoding="utf-8")
        old = (utcnow() - timedelta(days=40)).timestamp()
        os.utime(entry, (old, old))
        os.utime(cache, (old, old))
        self.runner.du[str(entry)] = 4096
        cache_action = host.plan_cache_actions(
            host.cache_inventory(cfg, self.runner), cfg, self.runner
        )[0]
        ctx = self.ctx(cfg, snapshot=self.make_snapshot())
        (entry / "new-child").write_text("changed", encoding="utf-8")
        status, reasons = engine._revalidate_host_action(
            ctx, cfg, cache_action, critical=False
        )
        self.assertEqual(status, "protected")
        self.assertTrue(any("changed since planning" in reason for reason in reasons))
        # Size-only change with restored metadata still blocks the cache action.
        (entry / "new-child").unlink()
        os.utime(
            entry,
            ns=(cache_action["source_mtime_ns"], cache_action["source_mtime_ns"]),
        )
        self.runner.du[str(entry)] = 8192
        status, reasons = engine._revalidate_host_action(
            ctx, cfg, cache_action, critical=False
        )
        self.assertEqual(status, "protected")
        self.assertTrue(
            any(
                "size changed" in reason or "changed since planning" in reason
                for reason in reasons
            ),
            reasons,
        )

        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        rotated = logs / "server.log.1"
        rotated.write_text("rotated", encoding="utf-8")
        os.utime(rotated, (old, old))
        log_action = next(
            item
            for item in host.plan_log_actions(host.log_inventory(cfg, self.runner), cfg)
            if item.get("path") == str(rotated)
        )
        rotated.write_text("changed-after-plan", encoding="utf-8")
        status, reasons = engine._revalidate_host_action(
            ctx, cfg, log_action, critical=False
        )
        self.assertEqual(status, "protected")
        self.assertTrue(any("log file changed" in reason for reason in reasons))

        versions = self.home / ".t3" / "runtime" / "versions"
        for name in ("1.0.0", "1.1.0", "2.0.0"):
            (versions / name).mkdir(parents=True)
        metadata = config.t3_base_dir() / "userdata" / "server-runtime.json"
        metadata.parent.mkdir(parents=True, exist_ok=True)
        metadata.write_text(json.dumps({"serverVersion": "2.0.0"}), encoding="utf-8")
        for child in versions.iterdir():
            os.utime(child, (old, old))
        (versions / "1.0.0" / "file").write_text("x", encoding="utf-8")
        for child in versions.iterdir():
            os.utime(child, (old, old))
        self.tmp.joinpath("empty-proc-runtime").mkdir(exist_ok=True)
        runtime_inventory = host.runtime_inventory(
            cfg, self.runner, proc_root=self.tmp / "empty-proc-runtime"
        )
        runtime_action = host.plan_runtime_actions(runtime_inventory, cfg)[0]
        self.runner.du[str(versions / "1.0.0")] = 8192
        status, reasons = engine._revalidate_host_action(
            ctx, cfg, runtime_action, critical=False
        )
        self.assertEqual(status, "protected")
        self.assertTrue(any("size changed" in reason for reason in reasons), reasons)
        # Keep the old inode allocated so replacement is deterministic.
        runtime = versions / "1.0.0"
        runtime.rename(versions / "previous-runtime")
        runtime.mkdir()
        self.assertNotEqual(
            runtime.stat().st_ino, (versions / "previous-runtime").stat().st_ino
        )
        old_ns = runtime_action["source_mtime_ns"]
        os.utime(runtime, ns=(old_ns, old_ns))
        self.runner.du.pop(str(versions / "1.0.0"), None)
        ok, error, _details = host.execute_runtime_action(
            runtime_action, cfg, self.runner
        )
        self.assertFalse(ok)
        self.assertTrue(runtime.exists())
        self.assertIn("instance changed since planning", error)
        # Simulate inode reuse with the mtime, inode size and du result all matching.
        info = runtime.stat()
        reused_token_action = dict(
            runtime_action,
            instance_token=f"dir:{runtime}:{info.st_dev}:{info.st_ino}",
            source_size_bytes=info.st_size,
        )
        self.assertNotEqual(info.st_ctime_ns, runtime_action["source_ctime_ns"])
        ok, error, _details = host.execute_runtime_action(
            reused_token_action, cfg, self.runner
        )
        self.assertFalse(ok)
        self.assertTrue(runtime.exists())
        self.assertEqual(error, "resource changed since planning")

        browser_root = self.home / ".cache" / "ms-playwright"
        browser = browser_root / "chromium-100"
        browser.mkdir(parents=True)
        os.utime(browser, (old, old))
        with mock.patch.dict(
            os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(browser_root)}
        ):
            inventory = host.playwright_inventory(cfg, self.runner, worktree_paths=[])
            browser_action = host.plan_browser_actions(inventory, cfg)[0]
            self.runner.du[str(browser)] = 200
            status, reasons = engine._revalidate_host_action(
                ctx, cfg, browser_action, critical=False
            )
            self.assertEqual(status, "protected")
            self.assertTrue(
                any("size changed" in reason for reason in reasons), reasons
            )
            browser.rename(browser_root / "previous-browser")
            browser.mkdir()
            self.runner.du.pop(str(browser), None)
            ok, error, _details = host.execute_browser_action(
                browser_action, cfg, self.runner
            )
            self.assertFalse(ok)
            self.assertTrue(browser.exists())
            self.assertIn("changed since planning", error)

    def test_engine_blocks_active_and_unknown_host_actions_before_execution(self):
        cfg = self.dcfg(
            [
                "package-caches",
                "logs",
                "runtime-versions",
                "browser-caches",
            ],
            dedicated={"cache_budgets_mib": {"npm": 0}},
        )
        cache = self.home / ".npm" / "_cacache"
        entry = cache / "entry"
        entry.mkdir(parents=True)
        (entry / "blob").write_text("cache", encoding="utf-8")
        old = (utcnow() - timedelta(days=40)).timestamp()
        os.utime(entry, (old, old))
        os.utime(cache, (old, old))
        self.runner.du[str(entry)] = 4096
        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        rotated = logs / "server.log.1"
        rotated.write_text("rotated-log", encoding="utf-8")
        os.utime(rotated, (old, old))
        with mock.patch.object(
            host,
            "action_activity_reasons",
            return_value=["path is in use by active process(es) 77 via fd"],
        ):
            report = self.cleanup_with(cfg, snapshot=self.make_snapshot())
        self.assertTrue(entry.exists())
        self.assertTrue(rotated.exists())
        protected = [
            action
            for action in report["skipped"]
            if action.get("status") == "protected"
            and any("active process" in reason for reason in action.get("reasons", []))
        ]
        self.assertGreaterEqual(len(protected), 2, report["skipped"])
        with mock.patch.object(
            host,
            "action_activity_reasons",
            return_value=["process activity could not be verified: proc unreadable"],
        ):
            report = self.cleanup_with(cfg, snapshot=self.make_snapshot())
        self.assertTrue(entry.exists())
        self.assertTrue(rotated.exists())
        self.assertTrue(
            any(
                "process activity could not be verified" in reason
                for action in report["skipped"]
                for reason in action.get("reasons", [])
            ),
            report["skipped"],
        )

    def test_native_uv_command_is_only_whitelisted_and_ignores_activity_gate(self):
        cfg = self.dcfg(["package-caches"], dedicated={"cache_budgets_mib": {"uv": 0}})
        uv_cache = self.runner.uv_cache
        uv_cache.mkdir(parents=True)
        old = (utcnow() - timedelta(days=40)).timestamp()
        os.utime(uv_cache, (old, old))
        data = host.cache_inventory(cfg, self.runner)
        actions = host.plan_cache_actions(data, cfg, self.runner)
        command_action = next(
            action for action in actions if action.get("action") == "command"
        )
        self.assertEqual(command_action["command"], ["uv", "cache", "prune"])
        tampered = dict(command_action, command=["sh", "-c", "rm -rf /"])
        ctx = self.ctx(cfg, snapshot=self.make_snapshot())
        status, reasons = engine._revalidate_host_action(
            ctx, cfg, tampered, critical=False
        )
        self.assertEqual(status, "protected")
        self.assertIn("native cache command is not verified", reasons)
        ok, error, details = host.execute_cache_action(tampered, cfg, self.runner)
        self.assertFalse(ok)
        self.assertIn("not verified", error)
        self.assertNotIn(["sh", "-c", "rm -rf /"], self.runner.calls)
        with mock.patch.object(
            host,
            "action_activity_reasons",
            return_value=["would block entry deletions"],
        ):
            ok, error, details = host.execute_cache_action(
                command_action, cfg, self.runner
            )
        self.assertTrue(ok, error)
        self.assertEqual(details["strategy"], "native-locked-command")
        self.assertIn(["uv", "cache", "prune"], self.runner.calls)


class AttributionLifecycleTests(_DedicatedHelpers, BaseCase):
    def _container(self, **overrides):
        now = utcnow()
        defaults = {
            "id": "a" * 64,
            "name": "pg-test",
            "created": iso(now - timedelta(hours=4)),
            "running": False,
            "status": "exited",
            "finished_at": iso(now - timedelta(hours=3)),
            "image_id": "sha256:" + "b" * 64,
            "labels": {},
            "mounts": [],
            "stopped_hours": 3.0,
        }
        defaults.update(overrides)
        return Container(**defaults)

    def _volume(self, name, *, labels=None, anonymous=False, attached=None):
        now = utcnow()
        return Volume(
            name=name,
            driver="local",
            created=iso(now - timedelta(hours=4)),
            labels=labels or {},
            attached=attached or [],
            anonymous=anonymous,
        )

    def test_wrapper_attribution_covers_containers_networks_images_not_named_volumes(
        self,
    ):
        cfg = self.dcfg(
            [
                "abandoned-containers",
                "unused-networks",
                "unused-images",
                "disposable-volumes",
            ]
        )
        snapshot = self.make_snapshot(self.completed_thread("task-wrap"))
        labels = {
            "io.t3code.task-id": "task-wrap",
            "io.t3code.provenance": "cli-wrapper",
        }
        container = self._container(labels=labels)
        assessment = lifecycle.assess_container(container, cfg, snapshot)
        self.assertTrue(assessment["cleanup_eligible"], assessment)
        self.assertTrue(assessment["verified_disposable"], assessment)
        self.assertEqual(assessment["task_id"], "task-wrap")
        self.assertEqual(assessment["association_source"], "label")
        self.assertIn(
            "wrapper-attributed task-scoped resource",
            assessment["association_evidence"],
        )
        now = utcnow()
        network = Network(
            id="c" * 64,
            name="net-test",
            driver="bridge",
            created=iso(now - timedelta(hours=4)),
            labels=dict(labels),
            attached=[],
        )
        net_assessment = lifecycle.assess_network(network, cfg, snapshot)
        self.assertTrue(net_assessment["cleanup_eligible"], net_assessment)
        image = Image(
            id="sha256:" + "d" * 64,
            tags=["example:test"],
            created=iso(now - timedelta(hours=25)),
            size_bytes=100,
            labels=dict(labels),
            age_hours=25.0,
        )
        image_assessment = lifecycle.assess_image(image, cfg, snapshot)
        self.assertTrue(image_assessment["cleanup_eligible"], image_assessment)
        volume = self._volume("named-data", labels=dict(labels))
        vol_assessment = lifecycle.assess_volume(volume, cfg, snapshot)
        self.assertFalse(vol_assessment["disposable"], vol_assessment)
        self.assertFalse(vol_assessment["cleanup_eligible"], vol_assessment)
        self.assertIn(
            "unreferenced volume is not classified as disposable",
            " ".join(vol_assessment["protected_reasons"]),
        )
        # Named volume wrapper provenance protects a container mounting it.
        mount_container = self._container(
            labels=labels,
            mounts=[
                {
                    "Type": "volume",
                    "Name": "named-data",
                    "Destination": "/data",
                }
            ],
        )
        mounted = lifecycle.assess_container(
            mount_container,
            cfg,
            snapshot,
            volumes_by_name={"named-data": volume},
        )
        self.assertFalse(mounted["cleanup_eligible"], mounted)
        self.assertIn(
            "mounts unclassified named volume",
            " ".join(mounted["protected_reasons"]),
        )
        # Anonymous volume attached to a wrapper-disposable container can be
        # reclaimed after the container, but not before it is unreferenced.
        anon = self._volume("anon", anonymous=True, attached=[mount_container.id])
        anon_assessment = lifecycle.assess_volume(
            anon,
            cfg,
            snapshot,
            container_assessments={container.id: assessment},
        )
        self.assertFalse(anon_assessment["cleanup_eligible"], anon_assessment)
        self.assertTrue(
            anon_assessment["pending_after_container_removal"], anon_assessment
        )
        # Shared-host mode never infers disposability from wrapper provenance.
        shared = copy.deepcopy(cfg)
        shared["host_mode"] = "shared"
        shared_assessment = lifecycle.assess_container(container, shared, snapshot)
        self.assertFalse(shared_assessment["cleanup_eligible"])
        self.assertNotEqual(shared_assessment["disposable"], True)

    def test_wrapper_attribution_blocks_missing_task_unverified_state_and_conflicts(
        self,
    ):
        cfg = self.dcfg(["abandoned-containers"])
        labels = {
            "io.t3code.task-id": "task-wrap",
            "io.t3code.provenance": "cli-wrapper",
        }
        container = self._container(labels=labels)
        missing = self.make_snapshot(self.completed_thread("other"))
        assessment = lifecycle.assess_container(container, cfg, missing)
        self.assertFalse(assessment["cleanup_eligible"])
        self.assertIn(
            "associated task is not present in verified T3 state",
            " ".join(assessment["protected_reasons"]),
        )
        unverified = T3Snapshot(available=False, complete=False, warnings=["missing"])
        assessment = lifecycle.assess_container(container, cfg, unverified)
        self.assertFalse(assessment["cleanup_eligible"])
        self.assertIn(
            "task association unverified",
            " ".join(assessment["protected_reasons"]),
        )
        conflict = self._container(
            labels=labels,
            ownership=Ownership(
                owned=True,
                source="labels",
                task_id="different-task",
                role="test",
                disposable=True,
                reason="verified ownership labels",
            ),
        )
        snapshot = self.make_snapshot(self.completed_thread("task-wrap"))
        assessment = lifecycle.assess_container(conflict, cfg, snapshot)
        self.assertFalse(assessment["cleanup_eligible"])
        self.assertIn(
            "task-id label disagrees with ownership record",
            " ".join(assessment["protected_reasons"]),
        )
        malformed = self._container(
            labels={
                "io.t3code.task-id": "task-wrap",
                "io.t3code.provenance": "mystery-source",
            }
        )
        assessment = lifecycle.assess_container(malformed, cfg, snapshot)
        self.assertFalse(assessment["cleanup_eligible"])
        self.assertIn(
            "unrecognized io.t3code.provenance label",
            " ".join(assessment["protected_reasons"]),
        )
        protected = self._container(
            labels={
                **labels,
                "io.t3code.disposable": "false",
                "io.t3code.role": "keep",
            }
        )
        assessment = lifecycle.assess_container(protected, cfg, snapshot)
        self.assertFalse(assessment["cleanup_eligible"])
        reasons = " ".join(assessment["protected_reasons"])
        self.assertIn("protected resource role", reasons)
        self.assertIn("not marked disposable", reasons)
        self.assertTrue(assessment["protected_reason_categories"])

    def test_fresh_image_last_tag_time_resets_inherited_base_created_age(self):
        cfg = self.dcfg(["unused-images"])
        snapshot = self.make_snapshot(self.completed_thread("task-image"))
        now = utcnow()
        image = Image(
            id="sha256:" + "9" * 64,
            tags=["task-image:1"],
            created=iso(now - timedelta(days=30)),
            last_tag_time=iso(now),
            size_bytes=100,
            labels={
                "io.t3code.task-id": "task-image",
                "io.t3code.provenance": "cli-wrapper",
            },
            age_hours=30 * 24.0,
        )
        assessment = lifecycle.assess_image(image, cfg, snapshot)
        self.assertFalse(assessment["cleanup_eligible"], assessment)
        self.assertEqual(
            assessment["last_activity_source"], "docker_image_last_tag_time"
        )
        self.assertIn(
            "below 24.0h disposable retention",
            " ".join(assessment["protected_reasons"]),
        )

    def test_explicit_volume_protection_always_wins_for_anonymous_volumes(self):
        cfg = self.dcfg(["abandoned-containers", "disposable-volumes"])
        snapshot = self.make_snapshot(self.completed_thread("task-test"))
        container = self._container(
            labels=self.discard_labels("task-test"),
            mounts=[
                {
                    "Type": "volume",
                    "Name": "anon-protected",
                    "Destination": "/data",
                }
            ],
        )
        for volume, expected in (
            (
                self._volume(
                    "anon-protected",
                    labels={"io.t3code.role": "keep"},
                    anonymous=True,
                    attached=[container.id],
                ),
                "mounts protected volume",
            ),
            (
                self._volume(
                    "anon-protected",
                    labels={"io.t3code.pinned": "true"},
                    anonymous=True,
                    attached=[container.id],
                ),
                "mounts protected volume",
            ),
            (
                self._volume(
                    "anon-protected",
                    anonymous=True,
                    attached=[container.id],
                    labels={"com.docker.volume.anonymous": ""},
                ),
                None,
            ),
        ):
            assessment = lifecycle.assess_container(
                container,
                cfg,
                snapshot,
                volumes_by_name={"anon-protected": volume},
            )
            if expected is None:
                self.assertTrue(assessment["cleanup_eligible"], assessment)
                self.assertTrue(assessment["verified_disposable"], assessment)
            else:
                self.assertFalse(assessment["cleanup_eligible"], assessment)
                self.assertIn(expected, " ".join(assessment["protected_reasons"]))
                self.assertFalse(assessment["verified_disposable"])
                self.assertIn(
                    "explicit_protection",
                    assessment["protected_reason_categories"],
                )

    def test_structured_reason_categories_cover_container_volume_network_image(self):
        cfg = self.dcfg(["abandoned-containers"])
        active = self.make_snapshot(self.active_thread("task-live"))
        container = self._container(labels=self.discard_labels("task-live"))
        assessment = lifecycle.assess_container(container, cfg, active)
        self.assertFalse(assessment["cleanup_eligible"])
        self.assertIn("task_activity", assessment["protected_reason_categories"])
        volume = self._volume("persistent-db", labels={"io.t3code.role": "database"})
        vol = lifecycle.assess_volume(volume, cfg, active)
        self.assertIn("explicit_protection", vol["protected_reason_categories"])
        now = utcnow()
        network = Network(
            id="e" * 64,
            name="bridge2",
            driver="bridge",
            created=iso(now - timedelta(hours=4)),
            labels={},
            attached=[],
        )
        net = lifecycle.assess_network(network, cfg, active)
        self.assertIn("explicit_protection", net["protected_reason_categories"])
        image = Image(
            id="sha256:" + "f" * 64,
            tags=["example:test"],
            created=iso(now - timedelta(hours=25)),
            size_bytes=100,
            labels={},
            age_hours=25.0,
            container_references=["container-1"],
        )
        img = lifecycle.assess_image(image, cfg, active)
        self.assertIn("reference", img["protected_reason_categories"])
        self.assertIn("explicit_protection", img["protected_reason_categories"])

    def test_wrapper_named_volume_can_only_be_reclaimed_after_explicit_disposable_role(
        self,
    ):
        cfg = self.dcfg(["disposable-volumes"])
        snapshot = self.make_snapshot(self.completed_thread("task-wrap"))
        explicit = self._volume(
            "test-volume",
            labels={
                "io.t3code.task-id": "task-wrap",
                "io.t3code.provenance": "cli-wrapper",
                "io.t3code.disposable": "true",
                "io.t3code.role": "test",
            },
        )
        assessment = lifecycle.assess_volume(explicit, cfg, snapshot)
        self.assertTrue(assessment["cleanup_eligible"], assessment)
        bare = self._volume(
            "bare-volume",
            labels={
                "io.t3code.task-id": "task-wrap",
                "io.t3code.provenance": "cli-wrapper",
            },
        )
        bare_assessment = lifecycle.assess_volume(bare, cfg, snapshot)
        self.assertFalse(bare_assessment["cleanup_eligible"], bare_assessment)
        # Referenced volumes are protected until the container is gone.
        attached = self._volume(
            "test-volume",
            labels=explicit.labels,
            attached=["a" * 64],
        )
        container = self._container(
            id="a" * 64, labels=self.discard_labels("task-wrap")
        )
        attached_assessment = lifecycle.assess_volume(
            attached,
            cfg,
            snapshot,
            container_assessments={
                container.id: lifecycle.assess_container(container, cfg, snapshot)
            },
        )
        self.assertFalse(attached_assessment["cleanup_eligible"])
        self.assertTrue(attached_assessment["pending_after_container_removal"])


class ConcurrencyRaceTests(_DedicatedHelpers, BaseCase):
    def _sequence_loader(self, snapshots):
        remaining = list(snapshots)

        def load():
            if len(remaining) > 1:
                return remaining.pop(0)
            return remaining[0]

        return load

    def test_resume_after_final_authorization_before_shutdown_prevents_stop(self):
        cfg = self.dcfg(["abandoned-containers"])
        completed = self.make_snapshot(self.completed_thread("task-race"))
        active = self.make_snapshot(self.active_thread("task-race"))
        self.runner.add_container(
            "a1" * 32,
            "running-race",
            running=True,
            started_at=iso(utcnow() - timedelta(hours=2)),
            labels=self.discard_labels("task-race"),
        )
        ctx = self.context_with_loader(
            cfg, completed, self._sequence_loader([completed, active])
        )
        report = self.cleanup_with(cfg, ctx=ctx)
        self.assertFalse(
            any(call[:2] == ["docker", "stop"] for call in self.runner.calls)
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("status") == "protected"
                and any(
                    "task protection" in reason for reason in action.get("reasons", [])
                )
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_resume_between_graceful_shutdown_and_removal_preserves_container(self):
        cfg = self.dcfg(["abandoned-containers"])
        completed = self.make_snapshot(self.completed_thread("task-race"))
        active = self.make_snapshot(self.active_thread("task-race"))
        identity = "a2" * 32
        self.runner.add_container(
            identity,
            "running-race",
            running=True,
            started_at=iso(utcnow() - timedelta(hours=2)),
            labels=self.discard_labels("task-race"),
        )
        ctx = self.context_with_loader(
            cfg, completed, self._sequence_loader([completed, completed, active])
        )
        report = self.cleanup_with(cfg, ctx=ctx)
        stops = [call for call in self.runner.calls if call[:2] == ["docker", "stop"]]
        removals = [call for call in self.runner.calls if call[:2] == ["docker", "rm"]]
        self.assertEqual(len(stops), 1, report)
        self.assertFalse(removals, report)
        self.assertTrue(
            any(call.get("Id") == identity for call in self.runner.containers)
        )
        self.assertTrue(
            any(
                action.get("status") == "protected"
                and any(
                    "task protection" in reason for reason in action.get("reasons", [])
                )
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_resume_after_container_removal_blocks_volume_cleanup(self):
        cfg = self.dcfg(["abandoned-containers", "disposable-volumes"])
        completed = self.make_snapshot(self.completed_thread("task-race"))
        active = self.make_snapshot(self.active_thread("task-race"))
        self.runner.add_volume("test-volume", labels=self.discard_labels("task-race"))
        self.runner.add_container(
            "a3" * 32,
            "test-db",
            labels=self.discard_labels("task-race"),
            mounts=[
                {
                    "Type": "volume",
                    "Name": "test-volume",
                    "Destination": "/data",
                }
            ],
        )
        ctx = self.context_with_loader(
            cfg, completed, self._sequence_loader([completed, completed, active])
        )
        report = self.cleanup_with(cfg, ctx=ctx)
        self.assertIn(["docker", "rm", "a3" * 32], self.runner.calls)
        self.assertFalse(
            any(call[:3] == ["docker", "volume", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(item.get("Name") == "test-volume" for item in self.runner.volumes)
        )
        self.assertTrue(
            any(
                "concurrent task resume was detected" in warning
                for warning in report["warnings"]
            ),
            report["warnings"],
        )
        self.assertTrue(
            any(
                action.get("kind") == "volume" and action.get("status") == "skipped"
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_idle_host_becoming_active_during_reconciliation_blocks_actions(self):
        cfg = self.dcfg(["abandoned-containers", "unused-networks"])
        idle = self.make_snapshot(self.completed_thread("task-idle"))
        active = self.make_snapshot(
            self.completed_thread("task-idle"),
            self.active_thread("task-new"),
        )
        self.runner.add_container(
            "a4" * 32, "orphan", labels={"io.t3code.role": "test"}
        )
        self.runner.add_network("a5" * 32, "orphan-net", age_hours=3)
        # Final authorization before removal sees active work: no mutation.
        ctx = self.context_with_loader(cfg, idle, self._sequence_loader([idle, active]))
        report = self.cleanup_with(cfg, ctx=ctx)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertFalse(
            any(call[:3] == ["docker", "network", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "no longer idle" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            ),
            report["skipped"],
        )
        # Activity appearing immediately after the first removal blocks the
        # remaining planned Docker action.
        self.runner.calls.clear()
        ctx = self.context_with_loader(
            cfg, idle, self._sequence_loader([idle, idle, active])
        )
        report = self.cleanup_with(cfg, ctx=ctx)
        self.assertIn(["docker", "rm", "a4" * 32], self.runner.calls)
        self.assertFalse(
            any(call[:3] == ["docker", "network", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "host became active during idle-host reconciliation" in warning
                for warning in report["warnings"]
            ),
            report["warnings"],
        )

    def test_concurrency_model_is_reported_in_status_audit_and_reports(self):
        cfg = self.dcfg(["abandoned-containers"])
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        report = self.cleanup_with(cfg, snapshot=snapshot, dry_run=True)
        for payload in (report,):
            self.assertIn("concurrency", payload)
            self.assertIn("bounded_guarantees", payload["concurrency"])
            self.assertIn("limitations", payload["concurrency"])
            self.assertIn("attribution", payload)
        status = engine.status_report(cfg, self.runner)
        self.assertIn("concurrency", status)
        audit = engine.audit_report(cfg, self.runner)
        self.assertIn("concurrency", audit)
        self.assertIn("attribution", audit)
        resources = engine.resources_report(cfg, self.runner)
        self.assertIn("concurrency", resources)
        self.assertIn("attribution", resources)


class ProvenanceTests(BaseCase):
    def test_direct_environment_and_safe_task_ids(self):
        self.assertEqual(
            provenance.resolve_task_id(
                {"T3CODE_THREAD_ID": "task-1"}, state_db=self.tmp / "missing.db"
            )[0],
            "task-1",
        )
        for bad in ("", "  ", "bad\nid", "x" * 257):
            task, source, reason = provenance.resolve_task_id(
                {"T3CODE_THREAD_ID": bad}, state_db=self.tmp / "missing.db"
            )
            self.assertIsNone(task)
            self.assertIsNone(source)
            self.assertTrue(reason)

    def test_opencode_session_mapping_is_unique_read_only_and_fails_closed(self):
        db = self.t3_db_path()
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads "
                "(thread_id, project_id, updated_at, archived_at, deleted_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("task-1", "proj", iso(utcnow()), None, None, "{}"),
            )
            payload = json.dumps({"nativeThreadRef": {"nativeId": "opencode-1"}})
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads "
                "(provider_thread_id, thread_id, status, payload_json) "
                "VALUES (?, ?, ?, ?)",
                ("provider-1", "task-1", "idle", payload),
            )
            conn.commit()
        finally:
            conn.close()
        task, source, reason = provenance.resolve_task_id(
            {"OPENCODE_SESSION_ID": "opencode-1"}, state_db=db
        )
        self.assertEqual(task, "task-1")
        self.assertIn("OPENCODE_SESSION_ID", source)
        self.assertIn("read-only", reason)
        # Unknown session maps to zero tasks and is not attributed.
        task, _source, reason = provenance.resolve_task_id(
            {"OPENCODE_SESSION_ID": "unknown-session"}, state_db=db
        )
        self.assertIsNone(task)
        self.assertIn("0 T3 tasks", reason)
        # Ambiguous mapping to two tasks fails closed.
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads "
                "(thread_id, project_id, updated_at, archived_at, deleted_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("task-2", "proj", iso(utcnow()), None, None, "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads "
                "(provider_thread_id, thread_id, status, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    "provider-2",
                    "task-2",
                    "idle",
                    json.dumps({"nativeThreadRef": {"nativeId": "opencode-1"}}),
                ),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_threads "
                "SET payload_json = ? WHERE provider_thread_id = ?",
                ("not-json opencode-1", "provider-2"),
            )
            conn.commit()
        finally:
            conn.close()
        task, _source, reason = provenance.resolve_task_id(
            {"OPENCODE_SESSION_ID": "opencode-1"}, state_db=db
        )
        self.assertIsNone(task)
        self.assertIn("malformed", reason)
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_threads "
                "SET payload_json = ? WHERE provider_thread_id = ?",
                (
                    json.dumps({"nativeThreadRef": {"nativeId": "opencode-1"}}),
                    "provider-2",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        # task-1 and task-2 share the session.
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads "
                "(thread_id, project_id, updated_at, archived_at, deleted_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("task-3", "proj", iso(utcnow()), None, None, "{}"),
            )
            conn.commit()
        finally:
            conn.close()
        ambiguous = self.tmp / "ambiguous.sqlite"
        shutil.copy2(db, ambiguous)
        conn = sqlite3.connect(ambiguous)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads "
                "(provider_thread_id, thread_id, status, payload_json) "
                "VALUES (?, ?, ?, ?)",
                (
                    "provider-3",
                    "task-3",
                    "idle",
                    json.dumps({"nativeThreadRef": {"nativeId": "opencode-1"}}),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        task, _source, reason = provenance.resolve_task_id(
            {"OPENCODE_SESSION_ID": "opencode-1"}, state_db=ambiguous
        )
        self.assertIsNone(task)
        self.assertIn("3 T3 tasks", reason)
        task, _source, reason = provenance.resolve_task_id(
            {"OPENCODE_SESSION_ID": "opencode-1"}, state_db=self.tmp / "missing.db"
        )
        self.assertIsNone(task)
        self.assertIn("not found", reason)

    def t3_db_path(self):
        return self.tmp / "t3" / "userdata" / "statev2.sqlite"

    def test_label_validation_and_docker_command_parsing(self):
        self.assertEqual(
            provenance.labels_for_task("io.t3code", "cli-wrapper", "task-1"),
            {
                "io.t3code.provenance": "cli-wrapper",
                "io.t3code.task-id": "task-1",
            },
        )
        with self.assertRaises(MaintenanceError):
            provenance.labels_for_task("io.t3code", "invalid", "task-1")
        env = {"T3CODE_THREAD_ID": "task-1", "PATH": "/usr/bin:/bin"}
        plan = provenance.build_wrapped_command(
            [
                "--context",
                "remote",
                "run",
                "--name",
                "pg",
                "postgres:16",
            ],
            env=env,
            real_docker="/usr/bin/docker",
        )
        self.assertEqual(
            plan["command"][:5],
            ["/usr/bin/docker", "--context", "remote", "run", "--label"],
        )
        self.assertIn("io.t3code.task-id=task-1", plan["command"])
        self.assertIn("io.t3code.provenance=cli-wrapper", plan["command"])
        self.assertEqual(
            plan["attribution"],
            {
                "io.t3code.provenance": "cli-wrapper",
                "io.t3code.task-id": "task-1",
            },
        )
        # container run, network/volume create, build/image build/buildx.
        for argv in (
            ["container", "run", "img"],
            ["container", "create", "img"],
            ["network", "create", "net"],
            ["volume", "create", "vol"],
            ["build", "."],
            ["image", "build", "."],
            ["buildx", "build", "."],
        ):
            wrapped = provenance.build_wrapped_command(
                argv, env=env, real_docker="/usr/bin/docker"
            )
            self.assertIsNotNone(wrapped["attribution"], argv)
            self.assertIn("io.t3code.provenance=cli-wrapper", wrapped["command"])
        # Commands that do not create resources are passed through unchanged.
        passthrough = provenance.build_wrapped_command(
            ["ps", "-a"], env=env, real_docker="/usr/bin/docker"
        )
        self.assertEqual(passthrough["command"], ["/usr/bin/docker", "ps", "-a"])
        self.assertIsNone(passthrough["attribution"])
        # Reservation of explicit labels and conflict refusal.
        explicit = provenance.build_wrapped_command(
            [
                "run",
                "--label",
                "io.t3code.task-id=task-1",
                "--label",
                "io.t3code.provenance=cli-wrapper",
                "img",
            ],
            env=env,
            real_docker="/usr/bin/docker",
        )
        self.assertEqual(explicit["command"].count("io.t3code.task-id=task-1"), 1)
        with self.assertRaises(MaintenanceError):
            provenance.build_wrapped_command(
                ["run", "--label", "io.t3code.task-id=other", "img"],
                env=env,
                real_docker="/usr/bin/docker",
            )
        with self.assertRaises(MaintenanceError):
            provenance.build_wrapped_command(
                ["run", "--label", "io.t3code.provenance=bogus", "img"],
                env=env,
                real_docker="/usr/bin/docker",
            )
        with self.assertRaises(MaintenanceError):
            provenance.build_wrapped_command(
                ["run", "--label", "io.t3code.provenance=compose-wrapper", "img"],
                env=env,
                real_docker="/usr/bin/docker",
            )

    def test_unresolved_task_passes_original_command_without_attribution(self):
        env = {"PATH": "/usr/bin:/bin"}
        raw = provenance.build_wrapped_command(
            ["run", "--name", "pg", "postgres:16"],
            env=env,
            real_docker="/usr/bin/docker",
        )
        self.assertEqual(
            raw["command"], ["/usr/bin/docker", "run", "--name", "pg", "postgres:16"]
        )
        self.assertIsNone(raw["attribution"])
        self.assertIsNone(raw["task_id"])
        compose = provenance.build_wrapped_command(
            ["compose", "up", "-d"], env=env, real_docker="/usr/bin/docker"
        )
        self.assertEqual(compose["command"], ["/usr/bin/docker", "compose", "up", "-d"])
        self.assertEqual(compose["argv"], ["compose", "up", "-d"])
        self.assertIsNone(compose["attribution"])
        self.assertEqual(compose["cleanup_paths"], [])

    def test_raw_docker_precreates_missing_named_volumes_without_relabeling(self):
        env = {"T3CODE_THREAD_ID": "task-1"}
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if "inspect" in command:
                return proc(command, 1, "", "No such volume")
            return proc(command, 0, command[-1])

        with mock.patch.object(provenance.subprocess, "run", side_effect=fake_run):
            plan = provenance.build_wrapped_command(
                [
                    "--context",
                    "ctx",
                    "run",
                    "--label",
                    "io.t3code.disposable=true",
                    "--label",
                    "io.t3code.role=test",
                    "--volume",
                    "pgdata:/var/lib/postgresql/data",
                    "--mount",
                    "type=volume,source=rediscache,target=/data",
                    "postgres:16",
                ],
                env=env,
                real_docker="/usr/bin/docker",
            )
        self.assertEqual(
            calls[0],
            ["/usr/bin/docker", "--context", "ctx", "volume", "inspect", "pgdata"],
        )
        self.assertEqual(
            calls[1][:5], ["/usr/bin/docker", "--context", "ctx", "volume", "create"]
        )
        self.assertIn("--label", calls[1])
        self.assertIn("io.t3code.provenance=cli-wrapper", calls[1])
        self.assertIn("io.t3code.task-id=task-1", calls[1])
        self.assertIn("io.t3code.disposable=true", calls[1])
        self.assertIn("io.t3code.role=test", calls[1])
        self.assertEqual(calls[1][-1], "pgdata")
        self.assertEqual(calls[2][-2:], ["inspect", "rediscache"])
        created = [record["volume"] for record in plan["records"]]
        self.assertEqual(created, ["pgdata", "rediscache"])
        self.assertTrue(all(record["created"] for record in plan["records"]))
        # Existing volumes are never relabeled or modified.
        calls.clear()

        def existing_run(command, **kwargs):
            calls.append(command)
            return proc(command, 0, "[]")

        with mock.patch.object(provenance.subprocess, "run", side_effect=existing_run):
            plan = provenance.build_wrapped_command(
                ["run", "--volume", "existing:/data", "postgres:16"],
                env=env,
                real_docker="/usr/bin/docker",
            )
        self.assertEqual(len(calls), 1)
        self.assertIn("inspect", calls[0])
        self.assertTrue(plan["attribution"])

    def test_compose_override_labels_services_and_managed_resources_only(self):
        config_data = {
            "services": {
                "db": {
                    "image": "postgres:16",
                    "labels": {"existing": "kept"},
                },
                "redis": {"image": "redis:7"},
            },
            "volumes": {
                "pgdata": {},
                "external_data": {"external": True},
            },
            "networks": {"default": {}, "external_net": {"external": True}},
        }
        labels = {
            "io.t3code.provenance": "compose-wrapper",
            "io.t3code.task-id": "task-1",
        }
        text = provenance._compose_override_text(
            config_data, labels, prefix="io.t3code"
        )
        self.assertIn('"db":', text)
        self.assertIn('"redis":', text)
        self.assertIn('"pgdata":', text)
        self.assertIn('"default":', text)
        self.assertNotIn('"external_data":', text)
        self.assertNotIn('"external_net":', text)
        self.assertIn('"io.t3code.task-id": "task-1"', text)
        with self.assertRaises(MaintenanceError):
            provenance._compose_override_text(
                {
                    "services": {
                        "db": {"labels": {"io.t3code.task-id": "different-task"}}
                    }
                },
                labels,
                prefix="io.t3code",
            )
        with self.assertRaises(MaintenanceError):
            provenance._compose_override_text(
                {
                    "services": {
                        "db": {"labels": {"io.t3code.provenance": "cli-wrapper"}}
                    }
                },
                labels,
                prefix="io.t3code",
            )
        with self.assertRaises(MaintenanceError):
            provenance._compose_override_text({"services": {}}, labels)

    def test_compose_build_preserves_global_args_and_auto_discovered_files(self):
        project = self.tmp / "compose-project"
        project.mkdir()
        (project / "compose.yaml").write_text(
            "services:\n  db:\n    image: postgres:16\n", encoding="utf-8"
        )
        (project / "compose.override.yaml").write_text(
            "services:\n  db:\n    environment:\n      A: B\n",
            encoding="utf-8",
        )
        previous = os.getcwd()
        os.chdir(project)
        try:

            def fake_run(command, **kwargs):
                self.assertIn("config", command)
                return proc(
                    command,
                    0,
                    json.dumps(
                        {
                            "services": {"db": {"image": "postgres:16"}},
                            "volumes": {"pgdata": {}},
                        }
                    ),
                )

            with mock.patch.object(provenance.subprocess, "run", side_effect=fake_run):
                plan = provenance.build_wrapped_command(
                    [
                        "compose",
                        "--project-directory",
                        str(project),
                        "-p",
                        "proj",
                        "up",
                        "-d",
                    ],
                    env={"T3CODE_THREAD_ID": "task-1"},
                    real_docker="/usr/bin/docker",
                )
            self.assertEqual(len(plan["cleanup_paths"]), 1)
            override = Path(plan["cleanup_paths"][0])
            self.assertTrue(override.exists())
            override_text = override.read_text(encoding="utf-8")
            self.assertIn("io.t3code.task-id", override_text)
            command = plan["command"]
            self.assertIn(str(project / "compose.yaml"), command)
            self.assertIn(str(project / "compose.override.yaml"), command)
            self.assertIn(str(override), command)
            self.assertLess(command.index("--project-directory"), command.index("-p"))
            self.assertIn("-p", command)
            self.assertIn("proj", command)
            self.assertEqual(
                plan["attribution"]["io.t3code.provenance"], "compose-wrapper"
            )
            override.unlink()
        finally:
            os.chdir(previous)
        # Explicit -f is not duplicated and COMPOSE_FILE is honored.
        with mock.patch.object(
            provenance.subprocess,
            "run",
            return_value=proc(
                ["config"],
                0,
                json.dumps({"services": {"db": {"image": "postgres:16"}}}),
            ),
        ):
            explicit = provenance.build_wrapped_command(
                ["compose", "-f", "custom.yml", "up"],
                env={"T3CODE_THREAD_ID": "task-1"},
                real_docker="/usr/bin/docker",
            )
        self.assertEqual(explicit["command"].count("custom.yml"), 1)
        self.assertTrue(Path(explicit["cleanup_paths"][0]).exists())
        for path in explicit["cleanup_paths"]:
            Path(path).unlink()
        files = provenance._discover_compose_files(
            {"COMPOSE_FILE": "a.yml" + os.pathsep + "b.yml"}, []
        )
        self.assertEqual(files, ["a.yml", "b.yml"])

    def test_compose_inspection_failures_fail_closed_without_mutation(self):
        for result in (
            proc(["config"], 1, "", "bad compose file"),
            proc(["config"], 0, "not-json"),
            proc(["config"], 0, "[]"),
        ):
            with mock.patch.object(provenance.subprocess, "run", return_value=result):
                with self.assertRaises(MaintenanceError):
                    provenance.build_wrapped_command(
                        ["compose", "up"],
                        env={"T3CODE_THREAD_ID": "task-1"},
                        real_docker="/usr/bin/docker",
                    )
        with mock.patch.object(
            provenance.subprocess,
            "run",
            side_effect=OSError("exec failed"),
        ):
            with self.assertRaises(MaintenanceError):
                provenance.build_wrapped_command(
                    ["compose", "up"],
                    env={"T3CODE_THREAD_ID": "task-1"},
                    real_docker="/usr/bin/docker",
                )

    def test_real_docker_locator_rejects_wrappers_and_honors_override(self):
        bin_dir = self.tmp / "docker-bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "docker"
        wrapper.write_text("#!/bin/sh\n# " + provenance.WRAPPER_MARKER + "\n")
        wrapper.chmod(0o755)
        real = self.tmp / "real-docker"
        real.write_text("#!/bin/sh\nexit 0\n")
        real.chmod(0o755)
        with self.assertRaises(MaintenanceError):
            provenance.find_real_docker(
                {"T3_MAINT_REAL_DOCKER": str(wrapper), "PATH": str(bin_dir)}
            )
        self.assertEqual(
            provenance.find_real_docker(
                {"T3_MAINT_REAL_DOCKER": str(real), "PATH": str(bin_dir)}
            ),
            str(real),
        )
        # A PATH that only contains a wrapper does not select it; fallback
        # search may find a system docker, but never the wrapper.
        found = provenance.find_real_docker(
            {"PATH": str(bin_dir), "T3_MAINT_REAL_DOCKER": str(real)}
        )
        self.assertNotEqual(found, str(wrapper))
        with mock.patch.object(provenance, "_is_wrapper_path", return_value=False):
            found = provenance.find_real_docker(
                {"PATH": str(bin_dir)}, exclude_dir=bin_dir
            )
        self.assertNotEqual(found, str(wrapper))

    def test_run_wrapped_forwards_environment_waits_and_cleans_temp_files(self):
        temp_file = self.tmp / "override.yml"
        temp_file.write_text("x", encoding="utf-8")
        plan = {
            "command": ["/usr/bin/docker", "version"],
            "cleanup_paths": [str(temp_file)],
        }
        child = mock.Mock()
        child.wait.return_value = 7
        child.poll.return_value = None
        env = {"T3CODE_THREAD_ID": "task-1"}
        with (
            mock.patch.object(provenance, "build_wrapped_command", return_value=plan),
            mock.patch.object(
                provenance.subprocess, "Popen", return_value=child
            ) as popen,
        ):
            code = provenance.run_wrapped(
                ["version"], env=env, real_docker="/usr/bin/docker"
            )
        self.assertEqual(code, 7)
        self.assertEqual(popen.call_args[0][0], plan["command"])
        self.assertEqual(popen.call_args[1]["env"], env)
        self.assertFalse(temp_file.exists())
        with mock.patch.object(
            provenance,
            "build_wrapped_command",
            side_effect=MaintenanceError("bad labels"),
        ):
            self.assertEqual(provenance.run_wrapped(["run", "img"]), 2)
        with (
            mock.patch.object(
                provenance,
                "build_wrapped_command",
                return_value={"command": ["/missing"], "cleanup_paths": []},
            ),
            mock.patch.object(
                provenance.subprocess, "Popen", side_effect=OSError("no exe")
            ),
        ):
            self.assertEqual(provenance.run_wrapped(["version"]), 127)

    def test_event_ledger_sanitizes_locked_validates_and_refuses_corruption(self):
        ledger = self.state / "events.json"
        lines = [
            json.dumps(
                {
                    "Type": "container",
                    "status": "start",
                    "id": "container-1",
                    "Actor": {
                        "ID": "container-1",
                        "Attributes": {
                            "name": "/pg-test",
                            "io.t3code.task-id": "task-1",
                            "io.t3code.provenance": "cli-wrapper",
                            "secret.env": "do-not-store",
                        },
                    },
                    "time": 1700000000,
                }
            ),
            json.dumps(
                {
                    "Type": "container",
                    "status": "start",
                    "Actor": {
                        "ID": "container-2",
                        "Attributes": {"name": "unlabelled"},
                    },
                }
            ),
            "not json",
        ]
        result = provenance.ingest_docker_events(lines, path=ledger)
        self.assertEqual(result["ingested"], 1)
        self.assertEqual(result["skipped"], 2)
        stored = json.loads(ledger.read_text(encoding="utf-8"))
        record = stored["records"]["container:container-1"]
        self.assertEqual(record["task_id"], "task-1")
        self.assertEqual(record["name"], "pg-test")
        self.assertNotIn("secret.env", record["labels"])
        self.assertEqual(record["labels"]["io.t3code.provenance"], "cli-wrapper")
        self.assertEqual(record["history"][-1]["action"], "start")
        self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)
        # History is capped at 20 entries and repeated ingestion is locked.
        more = [lines[0]] * 25
        provenance.ingest_docker_events(more, path=ledger)
        stored = json.loads(ledger.read_text(encoding="utf-8"))
        self.assertLessEqual(
            len(stored["records"]["container:container-1"]["history"]), 20
        )
        # Corrupt ledger fails closed and is not overwritten.
        corrupt = self.state / "corrupt-events.json"
        corrupt.write_text("{broken", encoding="utf-8")
        with self.assertRaises(MaintenanceError):
            provenance.ingest_docker_events([lines[0]], path=corrupt)
        self.assertEqual(corrupt.read_text(encoding="utf-8"), "{broken")
        # Symlinked ledger is refused.
        target = self.state / "real-events.json"
        target.write_text(json.dumps({"schema": 1, "records": {}}), encoding="utf-8")
        link = self.state / "link-events.json"
        link.symlink_to(target)
        with self.assertRaises(MaintenanceError):
            provenance.ingest_docker_events([lines[0]], path=link)
        # parse_docker_event_line rejects non-objects and unknown kinds.
        self.assertIsNone(provenance.parse_docker_event_line("[]"))
        self.assertIsNone(
            provenance.parse_docker_event_line(
                json.dumps({"Type": "daemon", "status": "x", "Actor": {"ID": "1"}})
            )
        )

    def test_wrapper_generation_status_and_path_precedence(self):
        prefix = "io.t3code"
        scripts = provenance.wrapper_scripts(prefix, self.base)
        self.assertEqual(set(scripts), {"docker", "docker-compose"})
        for name, text in scripts.items():
            self.assertIn(provenance.WRAPPER_MARKER, text)
            self.assertIn("T3-MAINT-DOCKER-WRAPPER", text)
            self.assertIn(prefix, text)
            self.assertIn("run_wrapped", text)
            self.assertIn(str(self.base.resolve()), text)
        paths = provenance.wrapper_paths(prefix, self.base)
        self.assertFalse(paths["path_modified"])
        self.assertEqual(paths["directory"], str(self.base / "agent-bin"))
        agent_bin = self.base / "agent-bin"
        agent_bin.mkdir()
        for name, text in scripts.items():
            target = agent_bin / name
            target.write_text(text, encoding="utf-8")
            target.chmod(0o755)
        summary = provenance.provenance_summary(prefix)
        self.assertTrue(summary["wrappers"]["files"]["docker"]["exists"])
        self.assertTrue(summary["wrappers"]["files"]["docker"]["marker"])
        self.assertTrue(summary["wrappers"]["files"]["docker"]["executable"])
        self.assertTrue(summary["wrappers"]["files"]["docker_compose"]["marker"])
        self.assertIn("manual_adoption", summary)
        self.assertIn("t3-maintenance adopt", summary["manual_adoption"])
        # PATH precedence reports the wrapper as active only when it is first.
        real_bin = self.tmp / "real-bin"
        real_bin.mkdir()
        real_docker = real_bin / "docker"
        real_docker.write_text("#!/bin/sh\nexit 0\n")
        real_docker.chmod(0o755)
        with mock.patch.dict(
            os.environ,
            {
                "PATH": str(agent_bin) + os.pathsep + str(real_bin),
                "T3_MAINT_REAL_DOCKER": str(real_docker),
            },
        ):
            summary = provenance.provenance_summary(prefix)
        self.assertTrue(summary["wrappers"]["path"]["active"])
        self.assertEqual(summary["wrappers"]["path"]["wrapper_path_position"], 0)
        with mock.patch.dict(
            os.environ,
            {
                "PATH": str(real_bin) + os.pathsep + str(agent_bin),
                "T3_MAINT_REAL_DOCKER": str(real_docker),
            },
        ):
            summary = provenance.provenance_summary(prefix)
        self.assertFalse(summary["wrappers"]["path"]["active"])
        # Corrupt/symlinked event ledger is reported read-only, not raised.
        ledger = provenance.events_path()
        ledger.write_text("{bad", encoding="utf-8")
        summary = provenance.provenance_summary(prefix)
        self.assertIn("json", summary["event_ledger"]["error"].lower())
        ledger.unlink()
        ledger.symlink_to(self.tmp / "missing-target")
        summary = provenance.provenance_summary(prefix)
        self.assertIn("symlinked", summary["event_ledger"]["error"])

    def test_attribution_cli_command_returns_summary(self):
        cfg = self.write_config()
        (self.base / "config.json").write_text(json.dumps(cfg))
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        result = subprocess.run(
            [sys.executable, str(ROOT / "t3-maintenance.py"), "attribution"],
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("primary_mechanism", payload)
        self.assertIn("wrappers", payload)
        self.assertIn("manual_adoption", payload)


class InstallerWrapperSafetyTests(BaseCase):
    def source(self):
        source = self.tmp / "checkout"
        source.mkdir()
        for name in (
            "install.sh",
            "uninstall.sh",
            "rollback.sh",
            "installer.py",
            "t3-maintenance.py",
            "README.md",
            "LICENSE",
            "config.example.json",
        ):
            shutil.copy2(ROOT / name, source / name)
        shutil.copytree(ROOT / "t3maintenance", source / "t3maintenance", symlinks=True)
        return source

    def run_script(self, source, script, *args):
        env = os.environ.copy()
        env.update(
            {
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_BIN": str(self.bin),
                "T3_MAINT_SYSTEMD_DIR": str(self.systemd),
                "T3_MAINT_SYSTEMCTL": str(self.systemctl),
                "T3_FAKE_SYSTEMCTL_STATE": str(self.systemctl_state),
                "T3_MAINT_ALLOW_NONROOT": "1",
                "T3_MAINT_PYTHON": sys.executable,
                "T3_FAKE_DOCKER": "/bin/true",
            }
        )
        return subprocess.run(
            ["bash", str(source / script), *args],
            text=True,
            capture_output=True,
            env=env,
        )

    def test_install_refuses_nonmanaged_wrapper_and_preserves_other_files(self):
        source = self.source()
        agent_bin = self.base / "agent-bin"
        agent_bin.mkdir(parents=True)
        user_docker = agent_bin / "docker"
        user_docker.write_text("#!/bin/sh\necho user\n", encoding="utf-8")
        blocked = self.run_script(source, "install.sh")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("refusing to overwrite unrecognized file", blocked.stderr)
        self.assertEqual(
            user_docker.read_text(encoding="utf-8"), "#!/bin/sh\necho user\n"
        )
        user_docker.unlink()
        unrelated = agent_bin / "tool"
        unrelated.write_text("keep", encoding="utf-8")
        installed = self.run_script(source, "install.sh")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        for name in ("docker", "docker-compose"):
            wrapper = agent_bin / name
            self.assertTrue(wrapper.exists(), name)
            self.assertEqual(wrapper.stat().st_mode & 0o777, 0o755)
            self.assertIn(
                provenance.WRAPPER_MARKER, wrapper.read_text(encoding="utf-8")
            )
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep")
        uninstalled = self.run_script(source, "uninstall.sh")
        self.assertEqual(uninstalled.returncode, 0, uninstalled.stderr)
        self.assertFalse((agent_bin / "docker").exists())
        self.assertFalse((agent_bin / "docker-compose").exists())
        self.assertTrue(unrelated.exists())

    def test_symlinked_agent_bin_refused_without_touching_target(self):
        source = self.source()
        target = self.tmp / "somewhere"
        target.mkdir()
        (self.base / "agent-bin").symlink_to(target)
        result = self.run_script(source, "install.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((target / "docker").exists())


if __name__ == "__main__":
    unittest.main()
