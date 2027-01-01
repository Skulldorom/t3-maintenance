"""Automatic storage recovery on dedicated hosts.

Covers unattributed anonymous volumes, package cache budgets, BuildKit under
critical pressure, recovery targets and reporting, against a fake Docker.
"""

from __future__ import annotations

import copy
import json
import os
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from test_maintenance import (  # noqa: E402
    BaseCase,
    make_disk,
    proc,
    use_isolated_proc,
)
from test_remediation import _DedicatedHelpers  # noqa: E402

from t3maintenance import (  # noqa: E402
    caches,
    config,
    docker,
    engine,
    event_history,
    host,
    provenance,
    storage,
)
from t3maintenance import (  # noqa: E402
    inventory as inventory_mod,
)
from t3maintenance.util import MaintenanceError, iso, utcnow  # noqa: E402

REAL_RESOLVE_TOOL = caches.resolve_tool
STAGE = "anonymous-volumes"
GIB = 1024 * 1024
A = "a1" * 32
B = "b2" * 32
C = "c3" * 32


def volume_mount(name):
    return {"Type": "volume", "Name": name, "Destination": "/data"}


class _RecoveryCase(_DedicatedHelpers, BaseCase):
    def setUp(self):
        super().setUp()
        use_isolated_proc(self)

    def age(self, name, minutes):
        """Pretend the volume was first observed unused ``minutes`` ago."""
        path = inventory_mod.inventory_path()
        data = json.loads(path.read_text())
        record = data["resources"][f"volume:{name}"]
        record["details"]["unreferenced_since"] = iso(
            utcnow() - timedelta(minutes=minutes)
        )
        record["first_seen_at"] = record["details"]["unreferenced_since"]
        path.write_text(json.dumps(data))

    def record(self, name):
        data = json.loads(inventory_mod.inventory_path().read_text())
        return data["resources"][f"volume:{name}"]

    def observe(self, cfg, **kwargs):
        return self.cleanup_with(cfg, snapshot=self.make_snapshot(), **kwargs)

    def names(self):
        return {item["Name"] for item in self.runner.volumes}

    def volume_removals(self):
        return [
            call for call in self.runner.calls if call[:3] == ["docker", "volume", "rm"]
        ]

    def reasons(self, report, name):
        return " ".join(
            reason
            for row in report["skipped"] + report["planned"]
            if row.get("resource") == name
            for reason in row.get("reasons", [])
        )


class AnonymousVolumeTests(_RecoveryCase):
    def sweep_after(self, minutes, cfg=None, *, snapshot=None, **kwargs):
        cfg = cfg or self.dcfg([STAGE])
        self.observe(cfg)
        for item in self.runner.volumes:
            self.age(item["Name"], minutes)
        return self.cleanup_with(cfg, snapshot=snapshot, **kwargs)

    def test_unattributed_volume_is_removed_while_unrelated_tasks_are_active(self):
        self.runner.add_anonymous_volume(A, size="1.5GB")
        self.runner.add_container("d" * 64, "busy", running=True)
        snapshot = self.make_snapshot(self.active_thread("task-live"))
        report = self.sweep_after(61, snapshot=snapshot)
        self.assertEqual(self.volume_removals(), [["docker", "volume", "rm", A]])
        self.assertEqual(report["anonymous_volumes"]["removed"]["count"], 1)
        self.assertEqual(
            report["anonymous_volumes"]["removed"]["size_bytes"], 1500000000
        )
        self.assertFalse(
            any(
                call[:2] in (["docker", "stop"], ["docker", "rm"])
                for call in self.runner.calls
            )
        )

    def test_unavailable_t3_state_does_not_block_unattributed_volumes(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 61)
        ctx = self.ctx(cfg, snapshot=self.make_snapshot())
        with mock.patch.object(
            engine.Context, "refresh_snapshot", side_effect=MaintenanceError("locked")
        ):
            self.cleanup_with(cfg, ctx=ctx)
        self.assertEqual(self.names(), set())

    def test_repeated_reliable_sweeps_preserve_the_first_unused_observation(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        old = self.record(A)["details"]["unreferenced_since"]
        self.assertIsNotNone(old)
        self.observe(cfg)
        self.assertEqual(self.record(A)["details"]["unreferenced_since"], old)

    def test_old_creation_time_never_establishes_retention(self):
        self.runner.add_anonymous_volume(A, age_days=400)
        cfg = self.dcfg([STAGE])
        for _sweep in range(2):
            report = self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.assertIn("observed unused for", self.reasons(report, A))
        self.assertEqual(
            report["anonymous_volumes"]["waiting_for_retention"]["count"], 1
        )

    def test_normal_and_critical_retention(self):
        for minutes, disk, removed in (
            (59, make_disk(80), False),
            (61, make_disk(80), True),
            (14, make_disk(90), False),
            (16, make_disk(90), True),
        ):
            with self.subTest(minutes=minutes, percent=disk["percent"]):
                self.runner.volumes.clear()
                self.runner.add_anonymous_volume(A)
                self.sweep_after(minutes, disk=disk)
                self.assertEqual(self.names(), set() if removed else {A})

    def test_stage_is_off_by_default_and_says_how_to_enable_it(self):
        self.runner.add_anonymous_volume(A)
        report = self.sweep_after(600, self.dcfg())
        self.assertEqual(self.names(), {A})
        kept = next(
            row
            for row in report["remaining_protected"]
            if row["category"] == "docker-volumes"
        )
        self.assertIn("stages --enable anonymous-volumes", kept["action"])

    def test_only_complete_docker_metadata_proves_an_anonymous_volume(self):
        anonymous = {"com.docker.volume.anonymous": ""}
        self.runner.add_volume("pgdata")
        self.runner.add_volume(A)  # generated-looking name, no Docker label
        self.runner.add_volume("named-with-label", labels=anonymous)
        self.runner.add_volume(B, labels=anonymous, driver="nfs")
        self.runner.add_volume(C, labels=anonymous)
        self.runner.volumes[-1]["Options"] = {"device": "/srv", "o": "bind"}
        d, e = "d4" * 32, "e5" * 32
        self.runner.add_volume(d, labels=anonymous)
        self.runner.volumes[-1]["Mountpoint"] = "/srv/data"
        self.runner.add_volume(e, labels=anonymous)
        self.runner.volumes[-1]["Scope"] = "global"
        before = self.names()
        self.sweep_after(9999, disk=make_disk(95))
        self.assertEqual(self.names(), before)
        self.assertEqual(self.volume_removals(), [])

    def test_custom_labels_exclusions_and_paths_protect(self):
        self.runner.add_anonymous_volume(A, labels={"com.example.keep": "yes"})
        self.runner.add_anonymous_volume(B)
        self.runner.add_anonymous_volume(C)
        d, e = "d4" * 32, "e5" * 32
        self.runner.add_anonymous_volume(d, labels={"io.t3code.role": "persistent"})
        self.runner.add_anonymous_volume(e, labels={"io.t3code.disposable": "false"})
        cfg = self.dcfg(
            [STAGE],
            exclusions={
                "volumes": [B],
                "paths": [f"{self.runner.docker_root}/volumes/{C}"],
            },
        )
        report = self.sweep_after(9999, cfg)
        self.assertEqual(self.names(), {A, B, C, d, e})
        self.assertEqual(report["anonymous_volumes"]["protected"]["count"], 5)

    def test_testcontainers_label_is_neutral(self):
        self.runner.add_anonymous_volume(A, labels={"org.testcontainers": "true"})
        self.sweep_after(61)
        self.assertEqual(self.names(), set())

    def test_volume_that_names_a_live_task_waits_for_that_task(self):
        self.runner.add_anonymous_volume(A, labels={"io.t3code.task-id": "task-1"})
        self.sweep_after(
            9999, snapshot=self.make_snapshot(self.active_thread("task-1"))
        )
        self.assertEqual(self.names(), {A})
        self.age(A, 9999)
        self.cleanup_with(
            self.dcfg([STAGE]),
            snapshot=self.make_snapshot(self.completed_thread("task-1")),
        )
        self.assertEqual(self.names(), set())

    def test_running_and_stopped_containers_protect_their_volumes(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_anonymous_volume(B)
        self.runner.add_anonymous_volume(C)
        self.runner.add_container(
            "1" * 64, "up", running=True, mounts=[volume_mount(A)]
        )
        self.runner.add_container("2" * 64, "down", mounts=[volume_mount(B)])
        self.runner.add_container(
            "3" * 64,
            "bind",
            mounts=[
                {
                    "Type": "bind",
                    "Source": f"{self.runner.docker_root}/volumes/{C}/_data/sub",
                    "Destination": "/data",
                }
            ],
        )
        self.observe(self.dcfg([STAGE]))
        self.assertIsNone(self.record(A)["details"]["unreferenced_since"])
        self.sweep_after(9999)
        self.assertEqual(self.names(), {A, B, C})
        self.assertEqual(len(self.runner.containers), 3)

    def test_ancestor_and_symlink_binds_preserve_all_protection_reasons(self):
        data = self.runner.docker_root / "volumes" / A / "_data"
        data.mkdir(parents=True, exist_ok=True)
        alias = self.tmp / "docker-data-alias"
        alias.symlink_to(self.runner.docker_root)
        self.runner.add_anonymous_volume(A, labels={"io.t3code.pinned": "true"})
        for source in (self.runner.docker_root, alias, Path("/"), alias / "volumes"):
            for running in (False, True):
                with self.subTest(source=source, running=running):
                    self.runner.containers.clear()
                    self.runner.add_container(
                        "1" * 64,
                        "test",
                        running=running,
                        mounts=[
                            {
                                "Type": "bind",
                                "Source": str(source),
                                "Destination": "/host",
                            }
                        ],
                    )
                    cfg = self.dcfg([STAGE], protected_paths=[str(data / "keep")])
                    report = self.observe(cfg)
                    reasons = self.reasons(report, A)
                    self.assertIn("referenced by a container", reasons)
                    self.assertIn("pinned", reasons)
                    self.assertIn("overlaps configured protected path", reasons)

    def test_excluded_descendant_and_unknown_bind_path_are_protected(self):
        self.runner.add_anonymous_volume(A)
        data = self.runner.docker_root / "volumes" / A / "_data"
        data.mkdir(parents=True, exist_ok=True)
        cfg = self.dcfg([STAGE], exclusions={"paths": [str(data / "keep" / "*.db")]})
        report = self.sweep_after(61, cfg)
        self.assertIn("overlaps configured excluded path", self.reasons(report, A))
        broken = self.tmp / "unknown"
        broken.symlink_to(broken)
        self.runner.add_container(
            "1" * 64,
            "test",
            mounts=[{"Type": "bind", "Source": str(broken), "Destination": "/host"}],
        )
        self.sweep_after(61, self.dcfg([STAGE]))
        self.assertEqual(self.names(), {A})

    def test_recently_detached_volume_starts_a_new_clock(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_container("1" * 64, "db", mounts=[volume_mount(A)])
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.runner.containers.clear()
        report = self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.assertIn("observed unused for 0.0m", self.reasons(report, A))
        self.assertEqual(self.record(A)["details"]["last_user"]["container"], "db")

    def test_use_between_two_sweeps_restarts_the_clock(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        self.runner.add_event("volume", "mount", A, container="1" * 64)
        self.runner.add_event("volume", "unmount", A, container="1" * 64)
        self.observe(cfg)
        self.assertEqual(self.names(), {A})

    def test_events_failure_fails_closed(self):
        self.runner.add_anonymous_volume(A)
        self.observe(self.dcfg([STAGE]))
        self.age(A, 300)
        self.runner.command_failures.add("docker events")
        report = self.observe(self.dcfg([STAGE]))
        self.assertEqual(self.names(), {A})
        self.assertIn("could not be verified", self.reasons(report, A))

    def test_full_event_buffer_restarts_unused_retention(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        for _ in range(docker.DOCKER_EVENT_BUFFER):
            self.runner.add_event("volume", "mount", B)
        report = self.observe(cfg)
        self.assertIn("may be truncated", self.reasons(report, A))
        self.runner.events.clear()
        self.observe(cfg)
        self.assertEqual(self.names(), {A})

    def test_use_during_a_failed_sweep_is_not_forgotten(self):
        for failure in ("docker volume", "docker events"):
            with self.subTest(failure=failure):
                self.runner.volumes.clear()
                self.runner.events.clear()
                self.runner.add_anonymous_volume(A)
                cfg = self.dcfg([STAGE])
                self.observe(cfg)
                self.age(A, 300)
                used = utcnow() - timedelta(minutes=4)
                path = inventory_mod.inventory_path()
                data = json.loads(path.read_text())
                data["scan_started_at"] = iso(utcnow() - timedelta(minutes=5))
                path.write_text(json.dumps(data))
                self.runner.add_event("volume", "mount", A, at=used)
                self.runner.command_failures = {failure}
                self.observe(cfg)
                self.runner.command_failures = set()
                self.observe(cfg)
                self.assertEqual(self.names(), {A})

    def test_timer_sweep_below_pressure_removes_old_volumes(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE], automatic_cleanup=True)
        report = self.sweep_after(61, cfg, disk=make_disk(40), automatic=True)
        self.assertTrue(report["maintenance_only"])
        self.assertEqual(self.names(), set())

    def test_monitor_uses_new_stage_without_enabling_other_docker_actions(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_volume("named")
        self.runner.add_container(
            "1" * 64,
            "running",
            running=True,
            labels=self.discard_labels("settled"),
        )
        self.dcfg(
            ["abandoned-containers"],
            automatic_cleanup=True,
            dedicated={
                "allow_unsynchronized_volume_removal": False,
                "allow_unsynchronized_container_stop": True,
            },
        )
        config.set_automatic_stages([STAGE], [], apply=True)
        cfg = config.load_config()
        self.assertFalse(cfg["automatic_stages"]["disposable-volumes"])
        self.assertFalse(cfg["dedicated"]["allow_unsynchronized_volume_removal"])
        self.observe(cfg)
        self.age(A, 61)
        ctx = self.ctx(
            cfg, snapshot=self.make_snapshot(self.completed_thread("settled"))
        )
        with (
            mock.patch.object(engine.Context, "build", return_value=ctx),
            mock.patch.object(ctx, "measure", return_value=make_disk(96)),
            mock.patch("builtins.print"),
        ):
            engine.monitor(cfg, use_lock=False)
        self.assertEqual(self.names(), {"named"})
        self.assertTrue(self.runner.containers[0]["State"]["Running"])
        self.assertFalse(
            any(call[:2] == ["docker", "stop"] for call in self.runner.calls)
        )

    def test_missing_t3_state_only_protects_volumes_that_name_a_task(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_anonymous_volume(B, labels={"io.t3code.task-id": "task-1"})
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 61)
        self.age(B, 61)
        (self.tmp / "t3" / "userdata" / "statev2.sqlite").unlink()
        self.cleanup_with(cfg, ctx=engine.Context.build(cfg, self.runner))
        self.assertEqual(self.names(), {B})

    def test_lifecycle_dry_run_blocks_removal(self):
        self.runner.add_anonymous_volume(A)
        self.sweep_after(61, self.dcfg([STAGE], lifecycle_dry_run=True))
        self.assertEqual(self.names(), {A})

    def test_incomplete_mounts_do_not_start_retention(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_container(
            "1" * 64,
            "unknown",
            mounts=[{"Type": "volume", "Destination": "/unknown"}],
        )
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.assertIsNone(self.record(A)["details"]["unreferenced_since"])
        self.runner.containers.clear()
        self.observe(cfg)
        self.assertEqual(self.names(), {A})

    def test_daemon_process_restart_with_same_info_id_resets_retention(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 61)
        self.runner.generation += 1
        self.observe(cfg)
        self.assertEqual(self.names(), {A})

    def test_missing_or_future_cursor_resets_retention(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        for cursor in (None, "bad", iso(utcnow() + timedelta(hours=1))):
            self.observe(cfg)
            self.age(A, 61)
            path = inventory_mod.inventory_path()
            saved = json.loads(path.read_text())
            saved["scan_started_at"] = cursor
            path.write_text(json.dumps(saved))
            self.observe(cfg)
            self.assertEqual(self.names(), {A})

    def test_busy_test_workloads_preserve_only_proven_volume_history(self):
        for remounted in (False, True):
            with self.subTest(remounted=remounted):
                self.runner.volumes.clear()
                self.runner.events.clear()
                self.runner.add_anonymous_volume(A)
                cfg = self.dcfg([STAGE])
                self.observe(cfg)
                self.age(A, 61)
                path = inventory_mod.inventory_path()
                saved = json.loads(path.read_text())
                start = utcnow() - timedelta(minutes=5)
                saved["scan_started_at"] = iso(start)
                path.write_text(json.dumps(saved))
                session = self.session(cfg)
                state = event_history.poll(session, now=start)
                if remounted:
                    self.runner.add_event(
                        "volume", "mount", A, at=start + timedelta(seconds=1)
                    )
                # Backend and frontend exec/start/die churn exceeds the global
                # ring across a timer interval, but fits in each collector poll.
                for tick in range(1, 30):
                    stamp = start + timedelta(seconds=tick * 5 - 1)
                    for index in range(20):
                        self.runner.add_event(
                            "container",
                            "exec_start" if index % 2 else "exec_die",
                            str(index),
                            at=stamp,
                        )
                    state = event_history.poll(
                        session, state, now=stamp + timedelta(seconds=1)
                    )
                event_history.atomic_write_json(event_history.history_path(), state)
                report = self.observe(cfg)
                self.assertTrue(report["docker_events"]["collector_coverage"])
                self.assertEqual(self.names(), {A} if remounted else set())

    def test_recreated_volume_and_changed_daemon_reset_the_clock(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        self.runner.volumes[0]["CreatedAt"] = iso(utcnow() - timedelta(days=1))
        self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.age(A, 300)
        self.runner.daemon_id = "another-daemon"
        self.observe(cfg)
        self.assertEqual(self.names(), {A})

    def test_identity_change_between_plan_and_removal(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        inspections = []

        def recreate(args):
            if args[:3] == ["docker", "volume", "inspect"]:
                inspections.append(args)
                if len(inspections) == 2:
                    self.runner.volumes[0]["CreatedAt"] = iso()

        self.runner.hooks.append(recreate)
        report = self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.assertIn("identity changed", self.reasons(report, A))

    def test_container_created_after_planning_protects_the_volume(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_anonymous_volume(B)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        self.age(B, 300)
        listings = []

        def attach(args):
            if args[:3] == ["docker", "ps", "-aq"]:
                listings.append(args)
                if len(listings) == 2:
                    self.runner.add_container(
                        "1" * 64, "new", running=True, mounts=[volume_mount(A)]
                    )

        self.runner.hooks.append(attach)
        report = self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.assertEqual(report["failures"], [])

    def test_container_created_after_the_last_check_is_caught_by_docker(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)

        def attach(args):
            if args[:3] == ["docker", "volume", "rm"]:
                self.runner.add_container(
                    "1" * 64, "late", running=True, mounts=[volume_mount(A)]
                )

        self.runner.hooks.append(attach)
        report = self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.assertEqual(report["failures"], [])
        self.assertIn("began using the volume", self.reasons(report, A))
        self.assertNotIn("--force", self.volume_removals()[0])
        self.assertNotIn("-f", self.volume_removals()[0])

    def test_incomplete_mount_metadata_fails_closed(self):
        self.runner.add_anonymous_volume(A)
        self.runner.add_container("1" * 64, "odd", mounts=[{"Type": "volume"}])
        self.sweep_after(300)
        self.assertEqual(self.names(), {A})

    def test_failed_inventory_removes_nothing(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        for failure in ("docker ps", "docker container", "docker volume"):
            with self.subTest(failure=failure):
                self.runner.add_container("1" * 64, "x")
                self.runner.command_failures = {failure}
                self.observe(cfg)
                self.runner.command_failures = set()
                self.runner.containers.clear()
                self.assertEqual(self.names(), {A})

    def test_inventory_retries_when_a_container_vanishes_mid_read(self):
        self.runner.add_container("1" * 64, "gone")
        self.runner.add_container("2" * 64, "kept")

        def vanish(args):
            if args[:3] == ["docker", "container", "inspect"]:
                self.runner.containers = [
                    row for row in self.runner.containers if row["Id"] != "1" * 64
                ]

        self.runner.hooks.append(vanish)
        cfg = self.dcfg()
        inv = docker.inventory(self.session(cfg), self.registry(), cfg)
        self.assertTrue(inv.ok, inv.error)
        self.assertEqual([item.name for item in inv.containers], ["kept"])

    def test_open_file_on_the_host_protects_the_volume(self):
        self.runner.add_anonymous_volume(A)
        data = Path(self.runner.volumes[0]["Mountpoint"])
        data.mkdir(parents=True, exist_ok=True)
        (data / "db").write_text("x")
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 300)
        fds = host.PROC_ROOT / "77" / "fd"
        fds.mkdir(parents=True)
        (fds / "3").symlink_to(data / "db")
        self.observe(cfg)
        self.assertEqual(self.names(), {A})

    def test_shared_mode_never_removes_volumes(self):
        self.runner.add_anonymous_volume(A)
        with self.assertRaisesRegex(MaintenanceError, "host_mode='dedicated'"):
            self.dcfg([STAGE], host_mode="shared")
        cfg = self.dcfg(host_mode="shared")
        report = self.observe(cfg, disk=make_disk(95))
        self.assertEqual(self.names(), {A})
        self.assertEqual(self.volume_removals(), [])
        self.assertEqual(report["executed"], [])

    def test_status_audit_dry_run_and_cleanup_agree(self):
        self.runner.add_anonymous_volume(A, size="1GB")
        self.runner.add_anonymous_volume(B, size="2GB")
        self.runner.add_volume("pgdata")
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        self.age(A, 20)  # Past critical retention only.
        self.runner.default_df = (90, GIB)
        disk = make_disk(90, GIB)
        dry = self.observe(cfg, disk=disk, dry_run=True)
        with mock.patch.object(
            engine.Context,
            "build",
            side_effect=lambda cfg, runner=None, **_k: self.ctx(
                cfg, snapshot=self.make_snapshot()
            ),
        ):
            reports = [
                engine.status_report(cfg, self.runner),
                engine.audit_report(cfg, self.runner),
                engine.resources_report(cfg, self.runner),
            ]
        self.assertEqual(self.volume_removals(), [])
        wet = self.observe(cfg, disk=disk)
        self.assertEqual(
            [row["resource"] for row in dry["planned"] if row["stage"] == STAGE], [A]
        )
        for report in reports + [dry]:
            summary = report["anonymous_volumes"]
            self.assertEqual(summary["eligible"]["count"], 1)
            self.assertEqual(summary["eligible"]["size_bytes"], 10**9)
            self.assertEqual(summary["waiting_for_retention"]["count"], 1)
            self.assertEqual(summary["retention_minutes"], 15)
        self.assertEqual(
            [row["resource"] for row in wet["executed"] if row["stage"] == STAGE], [A]
        )
        self.assertEqual(self.names(), {B, "pgdata"})


class StoragePressureScenarioTests(_RecoveryCase):
    """The 96% incident with fake resources and a disk model that follows them."""

    TOTAL = 26 * GIB

    def setUp(self):
        super().setUp()
        self.other = 0
        self.cache_mib = 1007
        self.npm_kib = 0
        self.runner.hooks.append(self.model)

    def model(self, args):
        if args[:3] == ["docker", "system", "df"]:
            self.runner.build_cache = (
                [{"Size": f"{self.cache_mib}MiB", "InUse": False, "Shared": False}]
                if self.cache_mib
                else []
            )
        if args[:3] == ["docker", "buildx", "prune"] and "--help" not in args:
            budget = 0
            if "--max-used-space" in args:
                value = args[args.index("--max-used-space") + 1]
                budget = int(value.replace("MiB", ""))
            self.cache_mib = min(self.cache_mib, budget)
        if args[:3] == ["npm", "cache", "clean"]:
            self.npm_kib = 0
            self.runner.du[str(self.npm)] = 0

    def disk(self):
        volumes = sum(
            docker.parse_docker_size(self.runner.volume_sizes[row["Name"]]) // 1024
            for row in self.runner.volumes
        )
        used = self.other + volumes + self.cache_mib * 1024 + self.npm_kib
        item = make_disk()["filesystems"][0]
        item.update(
            total_kib=self.TOTAL,
            used_kib=used,
            available_kib=self.TOTAL - used,
            percent=-(-used * 100 // self.TOTAL),
        )
        return {
            **item,
            "filesystems": [item],
            "measurement_errors": [],
            "complete": True,
        }

    def prepare(self, other_gib, volumes=56, npm_gib=2.5):
        self.other = int(other_gib * GIB)
        for index in range(volumes):
            self.runner.add_anonymous_volume(f"{index:064x}", size="102MB")
        self.npm = self.home / ".npm" / "_cacache"
        self.npm.mkdir(parents=True)
        self.npm_kib = int(npm_gib * GIB)
        self.runner.du[str(self.npm)] = self.npm_kib
        cfg = self.dcfg(
            [STAGE, "package-caches", "docker-build-cache"],
            capabilities={"buildkit": True},
            min_free_gib=4,
            dedicated={
                "buildkit_budget_mib": 1024,
                "cache_budgets_mib": {"npm": 1024},
            },
        )
        ctx = self.ctx(cfg, snapshot=self.make_snapshot(self.active_thread("live")))
        return cfg, ctx

    def sweep(self, cfg, ctx, **kwargs):
        return engine.cleanup(
            cfg, use_lock=False, ctx=ctx, disk_fn=self.disk, force=True, **kwargs
        )

    def test_incident_recovers_to_both_targets_without_manual_steps(self):
        cfg, ctx = self.prepare(15.4)
        self.assertGreaterEqual(self.disk()["percent"], 94)
        self.sweep(cfg, ctx)
        for item in self.runner.volumes:
            self.age(item["Name"], 61)
        # The caches alone ended the critical phase, so normal retention applies.
        self.assertLess(self.disk()["percent"], 85)
        report = self.sweep(cfg, ctx)
        self.assertTrue(report["recovery"]["targets_met"], report["recovery"])
        self.assertLessEqual(self.disk()["percent"], 60)
        self.assertGreaterEqual(self.disk()["available_kib"], 4 * GIB)
        self.assertNotIn("unresolved_pressure", report)

    def test_recovery_stops_once_both_targets_are_met(self):
        cfg, ctx = self.prepare(15.4, npm_gib=0)
        self.cache_mib = 0
        self.other = int(17.5 * GIB)
        self.sweep(cfg, ctx)
        for item in self.runner.volumes:
            self.age(item["Name"], 61)
        # 5.4 GiB of volumes sit on top of 17.5 GiB; keep some when enough is free.
        self.other = int(13 * GIB)
        self.sweep(cfg, ctx)
        self.assertTrue(0 < len(self.runner.volumes) < 56, len(self.runner.volumes))
        self.assertLessEqual(self.disk()["percent"], 60)

    def test_buildkit_steps_below_its_budget_only_as_far_as_needed(self):
        cfg, ctx = self.prepare(14.9, volumes=0, npm_gib=0)
        self.TOTAL = int(26 * GIB)
        with mock.patch.object(
            storage,
            "target_status",
            side_effect=lambda disk, cfg: {
                "reached": self.cache_mib <= 512,
                "percent_ok": self.cache_mib <= 512,
                "min_free_ok": True,
            },
        ):
            self.other = int(23 * GIB)
            report = self.sweep(cfg, ctx)
        action = next(
            row for row in report["executed"] if row["stage"] == "docker-build-cache"
        )
        self.assertEqual([row["budget_mib"] for row in action["passes"]], [1024, 512])
        # The first pass is the one that recovered nothing in the incident.
        self.assertEqual(action["passes"][0]["recovered_kib"], 0)
        self.assertEqual(action["passes"][1]["recovered_kib"], 495 * 1024)
        self.assertEqual(action["recovered_kib"], 495 * 1024)

    def test_normal_pressure_keeps_the_build_cache_budget(self):
        cfg, ctx = self.prepare(19, volumes=0, npm_gib=0)
        self.assertLess(self.disk()["percent"], 85)
        self.sweep(cfg, ctx)
        self.assertEqual(self.cache_mib, 1007)

    def test_unresolvable_pressure_is_reported_loudly(self):
        cfg, ctx = self.prepare(24, volumes=0, npm_gib=0)
        self.runner.add_volume("pgdata")
        self.runner.volume_sizes["pgdata"] = "3GB"
        report = self.sweep(cfg, ctx)
        self.assertIn("CRITICAL", report["unresolved_pressure"])
        self.assertIn("docker-volumes", report["unresolved_pressure"])
        self.assertIn(report["unresolved_pressure"], report["warnings"])
        self.assertGreater(report["recovery"]["still_needed_kib"], 0)
        self.assertFalse(report["recovery"]["targets_met"])
        self.assertIn("pgdata", {row["Name"] for row in self.runner.volumes})


class RecoveryTargetTests(BaseCase):
    def test_deficit_is_the_larger_of_both_targets(self):
        cfg = self.write_config(min_free_gib=4)
        for used, available, needed in (
            (96, 4, 36),  # percentage decides
            (60, 40, 0),
            (61, 39, 1),
        ):
            disk = make_disk()
            disk["filesystems"][0].update(
                used_kib=used * GIB, available_kib=available * GIB
            )
            deficit = storage.recovery_deficit(disk, cfg)
            self.assertEqual(deficit["needed_kib"], needed * GIB)
        disk["filesystems"][0].update(used_kib=1 * GIB, available_kib=3 * GIB)
        deficit = storage.recovery_deficit(disk, cfg)
        self.assertEqual(deficit["filesystems"][0]["for_percent_kib"], 0)
        self.assertEqual(deficit["needed_kib"], GIB)

    def test_thresholds_keep_their_values(self):
        cfg = config.DEFAULT_CONFIG
        self.assertEqual(cfg["target_threshold"], 60)
        self.assertEqual(cfg["min_free_gib"], 3)
        retention = cfg["dedicated"]
        self.assertEqual(retention["retention_minutes"]["anonymous_volumes"], 60)
        self.assertEqual(
            retention["critical_retention_minutes"]["anonymous_volumes"], 15
        )

    def test_docker_sizes(self):
        for text, expected in (
            ("0B", 0),
            ("164.3MB", 164300000),
            ("1.5kB", 1500),
            ("2GiB", 2 * 1024**3),
            ("N/A", None),
            (None, None),
        ):
            self.assertEqual(docker.parse_docker_size(text), expected, text)


class PackageCacheTests(_RecoveryCase):
    def setUp(self):
        super().setUp()
        self.npm_root = self.home / ".npm"
        for path in (
            self.npm_root / "_cacache",
            self.npm_root / "_npx",
            self.runner.pip_cache,
            self.runner.pnpm_store,
            self.runner.uv_cache,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def oversize(self, path, mib=4096):
        self.runner.du[str(path)] = mib * 1024

    def add_process(self, pid, *args, age_minutes=1, environ=b""):
        entry = host.PROC_ROOT / str(pid)
        (entry / "fd").mkdir(parents=True)
        (entry / "cmdline").write_bytes(b"\0".join(a.encode() for a in args) + b"\0")
        (entry / "environ").write_bytes(environ)
        (host.PROC_ROOT / "uptime").write_text("1000000.0 0\n")
        ticks = os.sysconf("SC_CLK_TCK")
        start = int((1000000 - age_minutes * 60) * ticks)
        (entry / "stat").write_text(
            f"{pid} (node (x) y) " + " ".join(["S"] + ["0"] * 18 + [str(start)])
        )
        return entry

    def commands(self, *prefix):
        return [call for call in self.runner.calls if call[: len(prefix)] == [*prefix]]

    def budget(self, report, key):
        return next(row for row in report["cache_budgets"] if row["cache"] == key)

    def test_over_budget_caches_use_native_commands_when_idle(self):
        for path in (
            self.npm_root / "_cacache",
            self.runner.pip_cache,
            self.runner.pnpm_store,
            self.runner.uv_cache,
        ):
            self.oversize(path)
        cfg = self.dcfg(["package-caches"])
        report = self.observe(cfg)
        self.assertEqual(report["failures"], [])
        self.assertEqual(
            self.commands("npm", "cache", "clean"),
            [
                [
                    "npm",
                    "cache",
                    "clean",
                    "--force",
                    "--cache",
                    str(self.npm_root),
                ]
            ],
        )
        self.assertTrue(self.commands("pip", "cache", "purge"))
        self.assertTrue(self.commands("pnpm", "store", "prune"))
        self.assertTrue(self.commands("uv", "cache", "prune"))
        # Never a delete of our own.
        self.assertFalse([c for c in self.runner.calls if Path(c[0]).name == "rm"])
        index = self.runner.calls.index(self.commands("uv", "cache", "prune")[0])
        self.assertEqual(self.runner.envs[index]["UV_LOCK_TIMEOUT"], "20")

    def test_active_install_protects_only_its_own_cache(self):
        self.oversize(self.npm_root / "_cacache")
        self.oversize(self.runner.pip_cache)
        self.add_process(10, "npm install left-pad")
        report = self.observe(self.dcfg(["package-caches"]))
        self.assertFalse(self.commands("npm", "cache", "clean"))
        self.assertTrue(self.commands("pip", "cache", "purge"))
        self.assertIn("npm is active (pid 10)", self.budget(report, "npm")["reasons"])
        self.assertNotIn("left-pad", json.dumps(report))

    def test_install_that_starts_after_planning_is_not_interrupted(self):
        self.oversize(self.npm_root / "_cacache")
        cfg = self.dcfg(["package-caches"])
        with mock.patch.object(
            host,
            "package_manager_activity",
            side_effect=[[], [], ["npm is active (pid 5)"]] + [["npm is active"]] * 9,
        ):
            report = self.observe(cfg)
        self.assertFalse(self.commands("npm", "cache", "clean"))
        self.assertEqual(report["failed"], [])

    def test_long_lived_npm_processes_do_not_block_forever(self):
        self.add_process(10, "npm run dev")
        self.add_process(11, "npm exec some-mcp-server", age_minutes=600)
        self.add_process(12, "node", "/app/server.js", "npm")
        self.assertEqual(host.package_manager_activity("npm"), [])
        self.add_process(13, "npm exec fresh-tool", age_minutes=2)
        self.assertEqual(
            host.package_manager_activity("npm"), ["npm is active (pid 13)"]
        )

    def test_package_manager_detection(self):
        for command, expected in (
            (["node", "/usr/bin/npm", "ci"], ("npm", "ci")),
            (["node", "--max-old-space-size=1", "npm-cli.js", "i"], ("npm", "i")),
            (["python3", "-m", "pip", "install", "x"], ("pip", "install")),
            (["pnpm", "install"], ("pnpm", "install")),
            (["npm exec foo"], ("npm", "exec")),
            (["grep", "npm"], None),
            ([""], None),
        ):
            raw = b"\0".join(part.encode() for part in command)
            self.assertEqual(host._package_manager(raw), expected, command)

    def test_npx_removes_only_idle_old_installs(self):
        root = self.npm_root / "_npx"
        old = utcnow().timestamp() - 86400
        keys = {name: name * 16 for name in "abcd"}
        for name, key in keys.items():
            (root / key).mkdir()
            self.runner.du[str(root / key)] = 1024 * 1024
            if name != "d":
                os.utime(root / key, (old, old))
        (root / "not-a-key").mkdir()
        self.oversize(root)
        self.add_process(
            20, "node", "server.js", environ=f"PATH={root}/{keys['a']}/bin".encode()
        )
        report = self.observe(
            self.dcfg(["package-caches"], dedicated={"cache_budgets_mib": {"npx": 100}})
        )
        call = self.commands("npm", "cache", "npx", "rm")[0]
        self.assertEqual(
            set(call) & set(keys.values()), {keys["b"], keys["c"]}, report["blockers"]
        )
        self.assertNotIn("not-a-key", call)

    def test_npx_without_a_native_command_is_advisory(self):
        self.oversize(self.npm_root / "_npx")
        self.runner.npm_has_npx_rm = False
        report = self.observe(self.dcfg(["package-caches"]))
        row = self.budget(report, "npx")
        self.assertEqual(row["budget_enforcement"], "advisory")
        self.assertIn("no `npm cache npx rm`", " ".join(row["reasons"]))

    def test_missing_tool_does_not_block_other_caches(self):
        self.runner.tools = {"npm", "uv"}
        self.oversize(self.npm_root / "_cacache")
        report = self.observe(self.dcfg(["package-caches"]))
        self.assertTrue(self.commands("npm", "cache", "clean"))
        self.assertEqual(report["failures"], [])
        self.assertIn("not installed", " ".join(self.budget(report, "pip")["reasons"]))

    def test_partial_and_advisory_budgets_say_why(self):
        self.oversize(self.runner.uv_cache)
        opencode = self.home / ".cache" / "opencode"
        opencode.mkdir(parents=True)
        self.oversize(opencode)
        cfg = self.dcfg(["package-caches"])
        report = self.observe(cfg)
        uv = next(row for row in report["executed"] if row.get("key") == "uv")
        self.assertFalse(uv["budget_met"])
        self.assertIn("uv only prunes", uv["note"])
        row = self.budget(report, "opencode")
        self.assertEqual(row["budget_enforcement"], "advisory")
        self.assertTrue(row["reasons"])
        self.assertTrue(opencode.is_dir())
        # A prune that cannot reach the budget is not repeated every sweep.
        self.runner.calls.clear()
        report = self.observe(cfg)
        self.assertFalse(self.commands("uv", "cache", "prune"))
        self.assertIn("already pruned", " ".join(self.budget(report, "uv")["reasons"]))

    def test_uv_lock_timeout_is_busy_not_failed(self):
        self.oversize(self.runner.uv_cache)
        real = self.runner.__class__.__call__

        def locked(runner, args, timeout=60, env=None, cwd=None):
            if list(args)[:3] == ["uv", "cache", "prune"]:
                return proc(args, 2, "", "Timeout (20s) when waiting for lock")
            return real(runner, args, timeout=timeout, env=env)

        with mock.patch.object(self.runner.__class__, "__call__", locked):
            report = self.observe(self.dcfg(["package-caches"]))
        self.assertEqual(report["failed"], [])
        self.assertTrue(
            any(
                row.get("key") == "uv" and row["status"] == "protected"
                for row in report["skipped"]
            )
        )

    def test_unverified_process_table_protects_caches(self):
        self.oversize(self.npm_root / "_cacache")
        with mock.patch.object(host, "PROC_ROOT", self.tmp / "missing-proc"):
            self.observe(self.dcfg(["package-caches"]))
        self.assertFalse(self.commands("npm", "cache", "clean"))

    def test_path_tools_require_trusted_parents_and_recheck_identity(self):
        real_identity = caches.executable_identity.side_effect
        # Use a trusted ancestor to exercise both secure and insecure paths.
        with tempfile.TemporaryDirectory(
            dir=pwd.getpwuid(os.geteuid()).pw_dir
        ) as directory:
            trusted = Path(directory)
            writable = trusted / "writable"
            writable.mkdir(mode=0o777)
            writable.chmod(0o777)
            stored = writable / "npm"
            stored.write_text("#!/bin/sh\nexit 0\n")
            stored.chmod(0o755)
            alias = trusted / "npm"
            alias.symlink_to(stored)
            safe = trusted / "safe"
            safe.mkdir()
            safe_tool = safe / "npm"
            safe_tool.write_text("#!/bin/sh\nexit 0\n")
            safe_tool.chmod(0o755)
            self.assertIsNotNone(real_identity(safe_tool))
            with mock.patch.dict(os.environ, {"PATH": f"{writable}:{safe}"}):
                self.assertEqual(REAL_RESOLVE_TOOL("npm"), str(safe_tool))
            with mock.patch.object(config, "project_root", return_value=safe):
                self.assertIsNone(REAL_RESOLVE_TOOL(str(safe_tool)))
            self.assertIsNone(real_identity(alias))
            self.assertIsNone(REAL_RESOLVE_TOOL(str(stored)))
            project_tool = self.project / "npm"
            project_tool.parent.mkdir(parents=True, exist_ok=True)
            project_tool.write_text("#!/bin/sh\nexit 0\n")
            project_tool.chmod(0o755)
            self.assertIsNone(REAL_RESOLVE_TOOL(str(project_tool)))
        self.oversize(self.npm_root / "_cacache")
        cfg = self.dcfg(["package-caches"])
        original = host.cache_action_blockers

        def changed(action, runner):
            reasons = original(action, runner)
            if action["key"] == "npm":
                caches.executable_identity.side_effect = lambda _path: (
                    "replacement",
                    1,
                    1,
                    1,
                )
            return reasons

        with mock.patch.object(host, "cache_action_blockers", side_effect=changed):
            report = self.observe(cfg)
        self.assertFalse(self.commands("npm", "cache", "clean"))
        self.assertTrue(
            any("executable changed" in failure for failure in report["failures"])
        )

    def test_real_npm_purges_a_disposable_download_cache(self):
        npm = shutil.which("npm")
        if not npm or not caches.executable_identity.side_effect(Path(npm)):
            self.skipTest("trusted npm is required")
        npm_root = self.home / ".npm"
        package = self.tmp / "package"
        package.mkdir()
        (package / "package.json").write_text('{"name":"audit-test","version":"1.0.0"}')
        (package / "payload").write_bytes(os.urandom(2 * 1024 * 1024))
        clean_env = {"PATH": caches.SYSTEM_TOOL_PATH, "HOME": str(self.home)}
        subprocess.run(
            [
                npm,
                "pack",
                str(package),
                "--pack-destination",
                str(self.tmp),
                "--cache",
                str(npm_root),
            ],
            env=clean_env,
            cwd="/",
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                npm,
                "cache",
                "add",
                str(self.tmp / "audit-test-1.0.0.tgz"),
                "--cache",
                str(npm_root),
            ],
            env=clean_env,
            cwd="/",
            check=True,
            capture_output=True,
        )
        target = npm_root / "_cacache"
        self.assertTrue(target.is_dir())
        fake_run = self.runner

        def runner(args, **kwargs):
            if args[0] == npm or args[:2] == ["du", "-sk"]:
                return engine.run(args, **kwargs)
            return fake_run(args, **kwargs)

        fake_resolve = caches.resolve_tool.side_effect
        with (
            mock.patch.dict(os.environ, {"NPM_CONFIG_CACHE": str(npm_root)}),
            mock.patch.object(
                caches,
                "resolve_tool",
                side_effect=lambda name: npm if name == "npm" else fake_resolve(name),
            ),
        ):
            cfg = self.dcfg(
                ["package-caches"], dedicated={"cache_budgets_mib": {"npm": 1}}
            )
            ctx = engine.Context.build(cfg, runner)
            report = engine.cleanup(
                cfg, ctx=ctx, disk_fn=lambda: make_disk(92), use_lock=False
            )
        self.assertFalse(target.exists(), report["cache_budgets"])
        self.assertTrue(any(row.get("key") == "npm" for row in report["executed"]))
        self.assertTrue((package / "payload").is_file())

    def test_excluded_cache_and_untrusted_commands_are_refused(self):
        cache = self.npm_root / "_cacache"
        self.oversize(cache)
        self.observe(
            self.dcfg(["package-caches"], exclusions={"paths": [str(self.npm_root)]})
        )
        self.assertFalse(self.commands("npm", "cache", "clean"))
        cfg = self.dcfg(["package-caches"])
        evil = self.tmp / "npm"
        evil.write_text("#!/bin/sh\n")
        evil.chmod(0o777)
        for tool in (str(evil), "rm", "/bin/rm"):
            with self.assertRaises(MaintenanceError):
                host.native_cache_command("npm", cache, cfg, tool=tool)
        with self.assertRaises(MaintenanceError):
            host.native_cache_command("npm", self.home / ".ssh", cfg, tool="npm")
        with self.assertRaises(MaintenanceError):
            host.native_cache_command(
                "npx", self.npm_root / "_npx", cfg, tool="npm", npx_keys=["../x"]
            )
        self.assertFalse(caches.trusted_executable(evil))


class BuildCacheCommandTests(BaseCase):
    def test_commands(self):
        build = docker.build_prune_command
        self.assertEqual(
            build(24, 1024)[4:],
            [
                "--filter",
                "until=24h",
                "--max-used-space",
                "1024MiB",
                "--builder",
                "default",
            ],
        )
        self.assertNotIn("--filter", build(24, 512, escalate=True))
        self.assertNotIn("--all", build(24, 512, escalate=True))
        self.assertIn("--all", build(24, 0, escalate=True))
        self.assertNotIn("--max-used-space", build(24, 0, escalate=True))

    def test_shared_hosts_never_escalate(self):
        cfg = self.write_config(allow_host_buildkit_prune=True)
        self.assertEqual(len(engine._build_cache_passes(cfg, True)), 1)
        session = self.session(cfg)
        ok, error, _command = docker.prune_build_cache(session, cfg, escalate=True)
        self.assertFalse(ok)
        self.assertIn("dedicated", error)


class ConfigMigrationTests(_RecoveryCase):
    def test_existing_dedicated_config_loads_unchanged_and_stays_off(self):
        raw = copy.deepcopy(config.DEFAULT_CONFIG)
        raw["host_mode"] = "dedicated"
        del raw["automatic_stages"][STAGE]
        for group in ("retention_minutes", "critical_retention_minutes"):
            del raw["dedicated"][group]["anonymous_volumes"]
        cfg, _notes = config.validate_config(raw)
        self.assertFalse(cfg["automatic_stages"][STAGE])
        self.assertEqual(cfg["dedicated"]["retention_minutes"]["anonymous_volumes"], 60)

    def test_stages_command_previews_then_applies_with_a_backup(self):
        self.dcfg()
        path = self.base / "config.json"
        before = path.read_text()
        plan = config.set_automatic_stages([STAGE, "package-caches"])
        self.assertEqual(plan["result"], "planned")
        self.assertEqual(path.read_text(), before)
        done = config.set_automatic_stages([STAGE], apply=True)
        self.assertTrue(done["applied"])
        self.assertEqual(
            json.loads(Path(done["backup"]).read_text()), json.loads(before)
        )
        expected = json.loads(before)
        expected["automatic_stages"][STAGE] = True
        self.assertEqual(json.loads(path.read_text()), expected)
        again = config.set_automatic_stages([STAGE], apply=True)
        self.assertEqual(again["result"], "unchanged")
        for enable, disable in ((["nope"], []), ([STAGE], [STAGE])):
            with self.assertRaises(MaintenanceError):
                config.set_automatic_stages(enable, disable, apply=True)

    def test_inventory_without_new_fields_starts_a_fresh_clock(self):
        self.runner.add_anonymous_volume(A)
        cfg = self.dcfg([STAGE])
        self.observe(cfg)
        path = inventory_mod.inventory_path()
        data = json.loads(path.read_text())
        data.pop("scan_started_at")
        details = data["resources"][f"volume:{A}"]["details"]
        details.pop("unreferenced_since")
        details.pop("last_user")
        path.write_text(json.dumps(data))
        self.observe(cfg)
        self.assertEqual(self.names(), {A})
        self.assertTrue(self.record(A)["details"]["unreferenced_since"])


class ProviderAttributionTests(BaseCase):
    def add_thread(self, task, *sessions):
        conn = sqlite3.connect(self.tmp / "t3" / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            (task, "p", iso(), None, None, "{}"),
        )
        for session in sessions:
            payload = json.dumps({"nativeThreadRef": {"nativeId": session}})
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads "
                "VALUES (?,?,?,?)",
                (session, task, "idle", payload),
            )
        conn.commit()
        conn.close()

    def test_every_provider_session_resolves_and_conflicts_do_not(self):
        self.add_thread("task-1", "codex-1", "claude-1", "open-1")
        self.add_thread("task-2", "codex-2")
        for name, value in (
            ("CODEX_THREAD_ID", "codex-1"),
            ("CLAUDE_CODE_SESSION_ID", "claude-1"),
            ("OPENCODE_SESSION_ID", "open-1"),
        ):
            task, source, _reason = provenance.resolve_task_id({name: value})
            self.assertEqual(task, "task-1")
            self.assertIn(name, source)
        agreeing = {"CODEX_THREAD_ID": "codex-1", "CLAUDE_CODE_SESSION_ID": "claude-1"}
        self.assertEqual(provenance.resolve_task_id(agreeing)[0], "task-1")
        conflict = {"CODEX_THREAD_ID": "codex-2", "CLAUDE_CODE_SESSION_ID": "claude-1"}
        self.assertIsNone(provenance.resolve_task_id(conflict)[0])
        self.assertIsNone(provenance.resolve_task_id({"CODEX_THREAD_ID": "x"})[0])

    def test_event_ledger_links_an_anonymous_volume_to_its_container(self):
        self.runner.add_event(
            "container",
            "create",
            "1" * 64,
            name="db",
            **{
                "io.t3code.task-id": "task-1",
                "io.t3code.provenance": "cli-wrapper",
            },
        )
        self.runner.add_event("volume", "mount", A, container="1" * 64)
        self.runner.add_event("volume", "mount", B, container="2" * 64)
        self.runner.add_event(
            "container", "exec_create: sh -c secret", "1" * 64, name="db"
        )
        ledger = self.tmp / "events.json"
        lines = [json.dumps(row) for row in self.runner.events]
        provenance.ingest_docker_events(lines, path=ledger)
        records = json.loads(ledger.read_text())["records"]
        self.assertEqual(records[f"volume:{A}"]["task_id"], "task-1")
        self.assertNotIn(f"volume:{B}", records)
        self.assertNotIn("secret", ledger.read_text())


class DocumentationTests(unittest.TestCase):
    def test_example_config_matches_the_defaults(self):
        root = TESTS.parent
        example = json.loads((root / "config.example.json").read_text())
        self.assertIn(STAGE, example["automatic_stages"])
        cfg, _notes = config.validate_config(example)
        self.assertEqual(cfg["dedicated"]["retention_minutes"]["anonymous_volumes"], 60)
        readme = (root / "README.md").read_text()
        self.assertTrue(re.search(r"stages --enable anonymous-volumes", readme))


if __name__ == "__main__":
    unittest.main()
