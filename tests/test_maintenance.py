import copy
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "t3-maintenance.py"
spec = importlib.util.spec_from_file_location("t3_maintenance", MODULE_PATH)
t3m = importlib.util.module_from_spec(spec)
sys.modules["t3_maintenance"] = t3m
spec.loader.exec_module(t3m)


def proc(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(args, rc, out, err)


class FakeRunner:
    def __init__(self, base):
        self.base = Path(base)
        self.calls = []
        self.docker_ok = True
        self.npm_ok = True
        self.uv_ok = True
        self.df_percent = 50
        self.ps_output = ""
        self.du_size = 100
        self.npm_cache = self.base / "npm-cache"
        self.uv_cache = self.base / "uv-cache"
        self.ps_ok = True

    def __call__(self, args, timeout=60):
        args = list(args)
        self.calls.append(args)
        if args[:3] == ["docker", "system", "df"]:
            if not self.docker_ok:
                return proc(args, 1, "", "docker daemon unavailable")
            rows = [
                {"Type": "Images", "TotalCount": "2", "Size": "1GB", "Reclaimable": "500MB"},
                {"Type": "Containers", "TotalCount": "0", "Size": "0B", "Reclaimable": "0B"},
                {"Type": "Local Volumes", "TotalCount": "0", "Size": "0B", "Reclaimable": "0B"},
                {"Type": "Build Cache", "TotalCount": "3", "Size": "2GB", "Reclaimable": "2GB"},
            ]
            return proc(args, 0, "\n".join(json.dumps(row) for row in rows))
        if args[:3] == ["npm", "config", "get"]:
            if not self.npm_ok:
                return proc(args, 1, "", "npm unavailable")
            return proc(args, 0, str(self.npm_cache) + "\n")
        if args[:2] == ["uv", "cache"]:
            if not self.uv_ok:
                return proc(args, 1, "", "uv unavailable")
            return proc(args, 0, str(self.uv_cache) + "\n")
        if args[0] == "du":
            return proc(args, 0, f"{self.du_size}\t{args[-1]}\n")
        if args[0] == "find":
            return proc(args, 0, "")
        if args[0] == "ps":
            if not self.ps_ok:
                return proc(args, 1, "", "ps failed")
            return proc(args, 0, self.ps_output)
        if args[0] == "df":
            return proc(
                args,
                0,
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                f"/dev/fake 1000 500 500 {self.df_percent}% /\n",
            )
        return proc(args, 0, "")


def disk_values(*values):
    iterator = iter(values)
    return lambda: next(iterator)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t3m-test-"))
        self.base = self.tmp / "base"
        self.scratch = self.tmp / "scratch"
        self.project = self.tmp / "project"
        self.protected = self.scratch / "protected-conversation"
        for path in (self.base, self.scratch, self.project, self.protected):
            path.mkdir(parents=True)
        (self.protected / "keep.txt").write_text("protected")
        self.env = mock.patch.dict(
            os.environ,
            {
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_CONFIG": str(self.base / "config.json"),
                "T3_MAINT_SCRATCH_ROOT": str(self.scratch),
                "T3_MAINT_PROJECT_ROOT": str(self.project),
                "T3_MAINT_PROTECTED_CONVERSATION": str(self.protected),
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_config(self, **overrides):
        cfg = copy.deepcopy(t3m.DEFAULT_CONFIG)
        cfg.update(overrides)
        (self.base / "config.json").write_text(json.dumps(cfg))
        return t3m.load_config()

    def disk(self, percent=80, available=1000):
        state = t3m.disk_usage(runner=FakeRunner(self.tmp))
        state.update(
            percent=percent,
            available_kib=available,
            available_human=t3m.human_kib(available),
        )
        return state

    def test_default_config(self):
        cfg = self.write_config()
        self.assertEqual(cfg["target_threshold"], 60)
        self.assertEqual(cfg["cleanup_threshold"], 75)
        self.assertEqual(cfg["critical_threshold"], 85)
        self.assertFalse(cfg["automatic_cleanup"])

    def test_invalid_threshold_order(self):
        (self.base / "config.json").write_text(
            json.dumps({"cleanup_threshold": 70, "critical_threshold": 90, "target_threshold": 80})
        )
        with self.assertRaises(t3m.MaintenanceError):
            t3m.load_config()

    def test_invalid_threshold_type_and_range(self):
        for value in ("75", 101, True):
            (self.base / "config.json").write_text(json.dumps({"cleanup_threshold": value}))
            with self.assertRaises(t3m.MaintenanceError):
                t3m.load_config()

    def test_invalid_automatic_stage(self):
        (self.base / "config.json").write_text(
            json.dumps({"automatic_stages": {"docker-volumes": True}})
        )
        with self.assertRaises(t3m.MaintenanceError):
            t3m.load_config()

    def test_missing_config(self):
        with self.assertRaises(t3m.MaintenanceError):
            t3m.load_config()

    def test_malformed_df(self):
        runner = FakeRunner(self.tmp)
        runner_result = lambda *_: proc(["df"], 0, "garbage\n")
        with self.assertRaises(t3m.MaintenanceError):
            t3m.disk_usage(runner=runner_result)

    def test_failed_docker_inventory(self):
        runner = FakeRunner(self.tmp)
        runner.docker_ok = False
        result = t3m.docker_inventory(runner)
        self.assertFalse(result["ok"])
        self.assertIn("unavailable", result["error"])

    def test_dry_run_has_no_destructive_commands(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        report = t3m.cleanup(cfg, dry_run=True, runner=runner, disk_fn=disk_values(
            self.disk()
        ))
        destructive = [
            call
            for call in runner.calls
            if call[:2] in (["docker", "builder"], ["docker", "image"])
            or call[:2] == ["npm", "cache"]
            or call[:2] == ["uv", "cache"] and "prune" in call
        ]
        self.assertEqual(destructive, [])
        self.assertTrue(all(action["status"] == "planned" for action in report["actions"]))

    def test_cleanup_stage_ordering(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        before = self.disk()
        report = t3m.cleanup(
            cfg,
            dry_run=True,
            runner=runner,
            disk_fn=disk_values(before),
        )
        self.assertEqual(
            [action["stage"] for action in report["actions"]],
            ["docker-build-cache", "docker-images", "uv-cache"],
        )

    def test_target_based_early_termination(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        before = self.disk()
        after = dict(before, percent=60, available_kib=before["available_kib"] + 1000)
        report = t3m.cleanup(
            cfg,
            runner=runner,
            disk_fn=disk_values(before, after),
        )
        self.assertTrue(report["target_reached"])
        self.assertEqual([a["stage"] for a in report["actions"]], ["docker-build-cache"])
        self.assertFalse(any(call[:2] == ["docker", "image"] for call in runner.calls))

    def test_reclaimed_space_reporting(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        before = self.disk()
        after_one = dict(before, percent=70, available_kib=before["available_kib"] + 300)
        after_two = dict(before, percent=60, available_kib=before["available_kib"] + 500)
        report = t3m.cleanup(
            cfg,
            runner=runner,
            disk_fn=disk_values(before, after_one, after_two),
        )
        self.assertEqual(report["reclaimed_kib"], 500)
        self.assertEqual(report["reclaimed_human"], "500 KiB")
        self.assertEqual(report["actions"][0]["reclaimed_kib"], 300)
        self.assertEqual(report["actions"][1]["reclaimed_kib"], 200)
        self.assertIn(["docker", "builder", "prune", "--force"], runner.calls)
        self.assertIn(["docker", "image", "prune", "--all", "--force"], runner.calls)

    def test_reclaimed_space_does_not_mix_filesystems(self):
        before = {
            "filesystems": [
                {"filesystem": "/dev/a", "available_kib": 1000},
                {"filesystem": "/dev/b", "available_kib": 1000},
            ]
        }
        after = {
            "filesystems": [
                {"filesystem": "/dev/a", "available_kib": 1300},
                {"filesystem": "/dev/b", "available_kib": 900},
            ]
        }
        self.assertEqual(t3m._reclaimed_kib(before, after), 300)

    def test_manual_cleanup_executes_uv_when_needed(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        before = self.disk()
        after = dict(before, percent=79, available_kib=before["available_kib"] + 10)
        report = t3m.cleanup(
            cfg,
            runner=runner,
            disk_fn=disk_values(before, after, after, after),
        )
        self.assertIn(["uv", "cache", "prune"], runner.calls)
        self.assertEqual([a["stage"] for a in report["actions"]],
                         ["docker-build-cache", "docker-images", "uv-cache"])

    def test_concurrent_lock_prevention(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        lock = t3m.acquire_lock()
        try:
            with self.assertRaises(t3m.MaintenanceError):
                t3m.cleanup(cfg, runner=runner, disk_fn=disk_values(self.disk()))
        finally:
            t3m.release_lock(lock)

    def test_cross_process_lock_prevention(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        lock_file = self.base / "maintenance.lock"
        lock_file.touch()
        holder = subprocess.Popen(["flock", str(lock_file), "sleep", "5"])
        try:
            time.sleep(0.1)
            with self.assertRaises(t3m.MaintenanceError):
                t3m.cleanup(
                    cfg,
                    dry_run=True,
                    runner=runner,
                    disk_fn=disk_values(self.disk()),
                )
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_lock_released_after_exception(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)

        def broken_disk():
            raise t3m.MaintenanceError("df failed")

        with self.assertRaises(t3m.MaintenanceError):
            t3m.cleanup(cfg, runner=runner, disk_fn=broken_disk)
        lock = t3m.acquire_lock()
        t3m.release_lock(lock)

    def test_inventory_failure_fails_closed(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        runner.docker_ok = False
        report = t3m.cleanup(
            cfg,
            dry_run=True,
            runner=runner,
            disk_fn=disk_values(self.disk()),
        )
        docker_actions = [a for a in report["actions"] if a["stage"].startswith("docker-")]
        self.assertTrue(docker_actions)
        self.assertTrue(all(a["status"] == "skipped" for a in docker_actions))
        self.assertTrue(report["failures"])

    def test_npm_cache_is_never_executed(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        runner.ps_output = "12345 npm install\n"
        before = self.disk()
        report = t3m.cleanup(
            cfg,
            dry_run=True,
            runner=runner,
            disk_fn=disk_values(before),
        )
        self.assertNotIn("npm-cache", [a["stage"] for a in report["actions"]])
        self.assertFalse(any(call[:2] == ["npm", "cache"] for call in runner.calls))
        self.assertIn("npm download cache", [a["resource"] for a in report["manual_only"]])

    def test_protected_paths_and_data(self):
        self.assertTrue(t3m.is_protected(self.protected))
        self.assertTrue(t3m.is_protected(self.scratch))
        self.assertTrue(t3m.is_protected(self.project))
        self.assertTrue(t3m.is_protected("/var/lib/docker"))
        self.assertTrue(t3m.is_protected("/var/lib/containerd"))
        self.assertFalse(t3m.is_protected(self.base / "npm-cache"))
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        t3m.cleanup(cfg, dry_run=True, runner=runner, disk_fn=disk_values(self.disk()))
        self.assertTrue((self.protected / "keep.txt").exists())

    def test_monitor_is_quiet_when_healthy(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        runner.df_percent = 50
        output = io.StringIO()
        with redirect_stdout(output):
            code = t3m.monitor(cfg, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "")

    def test_monitor_warns_above_threshold(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        runner.df_percent = 80
        output = io.StringIO()
        with redirect_stdout(output):
            t3m.monitor(cfg, runner=runner)
        text = output.getvalue()
        self.assertIn("WARNING", text)
        self.assertIn("monitoring-only", text)

    def test_critical_warning(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        runner.df_percent = 90
        output = io.StringIO()
        with redirect_stdout(output):
            code = t3m.monitor(cfg, runner=runner)
        self.assertIn("CRITICAL", output.getvalue())
        self.assertEqual(code, 1)

    def test_failed_npm_inventory_is_reported(self):
        runner = FakeRunner(self.tmp)
        runner.npm_ok = False
        result = t3m.npm_inventory(runner)
        self.assertFalse(result["ok"])
        self.assertIn("unavailable", result["error"])

    def test_disk_recheck_failure_is_logged(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        report = t3m.cleanup(
            cfg,
            runner=runner,
            disk_fn=disk_values(self.disk()),  # initial check only; recheck raises
        )
        self.assertEqual(report["result"], "partial")
        self.assertEqual(report["actions"][0]["status"], "failed")
        self.assertIn("disk recheck failed", report["failures"][0])

    def test_npm_cache_is_manual_only(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        report = t3m.cleanup(
            cfg,
            dry_run=True,
            runner=runner,
            disk_fn=disk_values(self.disk()),
        )
        self.assertNotIn("npm-cache", [a["stage"] for a in report["actions"]])
        manual = {a["resource"]: a for a in report["manual_only"]}
        self.assertIn("npm cache clean --force", manual["npm download cache"]["command"])

    def test_protected_cache_path_fails_closed(self):
        runner = FakeRunner(self.tmp)
        runner.npm_cache = self.project / "npm-cache"
        result = t3m.npm_inventory(runner)
        self.assertFalse(result["ok"])
        self.assertIn("protected", result["error"])

    def test_monitor_uses_post_cleanup_state_for_critical_exit(self):
        cfg = self.write_config(
            automatic_cleanup=True,
            automatic_stages={"docker-build-cache": True},
        )
        runner = FakeRunner(self.tmp)
        runner.df_percent = 90
        result = {
            "result": "ok",
            "reclaimed_human": "1.0 GiB",
            "target_reached": True,
            "failures": [],
            "disk_after": {"percent": 50},
        }
        with mock.patch.object(t3m, "cleanup", return_value=result):
            with redirect_stdout(io.StringIO()):
                code = t3m.monitor(cfg, runner=runner)
        self.assertEqual(code, 0)

    def test_automatic_cleanup_respects_stage_flags(self):
        cfg = self.write_config(
            automatic_cleanup=True,
            automatic_stages={"docker-build-cache": True},
        )
        runner = FakeRunner(self.tmp)
        before = self.disk()
        after = dict(before, percent=70, available_kib=before["available_kib"] + 100)
        report = t3m.cleanup(
            cfg,
            automatic=True,
            runner=runner,
            disk_fn=disk_values(before, after),
        )
        self.assertEqual([a["stage"] for a in report["actions"]], ["docker-build-cache"])
        self.assertFalse(any(call[:2] == ["docker", "image"] for call in runner.calls))
        self.assertFalse(any(call[:2] == ["uv", "cache"] and "prune" in call for call in runner.calls))

    def test_automatic_cleanup_globally_disabled(self):
        cfg = self.write_config(
            automatic_cleanup=False,
            automatic_stages={"docker-build-cache": True},
        )
        runner = FakeRunner(self.tmp)
        report = t3m.cleanup(cfg, automatic=True, runner=runner, disk_fn=disk_values(
            self.disk()
        ))
        self.assertEqual(report["result"], "disabled")
        self.assertFalse(any(call[:2] == ["docker", "builder"] for call in runner.calls))

    def test_npx_cache_is_manual_only(self):
        cfg = self.write_config()
        runner = FakeRunner(self.tmp)
        audit = t3m.audit_report(cfg, runner)
        self.assertEqual(audit["manual_only"][0]["resource"], "npx cache")
        report = t3m.cleanup(cfg, dry_run=True, runner=runner, disk_fn=disk_values(
            self.disk()
        ))
        self.assertEqual(report["manual_only"][0]["resource"], "npx cache")
        self.assertFalse(any("npx" in " ".join(call) for call in runner.calls))


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t3m-install-test-"))
        self.base = self.tmp / "opt" / "t3-maintenance"
        self.bin = self.tmp / "bin"
        self.systemd = self.tmp / "systemd"
        self.scratch = self.tmp / "scratch"
        self.project = self.tmp / "project"
        self.protected = self.scratch / "protected"
        for path in (self.base, self.bin, self.systemd, self.scratch, self.project, self.protected):
            path.mkdir(parents=True)
        shutil.copy(MODULE_PATH, self.base / "t3-maintenance.py")
        shutil.copy(MODULE_PATH.parent / "install.sh", self.base / "install.sh")
        shutil.copy(MODULE_PATH.parent / "uninstall.sh", self.base / "uninstall.sh")
        (self.protected / "keep.txt").write_text("keep")
        self.env = mock.patch.dict(
            os.environ,
            {
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_BIN": str(self.bin),
                "T3_MAINT_SYSTEMD_DIR": str(self.systemd),
                "T3_MAINT_SYSTEMCTL": "true",
                "T3_MAINT_SCRATCH_ROOT": str(self.scratch),
                "T3_MAINT_PROJECT_ROOT": str(self.project),
                "T3_MAINT_CONFIG": str(self.base / "config.json"),
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_script(self, name):
        return subprocess.run(
            [str(self.base / name)],
            text=True,
            capture_output=True,
            env=os.environ.copy(),
        )

    def test_idempotent_install_and_safe_uninstall(self):
        first = self.run_script("install.sh")
        self.assertEqual(first.returncode, 0, first.stderr)
        config = json.loads((self.base / "config.json").read_text())
        config["target_threshold"] = 55
        (self.base / "config.json").write_text(json.dumps(config))

        second = self.run_script("install.sh")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(json.loads((self.base / "config.json").read_text())["target_threshold"], 55)
        self.assertTrue((self.bin / "t3-maintenance").exists())
        self.assertTrue((self.systemd / "t3-maintenance.service").exists())
        self.assertTrue((self.systemd / "t3-maintenance.timer").exists())

        removed = self.run_script("uninstall.sh")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(self.base.exists())
        self.assertFalse((self.bin / "t3-maintenance").exists())
        self.assertFalse((self.systemd / "t3-maintenance.service").exists())
        self.assertFalse((self.systemd / "t3-maintenance.timer").exists())
        self.assertTrue((self.protected / "keep.txt").exists())
        self.assertTrue((self.project).exists())

    def test_uninstall_refuses_while_cleanup_lock_is_held(self):
        lock_file = self.base / "maintenance.lock"
        lock_file.touch()
        holder = subprocess.Popen(["flock", str(lock_file), "sleep", "5"])
        try:
            time.sleep(0.1)
            result = self.run_script("uninstall.sh")
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(self.base.exists())
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_uninstall_refuses_unsafe_base(self):
        for unsafe in (
            "/",
            "/var/lib/docker",
            "/var/lib/docker/t3-maintenance",
            str(self.scratch),
            str(self.project / "t3-maintenance"),
        ):
            result = subprocess.run(
                [str(self.base / "uninstall.sh")],
                text=True,
                capture_output=True,
                env={**os.environ, "T3_MAINT_BASE": unsafe, "T3_MAINT_SYSTEMCTL": "true"},
            )
            self.assertNotEqual(result.returncode, 0, unsafe)


if __name__ == "__main__":
    unittest.main(verbosity=2)
