"""Storage pressure and safety regressions using isolated paths and fake capacity."""

from __future__ import annotations

import io
import json
import os
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest import mock

from test_maintenance import BaseCase, make_disk, proc

from t3maintenance import engine, lifecycle, reporting, telemetry
from t3maintenance.docker import Image
from t3maintenance.util import MaintenanceError, iso, utcnow

GIB_KIB = 1024**2


class MonitorStorageTests(BaseCase):
    def prepare(self, **overrides):
        self.cfg = self.write_config(
            automatic_cleanup=True,
            automatic_stages={"docker-build-cache": True},
            allow_host_buildkit_prune=True,
            **overrides,
        )
        self.disk = make_disk(97, 800 * 1024)
        self.sample = {
            "category_bytes": {"download-caches": 0},
            "workspace_artifact_bytes": 0,
            "scan_errors": 0,
        }
        self.now = utcnow()
        self.events = mock.Mock(return_value=True)
        self.sweep = mock.Mock(
            side_effect=lambda *args, **kwargs: {
                "result": "blocked",
                "recovery_result": "insufficient",
                "disk_after": self.disk,
                "target_reached": False,
                "reclaimed_kib": 0,
            }
        )
        for patch in (
            mock.patch.object(
                engine.storage, "disk_state", side_effect=lambda **_: self.disk
            ),
            mock.patch.object(
                telemetry,
                "allocation_sample",
                side_effect=lambda *args: self.sample.copy(),
            ),
            mock.patch.object(telemetry, "deliver", self.events),
            mock.patch.object(engine, "cleanup", self.sweep),
            mock.patch.object(engine, "utcnow", side_effect=lambda: self.now),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def tick(self, minutes=0):
        self.now += timedelta(minutes=minutes)
        output = io.StringIO()
        with redirect_stdout(output):
            code = engine.monitor(self.cfg, self.runner)
        return code, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_critical_no_op_backoff_deduplication_and_recovery_with_other_alerts(self):
        self.prepare()
        self.sample["workspace_artifact_bytes"] = 4 * 1024**3
        code, rows = self.tick()
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["event"], "storage-alert")
        self.assertIn("critical-space", rows[0]["conditions"])
        self.assertEqual(self.tick(5), (0, []))
        self.assertEqual(self.sweep.call_count, 1)
        self.tick(25)
        self.assertEqual(self.sweep.call_count, 2)
        self.tick(30)
        self.assertEqual(self.sweep.call_count, 2)
        self.disk = make_disk(70, 7 * GIB_KIB)
        code, rows = self.tick(5)
        self.assertEqual(code, 0)
        self.assertEqual(rows[0]["event"], "storage-recovered")
        self.assertIn("storage-budget-exceeded", rows[0]["conditions"])
        self.assertFalse(telemetry.load_state()["recovery_pending"])

    def test_full_disk_state_write_refuses_mutation_and_reports_off_host(self):
        self.prepare()
        with mock.patch.object(telemetry, "save_state", side_effect=OSError("ENOSPC")):
            code, rows = self.tick()
        self.assertEqual(code, 1)
        self.sweep.assert_not_called()
        sent = [call.args[0]["event"] for call in self.events.call_args_list]
        self.assertIn("state-write-failed", sent)
        self.assertIn("ENOSPC", " ".join(rows[0]["errors"]))

    def test_corrupt_derived_state_recovers_before_another_sweep(self):
        self.prepare()
        telemetry.state_path().write_text('{"attempt":{"retry_at":"invalid"}}')
        code, rows = self.tick()
        self.assertEqual(code, 1)
        self.assertIn("state", rows[0]["errors"][0])
        self.sweep.assert_not_called()
        self.tick(5)
        self.sweep.assert_called_once()

    def test_delivery_failure_retries_and_does_not_lose_recovery(self):
        self.prepare()
        self.tick()
        self.disk = make_disk(65, 9 * GIB_KIB)
        self.events.side_effect = MaintenanceError("collector unreachable")
        self.assertEqual(self.tick(5)[0], 1)
        self.events.side_effect = None
        self.assertEqual(self.tick(5)[1][0]["event"], "storage-recovered")
        self.assertFalse(telemetry.load_state()["alert"].get("pending", False))

    def test_concurrent_writes_after_healthy_sweep_open_pressure_without_prune_repetition(
        self,
    ):
        self.prepare(host_mode="dedicated")
        self.disk = make_disk(50, 10 * GIB_KIB)
        self.sweep.side_effect = None
        self.sweep.return_value = {
            "disk_after": make_disk(86, 3 * GIB_KIB),
            "reclaimed_kib": -7 * GIB_KIB,
            "result": "ok",
            "recovery_result": "not-required",
        }
        _, rows = self.tick()
        self.assertIn("unresolved-pressure", rows[0]["conditions"])
        self.assertEqual(rows[0]["net_available_delta_kib"], -7 * GIB_KIB)

    def test_budget_breach_activates_guarded_dedicated_cleanup_below_disk_threshold(
        self,
    ):
        self.prepare(host_mode="dedicated")
        self.disk = make_disk(50, 10 * GIB_KIB)
        self.sample["category_bytes"]["download-caches"] = 2 * 1024**3
        telemetry.save_state(
            {
                "last_inventory": int(self.now.timestamp()),
                "allocation": {**self.sample, "at": int(self.now.timestamp())},
            }
        )
        self.tick()
        self.assertTrue(self.sweep.call_args.args[0]["_aggregate_cache_pressure"])


class StorageSafetyTests(BaseCase):
    def test_empty_and_in_use_buildkit_never_prunes_at_full_disk(self):
        cfg = self.write_config(
            automatic_cleanup=True,
            lifecycle_dry_run=False,
            automatic_stages={"docker-build-cache": True},
            allow_host_buildkit_prune=True,
        )
        for rows in ([], [{"InUse": True, "Size": "900MiB"}]):
            self.runner.build_cache = rows
            outcome = engine.cleanup(
                cfg,
                automatic=True,
                ctx=self.ctx(cfg),
                disk_fn=lambda: make_disk(99, 100 * 1024),
                use_lock=False,
            )
            self.assertEqual(outcome["recovery_result"], "insufficient")
            self.assertEqual(outcome["executed"], [])
            self.assertIn(
                "no reclaimable BuildKit cache",
                outcome["blockers"]["docker-build-cache"],
            )
        self.assertFalse(
            any(call[:3] == ["docker", "buildx", "prune"] for call in self.runner.calls)
        )

    def test_no_workspace_or_provider_mutations_during_inode_attribution(self):
        roots = self.tmp / "roots"
        work = roots / "project"
        deps = work / "node_modules"
        cache = roots / "cache"
        for directory in (deps, cache, work / ".git"):
            directory.mkdir(parents=True)
        (work / "dirty.py").write_text("uncommitted")
        (work / ".git" / "index").write_text("fixture")
        (deps / "dependency").write_bytes(b"a" * 8192)
        (deps / "source-link").symlink_to(work / "dirty.py")
        os.link(deps / "dependency", cache / "dependency")
        result = telemetry.allocation_sample(
            {"worktrees": (work, deps), "download-caches": (cache,)},
            roots.stat().st_dev,
        )
        self.assertEqual(result["scan_errors"], 0)
        self.assertEqual(
            result["category_bytes"]["download-caches"], cache.stat().st_blocks * 512
        )
        self.assertEqual(
            result["workspace_artifact_bytes"],
            (deps.stat().st_blocks + (deps / "dependency").stat().st_blocks) * 512,
        )
        self.assertEqual((work / "dirty.py").read_text(), "uncommitted")
        self.assertEqual((deps / "dependency").read_bytes(), b"a" * 8192)

    def test_unrelated_runtime_directory_is_never_chmoded(self):
        unrelated = self.tmp / "unrelated"
        unrelated.mkdir(mode=0o755)
        with mock.patch.dict(os.environ, {"RUNTIME_DIRECTORY": str(unrelated)}):
            telemetry.save_state({})
        self.assertEqual(unrelated.stat().st_mode & 0o777, 0o755)
        self.assertFalse(list(unrelated.iterdir()))

    def test_reports_remain_bounded_and_surface_write_errors(self):
        report = {"result": "partial", "actions": ["x" * 5_000_000]}
        path = reporting.write_report("cleanup", report)
        self.assertLess(path.stat().st_size, 4 * 1024**2)
        saved = reporting.read_report("cleanup")
        self.assertTrue(saved["details_truncated"])
        self.assertEqual(saved["counts"]["actions"], 1)
        with mock.patch.object(
            reporting, "atomic_write_json", side_effect=OSError("ENOSPC")
        ):
            reporting.record_maintenance_result(report)
        self.assertIn("ENOSPC", report["reporting_errors"][0])

    def test_unreadable_alert_credential_never_exposes_secret(self):
        credentials = self.tmp / "credentials"
        credentials.mkdir()
        (credentials / "storage-alert-url").write_bytes(b"\xffsecret")
        with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(credentials)}):
            with self.assertRaisesRegex(
                MaintenanceError, "^storage alert credential could not be read$"
            ):
                telemetry.deliver({"event": "storage-alert"})

    def test_new_unit_installs_tmpfs_state(self):
        import installer

        service, _ = installer._service_units()
        example = Path("systemd/t3-maintenance.service").read_text()
        for directive in (
            "RuntimeDirectory=t3-maintenance",
            "RuntimeDirectoryMode=0700",
            "RuntimeDirectoryPreserve=yes",
        ):
            self.assertIn(directive, service)
            self.assertIn(directive, example)

    def test_topology_change_is_not_measured_recovery(self):
        cfg = self.write_config()
        report = engine._new_report(cfg, dry_run=True, automatic=False)
        before = make_disk(98, 128 * 1024)
        after = make_disk(65, 8 * GIB_KIB)
        after["filesystems"][0]["filesystem"] = "/dev/replaced"
        result = engine._finish(report, before, after, cfg, True)
        self.assertFalse(result["target_reached"])
        self.assertFalse(result["reclaimed_complete"])
        self.assertIn(
            "monitored filesystem set changed during cleanup", result["failures"]
        )

    def test_scheduler_success_does_not_hide_failed_sweep_or_pressure(self):
        telemetry.save_state(
            {
                "heartbeat_at": int(utcnow().timestamp()),
                "execution": "sampled",
                "attempt": {"execution": "failed"},
                "recovery": "insufficient",
                "recovery_pending": True,
            }
        )

        def command(args, **kwargs):
            return proc(args, 0, "enabled" if "is-enabled" in args else "active")

        with mock.patch("t3maintenance.util.run", side_effect=command):
            status = reporting.service_health()
        self.assertTrue(status["scheduler_healthy"])
        self.assertFalse(status["healthy"])
        self.assertEqual(status["last_sweep_execution"], "failed")
        self.assertTrue(status["pressure_unresolved"])

    def test_automatic_image_requires_explicit_disposal_registry_and_retention(self):
        cfg = self.write_config(
            host_mode="dedicated",
            docker={"recovery_registries": ["registry.example.org"]},
        )
        cfg["_automatic_image_guard"] = True
        image = Image(
            "sha256:" + "a" * 64, [], iso(utcnow() - timedelta(days=8)), 50000, {}
        )
        association = {
            "reasons": [],
            "task_id": "task",
            "source": None,
            "evidence": None,
            "disposable": True,
            "recreatable": True,
            "shared": False,
            "survive_completion": False,
            "role": "test",
        }
        with (
            mock.patch.object(
                lifecycle, "_association_from_labels", return_value=association
            ),
            mock.patch.object(lifecycle, "task_proof", return_value=(True, "", None)),
        ):
            self.assertFalse(
                lifecycle.assess_image(image, cfg, None)["cleanup_eligible"]
            )
            image.repo_digests = ["registry.example.org/test/image@sha256:" + "b" * 64]
            self.assertTrue(
                lifecycle.assess_image(image, cfg, None)["cleanup_eligible"]
            )
            image.container_references = ["container"]
            self.assertFalse(
                lifecycle.assess_image(image, cfg, None)["cleanup_eligible"]
            )
            image.container_references = []
            image.age_hours = 6 * 24
            self.assertFalse(
                lifecycle.assess_image(image, cfg, None, critical=True)[
                    "cleanup_eligible"
                ]
            )
            image.age_hours = 8 * 24
            association["disposable"] = False
            self.assertFalse(
                lifecycle.assess_image(image, cfg, None)["cleanup_eligible"]
            )
