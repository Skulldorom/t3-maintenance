"""Docker resources follow the life of the tasks that made them."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import unittest
from datetime import timedelta
from unittest import mock

from test_maintenance import FakeRunner, proc
from test_workspaces import WorkspaceCase

from t3maintenance import dockercli, engine, provenance, resources, taskdocker
from t3maintenance.util import (
    MaintenanceError,
    atomic_write_json,
    iso,
    load_json,
    utcnow,
)

TASK = "io.t3code.task-id"
PROJECT = "com.docker.compose.project"


def ident(number):
    return f"{number:064x}"


class Docker(FakeRunner):
    """Adds what the policy needs: joined networks, start and named images."""

    def join(self, container, network):
        for item in self.containers:
            if item["Id"] == container:
                joined = item.setdefault("NetworkSettings", {"Networks": {}})
                joined["Networks"]["net"] = {"NetworkID": network}

    def __call__(self, args, timeout=60, env=None, cwd=None):
        if args[:2] == ["docker", "start"]:
            self.calls.append(args)
            if getattr(self, "start_fails", False):
                return proc(args, 1, "", "No such container")
            for item in self.containers:
                if item["Id"] == args[2]:
                    item["State"].update(Running=True, Status="running")
            return proc(args, 0)
        if args[:3] == ["docker", "image", "rm"]:
            self.calls.append(args)
            for item in list(self.images):
                if args[-1] in item["RepoTags"]:
                    item["RepoTags"].remove(args[-1])
                    if not item["RepoTags"]:
                        self.images.remove(item)
                    return proc(args, 0)
                if args[-1] == item["Id"]:
                    self.images.remove(item)
                    return proc(args, 0)
            return proc(args, 1, "", "No such image")
        if args[:3] == ["docker", "buildx", "prune"] and "--help" not in args:
            self.build_cache = []
        return super().__call__(args, timeout, env, cwd)

    def changes(self):
        verbs = {"rm", "stop", "start", "prune"}
        return [
            call
            for call in self.calls
            if verbs & set(call[1:3]) and "--help" not in call
        ]


class TaskDockerCase(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(provenance.release_notes)
        self.docker = Docker(self.tmp)
        self.local_patch = mock.patch.object(
            provenance, "_reaches_local_daemon", return_value=True
        )
        self.local_patch.start()
        self.addCleanup(self.stop_local_patch)
        self.sql(
            f"CREATE TABLE {taskdocker.ITEMS} (thread_id TEXT, type TEXT, "
            "updated_at TEXT, payload_json TEXT)"
        )
        # A policy that was there before every resource of these tests.
        self.policy_since(days=365)

    def stop_local_patch(self):
        if self.local_patch:
            self.local_patch.stop()
            self.local_patch = None

    def policy_since(self, **span):
        path = taskdocker.state_path()
        state = load_json(path, missing_ok=True) or {}
        state["since"] = iso(utcnow() - timedelta(**span))
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, state)

    def sweep(self, apply=True):
        return taskdocker.sweep(self.cfg, self.docker, apply=apply)

    def command(self, thread, text, *, hours=48.0, seconds=30):
        """A command T3 recorded. Containers in these tests are 48 hours old."""
        start = utcnow() - timedelta(hours=hours, seconds=seconds / 2)
        end = start + timedelta(seconds=seconds)
        self.sql(
            f"INSERT INTO {taskdocker.ITEMS} VALUES (?,?,?,?)",
            thread,
            "command_execution",
            iso(end),
            json.dumps(
                {"input": text, "startedAt": iso(start), "completedAt": iso(end)}
            ),
        )

    def stack(self, task, *, number=1, name="app", labels=None, running=True):
        """A container with a network, a named volume and its own image."""
        labels = {TASK: task} if labels is None else labels
        box, net, image = ident(number), ident(number + 100), f"sha256:{ident(number)}"
        self.docker.add_volume(f"{name}-data", labels=dict(labels))
        self.docker.add_network(net, f"{name}-net", labels=dict(labels))
        self.docker.add_image(image, tags=[f"{name}:test"])
        mount = {"Type": "volume", "Name": f"{name}-data", "Source": "/x"}
        self.docker.add_container(
            box, name, running=running, labels=labels, image=image, mounts=[mount]
        )
        self.docker.join(box, net)
        if task:
            made = {"image": [f"{name}:test"]}
            self.note(task, builds=True, image=image, makes=made)
        return box

    def note(self, task, *, hours=48.0, seconds=30, live=False, **row):
        """What the wrapper noted about a command that has ended since."""
        start = utcnow() - timedelta(hours=hours, seconds=seconds / 2)
        state = taskdocker.load_state()
        state["notes"][f"note-{len(state['notes'])}"] = {
            "task": task,
            "at": iso(start),
            "end": iso(start + timedelta(seconds=seconds)),
            "live": live,
            "timed": True,
            **row,
        }
        atomic_write_json(taskdocker.state_path(), state)

    def forget_recent_use(self):
        """As if the grace period had passed since the last command."""
        provenance.release_notes()
        state = taskdocker.load_state()
        done = taskdocker._absorb_notes(state)
        state["active"] = {}
        taskdocker._save(state, done)

    def left(self):
        return [
            len(rows)
            for rows in (
                self.docker.containers,
                self.docker.networks,
                self.docker.volumes,
                self.docker.images,
            )
        ]

    def reasons(self, report):
        return {
            row["path"]: row["reason"]
            for key in ("protected", "needs_approval")
            for row in report[key]
        }


class LifecycleTests(TaskDockerCase):
    def test_everything_a_finished_task_left_is_removed_once(self):
        self.thread("done", None)
        self.stack("done")
        self.docker.add_volume("unrelated")
        preview = self.sweep(apply=False)
        self.assertEqual(len(preview["eligible"]), 4, preview)
        self.assertEqual(self.docker.changes(), [])
        report = self.sweep()
        self.assertEqual(report["errors"], [])
        self.assertEqual(len(report["removed"]), 4)
        self.assertEqual(self.left(), [0, 0, 1, 0])
        self.assertEqual(self.docker.volumes[0]["Name"], "unrelated")
        notes = taskdocker.removed("done")
        self.assertEqual(len(notes), 4)
        self.assertEqual(notes[-1]["tags"], ["app:test"])
        # Running it again finds nothing to do and changes nothing.
        self.docker.calls.clear()
        self.assertEqual(self.sweep()["removed"], [])
        self.assertEqual(self.docker.changes(), [])

    def test_open_or_just_settled_tasks_keep_their_resources(self):
        self.thread("open", None, settled=None)
        self.thread("fresh", None, settled=0.5)
        self.stack("open")
        self.stack("fresh", number=2, name="web")
        report = self.sweep()
        self.assertEqual(report["removed"], [])
        self.assertEqual(len(report["protected"]), 8)
        self.assertIn("settled too recently", self.reasons(report)["container:web"])
        self.cfg["docker"]["settled_grace_minutes"] = 10
        self.sweep()
        self.assertEqual([c["Name"] for c in self.docker.containers], ["/app"])

    def test_it_runs_whatever_the_disk_usage_and_before_workspaces(self):
        self.cfg["automatic_stages"]["task-docker"] = True
        self.thread("done", None)
        self.stack("done")
        self.docker.set_disk(5, 9 * 1024 * 1024)
        with mock.patch.object(engine.workspaces, "sweep") as later:
            later.return_value = {"errors": [], "removed": []}
            report = engine.lifecycle_sweep(self.cfg, self.docker, apply=True)
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.left(), [0, 0, 0, 0])
        self.assertEqual(next(iter(report["stages"])), "task-docker")

    def test_subagents_and_their_parents_protect_each_other(self):
        lineage = {"parentThreadId": "parent", "relationshipToParent": "subagent"}
        self.thread("parent", None, settled=None)
        self.thread("child", None, lineage=lineage)
        self.stack("child")
        self.assertIn("task parent", self.reasons(self.sweep())["container:app"])
        self.stack("parent", number=2, name="web")
        self.sql(
            "UPDATE orchestration_v2_projection_threads SET updated_at = updated_at"
        )
        self.assertEqual(self.left()[0], 2)

    def test_a_volume_keeps_its_owner_when_its_container_is_gone(self):
        self.thread("open", None, settled=None)
        self.docker.add_anonymous_volume("a" * 64)
        self.docker.volumes[0]["CreatedAt"] = iso(utcnow() - timedelta(hours=48))
        mount = {"Type": "volume", "Name": "a" * 64, "Source": "/x"}
        image = f"sha256:{ident(1)}"
        self.docker.add_image(image, tags=["base:1"])
        self.docker.add_container(
            ident(1), "db", labels={TASK: "open"}, mounts=[mount], image=image
        )
        self.sweep()
        self.docker.containers.clear()
        report = self.sweep()
        self.assertIn("task open", self.reasons(report)[f"volume:{'a' * 12}"])
        self.sql(
            "UPDATE orchestration_v2_projection_threads SET payload_json = "
            "json_set(payload_json, '$.settledOverride', 'settled', '$.settledAt', ?), "
            "updated_at = ?",
            *[iso(utcnow() - timedelta(hours=9))] * 2,
        )
        self.sql("UPDATE orchestration_v2_projection_runs SET status = 'completed'")
        self.sweep()
        self.assertEqual(self.docker.volumes, [])

    def test_build_cache_goes_when_no_open_task_builds(self):
        cache = {"Size": "5MB", "InUse": "false", "Shared": "false"}
        self.docker.build_cache = [cache]
        self.thread("open", None, settled=None)
        self.command("open", "docker build -t x .", hours=1)
        self.sweep()
        self.assertEqual(self.docker.build_cache, [cache])
        self.sql(f"DELETE FROM {taskdocker.ITEMS}")
        report = self.sweep()
        self.assertEqual(self.docker.build_cache, [])
        self.assertEqual(report["removed"][0]["kind"], "build-cache")

    def test_a_noted_build_of_an_open_task_keeps_the_cache(self):
        cache = {"Size": "5MB", "InUse": "false", "Shared": "false"}
        self.docker.build_cache = [cache]
        self.thread("open", None, settled=None)
        self.policy_since(days=365)
        self.note("open", builds=True)
        self.sweep()
        self.assertEqual(self.docker.build_cache, [cache])


class ProtectionTests(TaskDockerCase):
    def setUp(self):
        super().setUp()
        self.thread("done", None)

    def test_persistent_resources_stay(self):
        self.stack("done")
        for name, value in (
            ("persistent", "true"),
            ("persistent", "yes"),
            ("role", "database"),
            ("pinned", "true"),
            ("shared", "true"),
            ("disposable", "false"),
        ):
            with self.subTest(f"{name}={value}"):
                labels = {TASK: "done", f"io.t3code.{name}": value}
                self.docker.containers[0]["Config"]["Labels"] = labels
                self.assertEqual(self.sweep()["removed"], [])
                self.assertEqual(self.left(), [1, 1, 1, 1])
        self.docker.containers[0]["Config"]["Labels"] = {TASK: "done"}
        with mock.patch.dict(self.cfg["exclusions"], {"containers": ["app"]}):
            self.assertEqual(self.sweep()["removed"], [])
        # Only the volume is persistent: its container can go.
        self.docker.volumes[0]["Labels"]["io.t3code.persistent"] = "true"
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 1, 0])

    def test_a_person_can_keep_and_release(self):
        self.stack("done")
        taskdocker.choose(
            self.cfg, "keep", ["container:app"], "demo", self.docker, apply=True
        )
        self.assertIn("demo", self.reasons(self.sweep())["container:app"])
        self.assertEqual(self.left(), [1, 1, 1, 1])
        taskdocker.choose(
            self.cfg, "unkeep", ["container:app"], "", self.docker, apply=True
        )
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0])
        with self.assertRaisesRegex(MaintenanceError, "nothing to keep"):
            taskdocker.choose(
                self.cfg, "keep", ["container:x"], "", self.docker, apply=True
            )

    def test_what_an_open_task_shares_stays(self):
        self.thread("open", None, settled=None)
        box = self.stack("done")
        image = self.docker.containers[0]["Image"]
        self.docker.add_container(ident(9), "other", labels={TASK: "open"}, image=image)
        self.docker.join(ident(9), self.docker.networks[0]["Id"])
        self.sweep()
        self.assertEqual([c["Id"] for c in self.docker.containers], [ident(9)])
        self.assertEqual(self.left(), [1, 1, 0, 1])
        self.assertNotEqual(box, ident(9))

    def test_an_image_an_open_task_runs_by_name_stays(self):
        self.stack("done")
        self.thread("open", None, settled=None)
        self.command("open", "cd x && docker run --rm \\\n  app:test true", hours=1)
        report = self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 1])
        self.assertIn("task open", self.reasons(report)["image:app:test"])
        self.sql(
            f"UPDATE {taskdocker.ITEMS} SET payload_json = ?",
            '{"input": "docker rmi app:test"}',
        )
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0])

    def test_one_kept_service_keeps_its_stack(self):
        labels = {TASK: "done", PROJECT: "shop"}
        self.stack("done", labels=labels)
        self.stack("done", number=2, name="web", labels=labels)
        self.docker.containers[0]["Config"]["Labels"] = {
            **labels,
            "io.t3code.persistent": "true",
        }
        self.assertEqual(self.sweep()["removed"], [])
        self.assertEqual(self.left(), [2, 2, 2, 2])

    def test_unknown_resources_and_unknown_tasks_wait_for_a_person(self):
        self.stack("vanished")
        self.stack("", number=2, name="web", labels={})
        report = self.sweep()
        self.assertEqual(report["removed"], [])
        self.assertEqual(len(report["needs_approval"]), 8, report)
        self.assertIn("no longer knows", self.reasons(report)["container:app"])
        self.assertIn("no task is known", self.reasons(report)["container:web"])

    def test_data_outside_docker_and_foreign_networks_stay(self):
        self.stack("done")
        self.docker.volumes[0]["Options"] = {"type": "nfs", "device": ":/data"}
        self.docker.networks[0]["Driver"] = "macvlan"
        self.sweep()
        self.assertEqual(self.left(), [0, 1, 1, 0])

    def test_damaged_state_or_unreadable_t3_removes_nothing(self):
        self.stack("done")
        taskdocker.state_path().write_text("{broken")
        with self.assertRaises(MaintenanceError):
            self.sweep()
        taskdocker.state_path().write_text('{"kept": []}')
        with self.assertRaises(MaintenanceError):
            self.sweep()
        taskdocker.state_path().unlink()
        self.sql("DROP TABLE orchestration_v2_projection_runs")
        with self.assertRaises(MaintenanceError):
            self.sweep()
        self.assertEqual(self.docker.changes(), [])


class LegacyTests(TaskDockerCase):
    """Resources from before the policy, which carry no note of their task."""

    def setUp(self):
        super().setUp()
        self.policy_since(days=0)
        self.thread("done", None)

    def test_old_data_and_old_running_containers_need_one_approval(self):
        self.stack("done")
        image = self.docker.containers[0]["Image"]
        self.docker.add_container(
            ident(5), "stopped", labels={TASK: "done"}, image=image
        )
        report = self.sweep()
        # Files inside a container are data too, so a stopped one waits as well.
        self.assertEqual(report["removed"], [])
        self.assertIn("older than", self.reasons(report)["container:stopped"])
        self.docker.containers.pop()
        preview = taskdocker.choose(
            self.cfg, "approve", ["container:app"], "", self.docker, apply=False
        )
        self.assertEqual(len(preview["resources"]), 2, "a container goes with its data")
        self.assertEqual(self.sweep()["removed"], [])
        taskdocker.choose(
            self.cfg, "approve", ["container:app"], "", self.docker, apply=True
        )
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0])

    def test_an_approval_covers_only_the_instance_it_named(self):
        self.stack("done")
        taskdocker.choose(
            self.cfg, "approve", ["task:done"], "", self.docker, apply=True
        )
        self.docker.volumes[0]["CreatedAt"] = iso(utcnow() - timedelta(days=3))
        report = self.sweep()
        self.assertEqual(self.left()[2], 1)
        self.assertIn("volume:app-data", self.reasons(report))

    def test_an_approval_never_overrides_an_open_task(self):
        self.thread("open", None, settled=None)
        self.stack("open")
        with self.assertRaisesRegex(MaintenanceError, "nothing to approve"):
            taskdocker.choose(
                self.cfg, "approve", ["container:app"], "", self.docker, apply=True
            )
        self.stack("done", number=2, name="web")
        taskdocker.choose(
            self.cfg, "approve", ["task:done"], "", self.docker, apply=True
        )
        self.resume("done")
        self.assertEqual(self.sweep()["removed"], [])

    def test_history_names_the_task_of_an_unlabelled_resource(self):
        self.policy_since(days=365)
        self.docker.add_container(ident(1), "pg-test")
        self.docker.add_container(ident(2), "mystery")
        self.command("done", "docker run -d --name pg-test postgres")
        report = self.sweep()
        self.assertEqual([c["Name"] for c in self.docker.containers], ["/mystery"])
        # Something ran at the time, but nothing says it made this one.
        self.assertEqual(list(report["needs_approval"][0]["tasks"]), ["done"])

    def test_history_of_another_daemon_makes_nothing_here(self):
        run = "docker run -d --name pg-test postgres"
        for text in (
            f"DOCKER_HOST=tcp://10.0.0.5:2375 {run}",
            f"export DOCKER_HOST='ssh://build.example'\n{run}",
            f"DOCKER_HOST=unix:///tmp/forwarded.sock {run}",
            f"DOCKER_CONTEXT=build {run}",
            f"DOCKER_CONFIG=/other {run}",
            f"docker context use build && {run}; docker context use default",
            f"eval $(docker-machine env build); {run}",
            f"bash -c 'export DOCKER_HOST=tcp://x:1; {run}'",
            run.replace("docker", "docker -H tcp://x:1"),
            run.replace("docker", "docker --host=unix:///tmp/forwarded.sock"),
            run.replace("docker", "docker --context build"),
            run.replace("docker", "docker -Htcp://10.0.0.5:2375"),
            run.replace("docker", "docker -DH tcp://10.0.0.5:2375"),
            run.replace("docker", "docker -cbuild"),
            f"set -gx DOCKER_HOST tcp://x:1; {run}",
            f"read DOCKER_HOST < host; {run}",
            f'"DOCKER_HOST"=tcp://x:1 {run}',
            "docker buildx build --builder far -t web .",
            "BUILDX_BUILDER=far docker build -t web .",
            "docker buildx use far; docker build -t web .",
            run.replace("docker", "docker --config /other"),
            "docker --context build compose -p shop up -d",
            "docker --context build build -t web .",
        ):
            with self.subTest(text):
                found = dockercli.commands(text)
                self.assertTrue(found)
                for command in found:
                    self.assertFalse(command.makes or command.builds or command.tags)
                    self.assertFalse(command.compose or command.project)
        for text in (
            f"DOCKER_HOST=unix:///var/run/docker.sock {run}",
            f'export DOCKER_HOST="unix:///run/docker.sock"; {run}',
            f"DOCKER_HOST= DOCKER_CONTEXT=default {run}",
            f"docker context use default; {run}",
            run.replace("docker", "docker --context default"),
            run.replace("docker", "docker -D -Hunix:///run/docker.sock"),
            f'echo "$DOCKER_HOST ${{DOCKER_HOST:-none}}"; {run}',
        ):
            with self.subTest(text):
                (command,) = dockercli.commands(text)
                self.assertEqual(command.makes["container"], {"pg-test"})
        self.docker.add_container(ident(1), "pg-test")
        self.command("done", f"DOCKER_HOST=tcp://10.0.0.5:2375 {run}")
        self.assertEqual(self.sweep()["needs_approval"][0]["path"], "container:pg-test")
        self.assertEqual(len(self.docker.containers), 1)

    def test_a_hidden_remote_command_makes_nothing_here(self):
        """The text does not show that a sourced file chose another daemon."""
        self.docker.add_container(ident(1), "pg-test")
        self.command("done", ". ./remote.env; docker run -d --name pg-test postgres")
        self.note("done", elsewhere=True, uses=["pg-test", "postgres"])
        report = self.sweep()
        self.assertEqual(len(self.docker.containers), 1)
        self.assertEqual(report["needs_approval"][0]["path"], "container:pg-test")

    def test_an_approval_lists_each_resource_once(self):
        self.stack(None, labels={})
        report = taskdocker.choose(
            self.cfg,
            "approve",
            ["volume:app-data", "container:app", "volume:app-data"],
            "",
            self.docker,
            apply=False,
        )
        paths = [row["path"] for row in report["resources"]]
        self.assertEqual(sorted(paths), ["container:app", "volume:app-data"])

    def test_history_finds_the_build_of_an_untagged_image(self):
        for number, hours in ((1, 48), (2, 90)):
            self.docker.add_image(f"sha256:{ident(number)}", age_hours=hours)
            self.docker.images[-1]["RepoTags"] = []
        self.command("done", "docker build -f api/Dockerfile . > /tmp/log 2>&1")
        self.sweep()
        self.assertEqual([i["Id"] for i in self.docker.images], [f"sha256:{ident(2)}"])

    def test_every_task_that_ran_docker_then_has_to_be_finished(self):
        self.docker.add_container(ident(1), "pg-test")
        self.thread("open", None, settled=None)
        self.command("done", "docker run -d --name pg-test postgres")
        self.command("open", "docker compose up -d")
        self.assertIn("task open", self.reasons(self.sweep())["container:pg-test"])

    def test_a_late_history_is_asked_again(self):
        self.policy_since(days=365)
        self.docker.add_container(ident(1), "pg-test")
        self.docker.containers[0]["Created"] = iso(utcnow() - timedelta(minutes=5))
        self.sweep()
        self.command("done", "docker run -d --name pg-test postgres", hours=5 / 60)
        self.sweep()
        self.assertEqual(self.docker.containers, [])


class RaceTests(TaskDockerCase):
    def setUp(self):
        super().setUp()
        self.thread("done", None)
        self.stack("done")

    def at(self, words, action):
        fired = []

        def hook(args):
            if args[1 : 1 + len(words)] == words and not fired:
                fired.append(args)
                action()

        self.docker.hooks.append(hook)
        return fired

    def test_a_task_that_resumes_while_stopping_gets_its_stack_back(self):
        self.assertFalse(self.at(["stop"], lambda: self.resume("done")))
        report = self.sweep()
        self.assertIn("started again", report["errors"][0])
        self.assertEqual(self.left(), [1, 1, 1, 1])
        self.assertTrue(self.docker.containers[0]["State"]["Running"])

    def test_a_failed_restart_is_reported(self):
        self.at(["stop"], lambda: self.resume("done"))
        self.docker.start_fails = True
        report = self.sweep()
        self.assertIn("could not be started again", report["errors"][0])
        self.assertNotIn("were started again", report["errors"][0])
        self.assertEqual(self.left(), [1, 1, 1, 1])

    def test_a_use_while_stopping_brings_the_stack_back(self):
        self.thread("open", None, settled=None)
        note = {"uses": ["app-data"]}
        self.at(["stop"], lambda: os.close(taskdocker.note("open", note)))
        report = self.sweep()
        self.assertIn("started again", report["errors"][0])
        self.assertEqual(self.left(), [1, 1, 1, 1])

    def test_an_interrupted_removal_is_undone_for_a_resumed_task(self):
        def die():
            raise KeyboardInterrupt

        self.at(["rm"], die)
        with self.assertRaises(KeyboardInterrupt):
            self.sweep()
        self.assertFalse(self.docker.containers[0]["State"]["Running"])
        self.resume("done")
        report = self.sweep()
        self.assertIn("interrupted cleanup", report["errors"][0])
        self.assertTrue(self.docker.containers[0]["State"]["Running"])
        self.assertEqual(self.sweep()["errors"], [])

    def test_a_docker_command_after_the_first_look_protects(self):
        # Sizes are read between the first look and the removal.
        fired = self.at(["system", "df"], lambda: os.close(taskdocker.note("done", {})))
        report = self.sweep()
        self.assertTrue(fired)
        self.assertEqual(report["removed"], [])
        self.assertEqual(self.docker.changes(), [])
        reason = self.reasons(self.sweep())["container:app"]
        self.assertIn("used Docker less than 60 minutes ago", reason)

    def test_a_docker_command_waits_for_a_removal(self):
        order = []

        def start():
            with taskdocker.lock(shared=True, seconds=30):
                order.append("command")

        threads = []

        def launch():
            threads.append(threading.Thread(target=start))
            threads[0].start()
            time.sleep(0.2)

        self.at(["stop"], launch)
        self.docker.hooks.append(
            lambda args: order.append("volume")
            if args[1:3] == ["volume", "rm"]
            else None
        )
        self.sweep()
        threads[0].join()
        self.assertEqual(order, ["volume", "command"])

    def test_a_failure_stops_the_group_and_the_next_run_finishes(self):
        self.docker.command_failures.add("docker rm")
        report = self.sweep()
        self.assertIn("injected failure", report["errors"][0])
        self.assertEqual(self.left(), [1, 1, 1, 1])
        self.docker.command_failures.clear()
        self.assertEqual(self.sweep()["errors"], [])
        self.assertEqual(self.left(), [0, 0, 0, 0])

    def test_a_stop_request_ends_between_groups(self):
        self.stack("done", number=2, name="web")
        self.addCleanup(setattr, resources, "_stopping", False)
        self.at(["rm"], lambda: setattr(resources, "_stopping", True))
        with self.assertRaisesRegex(MaintenanceError, "stopped on request"):
            self.sweep()
        self.assertEqual(self.left()[:3], [1, 1, 1])

    def test_a_resumed_task_starts_afresh_and_is_cleaned_up_again(self):
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0])
        self.resume("done")
        self.stack("done")
        self.sweep()
        self.assertEqual(self.left(), [1, 1, 1, 1])


class WrapperTests(TaskDockerCase):
    def announce(self, *argv, **env):
        return provenance.announce(list(argv), {**env}, "docker", "done")

    def docker_program(self, current):
        """Stands in for Docker's own choice of the daemon."""
        path = self.tmp / "docker-cli"
        path.write_text(
            f"#!/bin/sh\nhost=${{DOCKER_HOST:-{current}}}\n"
            'if [ "$1" = --host ]; then host=$2; fi\necho "$host"\n'
        )
        path.chmod(0o755)
        return str(path)

    def test_a_command_for_another_daemon_is_unchanged_and_makes_nothing(self):
        self.stop_local_patch()
        self.thread("done", None)
        local = f"unix://{self.runner.socket}"
        remote = "tcp://10.0.0.5:2375"
        for current, options, env, reached in (
            (local, [], {}, True),
            (local, [], {"DOCKER_HOST": remote}, False),
            (local, ["--host", remote], {}, False),
            (remote, ["--host", local], {}, True),
            (remote, [], {}, False),
            ("unix:///tmp/forwarded.sock", [], {}, False),
            ("", [], {}, False),
        ):
            real = self.docker_program(current)
            with self.subTest(current=current, options=options, env=env):
                extra = provenance.announce([*options, "build", "."], env, real, "done")
                self.assertEqual(bool(extra), reached)
                provenance.announce(
                    [*options, "run", "--name", "web", "-v", "d:/d", "img"],
                    env,
                    real,
                    "done",
                )
                provenance.announce(
                    [*options, "compose", "-p", "shop", "up"], env, real, "done"
                )
                provenance.release_notes()
                rows = [
                    json.loads(path.read_text())
                    for path in taskdocker.notes_dir().glob("*.json")
                ]
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertEqual(bool(row.get("elsewhere")), not reached)
                    if not reached:
                        self.assertFalse({"makes", "tags"} & set(row))
                # What was used still protects, if the daemon was local after all.
                self.assertIn("shop", [row.get("project") for row in rows])
                self.assertEqual(sum(bool(row.get("builds")) for row in rows), 1)
                self.assertIn(["d", "img", "web"], [row.get("uses") for row in rows])
                for path in taskdocker.notes_dir().iterdir():
                    path.unlink()
        for broken in ("/nonexistent/docker", "/bin/false"):
            self.assertFalse(provenance._reaches_local_daemon(broken, [], {}))

    def test_an_unanswered_check_keeps_what_an_open_task_uses(self):
        self.stop_local_patch()
        self.thread("done", None)
        self.thread("open", None, settled=None)
        self.docker.add_container(
            ident(1), "shop-web-1", labels={TASK: "done", PROJECT: "shop"}
        )
        slow = subprocess.TimeoutExpired("docker", 5)
        with mock.patch.object(provenance.subprocess, "run", side_effect=slow):
            provenance.announce(["compose", "-p", "shop", "start"], {}, "d", "open")
        for _ in range(2):  # While it runs, and afterwards.
            reasons = self.reasons(self.sweep())
            self.assertIn("task open", reasons["container:shop-web-1"])
            provenance.release_notes()

    def test_old_notes_about_other_daemons_are_folded(self):
        for _ in range(5):
            self.note("done", elsewhere=True, uses=["web"])
        self.note("done", hours=1, elsewhere=True, uses=["web"])
        rows = self.notes()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["elsewhere"] for row in rows))

    def compose_project(self):
        labels = {PROJECT: "shop", f"{PROJECT}.working_dir": "/srv/shop"}
        self.docker.add_container(ident(1), "shop-web-1", labels=labels)
        self.docker.add_network(
            ident(2), "shop_default", age_hours=48, labels={PROJECT: "shop"}
        )

    def test_a_folded_note_about_another_daemon_still_makes_nothing(self):
        self.thread("done", None)
        self.compose_project()
        self.note("done", elsewhere=True, project="shop", directory="/srv/shop")
        for _ in range(2):
            self.assertEqual(self.sweep()["errors"], [])
            (name,) = taskdocker.load_state()["notes"]
            self.assertTrue(name.startswith("use-"))
        self.assertEqual(self.left()[:2], [1, 1])

    def test_a_project_whose_names_are_unknown_does_not_stop_the_stage(self):
        """Compose read its file from standard input, which is not ours."""
        self.thread("done", None)
        self.compose_project()
        self.note("done", project="shop")
        self.assertEqual(self.sweep()["errors"], [])
        self.assertEqual(self.left()[:2], [1, 1])

    def test_a_build_in_another_builder_makes_no_image_here(self):
        home = self.tmp / "docker-home"
        (home / "buildx").mkdir(parents=True)
        for argv, env, current, extra in (
            (["build", "-t", "web", "."], {}, None, True),
            (["build", "-t", "web", "."], {}, '{"Name": ""}', True),
            (["build", "-t", "web", "."], {}, '{"Name": "far"}', False),
            (["build", "-t", "web", "."], {}, "broken", False),
            (["build", "--builder", "default", "."], {}, '{"Name": "far"}', True),
            (["buildx", "build", "--builder", "far", "-t", "w", "."], {}, None, False),
            (["buildx", "build", "--builder=far", "."], {}, None, False),
            (["build", "-t", "web", "."], {"BUILDX_BUILDER": "far"}, None, False),
        ):
            with self.subTest(argv=argv, env=env, current=current):
                path = home / "buildx" / "current"
                path.unlink(missing_ok=True)
                if current is not None:
                    path.write_text(current)
                env = {"DOCKER_CONFIG": str(home), **env}
                self.assertEqual(bool(self.announce(*argv, **env)), extra)
                provenance.release_notes()
                (note,) = taskdocker.notes_dir().glob("*.json")
                row = json.loads(note.read_text())
                self.assertEqual(bool(row.get("elsewhere")), not extra)
                self.assertEqual("makes" in row, extra and "-t" in argv)
                note.unlink()

    def test_options_before_the_command_never_hide_it(self):
        for options in (
            ["-D"],
            ["--debug", "--tls", "--tlsverify"],
            ["-Hunix:///run/docker.sock"],
            ["-DH", "unix:///run/docker.sock"],
            ["-lerror", "-cdefault"],
            ["-D", "--log-level=error"],
        ):
            argv = [*options, "run", "--name", "web", "img"]
            self.assertEqual(provenance._docker_command_index(argv), len(options))
            self.announce(*argv)
            self.assertEqual(self.notes()[-1]["makes"]["container"], ["web"])

    def test_a_socket_that_is_not_the_native_daemon_is_not_local(self):
        self.stop_local_patch()
        real = self.docker_program(f"unix://{self.runner.socket}")
        self.assertTrue(provenance._reaches_local_daemon(real, [], {}))
        with mock.patch.object(
            provenance.docker, "verify_local_daemon", return_value=(False, "proxy")
        ):
            self.assertFalse(provenance._reaches_local_daemon(real, [], {}))

    def notes(self):
        state = taskdocker.load_state()
        taskdocker._absorb_notes(state)
        return list(state["notes"].values())

    def test_builds_note_their_image(self):
        self.thread("done", None)
        flag, path = self.announce("build", ".")
        self.assertEqual(flag, "--iidfile")
        image = f"sha256:{ident(7)}"
        with open(path, "w") as handle:
            handle.write(image)
        self.docker.add_image(image)
        self.docker.images[0]["RepoTags"] = []
        key = f"image:{ident(7)[:12]}"
        self.assertIn("command is running", self.reasons(self.sweep())[key])
        provenance.release_notes()
        # The wrapper's own note protects it for the grace period.
        self.assertIn("used Docker", self.reasons(self.sweep())[key])
        self.forget_recent_use()
        self.sweep()
        self.assertEqual(self.docker.images, [])
        self.assertEqual(os.listdir(taskdocker.notes_dir()), [])

    def test_builds_that_write_no_image_are_left_alone(self):
        for argv in (
            ["build", "-o", "out", "."],
            ["build", "-oout", "."],
            ["build", "-qo", "out", "."],
            ["build", "--output=type=local,dest=out", "."],
            ["buildx", "build", "--output", "type=tar,dest=x", "."],
            ["build", "--iidfile", "x", "."],
            ["build", "--check", "."],
            ["buildx", "build", "--help"],
        ):
            with self.subTest(argv):
                self.assertEqual(self.announce(*argv), [])

    def test_notes_hold_names_and_no_secrets(self):
        self.announce(
            *("run", "-itd", "--rm", "-e", "KEY=s3cret", "--env=B=s3cret"),
            *("--name", "web", "-v", "data:/d", "-v", "/home:/h", "--network", "n"),
            *("--mount", "type=volume,source=more,target=/m", "img", "s3cret"),
        )
        self.announce("exec", "-e", "K=s3cret", "web", "login", "s3cret")
        text = "".join(p.read_text() for p in taskdocker.notes_dir().iterdir())
        self.assertNotIn("s3cret", text)
        used, run = sorted(self.notes(), key=lambda row: len(row["uses"]))
        self.assertEqual(used["uses"], ["web"])
        self.assertEqual(run["uses"], ["data", "img", "more", "n", "web"])
        self.assertEqual(run["makes"]["volume"], ["data", "more"])

    def test_compose_is_asked_for_its_names(self):
        plan = {
            "name": "four",
            "services": {"app": {"build": {}}, "db": {"image": "redis:7"}},
            "volumes": {"d": {"name": "four_d"}, "e": {"name": "e", "external": True}},
            "networks": {"default": {"name": "four_default"}},
        }
        answer = subprocess.CompletedProcess([], 0, json.dumps(plan), "")
        with mock.patch.object(
            provenance.subprocess, "run", return_value=answer
        ) as run:
            self.announce("--host", "unix:///x", "compose", "-f", "/p/a.yml", "up")
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "--host", "unix:///x", "compose", "-f", "/p/a.yml"]
            + ["config", "--format", "json"],
        )
        (row,) = self.notes()
        self.assertEqual((row["project"], row["directory"]), ("four", "/p"))
        self.assertEqual(row["makes"]["volume"], ["four_d"])
        self.assertEqual(row["makes"]["image"], ["four-app", "redis:7"])
        self.assertIn("e", row["uses"])

    def test_a_project_name_is_noted_even_if_compose_fails(self):
        for argv, env, name in (
            (["compose", "-p", "one", "up", "-d"], {}, "one"),
            (["compose", "--project-name=two", "-f", "x.yml", "run", "a"], {}, "two"),
            (["compose", "up"], {"COMPOSE_PROJECT_NAME": "three"}, "three"),
        ):
            with mock.patch.object(provenance.subprocess, "run", side_effect=OSError):
                self.announce(*argv, **env)
            self.assertIn(name, [row.get("project") for row in self.notes()])

    def test_the_build_option_lands_behind_the_right_word(self):
        for argv, at in (
            (["--context", "build", "build", "."], 4),
            (["buildx", "build", "."], 3),
        ):
            with mock.patch.object(provenance.os, "execvpe") as execute:
                provenance.run_wrapped(
                    argv, env={"PATH": "/x"}, real_docker="/bin/docker", task_id="done"
                )
            command = execute.call_args.args[1]
            self.assertEqual(command[at], "--iidfile")
            self.assertEqual(command[:at] + command[at + 2 :], ["/bin/docker", *argv])

    def test_looking_at_docker_leaves_no_note(self):
        for argv in (
            ["ps"],
            ["compose", "logs"],
            ["image", "ls"],
            ["volume", "rm", "x"],
        ):
            self.assertEqual(self.announce(*argv), [])
        self.assertFalse(taskdocker.notes_dir().exists())

    def test_a_note_that_fails_never_fails_the_command(self):
        with (
            mock.patch.object(provenance, "announce", side_effect=OSError("full")),
            mock.patch.object(provenance.os, "execvpe") as execute,
        ):
            provenance.run_wrapped(
                ["ps"], env={"PATH": "/x"}, real_docker="/bin/docker", task_id="done"
            )
        self.assertEqual(execute.call_args.args[1], ["/bin/docker", "ps"])

    def test_an_agent_does_not_wait_long_for_a_removal(self):
        with (
            mock.patch.object(taskdocker, "WRAPPER_SECONDS", 0.2),
            taskdocker.lock(),
        ):
            start = time.monotonic()
            self.announce("start", "web")
        self.assertLess(time.monotonic() - start, 2)
        self.assertLessEqual(taskdocker.WRAPPER_SECONDS, 10)
        self.assertEqual(self.notes()[0]["uses"], ["web"])

    def test_a_cut_off_note_loses_only_itself(self):
        self.announce("start", "web")
        broken = taskdocker.notes_dir() / "0.json"
        broken.write_text('{"at": "20')
        with self.assertRaisesRegex(MaintenanceError, "just starting"):
            self.notes()
        os.utime(broken, (1, 1))
        self.assertEqual(len(self.notes()), 1)

    def test_notes_do_not_pile_up_while_the_stage_is_off(self):
        for _ in range(3):
            self.announce("start", "web")
        provenance.release_notes()
        self.cfg["automatic_stages"] = dict.fromkeys(
            self.cfg["automatic_stages"], False
        )
        engine.lifecycle_sweep(self.cfg, self.docker, apply=True)
        self.assertEqual(os.listdir(taskdocker.notes_dir()), [])
        self.assertEqual(len(taskdocker.load_state()["notes"]), 1)


class RunningCommandTests(TaskDockerCase):
    """Commands that overlap a pass, each other, or the end of their task."""

    def setUp(self):
        super().setUp()
        self.thread("done", None)

    def test_a_use_that_spans_a_pass_does_not_break_the_next(self):
        self.stack("done")
        for argv in (["exec", "other", "true"], ["compose", "-p", "x", "restart"]):
            with mock.patch.object(provenance.subprocess, "run", side_effect=OSError):
                provenance.announce(argv, {}, "docker", "done")
        self.assertEqual(self.sweep()["errors"], [])
        provenance.release_notes()
        for _ in range(2):
            self.assertEqual(self.sweep()["errors"], [])
        rows = taskdocker.load_state()["notes"].values()
        self.assertFalse([row for row in rows if row["live"] or "end" not in row])
        self.forget_recent_use()
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0])

    def test_a_quick_command_alongside_does_not_hide_the_maker(self):
        labels = {PROJECT: "shop", f"{PROJECT}.working_dir": "/task"}
        image = f"sha256:{ident(1)}"
        self.docker.add_image(image, tags=["shop-app:latest"], age_hours=48)
        self.docker.add_container(ident(1), "app", labels=labels, image=image)
        made = {"project": "shop", "directory": "/task", "timed": False}
        made["makes"] = {"image": ["shop-app"]}
        self.note("done", seconds=60, **made)
        self.command("done", "docker compose up -d --build", seconds=60)
        self.command("done", "ls", hours=48 + 29 / 3600, seconds=2)
        self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0])

    def test_a_client_left_running_does_not_keep_its_stack(self):
        self.stack("done")
        row = {"uses": ["app"], "at": iso(utcnow() - timedelta(hours=50))}
        handle = taskdocker.note("done", row)
        self.addCleanup(os.close, handle)
        report = self.sweep()
        self.assertEqual(self.left(), [0, 0, 0, 0], report)
        # One that started after the task settled still counts.
        self.stack("done")
        self.addCleanup(os.close, taskdocker.note("done", {"uses": ["app"]}))
        self.assertEqual(self.sweep()["removed"], [])

    def test_a_client_that_ends_with_its_container_is_no_new_use(self):
        self.stack("done")
        row = {"uses": ["app"], "at": iso(utcnow() - timedelta(hours=50))}
        handle = taskdocker.note("done", row)
        self.docker.hooks.append(
            lambda args: os.close(handle) if args[1] == "stop" else None
        )
        report = self.sweep()
        self.assertEqual(report["errors"], [])
        self.assertEqual(self.left(), [0, 0, 0, 0])

    def test_many_notes_stay_cheap(self):
        self.stack("done")
        state = taskdocker.load_state()
        for number in range(5000):
            state["notes"][f"use-{number}"] = {
                **{"task": "done", "live": False, "uses": [f"name-{number}:x", "y"]},
                **{"at": iso(), "end": iso()},
            }
        atomic_write_json(taskdocker.state_path(), state)
        start = time.process_time()
        self.sweep(apply=False)
        self.assertLess(time.process_time() - start, 3)


class CommandLineTests(unittest.TestCase):
    def one(self, text):
        (command,) = dockercli.commands(text)
        return command

    def test_names_are_found_behind_any_option(self):
        for text, kind, name in (
            ("docker run --attach STDOUT --name web x", "container", "web"),
            ("docker run -a stdin -a stdout --name=web x", "container", "web"),
            ("docker run -itd -p 1:1 --name web x", "container", "web"),
            ("docker network create --attachable net1", "network", "net1"),
            ("sudo docker volume create --label a=b vol", "volume", "vol"),
            ("X=1 /usr/bin/docker container create --name web x", "container", "web"),
            ("bash -lc 'cd /x && docker build -qt web:1 .'", "image", "web:1"),
        ):
            with self.subTest(text):
                self.assertIn(name, self.one(text).makes.get(kind, ()))

    def test_text_and_other_hosts_make_nothing(self):
        for text in (
            "echo docker run --name web x",
            "# docker run --name web x",
            "git commit -m 'docker run --name web x'",
            "docker ps && echo --name web",
            "docker run --name 'web",
        ):
            with self.subTest(text):
                made = [command.makes for command in dockercli.commands(text)]
                self.assertEqual([found for found in made if found], [])
        self.assertEqual(self.one("docker -H ssh://h run --name web x").makes, {})
        local = self.one("docker --host unix:///run/docker.sock run --name web x")
        self.assertIn("container", local.makes)

    def test_addresses_are_never_kept(self):
        found = self.one("docker import https://user:secret@host/x.tar img:1")
        self.assertEqual((found.uses, found.copies), ({"img:1"}, {"img:1"}))


class MakingIsNotUsingTests(TaskDockerCase):
    """Only proof that a task made something allows its removal."""

    def setUp(self):
        super().setUp()
        self.thread("done", None)

    def container(self, number=1, name="web", *, image=True, age=48, **options):
        if image:
            self.docker.add_image(f"sha256:{ident(number)}", age_hours=500)
            self.docker.images[-1]["RepoTags"] = ["base:1"]
            options["image"] = f"sha256:{ident(number)}"
        self.docker.add_container(ident(number), name, **options)
        self.docker.containers[-1]["Created"] = iso(utcnow() - timedelta(hours=age))

    def test_a_volume_a_task_only_mounted_is_not_its_own(self):
        self.docker.add_volume("precious")
        self.docker.volumes[0]["CreatedAt"] = iso(utcnow() - timedelta(hours=60))
        mount = {"Type": "volume", "Name": "precious", "Source": "/x"}
        self.container(labels={TASK: "done"}, mounts=[mount])
        for _ in range(2):  # With its container, and when that is gone.
            report = self.sweep()
            self.assertEqual(len(self.docker.volumes), 1, report)
        self.assertEqual(self.docker.containers, [])
        self.assertIn("no task is known", self.reasons(report)["volume:precious"])

    def test_a_reused_project_name_claims_nothing(self):
        labels = {PROJECT: "shop", f"{PROJECT}.working_dir": "/mine"}
        self.container(labels=labels)
        self.docker.add_volume("shop_data", labels={PROJECT: "shop"})
        makes = {"volume": ["shop_data"]}
        # Same name from another folder, and same folder at another time.
        self.note("done", project="shop", directory="/task", makes={})
        self.note("done", project="shop", directory="/mine", makes=makes, hours=90)
        self.assertEqual(self.sweep()["removed"], [])
        self.assertEqual(self.left()[:3], [1, 0, 1])

    def test_a_noted_project_owns_what_it_made(self):
        labels = {PROJECT: "shop", f"{PROJECT}.working_dir": "/task"}
        self.container(labels=labels)
        self.docker.add_volume("shop_data", labels={PROJECT: "shop"})
        self.docker.volumes[0]["CreatedAt"] = iso(utcnow() - timedelta(hours=48))
        makes = {"volume": ["shop_data"]}
        self.note("done", project="shop", directory="/task", makes=makes)
        self.sweep()
        self.assertEqual(self.left()[:3], [0, 0, 0])

    def test_an_open_task_protects_what_it_names_in_any_form(self):
        self.thread("open", None, settled=None)
        box = ident(0xABCDEF1234567 << 200)
        for text, note in (
            ("docker run --rm -v app-data:/d alpine true", {"uses": ["app-data"]}),
            (f"docker exec {box[:12]} true", {"uses": [box[:5]]}),
            ("docker compose -p shop restart", {"project": "shop"}),
            ("cd /srv/shop && docker compose up -d", {"project": "shop"}),
            ("docker start app", {"uses": ["app"]}),
        ):
            for how in ("history", "note"):
                with self.subTest(text, how=how):
                    self.docker.containers.clear()
                    self.docker.volumes.clear()
                    self.docker.networks.clear()
                    self.docker.images.clear()
                    self.stack("done", labels={TASK: "done", PROJECT: "shop"})
                    self.docker.containers[0]["Id"] = box
                    self.docker.containers[0]["Config"]["Labels"] = {
                        TASK: "done",
                        PROJECT: "shop",
                    }
                    self.sql(f"DELETE FROM {taskdocker.ITEMS}")
                    taskdocker.state_path().unlink()
                    taskdocker.began_path().unlink(missing_ok=True)
                    self.policy_since(days=365)
                    if how == "history":
                        self.command("open", text, hours=1)
                    else:
                        self.note("open", hours=1, **note)
                    report = self.sweep()
                    self.assertEqual(self.left()[2], 1, report)

    def test_a_name_in_passing_makes_nothing(self):
        self.container(name="web", image=False)
        self.docker.add_volume("data")
        self.docker.add_image(f"sha256:{ident(3)}", age_hours=48)
        self.docker.images[-1]["RepoTags"] = []
        for text in (
            "docker ps; echo will start web and run data checks",
            "cat > x.sh <<E\ndocker run --name web -v data:/d alpine\nE\ndocker ps",
            "docker exec db psql -c 'create web data'",
            "docker compose up",
        ):
            self.command("done", text)
        self.assertEqual(self.sweep()["removed"], [])

    def test_an_image_made_by_hand_needs_approval(self):
        self.docker.add_image(f"sha256:{ident(3)}", tags=["saved:1"], age_hours=48)
        self.command("done", "docker commit web saved:1")
        report = self.sweep()
        self.assertEqual(report["removed"], [])
        self.assertIn("made by hand", self.reasons(report)["image:saved:1"])

    def test_a_label_from_a_committed_image_proves_nothing(self):
        self.container(labels={TASK: "done"})
        self.docker.images[0]["Config"] = {"Labels": {TASK: "done"}}
        report = self.sweep()
        self.assertEqual(report["removed"], [])
        self.assertIn("container:web", self.reasons(report))

    def test_an_extra_name_on_a_built_image_keeps_it(self):
        image = f"sha256:{ident(3)}"
        self.docker.add_image(image, tags=["x:test", "mine:keep"], age_hours=48)
        self.note("done", builds=True, image=image, makes={"image": ["x:test"]})
        self.assertEqual(self.sweep()["removed"], [])
        # Unless the task itself gave it that name.
        self.note("done", tags=["mine:keep"], uses=["x:test", "mine:keep"])
        self.sweep()
        self.assertEqual(self.docker.images, [])

    def test_images_stay_while_a_build_runs(self):
        self.docker.add_image(f"sha256:{ident(3)}", tags=["x:test"], age_hours=48)
        self.command("done", "docker build -t x:test .")
        self.thread("open", None, settled=None)
        provenance.announce(["build", "."], {}, "docker", "open")
        self.assertIn("build is running", self.reasons(self.sweep())["image:x:test"])

    def test_a_mark_survives_a_new_tag_and_holds_for_every_stage(self):
        image = f"sha256:{ident(3)}"
        self.docker.add_image(image, tags=["x:test"], age_hours=48)
        self.command("done", "docker build -t x:test .")
        taskdocker.choose(
            self.cfg, "keep", ["image:x:test"], "", self.docker, apply=True
        )
        self.docker.images[0]["Metadata"] = {"LastTagTime": iso()}
        self.assertIn("marked", self.reasons(self.sweep())["image:x:test"])
        self.assertIn(image, taskdocker.with_kept(self.cfg)["exclusions"]["images"])
        # Losing the marks must not look like having none.
        taskdocker.state_path().unlink()
        with self.assertRaisesRegex(MaintenanceError, "is missing"):
            self.sweep()
        self.assertEqual(
            taskdocker.with_kept(self.cfg)["exclusions"]["volumes"][-1], "*"
        )

    def test_a_use_after_the_approval_counts(self):
        self.policy_since(days=0)
        self.thread("open", None, settled=None)
        self.stack("done")
        self.command("open", "docker logs app; docker start app", hours=1)
        choose = ("approve", ["container:app"], "", self.docker)
        taskdocker.choose(self.cfg, *choose, apply=True)
        self.command("open", "docker start app", hours=-0.01)
        self.assertEqual(self.sweep()["removed"], [])
        self.sql(
            f"DELETE FROM {taskdocker.ITEMS} WHERE updated_at > ?",
            iso(utcnow() - timedelta(minutes=30)),
        )
        self.sweep()
        self.assertEqual(self.docker.containers, [])

    def test_renamed_t3_fields_stop_the_stage(self):
        self.stack("done")
        self.command("done", "docker ps")
        self.sql(f"UPDATE {taskdocker.ITEMS} SET type = 'renamed'")
        with self.assertRaisesRegex(MaintenanceError, "cannot read"):
            self.sweep()
        self.sql(f"DELETE FROM {taskdocker.ITEMS}")
        self.thread("thread:subagent:1", None)
        with self.assertRaisesRegex(MaintenanceError, "cannot read"):
            self.sweep()
        self.assertEqual(self.docker.changes(), [])
