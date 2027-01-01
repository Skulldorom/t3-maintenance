import copy
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from t3maintenance import (  # noqa: E402
    caches,
    config,
    docker,
    engine,
    host,
    lifecycle,
    provenance,
    reporting,
    storage,
    telemetry,
)
from t3maintenance import (  # noqa: E402
    inventory as inventory_mod,
)
from t3maintenance.adoption import adopt, release, revoke  # noqa: E402
from t3maintenance.docker import (  # noqa: E402
    DockerSession,
    instance_token,
    protected_reasons,
    resolve_ownership,
)
from t3maintenance.registry import (  # noqa: E402
    OwnershipRecord,
    Registry,
    ReleaseRecord,
)
from t3maintenance.t3state import T3Snapshot, ThreadState  # noqa: E402
from t3maintenance.util import MaintenanceError, iso, utcnow  # noqa: E402


def proc(args, rc=0, out="", err=""):
    return subprocess.CompletedProcess(args, rc, out, err)


FAKE_SYSTEMCTL = """#!/usr/bin/env python3
import os
import pathlib
import sys

state = pathlib.Path(os.environ["T3_FAKE_SYSTEMCTL_STATE"])
state.mkdir(parents=True, exist_ok=True)
args = list(sys.argv[1:])


def active(name):
    return (state / f"{name}.active").exists()


def enabled(name):
    return (state / f"{name}.enabled").exists()


def setflag(name, value):
    target = state / ("timer.active" if name == "timer" else "service.active")
    if value:
        target.write_text("1")
    elif target.exists():
        target.unlink()


def setenabled(value):
    target = state / "timer.enabled"
    if value:
        target.write_text("1")
    elif target.exists():
        target.unlink()


cmd = args[0] if args else ""
if cmd == "is-active":
    unit = args[1] if len(args) > 1 else ""
    key = "timer" if "timer" in unit else "service"
    if active(key):
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)
if cmd == "is-enabled":
    if enabled("timer"):
        print("enabled")
        sys.exit(0)
    print("disabled")
    sys.exit(1)
if cmd == "enable":
    setenabled(True)
    if "--now" in args:
        setflag("timer", True)
    sys.exit(0)
if cmd == "disable":
    setenabled(False)
    if "--now" in args:
        setflag("timer", False)
    sys.exit(0)
if cmd == "start":
    unit = args[1] if len(args) > 1 else ""
    setflag("timer" if "timer" in unit else "service", True)
    sys.exit(0)
if cmd == "stop":
    unit = args[1] if len(args) > 1 else ""
    setflag("timer" if "timer" in unit else "service", False)
    sys.exit(0)
sys.exit(0)
"""


class FakeRunner:
    def __init__(self, tmp):
        self.tmp = Path(tmp)
        self.socket = self.tmp / "docker.sock"
        self.docker_root = self.tmp / "docker-root"
        self.docker_root.mkdir(exist_ok=True)
        self.containers = []
        self.networks = []
        self.images = []
        self.volumes = []
        self.calls = []
        self.envs = []
        self.docker_ok = True
        self.df = {}
        self.default_df = (80, 4 * 1024 * 1024)
        self.du = {}
        self.default_du = 100
        self.npm_cache = self.tmp / "npm-cache"
        self.uv_cache = self.tmp / "uv-cache"
        self.pip_cache = self.tmp / "pip-cache"
        self.pnpm_store = self.tmp / "pnpm-store"
        self.npm_global = self.tmp / "npm-global"
        self.command_failures = set()
        self.help_filter = True
        self.daemon_id = "test-daemon-id"
        self.daemon_name = "test-daemon"
        self.server_version = "29.0.0"
        self.buildx_driver = "docker"
        self.buildx_endpoint = "default"
        self.generation = 1
        self.events = []
        self.volume_sizes = {}
        self.build_cache = []
        self.tools = {"npm", "uv", "pip", "pnpm"}
        self.npm_has_npx_rm = True
        # Called with the argument list before each command is answered.
        self.hooks = []

    def add_event(self, kind, action, identity, *, at=None, **attributes):
        moment = at or utcnow()
        self.events.append(
            {
                "Type": kind,
                "Action": action,
                "Actor": {"ID": identity, "Attributes": attributes},
                "time": int(moment.timestamp()),
                "timeNano": int(moment.timestamp() * 1e9),
            }
        )

    def set_disk(self, percent=80, available_kib=4 * 1024 * 1024, path="/"):
        self.df[str(Path(path))] = (percent, available_kib)

    def add_container(
        self,
        identity,
        name,
        *,
        running=False,
        stopped_hours=13,
        labels=None,
        image="sha256:" + "a" * 64,
        mounts=None,
        stopped_time=None,
        started_at=None,
        restart_policy=None,
    ):
        now = utcnow()
        created = iso(now - timedelta(days=2))
        if running:
            state = {
                "Running": True,
                "Status": "running",
                "FinishedAt": "0001-01-01T00:00:00Z",
                "StartedAt": started_at or created,
            }
        else:
            finished = stopped_time or iso(now - timedelta(hours=stopped_hours))
            state = {
                "Running": False,
                "Status": "exited",
                "FinishedAt": finished,
                "StartedAt": created,
            }
        record = {
            "Id": identity,
            "Name": "/" + name,
            "Created": created,
            "State": state,
            "Config": {"Labels": labels or {}, "Image": "example:latest"},
            "Image": image,
            "Mounts": mounts or [],
        }
        record["HostConfig"] = {
            "AutoRemove": False,
            "RestartPolicy": {"Name": restart_policy or "no"},
        }
        self.containers.append(record)

    def add_network(self, identity, name, *, age_hours=13, labels=None, attached=None):
        self.networks.append(
            {
                "Id": identity,
                "Name": name,
                "Driver": "bridge",
                "Created": iso(utcnow() - timedelta(hours=age_hours)),
                "Labels": labels or {},
                "Containers": {key: {} for key in (attached or [])},
            }
        )

    def add_image(self, identity, *, age_hours=25, labels=None, tags=None):
        self.images.append(
            {
                "Id": identity,
                "RepoTags": tags or ["example:latest"],
                "Created": iso(utcnow() - timedelta(hours=age_hours)),
                "Size": 1234,
                "Config": {"Labels": labels or {}},
            }
        )

    def add_volume(self, name, *, labels=None, driver="local", age_days=20):
        data = self.docker_root / "volumes" / name / "_data"
        data.mkdir(parents=True, exist_ok=True)
        self.volumes.append(
            {
                "Name": name,
                "Driver": driver,
                "CreatedAt": iso(utcnow() - timedelta(days=age_days)),
                "Labels": labels or {},
                "Mountpoint": f"{self.docker_root}/volumes/{name}/_data",
                "Options": None,
                "Scope": "local",
            }
        )

    def add_anonymous_volume(self, name, *, size="100MB", **kwargs):
        labels = {"com.docker.volume.anonymous": "", **kwargs.pop("labels", {})}
        self.add_volume(name, labels=labels, **kwargs)
        self.volume_sizes[name] = size
        return name

    def _ids_arg(self, args, index):
        return args[index:]

    def __call__(self, args, timeout=60, env=None, cwd=None):
        args = list(args)
        self.calls.append(args)
        self.envs.append(env)
        for hook in list(self.hooks):
            hook(args)
        if args and " ".join(args[:2]) in self.command_failures:
            return proc(args, 1, "", "injected failure")
        if args and Path(args[0]).name in {"npm", "uv", "pip", "pip3", "pnpm"}:
            if args[0] not in self.tools:
                return proc(args, 127, "", "not found")
        if args[:2] == ["docker", "events"]:
            since = int(args[args.index("--since") + 1])
            rows = [
                row
                for row in self.events[-docker.DOCKER_EVENT_BUFFER :]
                if row["time"] >= since
            ]
            return proc(args, 0, "".join(json.dumps(row) + "\n" for row in rows))
        if args[:3] == ["docker", "system", "df"]:
            payload = {
                "Volumes": [
                    {"Name": row["Name"], "Size": self.volume_sizes[row["Name"]]}
                    for row in self.volumes
                    if row["Name"] in self.volume_sizes
                ],
                "BuildCache": self.build_cache,
            }
            return proc(args, 0, json.dumps(payload))
        if args[:3] == ["npm", "cache", "--help"]:
            return proc(args, 0, "npm cache npx rm" if self.npm_has_npx_rm else "npm")
        if args[:3] == ["docker", "context", "inspect"]:
            if not self.docker_ok:
                return proc(args, 1, "", "docker unavailable")
            return proc(args, 0, f"unix://{self.socket}\n")
        if args[:2] == ["docker", "info"]:
            if not self.docker_ok:
                return proc(args, 1, "", "docker unavailable")
            if any("{{json .}}" in arg for arg in args):
                payload = {
                    "DockerRootDir": str(self.docker_root),
                    "ID": self.daemon_id,
                    "Name": self.daemon_name,
                    "ServerVersion": self.server_version,
                }
                return proc(args, 0, json.dumps(payload))
            return proc(args, 0, f"{self.docker_root}\n")
        if args[:3] == ["docker", "ps", "-aq"]:
            return proc(
                args, 0, "\n".join(item["Id"] for item in self.containers) + "\n"
            )
        if args[:3] == ["docker", "container", "inspect"]:
            wanted = args[3:]
            by_id = {}
            for item in self.containers:
                by_id[item["Id"]] = item
                by_id[item["Name"].lstrip("/")] = item
            if any(item not in by_id for item in wanted):
                return proc(args, 1, "", "No such container")
            return proc(args, 0, json.dumps([by_id[item] for item in wanted]))
        if args[:4] == ["docker", "network", "ls", "-q"]:
            return proc(args, 0, "\n".join(item["Id"] for item in self.networks) + "\n")
        if args[:3] == ["docker", "network", "inspect"]:
            by_id = {}
            for item in self.networks:
                by_id[item["Id"]] = item
                by_id[item["Name"]] = item
            wanted = args[3:]
            if any(item not in by_id for item in wanted):
                return proc(args, 1, "", "No such network")
            return proc(args, 0, json.dumps([by_id[item] for item in wanted]))
        if args[:4] == ["docker", "image", "ls", "-aq"]:
            return proc(args, 0, "\n".join(item["Id"] for item in self.images) + "\n")
        if args[:3] == ["docker", "image", "inspect"]:
            by_id = {}
            for item in self.images:
                by_id[item["Id"]] = item
                for tag in item["RepoTags"]:
                    by_id[tag] = item
            wanted = args[3:]
            if any(item not in by_id for item in wanted):
                return proc(args, 1, "", "No such image")
            return proc(args, 0, json.dumps([by_id[item] for item in wanted]))
        if args[:4] == ["docker", "volume", "ls", "-q"]:
            return proc(
                args, 0, "\n".join(item["Name"] for item in self.volumes) + "\n"
            )
        if args[:3] == ["docker", "volume", "inspect"]:
            by_name = {item["Name"]: item for item in self.volumes}
            wanted = args[3:]
            if any(item not in by_name for item in wanted):
                return proc(args, 1, "", "No such volume")
            return proc(args, 0, json.dumps([by_name[item] for item in wanted]))
        if args[:2] == ["docker", "stop"]:
            identity = args[-1]
            for item in self.containers:
                if item["Id"] == identity:
                    item["State"]["Running"] = False
                    item["State"]["Status"] = "exited"
                    item["State"]["FinishedAt"] = iso(utcnow())
                    return proc(args, 0, identity)
            return proc(args, 1, "", "no such container")
        if args[:2] == ["docker", "rm"]:
            identity = args[2]
            before = len(self.containers)
            self.containers = [
                item for item in self.containers if item["Id"] != identity
            ]
            return proc(
                args,
                0 if len(self.containers) < before else 1,
                "",
                "" if len(self.containers) < before else "no such container",
            )
        if args[:3] == ["docker", "network", "rm"]:
            identity = args[3]
            before = len(self.networks)
            self.networks = [item for item in self.networks if item["Id"] != identity]
            return proc(args, 0 if len(self.networks) < before else 1)
        if args[:3] == ["docker", "image", "rm"]:
            identity = args[-1]
            before = len(self.images)
            self.images = [item for item in self.images if item["Id"] != identity]
            return proc(args, 0 if len(self.images) < before else 1)
        if args[:3] == ["docker", "volume", "rm"]:
            name = args[3]
            if any(
                mount.get("Name") == name
                for item in self.containers
                for mount in item["Mounts"]
            ):
                return proc(args, 1, "", f"remove {name}: volume is in use")
            before = len(self.volumes)
            self.volumes = [item for item in self.volumes if item["Name"] != name]
            return proc(args, 0 if len(self.volumes) < before else 1)
        if args[:3] == ["docker", "buildx", "inspect"]:
            text = (
                "Name:   default\n"
                f"Driver: {self.buildx_driver}\n\n"
                "Nodes:\n"
                "Name:      default\n"
                f"Endpoint:  {self.buildx_endpoint}\n"
                "Status:    running\n"
            )
            return proc(args, 0, text)
        if args[:4] == ["docker", "buildx", "prune", "--help"]:
            text = (
                "Options:\n--filter filter\n--max-used-space bytes\n--force\n"
                if self.help_filter
                else "Options:\n--force\n"
            )
            return proc(args, 0, text)
        if args[:3] == ["docker", "buildx", "prune"]:
            return proc(args, 0, "pruned")
        if args[:3] == ["npm", "config", "get"]:
            return proc(args, 0, f"{self.npm_cache}\n")
        if args[:2] == ["uv", "cache"]:
            if args[2:] == ["dir"]:
                return proc(args, 0, f"{self.uv_cache}\n")
            return proc(args, 0, "pruned")
        if args[:3] == ["pip", "cache", "dir"]:
            return proc(args, 0, f"{self.pip_cache}\n")
        if args[:3] == ["pnpm", "store", "path"]:
            return proc(args, 0, f"{self.pnpm_store}\n")
        if args[:3] == ["npm", "root", "-g"]:
            return proc(args, 0, f"{self.npm_global}\n")
        if args[0] == "du":
            target = args[-1]
            return proc(args, 0, f"{self.du.get(target, self.default_du)}\t{target}\n")
        if args[0] == "find":
            return proc(args, 0, "")
        if args[0] == "git":
            return proc(args, 0, "")
        if args[0] == "df":
            target = args[-1]
            percent, available = self.df.get(str(Path(target)), self.default_df)
            total = 10 * 1024 * 1024
            used = int(total * percent / 100)
            available = min(available, total - used)
            percent = int(round(used * 100 / total))
            return proc(
                args,
                0,
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                f"/dev/fake {total} {used} {available} {percent}% {target}\n",
            )
        return proc(args, 0, "")


def make_disk(
    percent=80, available_kib=4 * 1024 * 1024, complete=True, filesystem="/dev/fake"
):
    total = 10 * 1024 * 1024
    used = int(total * percent / 100)
    item = {
        "path": "/",
        "filesystem": filesystem,
        "total_kib": total,
        "used_kib": used,
        "available_kib": available_kib,
        "percent": percent,
        "total_human": storage.human_kib(total),
        "used_human": storage.human_kib(used),
        "available_human": storage.human_kib(available_kib),
    }
    result = dict(item)
    result["filesystems"] = [item]
    result["measurement_errors"] = (
        [] if complete else ["injected incomplete measurement"]
    )
    result["complete"] = complete
    return result


def disk_values(*values):
    index = 0

    def measure():
        nonlocal index
        value = values[min(index, len(values) - 1)]
        index += 1
        return value

    return measure


def owned_labels(task="task-retired", kind="container", disposable="true", role="test"):
    return {
        "io.t3code.managed": "true",
        "io.t3code.owner": "t3code",
        "io.t3code.resource": kind,
        "io.t3code.task-id": task,
        "io.t3code.disposable": disposable,
        "io.t3code.role": role,
    }


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t3m-v2-"))
        self.base = self.tmp / "opt" / "t3-maintenance"
        self.state = self.base / "state"
        self.project = self.tmp / "project"
        self.scratch = self.project / "scratch"
        self.systemd = self.tmp / "systemd"
        self.bin = self.tmp / "bin"
        self.home = self.tmp / "home"
        for path in (
            self.base,
            self.project,
            self.scratch,
            self.systemd,
            self.bin,
            self.home,
        ):
            path.mkdir(parents=True, exist_ok=True)
        self.state.mkdir(parents=True, exist_ok=True)
        t3_userdata = self.tmp / "t3" / "userdata"
        t3_userdata.mkdir(parents=True, exist_ok=True)
        db = t3_userdata / "statev2.sqlite"
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
              thread_id TEXT, project_id TEXT, updated_at TEXT, archived_at TEXT,
              deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runs (
              run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_sessions (
              provider_session_id TEXT, thread_id TEXT, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads (
              provider_thread_id TEXT, thread_id TEXT, status TEXT,
              payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
              runtime_request_id TEXT, thread_id TEXT, status TEXT);
            """
        )
        conn.commit()
        conn.close()
        self.systemctl_state = self.tmp / "systemctl-state"
        self.systemctl_state.mkdir(parents=True, exist_ok=True)
        self.systemctl = self.tmp / "fake-systemctl"
        self.systemctl.write_text(FAKE_SYSTEMCTL)
        self.systemctl.chmod(0o755)
        self.env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_STATE": str(self.state),
                "T3_MAINT_CONFIG": str(self.base / "config.json"),
                "T3_MAINT_PROJECT_ROOT": str(self.project),
                "T3_MAINT_SCRATCH_ROOT": str(self.scratch),
                "T3_MAINT_T3_BASE": str(self.tmp / "t3"),
                "T3_MAINT_BIN": str(self.bin),
                "T3_MAINT_SYSTEMD_DIR": str(self.systemd),
                "T3_MAINT_SYSTEMCTL": str(self.systemctl),
                "T3_FAKE_SYSTEMCTL_STATE": str(self.systemctl_state),
                "T3_MAINT_ALLOW_NONROOT": "1",
                "T3_MAINT_PYTHON": sys.executable,
            },
            clear=False,
        )
        self.env.start()
        fake_tools = {"npm", "pip", "pip3", "pnpm", "uv", "apt-get"}
        real_resolve = caches.resolve_tool
        tool_patch = mock.patch.object(
            caches,
            "resolve_tool",
            side_effect=lambda name: name if name in fake_tools else real_resolve(name),
        )
        tool_patch.start()
        self.addCleanup(tool_patch.stop)
        real_identity = caches.executable_identity
        identity_patch = mock.patch.object(
            caches,
            "executable_identity",
            side_effect=lambda path: (str(path), 0, 0, 0)
            if str(path) in fake_tools
            else real_identity(path),
        )
        identity_patch.start()
        self.addCleanup(identity_patch.stop)
        generation_patch = mock.patch.object(
            DockerSession,
            "event_generation",
            lambda session,
            **_kwargs: f"test:{session.daemon_id}:{self.runner.generation}"
            if session.verified
            else None,
        )
        generation_patch.start()
        self.addCleanup(generation_patch.stop)
        self.peer_patch = mock.patch(
            "t3maintenance.docker.verify_local_daemon",
            return_value=(True, "test local daemon peer"),
        )
        self.peer_patch.start()
        self.addCleanup(self.peer_patch.stop)
        for key in ("DOCKER_HOST", "DOCKER_CONTEXT"):
            os.environ.pop(key, None)
        self.apt_cache = self.home / "apt-archives"
        self.apt_patch = mock.patch(
            "t3maintenance.caches.APT_CACHE_PATH", self.apt_cache
        )
        self.apt_patch.start()
        self.addCleanup(self.apt_patch.stop)
        self.runner = FakeRunner(self.tmp)
        self.runner.socket.touch()
        self.runner.uv_cache.mkdir()

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def real_verify_local_daemon(self):
        """Return the unpatched verifier for tests of the security boundary."""
        self.peer_patch.stop()
        from t3maintenance import docker

        return docker.verify_local_daemon

    def write_config(self, **overrides):
        cfg = copy.deepcopy(config.DEFAULT_CONFIG)
        cfg["docker"]["allowed_endpoints"] = [f"unix://{self.runner.socket}"]
        cfg.update(overrides)
        (self.base / "config.json").write_text(json.dumps(cfg))
        return config.load_config()

    def session(self, cfg=None):
        cfg = cfg or self.write_config()
        session = DockerSession(cfg, self.runner)
        status = session.verify()
        self.assertTrue(status["verified"], status)
        return session

    def registry(self, records=None):
        registry = Registry(self.state / "ownership.json")
        for record in records or []:
            registry.put(record)
        if records:
            registry.save()
        return registry

    def snapshot(self, task="task-retired", active=False, unavailable=False):
        if unavailable:
            return T3Snapshot(available=False, complete=False, warnings=["db missing"])
        now = utcnow()
        thread = ThreadState(
            id=task,
            updated_at=now - timedelta(hours=48),
            deleted_at=now - timedelta(hours=48),
            archived=False,
        )
        if active:
            thread.deleted_at = None
            thread.updated_at = now
            thread.session_running = True
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            database=str(self.tmp / "statev2.sqlite"),
            threads={task: thread},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        for item in snapshot.threads.values():
            if snapshot.is_active(item):
                snapshot.active_thread_ids.add(item.id)
        return snapshot

    def ctx(self, cfg, records=None, snapshot=None):
        fixed_snapshot = snapshot or self.snapshot()

        def load_snapshot():
            return fixed_snapshot

        def load_registry():
            return Registry.load(self.state / "ownership.json")

        return engine.Context(
            cfg=cfg,
            runner=self.runner,
            session=self.session(cfg),
            registry=self.registry(records) if records is not None else Registry.load(),
            snapshot=fixed_snapshot,
            registry_loader=load_registry,
            snapshot_loader=load_snapshot,
        )


class ConfigTests(BaseCase):
    def test_public_defaults_are_conservative(self):
        cfg = self.write_config()
        self.assertEqual(cfg["config_version"], 3)
        self.assertEqual(cfg["host_mode"], "shared")
        self.assertEqual(cfg["cleanup_threshold"], 70)
        self.assertEqual(cfg["critical_threshold"], 85)
        self.assertEqual(cfg["target_threshold"], 60)
        self.assertEqual(cfg["min_free_gib"], 3.0)
        self.assertEqual(cfg["maintenance_interval_minutes"], 5)
        self.assertFalse(cfg["automatic_cleanup"])
        self.assertTrue(cfg["lifecycle_dry_run"])
        self.assertFalse(any(cfg["automatic_stages"].values()))

    def test_v1_migration_preserves_thresholds_and_safe_stage_intent(self):
        raw = {
            "cleanup_threshold": 70,
            "critical_threshold": 85,
            "target_threshold": 60,
            "automatic_cleanup": True,
            "automatic_stages": {
                "docker-build-cache": True,
                "docker-images": True,
                "uv-cache": True,
            },
        }
        cfg, notes = config.validate_config(raw)
        self.assertEqual(cfg["cleanup_threshold"], 70)
        self.assertTrue(cfg["automatic_cleanup"])
        self.assertTrue(cfg["automatic_stages"]["uv-cache"])
        self.assertTrue(cfg["automatic_stages"]["owned-images"])
        self.assertFalse(cfg["automatic_stages"]["docker-build-cache"])
        self.assertTrue(any("host-wide" in note for note in notes))

    def test_threshold_order_rejected(self):
        with self.assertRaises(MaintenanceError):
            config.validate_config(
                {
                    "cleanup_threshold": 70,
                    "critical_threshold": 90,
                    "target_threshold": 80,
                }
            )

    def test_threshold_types_rejected(self):
        for bad in ("75", 101, True, 7.5):
            with self.assertRaises(MaintenanceError):
                config.validate_config({"cleanup_threshold": bad})

    def test_unknown_keys_and_stages_rejected(self):
        with self.assertRaises(MaintenanceError):
            config.validate_config({"unknown": 1})
        with self.assertRaises(MaintenanceError):
            config.validate_config({"automatic_stages": {"docker-volumes": True}})

    def test_host_buildkit_requires_separate_opt_in(self):
        with self.assertRaises(MaintenanceError):
            config.validate_config(
                {"config_version": 2, "automatic_stages": {"docker-build-cache": True}}
            )
        cfg, _ = config.validate_config(
            {
                "allow_host_buildkit_prune": True,
                "automatic_stages": {"docker-build-cache": True},
            }
        )
        self.assertTrue(cfg["automatic_stages"]["docker-build-cache"])

    def test_duplicate_json_keys_rejected(self):
        (self.base / "config.json").write_text(
            '{"cleanup_threshold": 70, "cleanup_threshold": 80}'
        )
        with self.assertRaises(MaintenanceError):
            config.load_config()

    def test_min_free_validation(self):
        for bad in (-1, "3", True):
            with self.assertRaises(MaintenanceError):
                config.validate_config({"min_free_gib": bad})

    def test_missing_config_fails(self):
        with self.assertRaises(MaintenanceError):
            config.load_config()

    def test_public_example_config_is_valid_and_conservative(self):
        cfg, notes = config.validate_config(
            json.loads((ROOT / "config.example.json").read_text())
        )
        self.assertEqual(notes, [])
        self.assertEqual(cfg, config.DEFAULT_CONFIG)


class StorageTests(BaseCase):
    def test_disk_usage_parses_and_rejects_malformed(self):
        state = storage.disk_usage("/", runner=self.runner)
        self.assertEqual(state["percent"], 80)

        def bad(*args, **kwargs):
            return proc(["df"], 0, "garbage\n")

        with self.assertRaises(MaintenanceError):
            storage.disk_usage("/", runner=bad)

        def mismatch(*args, **kwargs):
            return proc(
                ["df"],
                0,
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                "/dev/x 100 10 90 99% /\n",
            )

        with self.assertRaises(MaintenanceError):
            storage.disk_usage("/", runner=mismatch)

        def inconsistent(*args, **kwargs):
            return proc(
                ["df"],
                0,
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                "/dev/x 100 200 0 10% /\n",
            )

        with self.assertRaises(MaintenanceError):
            storage.disk_usage("/", runner=inconsistent)

    def test_measurement_failure_makes_state_incomplete(self):
        def runner(args, timeout=60):
            return proc(args, 1, "", "df failed")

        with self.assertRaises(MaintenanceError):
            storage.disk_state(runner=runner)

    def test_percent_and_min_free_both_required(self):
        cfg = self.write_config(min_free_gib=3)
        disk = make_disk(percent=59, available_kib=2 * 1024 * 1024)
        target = storage.target_status(disk, cfg)
        self.assertFalse(target["reached"])
        self.assertTrue(target["percent_ok"])
        self.assertFalse(target["min_free_ok"])

    def test_min_free_is_additional_pressure_trigger(self):
        cfg = self.write_config(cleanup_threshold=70, min_free_gib=3)
        disk = make_disk(percent=50, available_kib=2 * 1024 * 1024)
        pressure = storage.pressure_status(disk, cfg)
        self.assertTrue(pressure["active"])
        self.assertFalse(pressure["percent_pressure"])
        self.assertTrue(pressure["min_free_pressure"])

    def test_incomplete_measurement_never_satisfies_target(self):
        cfg = self.write_config()
        target = storage.target_status(make_disk(complete=False), cfg)
        self.assertFalse(target["reached"])
        self.assertFalse(target["complete"])

    def test_reclaimed_does_not_mix_filesystems(self):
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
        self.assertEqual(storage.reclaimed_kib(before, after), 200)
        self.assertEqual(
            storage.available_deltas(before, after), {"/dev/a": 300, "/dev/b": -100}
        )


class RegistryTests(BaseCase):
    def record(self, kind="container", identity="c" * 64):
        return OwnershipRecord(
            kind=kind,
            id=identity,
            name="demo",
            task_id="task-retired",
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
        )

    def test_valid_registry_roundtrip_and_private_mode(self):
        registry = self.registry([self.record()])
        loaded = Registry.load(registry.path)
        self.assertFalse(loaded.load_failed)
        self.assertTrue(loaded.get("container", "c" * 64))
        self.assertEqual(loaded.path.stat().st_mode & 0o777, 0o600)

    def test_whitespace_role_is_rejected_before_save(self):
        record = self.record()
        record.role = " "
        registry = Registry(self.state / "ownership.json")
        with self.assertRaises(MaintenanceError):
            registry.put(record)
        self.assertFalse(registry.path.exists())

    def test_put_rejects_unsafe_or_malformed_records(self):
        mutations = (
            ("role", "test\ninjected"),
            ("role", " "),
            ("adopted_at", "not-a-timestamp"),
            ("disposable", "true"),
            ("name", ""),
        )
        for field, value in mutations:
            record = self.record()
            setattr(record, field, value)
            registry = Registry(self.state / "ownership.json")
            with self.assertRaises(MaintenanceError):
                registry.put(record)
            self.assertFalse(registry.path.exists(), field)

    def test_image_registry_roundtrip(self):
        identity = "sha256:" + "a" * 64
        registry = self.registry([self.record("image", identity)])
        loaded = Registry.load(registry.path)
        self.assertFalse(loaded.load_failed)
        self.assertTrue(loaded.get("image", identity))

    def test_missing_registry_is_empty(self):
        loaded = Registry.load(self.state / "ownership.json")
        self.assertFalse(loaded.load_failed)
        self.assertEqual(loaded.resources, {})

    def test_malformed_registry_fails_closed(self):
        for payload in (
            "{",
            '{"schema": 1, "schema": 1, "resources": {}}',
            '{"schema": 2, "resources": {}}',
            '{"schema": 1}',
            '{"schema": 1, "resources": {"container:bad": {}}}',
        ):
            (self.state / "ownership.json").write_text(payload)
            loaded = Registry.load(self.state / "ownership.json")
            self.assertTrue(loaded.load_failed)
            with self.assertRaises(MaintenanceError):
                loaded.save()

    def test_registry_key_must_match_identity(self):
        good = self.record().to_dict()
        payload = {"schema": 1, "resources": {"container:" + "d" * 64: good}}
        (self.state / "ownership.json").write_text(json.dumps(payload))
        self.assertTrue(Registry.load(self.state / "ownership.json").load_failed)

    def test_unsupported_and_weak_identities_rejected(self):
        record = self.record().to_dict()
        record["kind"] = "pod"
        with self.assertRaises(ValueError):
            OwnershipRecord.from_dict(record)
        record = self.record(kind="image", identity="short").to_dict()
        with self.assertRaises(ValueError):
            OwnershipRecord.from_dict(record)

    def test_short_prefix_and_arbitrary_identities_rejected(self):
        from t3maintenance.registry import validate_identity

        for kind, identity in (
            ("container", "c" * 12),
            ("container", "old"),
            ("network", "n" * 63),
            ("image", "sha256:" + "a" * 12),
            ("image", "example:latest"),
            ("volume", "../escape"),
            ("volume", ""),
        ):
            with self.assertRaises(ValueError):
                validate_identity(kind, identity)
        validate_identity("container", "c" * 64)
        validate_identity("image", "sha256:" + "a" * 64)
        validate_identity("volume", "named_volume.v1")

    def test_daemon_binding_roundtrip_and_release_ledger(self):
        record = self.record()
        record.daemon_id = "00000000-0000-4000-8000-000000000000"
        registry = self.registry([record])
        release_id = Registry.new_release_id()
        registry.add_release(
            ReleaseRecord(
                release_id=release_id,
                kind="container",
                resource_id="c" * 64,
                task_id="task-retired",
                released_at=iso(),
                released_by="operator",
                reason="task completed; keep history",
                previous=record.to_dict(),
            )
        )
        registry.save()
        loaded = Registry.load(registry.path)
        self.assertFalse(loaded.load_failed)
        self.assertEqual(
            loaded.get("container", "c" * 64).daemon_id,
            "00000000-0000-4000-8000-000000000000",
        )
        self.assertTrue(loaded.releases[release_id].active)

    def test_relocated_registry_daemon_binding_is_reported(self):
        record = self.record()
        record.daemon_id = "other-daemon"
        registry = self.registry([record])
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64,
            "demo",
            labels=owned_labels(),
        )
        loaded = Registry.load(registry.path)
        ownership = resolve_ownership(
            "container",
            "c" * 64,
            owned_labels(),
            cfg,
            loaded,
            "test-daemon-id",
        )
        self.assertTrue(ownership.conflict)
        self.assertIn("different Docker daemon", ownership.reason)

    def test_unbound_registry_record_is_not_trusted_for_cleanup(self):
        record = self.record()
        record.daemon_id = None
        registry = self.registry([record])
        cfg = self.write_config()
        ownership = resolve_ownership(
            "container",
            "c" * 64,
            owned_labels(),
            cfg,
            registry,
            "test-daemon-id",
        )
        self.assertTrue(ownership.malformed)
        self.assertFalse(ownership.owned)
        self.assertIn("no Docker daemon binding", ownership.reason)

    def test_registry_symlink_write_refused(self):
        target = self.state / "real.json"
        target.write_text("{}")
        link = self.state / "ownership.json"
        link.symlink_to(target)
        loaded = Registry.load(link)
        with self.assertRaises(MaintenanceError):
            loaded.save()


class DockerOwnershipTests(BaseCase):
    def test_remote_endpoint_rejected(self):
        cfg = self.write_config()
        os.environ["DOCKER_HOST"] = "tcp://10.0.0.5:2375"
        try:
            session = DockerSession(cfg, self.runner)
            result = session.verify()
        finally:
            os.environ.pop("DOCKER_HOST", None)
        self.assertFalse(result["verified"])
        self.assertIn("non-local", result["errors"][0])

    def test_ambiguous_endpoint_environment_rejected(self):
        cfg = self.write_config()
        os.environ["DOCKER_HOST"] = f"unix://{self.runner.socket}"
        os.environ["DOCKER_CONTEXT"] = "remote"
        try:
            result = DockerSession(cfg, self.runner).verify()
        finally:
            os.environ.pop("DOCKER_HOST", None)
            os.environ.pop("DOCKER_CONTEXT", None)
        self.assertFalse(result["verified"])
        self.assertIn("ambiguity", result["errors"][0])

    def test_unlisted_local_socket_rejected(self):
        cfg = self.write_config()
        cfg["docker"]["allowed_endpoints"] = ["unix:///tmp/other.sock"]
        result = DockerSession(cfg, self.runner).verify()
        self.assertFalse(result["verified"])
        self.assertIn("allowlist", result["errors"][0])

    def test_verified_local_endpoint(self):
        result = self.session().status()
        self.assertTrue(result["verified"])
        self.assertTrue(result["endpoint"].startswith("unix://"))

    def test_unverified_peer_falls_back_to_metadata_only(self):
        cfg = self.write_config()
        with mock.patch(
            "t3maintenance.docker.verify_local_daemon",
            return_value=(False, "socket is a forwarded proxy"),
        ):
            session = DockerSession(cfg, self.runner)
            result = session.verify()
        self.assertTrue(result["readable"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["metadata_only"])
        self.assertIn("metadata-only", result["errors"][0])
        with self.assertRaises(MaintenanceError):
            session.mutation_env()

    def test_daemon_identity_drift_refuses_mutation(self):
        session = self.session()
        self.runner.daemon_id = "swapped-daemon"
        with self.assertRaises(MaintenanceError):
            session.assert_daemon_identity()
        self.runner.daemon_id = "test-daemon-id"
        self.assertIsInstance(session.assert_daemon_identity(), dict)

    def test_socket_owner_resolution_finds_listening_process(self):
        import socket as socket_module

        from t3maintenance.docker import _socket_owner_pids

        path = self.tmp / "owner.sock"
        server = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        try:
            server.bind(str(path))
            server.listen(1)
            self.assertIn(os.getpid(), _socket_owner_pids(str(path)))
        finally:
            server.close()

    def test_socket_inodes_only_counts_duplicate_listening_entries(self):
        from t3maintenance.docker import _socket_inodes

        net_unix = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 11111 /run/docker.sock\n"
            "0000: 00000002 00000000 00010000 0001 01 22222 /run/docker.sock\n"
            "0000: 00000002 00000000 00000000 0001 03 33333 /run/docker.sock\n"
        )
        self.assertEqual(
            _socket_inodes("/run/docker.sock", net_unix=net_unix),
            {"11111", "22222"},
        )

    def test_socket_owner_resolution_considers_all_inodes(self):
        from t3maintenance.docker import _socket_owner_pids

        proc = self.tmp / "proc"
        for pid, inode in ((4242, "11111"), (4243, "22222")):
            fd = proc / str(pid) / "fd"
            fd.mkdir(parents=True)
            (fd / "0").symlink_to(f"socket:[{inode}]")
        net_unix = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 11111 /run/docker.sock\n"
            "0000: 00000002 00000000 00010000 0001 01 22222 /run/docker.sock\n"
        )
        self.assertEqual(
            _socket_owner_pids("/run/docker.sock", proc_root=proc, net_unix=net_unix),
            {4242, 4243},
        )

    def test_verify_local_daemon_rejects_non_dockerd_socket_owner(self):
        import socket as socket_module

        verify_local_daemon = self.real_verify_local_daemon()

        path = self.tmp / "not-docker.sock"
        server = socket_module.socket(socket_module.AF_UNIX, socket_module.SOCK_STREAM)
        try:
            server.bind(str(path))
            server.listen(1)
            binary = self.tmp / "fake-dockerd"
            binary.write_text("#!/bin/sh\n")
            binary.chmod(0o755)
            ok, reason = verify_local_daemon(
                f"unix://{path}",
                expected_binary=binary,
            )
        finally:
            server.close()
        self.assertFalse(ok)
        self.assertTrue(
            "not the native dockerd binary" in reason
            or "does not match expected uid" in reason,
            reason,
        )

    def test_verify_local_daemon_rejects_non_dockerd_process(self):
        verify_local_daemon = self.real_verify_local_daemon()

        proc = self.tmp / "proc"
        self_proc = self.tmp / "selfproc"
        binary = self.tmp / "dockerd"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        other = self.tmp / "other-daemon"
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        pid = 5151
        proc_pid = proc / str(pid)
        (proc_pid / "ns").mkdir(parents=True)
        (self_proc / "ns").mkdir(parents=True)
        (proc_pid / "ns" / "mnt").write_text("")
        (self_proc / "ns" / "mnt").write_text("")
        self_root = self_proc / "root"
        self_root.mkdir()
        (proc_pid / "root").symlink_to(self_root)
        (proc_pid / "exe").symlink_to(other)
        ok, reason = verify_local_daemon(
            "unix:///run/docker.sock",
            expected_binary=binary,
            proc_root=proc,
            self_proc=self_proc,
            peer_factory=lambda _path: (pid, os.geteuid(), 0),
            net_unix="",
            expected_uid=os.geteuid(),
        )
        self.assertFalse(ok)
        self.assertIn("not the native dockerd binary", reason)

    def test_verify_local_daemon_proves_executable_and_namespaces(self):
        verify_local_daemon = self.real_verify_local_daemon()

        proc = self.tmp / "proc"
        self_proc = self.tmp / "selfproc"
        binary = self.tmp / "dockerd"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        pid = 4242
        proc_pid = proc / str(pid)
        (proc_pid / "ns").mkdir(parents=True)
        (self_proc / "ns").mkdir(parents=True)
        self_mount = self_proc / "ns" / "mnt"
        self_mount.write_text("")
        os.link(self_mount, proc_pid / "ns" / "mnt")
        self_root = self_proc / "root"
        self_root.mkdir()
        (proc_pid / "root").symlink_to(self_root)
        (proc_pid / "exe").symlink_to(binary)
        ok, reason = verify_local_daemon(
            "unix:///run/docker.sock",
            expected_binary=binary,
            proc_root=proc,
            self_proc=self_proc,
            peer_factory=lambda _path: (pid, os.geteuid(), 0),
            net_unix="",
            expected_uid=os.geteuid(),
        )
        self.assertTrue(ok, reason)
        self.assertIn(f"process {pid}", reason)

    def test_verify_local_daemon_rejects_proxy_with_stale_dockerd_listener(self):
        verify_local_daemon = self.real_verify_local_daemon()

        proc = self.tmp / "proc"
        self_proc = self.tmp / "selfproc"
        binary = self.tmp / "dockerd"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        proxy = self.tmp / "proxy"
        proxy.write_text("#!/bin/sh\n")
        proxy.chmod(0o755)
        (self_proc / "ns").mkdir(parents=True)
        (self_proc / "ns" / "mnt").write_text("")
        self_root = self_proc / "root"
        self_root.mkdir()
        for pid, exe in ((111, binary), (222, proxy)):
            proc_pid = proc / str(pid)
            (proc_pid / "ns").mkdir(parents=True)
            (proc_pid / "ns" / "mnt").write_text("")
            (proc_pid / "root").symlink_to(self_root)
            (proc_pid / "exe").symlink_to(exe)
        for pid, inode in ((111, "1111"), (222, "2222")):
            fd = proc / str(pid) / "fd"
            fd.mkdir()
            (fd / "0").symlink_to(f"socket:[{inode}]")
        net_unix = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 1111 /run/docker.sock\n"
            "0000: 00000002 00000000 00010000 0001 01 2222 /run/docker.sock\n"
        )
        ok, reason = verify_local_daemon(
            "unix:///run/docker.sock",
            expected_binary=binary,
            proc_root=proc,
            self_proc=self_proc,
            peer_factory=lambda _path: (222, os.geteuid(), 0),
            net_unix=net_unix,
            expected_uid=os.geteuid(),
        )
        self.assertFalse(ok)
        self.assertIn("not the native dockerd binary", reason)

    def test_verify_local_daemon_rejects_ambiguous_pid1_socket_owners(self):
        verify_local_daemon = self.real_verify_local_daemon()

        proc = self.tmp / "proc"
        binary = self.tmp / "dockerd"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        net_unix = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 1111 /run/docker.sock\n"
            "0000: 00000002 00000000 00010000 0001 01 2222 /run/docker.sock\n"
        )
        ok, reason = verify_local_daemon(
            "unix:///run/docker.sock",
            expected_binary=binary,
            proc_root=proc,
            self_proc=self.tmp / "selfproc",
            peer_factory=lambda _path: (1, os.geteuid(), 0),
            net_unix=net_unix,
            expected_uid=os.geteuid(),
        )
        self.assertFalse(ok)
        self.assertIn("competing listening inodes", reason)

    def test_verify_local_daemon_ignores_connected_socket_entries(self):
        verify_local_daemon = self.real_verify_local_daemon()

        proc = self.tmp / "proc"
        self_proc = self.tmp / "selfproc"
        binary = self.tmp / "dockerd"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        pid = 333
        proc_pid = proc / str(pid)
        (proc_pid / "ns").mkdir(parents=True)
        (self_proc / "ns").mkdir(parents=True)
        self_mount = self_proc / "ns" / "mnt"
        self_mount.write_text("")
        os.link(self_mount, proc_pid / "ns" / "mnt")
        self_root = self_proc / "root"
        self_root.mkdir()
        (proc_pid / "root").symlink_to(self_root)
        (proc_pid / "exe").symlink_to(binary)
        (proc_pid / "fd").mkdir()
        (proc_pid / "fd" / "0").symlink_to("socket:[3333]")
        net_unix = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 3333 /run/docker.sock\n"
            "0000: 00000002 00000000 00000000 0001 03 4444 /run/docker.sock\n"
        )
        ok, reason = verify_local_daemon(
            "unix:///run/docker.sock",
            expected_binary=binary,
            proc_root=proc,
            self_proc=self_proc,
            peer_factory=lambda _path: (1, os.geteuid(), 0),
            net_unix=net_unix,
            expected_uid=os.geteuid(),
        )
        self.assertTrue(ok, reason)
        self.assertIn(f"process {pid}", reason)

    def test_verify_local_daemon_resolves_systemd_socket_activation(self):
        verify_local_daemon = self.real_verify_local_daemon()

        proc = self.tmp / "proc"
        self_proc = self.tmp / "selfproc"
        binary = self.tmp / "dockerd"
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
        manager = self.tmp / "systemd-manager"
        manager.write_text("#!/bin/sh\n")
        manager.chmod(0o755)
        (self_proc / "ns").mkdir(parents=True)
        self_mount = self_proc / "ns" / "mnt"
        self_mount.write_text("")
        self_root = self_proc / "root"
        self_root.mkdir()
        for pid, exe in ((1, manager), (333, binary)):
            proc_pid = proc / str(pid)
            (proc_pid / "ns").mkdir(parents=True)
            (proc_pid / "root").symlink_to(self_root)
            (proc_pid / "exe").symlink_to(exe)
        os.link(self_mount, proc / "333" / "ns" / "mnt")
        (proc / "333" / "fd").mkdir()
        (proc / "333" / "fd" / "0").symlink_to("socket:[3333]")
        net_unix = (
            "Num       RefCount Protocol Flags    Type St Inode Path\n"
            "0000: 00000002 00000000 00010000 0001 01 3333 /run/docker.sock\n"
        )
        ok, reason = verify_local_daemon(
            "unix:///run/docker.sock",
            expected_binary=binary,
            proc_root=proc,
            self_proc=self_proc,
            peer_factory=lambda _path: (1, os.geteuid(), 0),
            net_unix=net_unix,
            expected_uid=os.geteuid(),
        )
        self.assertTrue(ok, reason)
        self.assertIn("process 333", reason)

    def test_peer_swap_after_verification_refuses_mutation(self):
        session = self.session()
        session.peer_checker = lambda _endpoint: (False, "socket replaced by proxy")
        with self.assertRaisesRegex(MaintenanceError, "locality"):
            session.assert_daemon_identity()
        self.assertEqual(session.daemon_id, "test-daemon-id")

    def test_buildx_builder_must_be_local_docker_driver(self):
        from t3maintenance.docker import verify_buildx_builder

        session = self.session()
        ok, reason, details = verify_buildx_builder(session)
        self.assertTrue(ok, reason)
        self.assertEqual(details["driver"], "docker")

        self.runner.buildx_driver = "remote"
        ok, reason, _details = verify_buildx_builder(session)
        self.assertFalse(ok)
        self.assertIn("not the local docker driver", reason)

        self.runner.buildx_driver = "docker"
        self.runner.buildx_endpoint = f"unix://{self.tmp / 'other.sock'}"
        ok, reason, _details = verify_buildx_builder(session)
        self.assertFalse(ok)
        self.assertIn("not the verified daemon", reason)

    def test_unowned_and_malformed_resources_are_never_owned(self):
        cfg = self.write_config()
        registry = self.registry()
        unowned = resolve_ownership("container", "c" * 64, {}, cfg, registry)
        self.assertFalse(unowned.owned)
        malformed = resolve_ownership(
            "container", "c" * 64, {"io.t3code.managed": "true"}, cfg, registry
        )
        self.assertTrue(malformed.malformed)
        self.assertFalse(malformed.owned)

    def test_registry_and_label_conflict_blocks_ownership(self):
        cfg = self.write_config()
        record = OwnershipRecord(
            kind="container",
            id="c" * 64,
            name="demo",
            task_id="other-task",
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
        )
        registry = self.registry([record])
        ownership = resolve_ownership(
            "container",
            "c" * 64,
            owned_labels(),
            cfg,
            registry,
            "test-daemon-id",
        )
        self.assertTrue(ownership.conflict)
        self.assertFalse(ownership.owned)

    def test_running_container_is_protected_even_when_old(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "running", running=True, labels=owned_labels()
        )
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        item = inv.containers[0]
        protected, reasons = protected_reasons("container", item, cfg, self.snapshot())
        self.assertTrue(protected)
        self.assertTrue(any("running" in reason for reason in reasons))

    def test_stopped_container_retention_uses_finished_time(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "fresh", stopped_hours=1, labels=owned_labels()
        )
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        item = inv.containers[0]
        protected, reasons = protected_reasons("container", item, cfg, self.snapshot())
        self.assertTrue(protected)
        self.assertTrue(any("retention" in reason for reason in reasons))

    def test_container_missing_stop_time_is_protected(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64,
            "unknown",
            stopped_time="0001-01-01T00:00:00Z",
            labels=owned_labels(),
        )
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        protected, reasons = protected_reasons(
            "container", inv.containers[0], cfg, self.snapshot()
        )
        self.assertTrue(protected)
        self.assertTrue(any("unknown" in reason for reason in reasons))

    def test_active_t3_task_and_unavailable_t3_state_protect(self):
        cfg = self.write_config()
        self.runner.add_container("c" * 64, "old", labels=owned_labels())
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        item = inv.containers[0]
        protected, reasons = protected_reasons(
            "container", item, cfg, self.snapshot(active=True)
        )
        self.assertTrue(protected)
        self.assertTrue(any("active" in reason for reason in reasons))
        protected, reasons = protected_reasons(
            "container", item, cfg, self.snapshot(unavailable=True)
        )
        self.assertTrue(protected)
        self.assertTrue(any("unavailable" in reason for reason in reasons))

    def test_non_disposable_resource_is_protected(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "keep", labels=owned_labels(disposable="false")
        )
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        protected, reasons = protected_reasons(
            "container", inv.containers[0], cfg, self.snapshot()
        )
        self.assertTrue(protected)
        self.assertTrue(any("disposable" in reason for reason in reasons))

    def test_label_registry_disposable_conflict_is_protected(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "keep", labels=owned_labels(disposable="false")
        )
        record = OwnershipRecord(
            kind="container",
            id="c" * 64,
            name="keep",
            task_id="task-retired",
            role="test",
            owner="t3code",
            adopted_at=iso(),
            disposable=True,
            daemon_id="test-daemon-id",
        )
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry([record]), cfg
        )
        ownership = inv.containers[0].ownership
        self.assertTrue(ownership.conflict)
        protected, reasons = protected_reasons(
            "container", inv.containers[0], cfg, self.snapshot()
        )
        self.assertTrue(protected)
        self.assertTrue(any("disagree" in reason for reason in reasons))

    def test_attached_and_builtin_networks_are_protected(self):
        cfg = self.write_config()
        self.runner.add_network(
            "n" * 64, "owned-net", labels=owned_labels(kind="network")
        )
        self.runner.add_network("b" * 64, "bridge", labels=owned_labels(kind="network"))
        self.runner.add_network(
            "a" * 64,
            "attached",
            labels=owned_labels(kind="network"),
            attached=["c" * 64],
        )
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        reasons = {
            item.name: protected_reasons("network", item, cfg, self.snapshot())
            for item in inv.networks
        }
        self.assertFalse(reasons["owned-net"][0])
        self.assertTrue(reasons["bridge"][0])
        self.assertTrue(reasons["attached"][0])

    def test_referenced_image_is_protected(self):
        cfg = self.write_config()
        image_id = "sha256:" + "a" * 64
        self.runner.add_image(image_id, labels=owned_labels(kind="image"))
        self.runner.add_container("c" * 64, "user", image=image_id)
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        protected, reasons = protected_reasons(
            "image", inv.images[0], cfg, self.snapshot()
        )
        self.assertTrue(protected)
        self.assertTrue(any("referenced" in reason for reason in reasons))

    def test_volumes_are_report_only(self):
        cfg = self.write_config()
        self.runner.add_volume("data", labels=owned_labels(kind="volume"))
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        volume = inv.volumes[0]
        self.assertIsNone(volume.size_bytes)
        self.assertNotIn("report_only", volume.to_dict())
        protected, reasons = protected_reasons("volume", volume, cfg, self.snapshot())
        self.assertTrue(protected)
        self.assertIn("report-only", " ".join(reasons))

    def test_inventory_failure_fails_closed(self):
        cfg = self.write_config()
        self.runner.command_failures.add("docker ps")
        session = self.session(cfg)
        inv = __import__("t3maintenance.docker", fromlist=["inventory"]).inventory(
            session, self.registry(), cfg
        )
        self.assertFalse(inv.ok)
        self.assertIn("failed", inv.error)


class CleanupTests(BaseCase):
    def base_container(self, **labels):
        self.runner.add_container("c" * 64, "old", labels=owned_labels(**labels))

    def test_dry_run_never_mutates(self):
        cfg = self.write_config()
        self.base_container()
        self.runner.add_image("sha256:" + "a" * 64, labels=owned_labels(kind="image"))
        self.runner.add_network(
            "n" * 64, "old-net", labels=owned_labels(kind="network")
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            dry_run=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80, 4 * 1024 * 1024)),
        )
        mutations = [
            call
            for call in self.runner.calls
            if call[:2] == ["docker", "rm"]
            or call[:3]
            in (
                ["docker", "network", "rm"],
                ["docker", "image", "rm"],
                ["docker", "buildx", "prune"],
                ["uv", "cache", "prune"],
            )
        ]
        self.assertEqual(mutations, [])
        self.assertEqual(report["result"], "dry-run")
        self.assertTrue(
            any(action["status"] == "planned" for action in report["actions"])
        )

    def test_lifecycle_dry_run_blocks_owned_mutations(self):
        cfg = self.write_config()
        self.base_container()
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80, 4 * 1024 * 1024)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "lifecycle_dry_run" in reason
                for action in report["skipped"]
                for reason in action.get("reasons", [])
            )
        )

    def test_below_threshold_skips_but_force_bypasses_threshold(self):
        cfg = self.write_config(target_threshold=40, lifecycle_dry_run=False)
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(50, 4 * 1024 * 1024)),
        )
        self.assertEqual(report["result"], "skipped")
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.base_container()
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(50, 4 * 1024 * 1024),
                make_disk(50, 4 * 1024 * 1024),
                make_disk(45, 5 * 1024 * 1024),
            ),
        )
        self.assertTrue(any(call[:2] == ["docker", "rm"] for call in self.runner.calls))
        self.assertEqual(report["executed"][0]["resource"], "c" * 64)

    def test_target_stops_remaining_actions(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        self.runner.add_network(
            "n" * 64, "old-net", labels=owned_labels(kind="network")
        )
        ctx = self.ctx(cfg)
        before = make_disk(80, 1 * 1024 * 1024)
        after = make_disk(60, 4 * 1024 * 1024)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(before, before, after, after),
        )
        self.assertTrue(report["target_reached"])
        container_mutations = [
            call for call in self.runner.calls if call[:2] == ["docker", "rm"]
        ]
        network_mutations = [
            call
            for call in self.runner.calls
            if call[:3] == ["docker", "network", "rm"]
        ]
        self.assertTrue(container_mutations)
        self.assertFalse(network_mutations)
        self.assertTrue(
            any(action["status"] == "skipped" for action in report["skipped"])
        )

    def test_cleanup_continues_between_trigger_and_recovery_target(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        self.runner.add_network(
            "1" * 64, "old-net", labels=owned_labels(kind="network")
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(80, 4 * 1024 * 1024),
                make_disk(80, 4 * 1024 * 1024),
                make_disk(68, 4 * 1024 * 1024),
                make_disk(68, 4 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
            ),
        )
        # 68% is below the 70% trigger but above the 60% target: the sweep
        # must continue instead of stopping as soon as pressure clears.
        removals = [call for call in self.runner.calls if call[:2] == ["docker", "rm"]]
        network_removals = [
            call
            for call in self.runner.calls
            if call[:3] == ["docker", "network", "rm"]
        ]
        self.assertEqual(removals, [["docker", "rm", "c" * 64]])
        self.assertTrue(network_removals)
        self.assertEqual(len(report["executed"]), 2)
        self.assertTrue(report["target_reached"])

    def test_minimum_free_space_keeps_sweep_running_above_target_percent(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        self.runner.add_network(
            "2" * 64, "low-free-net", labels=owned_labels(kind="network")
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(80, 1 * 1024 * 1024),
                make_disk(80, 1 * 1024 * 1024),
                make_disk(65, 1 * 1024 * 1024),
                make_disk(65, 1 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
            ),
        )
        # 65% meets the percentage target but not the 3 GiB free-space target.
        self.assertTrue(
            any(call[:3] == ["docker", "network", "rm"] for call in self.runner.calls)
        )
        self.assertEqual(len(report["executed"]), 2)
        self.assertTrue(report["target_reached"])

    def test_target_met_before_operation_skips_mutation(self):
        cfg = self.write_config()
        self.base_container()
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(80, 4 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
            ),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "recovery target" in reason
                for action in report["skipped"]
                for reason in action.get("reasons", [])
            )
        )

    def test_disk_recheck_failure_stops_before_mutation(self):
        cfg = self.write_config()
        self.base_container()
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80, complete=False)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertEqual(report["result"], "blocked")
        self.assertTrue(report["failed"])

    def test_after_operation_measurement_failure_never_claims_recovery(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(80),
                make_disk(80),
                make_disk(80, complete=False),
                make_disk(80, complete=False),
            ),
        )
        self.assertFalse(report["target_reached"])
        self.assertEqual(report["recovery_result"], "measurement-error")
        self.assertTrue(report["failures"])
        self.assertFalse(report["reclaimed_complete"])
        self.assertEqual(report["reclaimed_kib"], 0)
        self.assertIn("not measured", report["reclaimed_human"])

    def test_final_measurement_exception_never_claims_recovery(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        ctx = self.ctx(cfg)
        before = make_disk(80, 1 * 1024 * 1024)
        pre_action = make_disk(70, 2 * 1024 * 1024)
        calls = {"count": 0}

        def disk_fn():
            calls["count"] += 1
            if calls["count"] == 1:
                return before
            if calls["count"] == 2:
                return pre_action
            raise MaintenanceError("df unavailable after deletion")

        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_fn,
        )
        self.assertEqual(report["result"], "blocked")
        self.assertEqual(report["recovery_result"], "measurement-error")
        self.assertFalse(report["reclaimed_complete"])
        self.assertEqual(report["reclaimed_kib"], 0)
        self.assertIn("not measured", report["reclaimed_human"])

    def test_no_space_recovered_is_reported_honestly(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        ctx = self.ctx(cfg)
        disk = make_disk(80, 1 * 1024 * 1024)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(disk, disk, disk, disk),
        )
        self.assertEqual(report["reclaimed_kib"], 0)
        self.assertTrue(report["reclaimed_complete"])
        self.assertFalse(report["target_reached"])
        self.assertEqual(report["recovery_result"], "insufficient")
        self.assertIn("minimum free-space target not met", report["recovery_reasons"])

    def test_command_failure_is_distinguished_from_recovery(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        self.runner.command_failures.add("docker rm")
        ctx = self.ctx(cfg)
        disk = make_disk(80)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(disk, disk, disk, disk),
        )
        self.assertEqual(report["command_result"], "partial")
        self.assertTrue(report["failed"])
        self.assertFalse(report["target_reached"])

    def test_registry_corruption_blocks_owned_cleanup(self):
        cfg = self.write_config()
        self.base_container()
        (self.state / "ownership.json").write_text("{broken")
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(any("registry" in warning for warning in report["warnings"]))
        self.assertIn(report["result"], {"blocked", "partial"})

    def test_unavailable_t3_state_blocks_owned_cleanup(self):
        cfg = self.write_config()
        self.base_container()
        ctx = self.ctx(cfg, snapshot=self.snapshot(unavailable=True))
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any("T3 state unavailable" in warning for warning in report["warnings"])
        )

    def test_running_container_never_stopped_or_removed(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "running", running=True, labels=owned_labels()
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(
                call[:2] in (["docker", "stop"], ["docker", "rm"])
                for call in self.runner.calls
            )
        )
        self.assertTrue(any("running" in warning for warning in report["warnings"]))

    def test_unowned_resources_never_deleted(self):
        cfg = self.write_config()
        self.runner.add_container("c" * 64, "unowned")
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(report["result"] in {"blocked", "partial"})

    def test_resource_state_change_after_inventory_protects(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        ctx = self.ctx(cfg)
        original = self.runner.containers[0]
        original["State"] = {
            "Running": True,
            "Status": "running",
            "FinishedAt": "0001-01-01T00:00:00Z",
        }
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_automatic_disabled_and_stage_flags(self):
        cfg = self.write_config(
            automatic_cleanup=False,
            automatic_stages={"uv-cache": True},
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80)),
        )
        self.assertEqual(report["result"], "disabled")
        cfg = self.write_config(
            automatic_cleanup=True,
            automatic_stages={"uv-cache": True},
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(70)),
        )
        self.assertIn("uv-cache", report["blockers"])
        self.assertNotIn(
            ["uv", "cache", "prune", "--cache-dir", str(self.runner.uv_cache)],
            self.runner.calls,
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )

    def test_host_buildkit_prune_requires_opt_in(self):
        cfg = self.write_config(allow_host_buildkit_prune=False)
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80)),
        )
        build_actions = [
            action
            for action in report["actions"]
            if action["stage"] == "docker-build-cache"
        ]
        self.assertTrue(build_actions)
        self.assertEqual(build_actions[0]["status"], "skipped")
        self.assertFalse(
            any(call[:3] == ["docker", "buildx", "prune"] for call in self.runner.calls)
        )

    def test_lifecycle_dry_run_blocks_host_build_cache(self):
        self.runner.build_cache = [{"Size": "3GiB", "InUse": False, "Shared": False}]
        cfg = self.write_config(
            automatic_cleanup=True,
            lifecycle_dry_run=True,
            allow_host_buildkit_prune=True,
            automatic_stages={"docker-build-cache": True},
        )
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:3] == ["docker", "buildx", "prune"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "lifecycle_dry_run" in reason
                for action in report["skipped"]
                for reason in action.get("reasons", [])
            )
        )

    def test_malformed_inventory_blocks_host_build_cache(self):
        cfg = self.write_config(
            automatic_cleanup=True,
            lifecycle_dry_run=False,
            allow_host_buildkit_prune=True,
            automatic_stages={"docker-build-cache": True},
        )
        self.runner.command_failures.add("docker ps")
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:3] == ["docker", "buildx", "prune"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "Docker inventory failed" in reason
                for action in report["skipped"]
                for reason in action.get("reasons", [])
            )
        )

    def test_mutations_pin_verified_endpoint(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        ctx = self.ctx(cfg)
        engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(70)),
        )
        index = next(
            index
            for index, call in enumerate(self.runner.calls)
            if call[:2] == ["docker", "rm"]
        )
        env = self.runner.envs[index]
        self.assertIsNotNone(env)
        self.assertEqual(env["DOCKER_HOST"], ctx.session.endpoint)
        self.assertNotIn("DOCKER_CONTEXT", env)

    def test_automatic_uv_prune_is_blocked_without_reader_interlock(self):
        cfg = self.write_config(
            automatic_cleanup=True, automatic_stages={"uv-cache": True}
        )
        ctx = self.ctx(cfg)
        engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        calls = [
            call for call in self.runner.calls if call[:3] == ["uv", "cache", "prune"]
        ]
        self.assertEqual(calls, [])

    def test_concurrent_cleanup_lock_rejected(self):
        cfg = self.write_config()
        ctx = self.ctx(cfg)
        handle = reporting.acquire_lock()
        try:
            with self.assertRaises(MaintenanceError):
                engine.cleanup(cfg, ctx=ctx, disk_fn=disk_values(make_disk(80)))
        finally:
            reporting.close_lock(handle)

    def test_actions_are_persisted_atomically(self):
        cfg = self.write_config()
        ctx = self.ctx(cfg)
        engine.cleanup(
            cfg,
            dry_run=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80)),
        )
        report_file = reporting.report_path("cleanup")
        self.assertTrue(report_file.exists())
        self.assertEqual(report_file.stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(report_file.parent.glob("*.tmp")))

    def test_metadata_only_protects_owned_docker_and_uv(self):
        cfg = self.write_config(
            lifecycle_dry_run=False,
            automatic_cleanup=True,
            automatic_stages={"owned-containers": True, "uv-cache": True},
        )
        self.base_container()
        with mock.patch(
            "t3maintenance.docker.verify_local_daemon",
            return_value=(False, "socket peer is unverifiable"),
        ):
            session = DockerSession(cfg, self.runner)
            session.verify()
        self.assertFalse(session.verified)
        self.assertTrue(session.readable)
        ctx = engine.Context(
            cfg=cfg,
            runner=self.runner,
            session=session,
            registry=Registry.load(),
            snapshot=self.snapshot(),
            registry_loader=lambda: Registry.load(self.state / "ownership.json"),
            snapshot_loader=lambda: self.snapshot(),
        )
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertNotIn(
            ["uv", "cache", "prune", "--cache-dir", str(self.runner.uv_cache)],
            self.runner.calls,
        )
        self.assertTrue(
            any(
                action["stage"] == "owned-containers" and action["status"] == "skipped"
                for action in report["skipped"]
            )
        )
        self.assertTrue(
            any("metadata-only" in warning for warning in report["warnings"])
        )

    def test_daemon_identity_drift_blocks_remaining_docker_and_uv(self):
        cfg = self.write_config(
            lifecycle_dry_run=False,
            automatic_cleanup=True,
            automatic_stages={
                "owned-containers": True,
                "owned-networks": True,
                "owned-images": True,
                "uv-cache": True,
            },
        )
        self.base_container()
        self.runner.add_network(
            "n" * 64, "old-net", labels=owned_labels(kind="network")
        )
        self.runner.add_image("sha256:" + "a" * 64, labels=owned_labels(kind="image"))
        ctx = self.ctx(cfg)
        self.runner.daemon_id = "swapped-daemon"
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        for call in self.runner.calls:
            self.assertNotEqual(call[:2], ["docker", "rm"])
            self.assertNotEqual(call[:3], ["docker", "network", "rm"])
            self.assertNotEqual(call[:3], ["docker", "image", "rm"])
            self.assertNotEqual(call[:3], ["docker", "buildx", "prune"])
        self.assertNotIn(
            ["uv", "cache", "prune", "--cache-dir", str(self.runner.uv_cache)],
            self.runner.calls,
        )
        self.assertTrue(report["failed"])
        self.assertTrue(
            any(
                "Docker revalidation failed during this sweep" in warning
                for warning in report["warnings"]
            )
        )
        self.assertTrue(
            any("Docker revalidation failed" in item for item in report["failures"])
        )

    def test_fresh_snapshot_reactivation_blocks_planned_deletion(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        ctx = self.ctx(cfg)
        ctx.snapshot_loader = lambda: self.snapshot(active=True)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_trigger_pressure_and_recovery_target_are_reported_separately(self):
        cfg = self.write_config()
        self.runner.set_disk(55, 8 * 1024 * 1024)
        ctx = self.ctx(cfg)
        report = engine.cleanup(
            cfg,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(55, 8 * 1024 * 1024)),
        )
        self.assertEqual(report["result"], "skipped")
        self.assertFalse(report["trigger_pressure"]["active"])
        self.assertTrue(report["recovery_target"]["reached"])
        self.assertIn("reasons", report["trigger_pressure"])
        self.assertIn("percent_failures", report["recovery_target"])
        self.assertEqual(report["recovery_target"]["percent_failures"], [])

    def test_never_uses_forbidden_docker_commands(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.base_container()
        self.runner.add_network(
            "n" * 64, "old-net", labels=owned_labels(kind="network")
        )
        self.runner.add_image("sha256:" + "a" * 64, labels=owned_labels(kind="image"))
        ctx = self.ctx(cfg)
        engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        for call in self.runner.calls:
            self.assertNotIn("--force", call)
            self.assertNotEqual(call[:3], ["docker", "system", "prune"])
            self.assertNotEqual(call[:3], ["docker", "volume", "rm"])
            self.assertNotEqual(call[:3], ["docker", "container", "stop"])
            self.assertNotIn(call[:2], (["docker", "stop"], ["docker", "kill"]))
            self.assertNotIn(call[:2], (["docker", "restart"], ["docker", "update"]))

    def test_only_buildkit_opt_in_uses_force(self):
        self.runner.build_cache = [{"Size": "3GiB", "InUse": False, "Shared": False}]
        cfg = self.write_config(
            automatic_cleanup=True,
            lifecycle_dry_run=False,
            allow_host_buildkit_prune=True,
            automatic_stages={"docker-build-cache": True},
        )
        ctx = self.ctx(cfg)
        engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        force_calls = [call for call in self.runner.calls if "--force" in call]
        self.assertEqual(len(force_calls), 1, self.runner.calls)
        self.assertEqual(force_calls[0][:3], ["docker", "buildx", "prune"])


class ReportingTests(BaseCase):
    def setUp(self):
        super().setUp()
        roots = mock.patch.object(
            telemetry, "roots", return_value={"fixture": (self.tmp / "allocation",)}
        )
        roots.start()
        self.addCleanup(roots.stop)

    def test_audit_persists_private_report(self):
        cfg = self.write_config()
        report = engine.audit_report(cfg, self.runner)
        self.assertTrue(reporting.report_path("audit").exists())
        self.assertEqual(reporting.report_path("audit").stat().st_mode & 0o777, 0o600)
        self.assertIn("report_only", report["worktrees"])

    def test_lock_refuses_symlinked_ancestor_and_outside_path(self):
        real = self.base / "real-state"
        real.mkdir()
        link = self.base / "linked-state"
        link.symlink_to(real)
        with self.assertRaises(MaintenanceError):
            reporting.acquire_lock(link / "maintenance.lock")
        self.assertFalse((real / "maintenance.lock").exists())
        with self.assertRaises(MaintenanceError):
            reporting.acquire_lock(self.tmp / "outside.lock")
        self.assertFalse((self.tmp / "outside.lock").exists())

    def test_critical_warning_cooldown(self):
        cfg = self.write_config(critical_cooldown_minutes=60)
        self.assertTrue(reporting.critical_warning_due(cfg))
        self.assertFalse(reporting.critical_warning_due(cfg))

    def test_monitor_is_quiet_when_healthy(self):
        cfg = self.write_config()
        self.runner.set_disk(50, 8 * 1024 * 1024)
        output = io.StringIO()
        with redirect_stdout(output):
            code = engine.monitor(cfg, self.runner)
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue(), "")

    def test_monitor_reports_critical_pressure_without_failing_execution(self):
        cfg = self.write_config()
        self.runner.set_disk(90, 100 * 1024)
        first = io.StringIO()
        with redirect_stdout(first):
            code = engine.monitor(cfg, self.runner)
        self.assertEqual(code, 0)
        self.assertIn("critical-space", first.getvalue())
        second = io.StringIO()
        with redirect_stdout(second):
            code = engine.monitor(cfg, self.runner)
        self.assertEqual(code, 0)
        self.assertEqual(second.getvalue(), "")

    def test_lightweight_monitor_does_not_contact_docker(self):
        cfg = self.write_config()
        self.runner.docker_ok = False
        self.runner.set_disk(50, 8 * 1024 * 1024)
        output = io.StringIO()
        with redirect_stdout(output):
            code = engine.monitor(cfg, self.runner)
        self.assertEqual(code, 0)
        self.assertFalse(any(call[0] == "docker" for call in self.runner.calls))


class CacheAndReportingTests(BaseCase):
    def test_npm_npx_are_reported_and_never_executed(self):
        cfg = self.write_config()
        inv = caches.cache_inventory(self.runner, cfg)
        resources = {entry["resource"]: entry for entry in inv["entries"]}
        self.assertIn("npm download cache", resources)
        self.assertIn("npx cache", resources)
        self.assertFalse(resources["npm download cache"]["automatic"])
        engine.cleanup(
            cfg,
            use_lock=False,
            ctx=self.ctx(cfg),
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["npm", "cache"] for call in self.runner.calls)
        )

    def test_playwright_report_only(self):
        cfg = self.write_config()
        browser = self.home / ".cache" / "ms-playwright" / "chromium-1234"
        browser.mkdir(parents=True)
        (browser / "binary").write_text("x")
        report = caches.playwright_inventory(self.runner, cfg)
        self.assertTrue(report["report_only"])
        self.assertEqual(report["browsers"][0]["version"], "1234")
        self.assertFalse(report["browsers"][0]["obsolete_candidate"])
        self.assertFalse(any(call[0] == "rm" for call in self.runner.calls))

    def test_opencode_platform_hardlinks_detected(self):
        cfg = self.write_config()
        package = self.runner.npm_global / "opencode-linux"
        package.mkdir(parents=True)
        binary = package / "opencode-linux-x64"
        binary.write_text("x")
        alias = package / "opencode-linux-arm64"
        os.link(binary, alias)
        os.chmod(binary, 0o755)
        report = caches.global_software_inventory(self.runner, cfg)
        record = next(
            item for item in report["packages"] if item["name"] == "opencode-linux"
        )
        self.assertTrue(record["opencode_platform_binaries"][0]["hard_linked"])

    def test_worktrees_and_scratch_are_report_only(self):
        cfg = self.write_config()
        scratch_item = self.scratch / "2026-01-01-example"
        scratch_item.mkdir()
        (scratch_item / "data").write_text("x")
        report = engine.audit_report(cfg, self.runner)
        self.assertTrue(report["scratch"]["report_only"])
        self.assertTrue(report["worktrees"]["report_only"])
        engine.cleanup(
            cfg,
            use_lock=False,
            ctx=self.ctx(cfg),
            disk_fn=disk_values(make_disk(80), make_disk(80)),
        )
        self.assertTrue((scratch_item / "data").exists())
        self.assertFalse(any(call[0] == "rm" for call in self.runner.calls))

    def test_protected_cache_path_and_symlink_fail_closed(self):
        cfg = self.write_config()
        self.runner.npm_cache = self.project / "npm-cache"
        entry = caches.cache_inventory(self.runner, cfg)
        npm = next(
            item
            for item in entry["entries"]
            if item["resource"] == "npm download cache"
        )
        self.assertFalse(npm["ok"])
        self.assertIn("protected", npm["error"])
        actual = self.tmp / "real-cache"
        actual.mkdir()
        (actual / "x").write_text("x")
        link = self.tmp / "link-cache"
        link.symlink_to(actual)
        with self.assertRaises(MaintenanceError):
            caches._du_kib(link, self.runner, cfg)

    def test_uv_cache_native_prune_only(self):
        cfg = self.write_config()
        entry = caches.uv_cache_inventory(self.runner, cfg)
        self.assertTrue(entry["ok"])
        self.assertFalse(entry["automatic"])
        self.assertFalse(
            any(call[:3] == ["uv", "cache", "prune"] for call in self.runner.calls)
        )


class T3StateTests(BaseCase):
    def make_db(self, *, active=False, deleted=True):
        db_dir = self.tmp / "t3" / "userdata"
        db_dir.mkdir(parents=True, exist_ok=True)
        db = db_dir / "statev2.sqlite"
        db.unlink(missing_ok=True)
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
              thread_id TEXT, project_id TEXT, updated_at TEXT, archived_at TEXT,
              deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runs (
              run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_sessions (
              provider_session_id TEXT, thread_id TEXT, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads (
              provider_thread_id TEXT, thread_id TEXT, status TEXT,
              payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
              runtime_request_id TEXT, thread_id TEXT, status TEXT);
            """
        )
        now = utcnow()
        updated = iso(now if active else now - timedelta(days=3))
        deleted_at = None if active else iso(now - timedelta(days=3))
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            (
                "task-retired",
                "project",
                updated,
                None,
                deleted_at,
                json.dumps({"worktreePath": "/tmp/worktree", "deletedAt": deleted_at}),
            ),
        )
        if active:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_sessions VALUES (?,?,?)",
                ("session", "task-retired", "running"),
            )
        conn.commit()
        conn.close()
        return db

    def test_db_metadata_is_read_without_message_tables(self):
        self.make_db()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertTrue(snapshot.verified)
        self.assertIn("task-retired", snapshot.threads)
        self.assertTrue(snapshot.task_retired("task-retired")[0])
        self.assertEqual(snapshot.worktree_paths(), {"/tmp/worktree"})

    def test_deleted_state_must_agree_between_column_and_payload(self):
        db = self.make_db()
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_threads "
            "SET payload_json = ? WHERE thread_id = 'task-retired'",
            (json.dumps({"worktreePath": "/tmp/worktree"}),),
        )
        conn.commit()
        conn.close()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.verified)
        self.assertTrue(
            any("deletion state disagrees" in warning for warning in snapshot.warnings)
        )
        self.assertFalse(snapshot.task_retired("task-retired")[0])

    def test_payload_only_deletion_does_not_authorize_retirement(self):
        db = self.make_db()
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_threads "
            "SET deleted_at = NULL, payload_json = ? WHERE thread_id = 'task-retired'",
            (json.dumps({"worktreePath": "/tmp/worktree", "deletedAt": iso()}),),
        )
        conn.commit()
        conn.close()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.verified)
        self.assertTrue(
            any("deletion state disagrees" in warning for warning in snapshot.warnings)
        )

    def test_archive_state_must_agree_between_column_and_payload(self):
        db = self.make_db()
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_threads "
            "SET archived_at = ? WHERE thread_id = 'task-retired'",
            (iso(),),
        )
        conn.commit()
        conn.close()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.verified)
        self.assertTrue(
            any("archive state disagrees" in warning for warning in snapshot.warnings)
        )

    def test_active_session_protects_task(self):
        self.make_db(active=True)
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_retired("task-retired")[0])

    def test_incomplete_db_schema_is_unverified(self):
        db_dir = self.tmp / "t3" / "userdata"
        db_dir.mkdir(parents=True, exist_ok=True)
        db = db_dir / "statev2.sqlite"
        db.unlink(missing_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE unrelated (id TEXT)")
        conn.commit()
        conn.close()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.verified)
        self.assertTrue(snapshot.warnings)

    def test_unknown_task_is_never_retired(self):
        snapshot = self.snapshot()
        self.assertFalse(snapshot.task_retired("other-task")[0])

    def test_malformed_thread_payload_fails_closed(self):
        db_dir = self.tmp / "t3" / "userdata"
        db_dir.mkdir(parents=True, exist_ok=True)
        db = db_dir / "statev2.sqlite"
        db.unlink(missing_ok=True)
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
              thread_id TEXT, project_id TEXT, updated_at TEXT, archived_at TEXT,
              deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runs (
              run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_sessions (
              provider_session_id TEXT, thread_id TEXT, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads (
              provider_thread_id TEXT, thread_id TEXT, status TEXT,
              payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
              runtime_request_id TEXT, thread_id TEXT, status TEXT);
            """
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("task-retired", "project", iso(), None, iso(), "{not-json"),
        )
        conn.commit()
        conn.close()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.verified)
        self.assertTrue(snapshot.warnings)

    def test_completed_task_is_weaker_than_retirement(self):
        now = utcnow()
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        thread = ThreadState(
            id="resumable",
            updated_at=now - timedelta(minutes=5),
            archived=False,
            latest_run_status="completed",
        )
        snapshot.threads = {"resumable": thread}
        # Completion permits an explicit resource release for an ordinary
        # completed-but-resumable task. It is not deletion authorization.
        self.assertFalse(snapshot.task_retired("resumable")[0])
        ok, reason = snapshot.task_completed("resumable")
        self.assertTrue(ok, reason)
        thread.latest_run_status = "running"
        self.assertFalse(snapshot.task_completed("resumable")[0])
        thread.latest_run_status = "completed"
        thread.session_running = True
        self.assertFalse(snapshot.task_completed("resumable")[0])

    def test_settled_state_requires_t3_evidence_and_no_live_provider(self):
        db_dir = self.tmp / "t3" / "userdata"
        db_dir.mkdir(parents=True, exist_ok=True)
        db = db_dir / "statev2.sqlite"
        db.unlink(missing_ok=True)
        conn = sqlite3.connect(db)
        conn.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
              thread_id TEXT, project_id TEXT, updated_at TEXT, archived_at TEXT,
              deleted_at TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runs (
              run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_sessions (
              provider_session_id TEXT, thread_id TEXT, status TEXT);
            CREATE TABLE orchestration_v2_projection_provider_threads (
              provider_thread_id TEXT, thread_id TEXT, status TEXT,
              payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_runtime_requests (
              runtime_request_id TEXT, thread_id TEXT, status TEXT);
            """
        )
        now = utcnow()
        settled_at = iso(now - timedelta(days=3))
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            (
                "task-settled",
                "project",
                iso(now - timedelta(days=2)),
                None,
                None,
                json.dumps(
                    {
                        "settledAt": settled_at,
                        "settledOverride": "settled",
                        "archivedAt": None,
                        "deletedAt": None,
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?)",
            ("run", "task-settled", 1, "completed"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "provider-thread",
                "task-settled",
                "idle",
                json.dumps({"pendingBackgroundTasks": []}),
            ),
        )
        conn.commit()
        conn.close()
        from t3maintenance.t3state import load_t3_snapshot

        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertTrue(snapshot.verified)
        ok, reason = snapshot.task_settled("task-settled")
        self.assertTrue(ok, reason)
        self.assertIn("settled", reason)

        # An explicitly not-loaded provider thread is quiescent, and an empty
        # background-task array is harmless.
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET status = ?, "
            "payload_json = ?",
            ("not_loaded", json.dumps({"pendingBackgroundTasks": []})),
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertTrue(snapshot.verified)
        self.assertTrue(snapshot.task_settled("task-settled")[0])

        # Non-empty provider background work blocks settlement. T3 stores
        # pendingBackgroundTasks on the provider thread, not the conversation.
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ?",
            (json.dumps({"pendingBackgroundTasks": [{"taskId": "bg"}]}),),
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])

        # One live provider thread cannot be hidden by a quiescent sibling.
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET "
            "status = 'idle', payload_json = ?",
            (json.dumps({"pendingBackgroundTasks": []}),),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "provider-thread-2",
                "task-settled",
                "active",
                json.dumps({"pendingBackgroundTasks": []}),
            ),
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])

        # Malformed provider background work fails closed.
        conn = sqlite3.connect(db)
        conn.execute(
            "DELETE FROM orchestration_v2_projection_provider_threads "
            "WHERE provider_thread_id = 'provider-thread-2'"
        )
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ?",
            (json.dumps({"pendingBackgroundTasks": {"not": "an array"}}),),
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])

        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json = ?",
            (json.dumps({"pendingBackgroundTasks": []}),),
        )
        conn.commit()
        conn.close()

        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET status = ?",
            ("active",),
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])

        # An empty provider status is unknown and fails closed.
        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET status = ''"
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])

        conn = sqlite3.connect(db)
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET status = 'idle'"
        )
        conn.execute("UPDATE orchestration_v2_projection_runs SET status = 'running'")
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])

        conn = sqlite3.connect(db)
        conn.execute("UPDATE orchestration_v2_projection_runs SET status = 'completed'")
        conn.execute(
            "UPDATE orchestration_v2_projection_threads SET payload_json = ?",
            (
                json.dumps(
                    {
                        "settledAt": None,
                        "settledOverride": "active",
                        "archivedAt": None,
                        "deletedAt": None,
                    }
                ),
            ),
        )
        conn.commit()
        conn.close()
        snapshot = load_t3_snapshot(cfg=self.write_config())
        self.assertFalse(snapshot.task_settled("task-settled")[0])


class AdoptionTests(BaseCase):
    def test_adopt_requires_retired_task_and_exact_reference(self):
        cfg = self.write_config()
        self.runner.add_container("c" * 64, "adopt-me")
        session = self.session(cfg)
        registry = self.registry()
        result = adopt(
            "container",
            "adopt-me",
            "task-retired",
            "test",
            cfg,
            registry,
            session,
            self.snapshot(),
            apply=False,
        )
        self.assertEqual(result["result"], "planned")
        self.assertFalse(result["applied"])
        self.assertFalse(registry.path.exists())
        with self.assertRaises(MaintenanceError):
            adopt(
                "container",
                "adopt-me",
                "task-retired",
                "test",
                cfg,
                registry,
                session,
                self.snapshot(active=True),
                apply=False,
            )
        with self.assertRaises(MaintenanceError):
            adopt(
                "container",
                "adopt",
                "task-retired",
                "test",
                cfg,
                registry,
                session,
                self.snapshot(),
                apply=False,
            )

    def test_adopt_apply_writes_private_registry_and_deduplicates(self):
        cfg = self.write_config()
        self.runner.add_container("c" * 64, "adopt-me")
        session = self.session(cfg)
        registry = self.registry()
        result = adopt(
            "container",
            "adopt-me",
            "task-retired",
            "test",
            cfg,
            registry,
            session,
            self.snapshot(),
            apply=True,
        )
        self.assertTrue(result["applied"])
        self.assertEqual(registry.path.stat().st_mode & 0o777, 0o600)
        again = adopt(
            "container",
            "adopt-me",
            "task-retired",
            "test",
            cfg,
            registry,
            session,
            self.snapshot(),
            apply=True,
        )
        self.assertEqual(again["result"], "already-adopted")

    def test_adopt_refuses_conflicting_existing_ownership(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "adopt-me", labels=owned_labels(task="other")
        )
        session = self.session(cfg)
        with self.assertRaises(MaintenanceError):
            adopt(
                "container",
                "adopt-me",
                "task-retired",
                "test",
                cfg,
                self.registry(),
                session,
                self.snapshot(),
                apply=False,
            )

    def test_adopt_derives_role_and_disposable_from_existing_labels(self):
        cfg = self.write_config()
        labels = owned_labels(task="task-retired", role="database", disposable="false")
        self.runner.add_container("c" * 64, "adopt-me", labels=labels)
        session = self.session(cfg)
        registry = self.registry()
        result = adopt(
            "container",
            "adopt-me",
            "task-retired",
            "test",
            cfg,
            registry,
            session,
            self.snapshot(),
            apply=True,
        )
        self.assertTrue(result["applied"])
        self.assertEqual(result["role"], "database")
        self.assertFalse(result["disposable"])
        loaded = Registry.load(registry.path)
        live_token = instance_token("container", self.runner.containers[0])
        ownership = resolve_ownership(
            "container",
            "c" * 64,
            labels,
            cfg,
            loaded,
            session.daemon_id,
            live_instance_token=live_token,
        )
        self.assertFalse(ownership.conflict, ownership.reason)
        self.assertTrue(ownership.owned)
        self.assertFalse(ownership.disposable)

    def test_adopt_rejects_whitespace_only_role(self):
        cfg = self.write_config()
        self.runner.add_container("c" * 64, "roleless")
        session = self.session(cfg)
        registry = self.registry()
        with self.assertRaises(MaintenanceError):
            adopt(
                "container",
                "roleless",
                "task-retired",
                " ",
                cfg,
                registry,
                session,
                self.snapshot(),
                apply=True,
            )
        self.assertFalse(registry.path.exists())

    def test_adopt_roleless_label_uses_requested_role_consistently(self):
        cfg = self.write_config()
        labels = owned_labels(task="task-retired")
        labels.pop("io.t3code.role")
        self.runner.add_container("c" * 64, "roleless-label", labels=labels)
        session = self.session(cfg)
        registry = self.registry()
        result = adopt(
            "container",
            "roleless-label",
            "task-retired",
            "derived",
            cfg,
            registry,
            session,
            self.snapshot(),
            apply=True,
        )
        self.assertTrue(result["applied"])
        loaded = Registry.load(registry.path)
        live_token = instance_token("container", self.runner.containers[0])
        ownership = resolve_ownership(
            "container",
            "c" * 64,
            labels,
            cfg,
            loaded,
            session.daemon_id,
            live_instance_token=live_token,
        )
        self.assertFalse(ownership.conflict, ownership.reason)
        self.assertTrue(ownership.owned)
        self.assertEqual(ownership.role, "derived")

    def test_adopt_repairs_legacy_image_record(self):
        cfg = self.write_config()
        identity = "sha256:" + "b" * 64
        self.runner.add_image(
            identity,
            tags=["retagged:v2"],
            labels=owned_labels(kind="image", task="task-done"),
        )
        legacy = OwnershipRecord(
            kind="image",
            id=identity,
            name="example:latest",
            task_id="task-done",
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
            instance_token=None,
        )
        registry = self.registry([legacy])
        session = self.session(cfg)
        now = utcnow()
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            threads={
                "task-done": ThreadState(
                    id="task-done",
                    updated_at=now - timedelta(hours=48),
                    latest_run_status="completed",
                )
            },
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        planned = adopt(
            "image",
            "retagged:v2",
            "task-done",
            "test",
            cfg,
            registry,
            session,
            snapshot,
            apply=False,
        )
        self.assertEqual(planned["result"], "planned")
        self.assertTrue(planned["instance_token_repaired"])
        repaired = adopt(
            "image",
            "retagged:v2",
            "task-done",
            "test",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        self.assertEqual(repaired["result"], "rebound")
        loaded = Registry.load(registry.path)
        record = loaded.get("image", identity)
        self.assertIsNotNone(record)
        self.assertEqual(
            record.instance_token,
            instance_token("image", self.runner.images[0]),
        )
        self.assertEqual(record.name, "example:latest")


class ReleaseTests(BaseCase):
    def completed_snapshot(
        self, task="task-done", *, status="completed", hours=48, archived=True
    ):
        now = utcnow()
        thread = ThreadState(
            id=task,
            updated_at=now - timedelta(hours=hours),
            archived=archived,
            latest_run_status=status,
        )
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            threads={task: thread},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        return snapshot

    def adopted(self, task="task-done"):
        record = OwnershipRecord(
            kind="container",
            id="c" * 64,
            name="release-me",
            task_id=task,
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
        )
        return self.registry([record])

    def test_release_requires_completed_non_live_task(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.adopted()
        with self.assertRaises(MaintenanceError):
            release(
                "container",
                "release-me",
                "task-done",
                "cleanup",
                cfg,
                registry,
                session,
                self.completed_snapshot(status="running"),
                apply=False,
            )
        # An ordinary completed-but-resumable task is explicitly releasable.
        # This authorizes cleanup of the released resource, not its thread.
        result = release(
            "container",
            "release-me",
            "task-done",
            "cleanup",
            cfg,
            registry,
            session,
            self.completed_snapshot(hours=0, archived=False),
            apply=True,
        )
        self.assertEqual(result["result"], "released")
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            Registry.load(registry.path).releases[result["release_id"]].active
        )

    def test_release_refuses_unadopted_and_prefix_references(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        with self.assertRaises(MaintenanceError):
            release(
                "container",
                "release-me",
                "task-done",
                "cleanup",
                cfg,
                self.registry(),
                session,
                self.completed_snapshot(),
                apply=False,
            )
        with self.assertRaises(MaintenanceError):
            release(
                "container",
                "c" * 12,
                "task-done",
                "cleanup",
                cfg,
                self.adopted(),
                session,
                self.completed_snapshot(),
                apply=False,
            )

    def test_release_is_audited_revocable_and_does_not_delete_immediately(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.adopted()
        result = release(
            "container",
            "release-me",
            "task-done",
            "task finished; history kept",
            cfg,
            registry,
            session,
            self.completed_snapshot(),
            apply=True,
            actor="operator@example",
        )
        self.assertEqual(result["result"], "released")
        self.assertTrue(result["applied"])
        self.assertTrue(result["cleanup_authorized"])
        self.assertIn("none now", result["deletion"])
        self.assertIn("T3 history", result["scope"])
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        loaded = Registry.load(registry.path)
        self.assertFalse(loaded.load_failed)
        self.assertIsNone(loaded.get("container", "c" * 64))
        entry = loaded.releases[result["release_id"]]
        self.assertTrue(entry.active)
        self.assertEqual(entry.released_by, "operator@example")
        self.assertEqual(entry.reason, "task finished; history kept")
        self.assertEqual(entry.previous["task_id"], "task-done")

        again = release(
            "container",
            "release-me",
            "task-done",
            "task finished; history kept",
            cfg,
            loaded,
            session,
            self.completed_snapshot(),
            apply=True,
        )
        self.assertEqual(again["result"], "already-released")

        revoked = revoke(result["release_id"], loaded, apply=True, actor="auditor")
        self.assertTrue(revoked["applied"])
        restored = Registry.load(registry.path)
        record = restored.get("container", "c" * 64)
        self.assertIsNotNone(record)
        self.assertEqual(record.task_id, "task-done")
        self.assertFalse(restored.releases[result["release_id"]].active)
        self.assertEqual(restored.releases[result["release_id"]].revoked_by, "auditor")
        with self.assertRaises(MaintenanceError):
            revoke(result["release_id"], restored, apply=True)

    def test_release_with_roleless_labels_authorizes_cleanup(self):
        cfg = self.lifecycle_config()
        labels = owned_labels(task="task-done")
        labels.pop("io.t3code.role")
        identity = "c" * 64
        self.runner.add_container(identity, "release-me", labels=labels)
        registry = self.registry()
        session = self.session(cfg)
        snapshot = self.completed_snapshot(hours=0, archived=False)
        adopted = adopt(
            "container",
            "release-me",
            "task-done",
            "derived",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        self.assertTrue(adopted["applied"])
        released = release(
            "container",
            "release-me",
            "task-done",
            "task finished; cleanup",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        self.assertEqual(released["result"], "released")
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=self.ctx(cfg, snapshot=snapshot),
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertIn(["docker", "rm", identity], self.runner.calls)
        self.assertEqual(report["executed"][0]["resource"], identity)

    def test_revoked_roleless_label_release_restores_protection(self):
        cfg = self.lifecycle_config()
        labels = owned_labels(task="task-done")
        labels.pop("io.t3code.role")
        identity = "d" * 64
        self.runner.add_container(identity, "release-me-2", labels=labels)
        registry = self.registry()
        session = self.session(cfg)
        snapshot = self.completed_snapshot(hours=0, archived=False)
        adopt(
            "container",
            "release-me-2",
            "task-done",
            "derived",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        released = release(
            "container",
            "release-me-2",
            "task-done",
            "task finished; cleanup",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        revoke(released["release_id"], registry, apply=True, actor="operator")
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=self.ctx(cfg, snapshot=snapshot),
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action["resource"] == identity and action["status"] == "protected"
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_release_repairs_legacy_record_without_daemon_binding(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        record = OwnershipRecord(
            kind="container",
            id="c" * 64,
            name="release-me",
            task_id="task-done",
            role="test",
            owner="t3code",
            adopted_at=iso(),
        )
        registry = self.registry([record])
        session = self.session(cfg)
        result = release(
            "container",
            "release-me",
            "task-done",
            "legacy record repair",
            cfg,
            registry,
            session,
            self.completed_snapshot(),
            apply=True,
        )
        self.assertTrue(result["applied"])
        self.assertEqual(
            Registry.load(registry.path)
            .releases[result["release_id"]]
            .previous["daemon_id"],
            None,
        )

    def lifecycle_config(self):
        return self.write_config(
            lifecycle_dry_run=False,
            automatic_cleanup=True,
            automatic_stages={"owned-containers": True},
        )

    def container_record(self, identity, name, task="task-done"):
        return OwnershipRecord(
            kind="container",
            id=identity,
            name=name,
            task_id=task,
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
        )

    def test_release_authorizes_cleanup_of_only_that_resource(self):
        cfg = self.lifecycle_config()
        released_id, kept_id = "c" * 64, "d" * 64
        self.runner.add_container(
            released_id, "release-me", labels=owned_labels(task="task-done")
        )
        self.runner.add_container(
            kept_id, "keep-me", labels=owned_labels(task="task-done")
        )
        self.runner.add_volume(
            "kept-volume", labels=owned_labels(task="task-done", kind="volume")
        )
        registry = self.registry(
            [
                self.container_record(released_id, "release-me"),
                self.container_record(kept_id, "keep-me"),
            ]
        )
        session = self.session(cfg)
        snapshot = self.completed_snapshot(hours=0, archived=False)
        result = release(
            "container",
            "release-me",
            "task-done",
            "task finished; cleanup this one",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        ctx = self.ctx(cfg, snapshot=snapshot)
        report = engine.cleanup(
            cfg,
            automatic=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(80, 1 * 1024 * 1024),
                make_disk(80, 1 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
            ),
        )
        removals = [call for call in self.runner.calls if call[:2] == ["docker", "rm"]]
        self.assertEqual(removals, [["docker", "rm", released_id]])
        self.assertEqual(report["result"], "ok")
        self.assertEqual(report["executed"][0]["resource"], released_id)
        self.assertTrue(
            any(
                action["resource"] == kept_id and action["status"] == "protected"
                for action in report["skipped"]
            )
        )
        self.assertFalse(
            any(call[:3] == ["docker", "volume", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                release_id == result["release_id"]
                for release_id in Registry.load(registry.path).releases
            )
        )

    def test_released_resource_is_protected_if_the_task_resumes(self):
        cfg = self.lifecycle_config()
        identity = "c" * 64
        self.runner.add_container(
            identity, "release-me", labels=owned_labels(task="task-done")
        )
        registry = self.registry([self.container_record(identity, "release-me")])
        session = self.session(cfg)
        release(
            "container",
            "release-me",
            "task-done",
            "task finished",
            cfg,
            registry,
            session,
            self.completed_snapshot(hours=0, archived=False),
            apply=True,
        )
        resumed = self.completed_snapshot(status="running", hours=0, archived=False)
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=self.ctx(cfg, snapshot=resumed),
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_revoking_release_cancels_cleanup_authorization(self):
        cfg = self.lifecycle_config()
        identity = "c" * 64
        self.runner.add_container(
            identity, "release-me", labels=owned_labels(task="task-done")
        )
        registry = self.registry([self.container_record(identity, "release-me")])
        session = self.session(cfg)
        released = release(
            "container",
            "release-me",
            "task-done",
            "task finished",
            cfg,
            registry,
            session,
            self.completed_snapshot(hours=0, archived=False),
            apply=True,
        )
        revoke(released["release_id"], registry, apply=True, actor="operator")
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=self.ctx(
                cfg, snapshot=self.completed_snapshot(hours=0, archived=False)
            ),
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_unbound_legacy_release_does_not_authorize_cleanup(self):
        cfg = self.lifecycle_config()
        identity = "c" * 64
        self.runner.add_container(
            identity, "release-me", labels=owned_labels(task="task-done")
        )
        record = self.container_record(identity, "release-me")
        record.daemon_id = None
        registry = self.registry([record])
        session = self.session(cfg)
        release(
            "container",
            "release-me",
            "task-done",
            "legacy record",
            cfg,
            registry,
            session,
            self.completed_snapshot(),
            apply=True,
        )
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=self.ctx(
                cfg, snapshot=self.completed_snapshot(hours=0, archived=False)
            ),
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "no Docker daemon binding" in "; ".join(action["reasons"])
                for action in report["skipped"]
            )
        )

    def test_release_refuses_a_different_task(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        with self.assertRaisesRegex(MaintenanceError, "different task"):
            release(
                "container",
                "release-me",
                "other-task",
                "not mine",
                cfg,
                self.adopted(),
                session,
                self.completed_snapshot(),
                apply=False,
            )

    def test_archived_thread_without_deletion_is_not_deletion_authorization(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        ctx = self.ctx(cfg, snapshot=self.completed_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(80)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_classification_explains_active_threads(self):
        now = utcnow()
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            recent_protection_hours=24,
        )
        snapshot.threads = {
            "running": ThreadState(id="running", latest_run_status="running"),
            "deleted": ThreadState(
                id="deleted",
                updated_at=now - timedelta(days=3),
                deleted_at=now - timedelta(days=3),
            ),
            "archived": ThreadState(
                id="archived",
                updated_at=now - timedelta(days=3),
                archived=True,
            ),
            "recent": ThreadState(
                id="recent",
                updated_at=now - timedelta(hours=1),
            ),
            "resumable": ThreadState(
                id="resumable",
                updated_at=now - timedelta(days=5),
            ),
        }
        for thread in snapshot.threads.values():
            if snapshot.is_active(thread):
                snapshot.active_thread_ids.add(thread.id)
        counts = snapshot.classification()
        self.assertEqual(counts["total"], 5)
        self.assertEqual(counts["active"], 3)
        self.assertEqual(counts["running"], 1)
        self.assertEqual(counts["deleted"], 1)
        self.assertEqual(counts["archived"], 1)
        self.assertEqual(counts["recently_updated"], 1)
        self.assertEqual(counts["resumable"], 1)

    def test_release_authorizes_cleanup_after_task_retirement(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.adopted()
        released = release(
            "container",
            "release-me",
            "task-done",
            "task finished; history kept",
            cfg,
            registry,
            session,
            self.completed_snapshot(),
            apply=True,
        )
        self.assertEqual(released["result"], "released")
        now = utcnow()
        thread = ThreadState(
            id="task-done",
            updated_at=now - timedelta(hours=48),
            deleted_at=now - timedelta(hours=48),
            archived=True,
            latest_run_status="completed",
        )
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            threads={"task-done": thread},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        ctx = self.ctx(cfg, snapshot=snapshot)
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(
                make_disk(80),
                make_disk(80),
                make_disk(59, 4 * 1024 * 1024),
                make_disk(59, 4 * 1024 * 1024),
            ),
        )
        self.assertTrue(any(call[:2] == ["docker", "rm"] for call in self.runner.calls))
        self.assertEqual(report["executed"][0]["resource"], "c" * 64)
        self.assertFalse(
            any(
                action.get("resource") == "c" * 64 and action["status"] == "protected"
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_adopt_refuses_resource_with_active_release(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.adopted()
        release(
            "container",
            "release-me",
            "task-done",
            "task finished; history kept",
            cfg,
            registry,
            session,
            self.completed_snapshot(),
            apply=True,
        )
        with self.assertRaises(MaintenanceError):
            adopt(
                "container",
                "release-me",
                "task-done",
                "test",
                cfg,
                Registry.load(registry.path),
                session,
                self.completed_snapshot(),
                apply=True,
            )
        self.assertIsNone(Registry.load(registry.path).get("container", "c" * 64))

    def test_adopt_completed_task_enables_documented_release_workflow(self):
        cfg = self.write_config()
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.registry()
        adopted = adopt(
            "container",
            "release-me",
            "task-done",
            "test",
            cfg,
            registry,
            session,
            self.completed_snapshot(),
            apply=True,
        )
        self.assertTrue(adopted["applied"])
        self.assertIn("terminal run", adopted["adoption_basis"])
        released = release(
            "container",
            "release-me",
            "task-done",
            "task finished; history kept",
            cfg,
            Registry.load(registry.path),
            session,
            self.completed_snapshot(),
            apply=True,
        )
        self.assertEqual(released["result"], "released")


class SettlementTests(BaseCase):
    def completed_snapshot(self, task="task-done", hours=48, archived=False):
        now = utcnow()
        thread = ThreadState(
            id=task,
            updated_at=now - timedelta(hours=hours),
            archived=archived,
            latest_run_status="completed",
        )
        return T3Snapshot(
            available=True,
            complete=True,
            threads={task: thread},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )

    def container_record(self, identity, name, task="task-done"):
        return OwnershipRecord(
            kind="container",
            id=identity,
            name=name,
            task_id=task,
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
        )

    def settled_snapshot(self, task="task-done", **overrides):
        now = utcnow()
        fields = {
            "id": task,
            "updated_at": now - timedelta(hours=48),
            "archived": False,
            "settled_at": now - timedelta(hours=48),
            "settled_override": "settled",
            "latest_run_status": "completed",
        }
        fields.update(overrides)
        thread = ThreadState(**fields)
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            threads={task: thread},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        return snapshot

    def lifecycle_config(self):
        return self.write_config(
            lifecycle_dry_run=False,
            automatic_cleanup=True,
            automatic_stages={
                "owned-containers": True,
                "owned-networks": True,
                "owned-images": True,
            },
        )

    def settled_resources(self):
        self.runner.add_container(
            "c" * 64, "settled-one", labels=owned_labels(task="task-done")
        )
        self.runner.add_network(
            "d" * 64,
            "settled-net",
            labels=owned_labels(kind="network", task="task-done"),
        )
        self.runner.add_image(
            "sha256:" + "b" * 64,
            labels=owned_labels(kind="image", task="task-done"),
        )

    def assert_settlement_protected(self, snapshot, resource="c" * 64):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            resource, "settled-one", labels=owned_labels(task="task-done")
        )
        ctx = self.ctx(cfg, snapshot=snapshot)
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("resource") == resource and action["status"] == "protected"
                for action in report["skipped"]
            ),
            report["skipped"],
        )
        return report

    def test_settled_conversation_automatically_cleans_owned_disposable_resources(self):
        cfg = self.lifecycle_config()
        self.settled_resources()
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(*([make_disk(80)] * 6), make_disk(59)),
        )
        self.assertIn(["docker", "rm", "c" * 64], self.runner.calls)
        self.assertIn(["docker", "network", "rm", "d" * 64], self.runner.calls)
        self.assertIn(
            ["docker", "image", "rm", "--no-prune", "sha256:" + "b" * 64],
            self.runner.calls,
        )
        self.assertEqual(
            {action["resource"] for action in report["executed"]},
            {"c" * 64, "d" * 64, "sha256:" + "b" * 64},
        )
        self.assertFalse(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_settlement_grace_blocks_premature_cleanup(self):
        now = utcnow()
        snapshot = self.settled_snapshot(settled_at=now - timedelta(hours=1))
        report = self.assert_settlement_protected(snapshot)
        self.assertTrue(
            any(
                "settled too recently" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )

    def test_active_override_blocks_even_with_a_settle_timestamp(self):
        snapshot = self.settled_snapshot(settled_override="active")
        self.assert_settlement_protected(snapshot)

    def test_missing_terminal_run_blocks_settlement(self):
        snapshot = self.settled_snapshot(latest_run_status="")
        self.assert_settlement_protected(snapshot)

    def test_live_provider_thread_blocks_settlement(self):
        snapshot = self.settled_snapshot(provider_status="active")
        self.assert_settlement_protected(snapshot)

    def test_pending_background_work_blocks_settlement(self):
        snapshot = self.settled_snapshot(pending_background=True)
        self.assert_settlement_protected(snapshot)

    def test_pending_background_blocks_retirement_and_release(self):
        now = utcnow()
        thread = ThreadState(
            id="task-bg",
            updated_at=now - timedelta(hours=48),
            deleted_at=now - timedelta(hours=48),
            archived=False,
            latest_run_status="completed",
            pending_background=True,
        )
        snapshot = T3Snapshot(
            available=True,
            complete=True,
            threads={"task-bg": thread},
            recent_protection_hours=24,
            retired_task_grace_hours=24,
        )
        self.assertFalse(snapshot.task_retired("task-bg")[0])
        self.assertFalse(snapshot.task_completed("task-bg")[0])
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "e" * 64, "background", labels=owned_labels(task="task-bg")
        )
        registry = self.registry(
            [
                OwnershipRecord(
                    kind="container",
                    id="e" * 64,
                    name="background",
                    task_id="task-bg",
                    role="test",
                    owner="t3code",
                    adopted_at=iso(),
                    daemon_id="test-daemon-id",
                )
            ]
        )
        with self.assertRaises(MaintenanceError):
            release(
                "container",
                "background",
                "task-bg",
                "cleanup",
                cfg,
                registry,
                self.session(cfg),
                snapshot,
                apply=False,
            )
        ctx = self.ctx(cfg, snapshot=snapshot)
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("resource") == "e" * 64 and action["status"] == "protected"
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_pending_runtime_request_blocks_settlement(self):
        snapshot = self.settled_snapshot(pending_request=True)
        self.assert_settlement_protected(snapshot)

    def test_live_provider_session_blocks_settlement(self):
        snapshot = self.settled_snapshot(session_running=True)
        self.assert_settlement_protected(snapshot)

    def test_snoozed_conversation_blocks_settlement(self):
        snapshot = self.settled_snapshot(snoozed_until=utcnow() + timedelta(hours=2))
        self.assert_settlement_protected(snapshot)

    def test_unsettled_after_settlement_blocks_cleanup(self):
        now = utcnow()
        snapshot = self.settled_snapshot(
            settled_at=now - timedelta(hours=48),
            unsettled_at=now - timedelta(hours=1),
        )
        self.assert_settlement_protected(snapshot)

    def test_explicit_keep_beats_settlement(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64,
            "kept",
            labels=owned_labels(task="task-done", role="keep"),
        )
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "protected resource role" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )

    def test_padded_protected_role_still_beats_settlement(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64,
            "kept",
            labels=owned_labels(task="task-done", role=" keep "),
        )
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "protected resource role" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )

    def test_release_reprotects_after_resume_and_settlement_reauthorizes(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.registry([self.container_record("c" * 64, "release-me")])
        released = release(
            "container",
            "release-me",
            "task-done",
            "task finished; history kept",
            cfg,
            registry,
            session,
            self.completed_snapshot(hours=48, archived=False),
            apply=True,
        )
        self.assertEqual(released["result"], "released")
        resumed = self.settled_snapshot(
            settled_override="active",
            settled_at=None,
            updated_at=utcnow(),
        )
        ctx = self.ctx(cfg, snapshot=resumed)
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "activity after the release" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )

        # T3 settles the conversation again. The still-active release is not
        # consulted because fresh settlement is sufficient authorization.
        self.runner.calls.clear()
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertIn(["docker", "rm", "c" * 64], self.runner.calls)
        self.assertEqual(report["executed"][0]["resource"], "c" * 64)

    def test_concurrent_release_revocation_blocks_preplanned_deletion(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64, "release-me", labels=owned_labels(task="task-done")
        )
        session = self.session(cfg)
        registry = self.registry([self.container_record("c" * 64, "release-me")])
        release(
            "container",
            "release-me",
            "task-done",
            "temporary",
            cfg,
            registry,
            session,
            self.completed_snapshot(hours=48, archived=False),
            apply=True,
        )
        ctx = self.ctx(cfg, snapshot=self.completed_snapshot(hours=48, archived=False))
        # A concurrent revoke removes the release between planning and the
        # final revalidation. The completed task is not settled, so the
        # resource must become protected again.
        ctx.registry_loader = lambda: Registry(self.state / "ownership.json")
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(action["status"] == "protected" for action in report["skipped"])
        )

    def test_daemon_identity_change_during_final_revalidation_blocks_deletion(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64, "settled-one", labels=owned_labels(task="task-done")
        )
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        snapshot = self.settled_snapshot()

        def swap_daemon():
            self.runner.daemon_id = "swapped-during-cleanup"
            return snapshot

        ctx.snapshot_loader = swap_daemon
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(report["failed"])
        self.assertTrue(
            any("Docker revalidation failed" in item for item in report["failures"])
        )

    def test_recovery_target_reached_at_final_recheck_blocks_deletion(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        self.runner.add_container(
            "c" * 64, "settled-one", labels=owned_labels(task="task-done")
        )
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(50)),
        )
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "recovery target met before operation" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )

    def image_record(self, identity, token, task="task-done"):
        return OwnershipRecord(
            kind="image",
            id=identity,
            name="example:latest",
            task_id=task,
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
            instance_token=token,
        )

    def test_tokenless_legacy_image_is_not_authorized(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        identity = "sha256:" + "b" * 64
        self.runner.add_image(
            identity, labels=owned_labels(kind="image", task="task-done")
        )
        legacy = OwnershipRecord(
            kind="image",
            id=identity,
            name="example:latest",
            task_id="task-done",
            role="test",
            owner="t3code",
            adopted_at=iso(),
            daemon_id="test-daemon-id",
            instance_token=None,
        )
        self.registry([legacy])
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:3] == ["docker", "image", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "predates instance identity" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )

    def test_recreated_content_identical_image_is_not_authorized(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        identity = "sha256:" + "b" * 64
        self.runner.add_image(
            identity, labels=owned_labels(kind="image", task="task-done")
        )
        live = instance_token("image", self.runner.images[0])
        record = self.image_record(identity, live)
        self.registry([record])
        # Same content ID, different daemon instance identity (recreated image).
        self.runner.images[0]["Created"] = iso(
            utcnow() - timedelta(hours=25, seconds=1)
        )
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:3] == ["docker", "image", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "different Docker instance" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )

    def test_matching_image_instance_identity_authorizes_deletion(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        identity = "sha256:" + "b" * 64
        self.runner.add_image(
            identity, labels=owned_labels(kind="image", task="task-done")
        )
        live = instance_token("image", self.runner.images[0])
        self.registry([self.image_record(identity, live)])
        ctx = self.ctx(cfg, snapshot=self.settled_snapshot())
        engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertIn(
            ["docker", "image", "rm", "--no-prune", identity], self.runner.calls
        )

    def test_stale_release_for_recreated_image_is_not_authorized(self):
        cfg = self.write_config(lifecycle_dry_run=False)
        identity = "sha256:" + "b" * 64
        self.runner.add_image(
            identity, labels=owned_labels(kind="image", task="task-done")
        )
        live = instance_token("image", self.runner.images[0])
        registry = self.registry([self.image_record(identity, live)])
        session = self.session(cfg)
        released = release(
            "image",
            "example:latest",
            "task-done",
            "temporary image",
            cfg,
            registry,
            session,
            self.completed_snapshot(hours=48, archived=False),
            apply=True,
        )
        self.assertEqual(released["result"], "released")
        self.runner.images[0]["Created"] = iso(
            utcnow() - timedelta(hours=25, seconds=1)
        )
        ctx = self.ctx(cfg, snapshot=self.completed_snapshot(hours=48, archived=False))
        report = engine.cleanup(
            cfg,
            force=True,
            use_lock=False,
            ctx=ctx,
            disk_fn=disk_values(make_disk(80), make_disk(80), make_disk(59)),
        )
        self.assertFalse(
            any(call[:3] == ["docker", "image", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                "active release cannot be verified" in " ".join(a.get("reasons", []))
                for a in report["skipped"]
            )
        )


class InstallationTests(BaseCase):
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
        shutil.copytree(ROOT / "t3maintenance", source / "t3maintenance")
        return source

    def run_script(self, source, name, *args):
        env = os.environ.copy()
        env.update(
            {
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_BIN": str(self.bin),
                "T3_MAINT_SYSTEMD_DIR": str(self.systemd),
                "T3_MAINT_STATE": str(self.state),
                "T3_MAINT_SYSTEMCTL": str(self.systemctl),
                "T3_FAKE_SYSTEMCTL_STATE": str(self.systemctl_state),
                "T3_MAINT_ALLOW_NONROOT": "1",
                "T3_MAINT_PYTHON": sys.executable,
                "T3_MAINT_PROJECT_ROOT": str(self.project),
                "T3_MAINT_SCRATCH_ROOT": str(self.scratch),
            }
        )
        return subprocess.run(
            [str(source / name), *args], text=True, capture_output=True, env=env
        )

    def test_idempotent_install_and_safe_uninstall(self):
        source = self.source()
        first = self.run_script(source, "install.sh")
        self.assertEqual(first.returncode, 0, first.stderr)
        cfg = json.loads((self.base / "config.json").read_text())
        cfg["target_threshold"] = 55
        (self.base / "config.json").write_text(json.dumps(cfg))
        (self.base / "state" / "ownership.json").write_text(
            '{"schema":1,"resources":{}}'
        )
        second = self.run_script(source, "install.sh")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(
            json.loads((self.base / "config.json").read_text())["target_threshold"], 55
        )
        self.assertTrue((self.base / "state" / "ownership.json").exists())
        self.assertTrue((self.bin / "t3-maintenance").exists())
        self.assertTrue((self.systemd / "t3-maintenance.timer").exists())
        self.assertIn(
            "OnUnitActiveSec=5min", (self.systemd / "t3-maintenance.timer").read_text()
        )
        self.assertTrue((self.base / "backups").is_dir())
        removed = self.run_script(source, "uninstall.sh")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(self.base.exists())
        self.assertFalse((self.bin / "t3-maintenance").exists())
        self.assertFalse((self.systemd / "t3-maintenance.timer").exists())
        self.assertTrue(self.project.exists())
        self.assertTrue(self.scratch.exists())

    def test_installer_interval_uses_config_and_env_override(self):
        source = self.source()
        env = os.environ.copy()
        env.update(
            {
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_BIN": str(self.bin),
                "T3_MAINT_SYSTEMD_DIR": str(self.systemd),
                "T3_MAINT_STATE": str(self.state),
                "T3_MAINT_SYSTEMCTL": str(self.systemctl),
                "T3_FAKE_SYSTEMCTL_STATE": str(self.systemctl_state),
                "T3_MAINT_ALLOW_NONROOT": "1",
                "T3_MAINT_PYTHON": sys.executable,
                "T3_MAINT_PROJECT_ROOT": str(self.project),
                "T3_MAINT_SCRATCH_ROOT": str(self.scratch),
            }
        )
        env.pop("T3_MAINT_INTERVAL", None)
        first = subprocess.run(
            [str(source / "install.sh")], text=True, capture_output=True, env=env
        )
        self.assertEqual(first.returncode, 0, first.stderr)
        timer = self.systemd / "t3-maintenance.timer"
        self.assertIn("OnUnitActiveSec=5min", timer.read_text())
        cfg = json.loads((self.base / "config.json").read_text())
        cfg["maintenance_interval_minutes"] = 15
        (self.base / "config.json").write_text(json.dumps(cfg))
        second = subprocess.run(
            [str(source / "install.sh")], text=True, capture_output=True, env=env
        )
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("OnUnitActiveSec=15min", timer.read_text())
        self.assertEqual(
            json.loads((self.base / "installed.json").read_text())["interval"],
            "15min",
        )
        env["T3_MAINT_INTERVAL"] = "7min"
        third = subprocess.run(
            [str(source / "install.sh")], text=True, capture_output=True, env=env
        )
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertIn("OnUnitActiveSec=7min", timer.read_text())

    def test_failed_activation_restores_prior_files_and_service_state(self):
        import installer

        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        (self.base / "t3-maintenance.py").write_text("# prior package\n")
        cfg = json.loads((self.base / "config.json").read_text())
        cfg["target_threshold"] = 55
        (self.base / "config.json").write_text(json.dumps(cfg))
        (self.systemctl_state / "timer.active").write_text("1")
        (self.systemctl_state / "timer.enabled").write_text("1")

        with mock.patch.object(
            installer, "_start_units", side_effect=MaintenanceError("no activation")
        ):
            with self.assertRaises(MaintenanceError):
                installer.install()

        self.assertIn("# prior package", (self.base / "t3-maintenance.py").read_text())
        self.assertEqual(
            json.loads((self.base / "config.json").read_text())["target_threshold"], 55
        )
        self.assertTrue((self.systemctl_state / "timer.active").exists())
        self.assertTrue((self.systemctl_state / "timer.enabled").exists())
        self.assertTrue((self.base / "backups").is_dir())

    def test_failed_health_check_restores_prior_installation(self):
        import installer

        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        (self.base / "README.md").write_text("operator readme\n")

        with mock.patch.object(
            installer, "_health_check", side_effect=MaintenanceError("unhealthy")
        ):
            with self.assertRaises(MaintenanceError):
                installer.install()

        self.assertEqual((self.base / "README.md").read_text(), "operator readme\n")
        self.assertTrue((self.base / "installer.py").exists())

    def test_failed_fresh_install_removes_partial_artifacts(self):
        import installer

        shutil.rmtree(self.base)
        self.assertFalse(self.base.exists())

        with mock.patch.object(
            installer, "_health_check", side_effect=MaintenanceError("unhealthy")
        ):
            with self.assertRaises(MaintenanceError):
                installer.install()

        self.assertFalse(self.base.exists())
        self.assertFalse((self.bin / "t3-maintenance").exists())
        self.assertFalse((self.systemd / "t3-maintenance.timer").exists())
        self.assertFalse((self.systemd / "t3-maintenance.service").exists())

    def test_dedicated_upgrade_preserves_configuration_and_inventory(self):
        source = self.source()
        cfg = self.write_config(
            host_mode="dedicated",
            min_free_gib=4.0,
            automatic_cleanup=True,
            lifecycle_dry_run=False,
        )
        cfg["dedicated"]["buildkit_budget_mib"] = 1024
        cfg["automatic_stages"]["docker-build-cache"] = True
        config.config_path().write_text(json.dumps(cfg))
        self.state.mkdir(exist_ok=True)
        state = inventory_mod.ResourceInventory.load()
        state.save()
        before = inventory_mod.inventory_path().read_bytes()
        result = self.run_script(source, "install.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(config.load_config(), cfg)
        self.assertEqual(inventory_mod.inventory_path().read_bytes(), before)
        timer = (self.systemd / "t3-maintenance.timer").read_text()
        self.assertIn("Wants=t3-maintenance-events.service", timer)
        self.assertIn("OnUnitActiveSec=5min", timer)
        collector = (self.systemd / "t3-maintenance-events.service").read_text()
        self.assertIn("PartOf=t3-maintenance.timer", collector)

    def test_upgrade_migrates_v1_config_and_preserves_live_config(self):
        source = self.source()
        self.base.mkdir(parents=True, exist_ok=True)
        (self.base / "config.json").write_text(
            json.dumps(
                {
                    "cleanup_threshold": 70,
                    "critical_threshold": 85,
                    "target_threshold": 60,
                    "automatic_cleanup": True,
                    "automatic_stages": {
                        "docker-build-cache": True,
                        "docker-images": True,
                        "uv-cache": True,
                    },
                }
            )
        )
        (self.base / "t3-maintenance.py").write_text("# baseline\n")
        result = self.run_script(source, "install.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        cfg = json.loads((self.base / "config.json").read_text())
        self.assertEqual(cfg["config_version"], 3)
        self.assertEqual(cfg["host_mode"], "shared")
        self.assertFalse(cfg["automatic_stages"]["abandoned-containers"])
        self.assertEqual(cfg["cleanup_threshold"], 70)
        self.assertTrue(cfg["automatic_cleanup"])
        backups = list((self.base / "backups").iterdir())
        self.assertEqual(len(backups), 1)
        self.assertIn(
            "# baseline", (backups[0] / "files" / "t3-maintenance.py").read_text()
        )

    def test_rollback_restores_baseline(self):
        source = self.source()
        self.base.mkdir(parents=True, exist_ok=True)
        (self.base / "t3-maintenance.py").write_text("# baseline\n")
        (self.base / "config.json").write_text(
            json.dumps(
                {
                    "cleanup_threshold": 70,
                    "critical_threshold": 85,
                    "target_threshold": 60,
                }
            )
        )
        install = self.run_script(source, "install.sh")
        self.assertEqual(install.returncode, 0, install.stderr)
        self.assertNotIn("# baseline", (self.base / "t3-maintenance.py").read_text())
        backup_id = sorted((self.base / "backups").iterdir())[0].name
        rollback = self.run_script(source, "rollback.sh", "--backup", backup_id)
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIn("# baseline", (self.base / "t3-maintenance.py").read_text())

    def test_rollback_rejects_backup_path_traversal(self):
        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "files").mkdir()
        for backup_id in ("../outside", str(outside), ".hidden"):
            result = self.run_script(source, "rollback.sh", "--backup", backup_id)
            self.assertNotEqual(result.returncode, 0, backup_id)

    def test_rollback_preserves_files_created_after_backup(self):
        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        note = self.base / "post-install-note.txt"
        note.write_text("operator data")
        rollback = self.run_script(source, "rollback.sh")
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertTrue(note.exists())
        self.assertEqual(note.read_text(), "operator data")

    def test_uninstall_leaves_unknown_files_untouched(self):
        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        note = self.base / "operator-notes.txt"
        note.write_text("keep me")
        removed = self.run_script(source, "uninstall.sh")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertTrue(note.exists())
        payload = json.loads(removed.stdout)
        self.assertIn("operator-notes.txt", payload["leftover"])
        self.assertTrue((self.bin / "t3-maintenance").exists() is False)
        self.assertTrue((self.systemd / "t3-maintenance.timer").exists() is False)

    def test_uninstall_refuses_held_lock(self):
        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        lock_file = self.base / "maintenance.lock"
        holder = subprocess.Popen(["flock", str(lock_file), "sleep", "5"])
        try:
            time.sleep(0.1)
            result = self.run_script(source, "uninstall.sh")
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(self.base.exists())
        finally:
            holder.terminate()
            holder.wait(timeout=5)

    def test_installer_refuses_protected_destination_and_bad_interval(self):
        source = self.source()
        env = os.environ.copy()
        env.update(
            {
                "T3_MAINT_BASE": "/",
                "T3_MAINT_SYSTEMCTL": "true",
                "T3_MAINT_ALLOW_NONROOT": "1",
                "T3_MAINT_PYTHON": sys.executable,
            }
        )
        result = subprocess.run(
            [str(source / "install.sh")], text=True, capture_output=True, env=env
        )
        self.assertNotEqual(result.returncode, 0)
        env["T3_MAINT_BASE"] = str(self.base)
        env["T3_MAINT_INTERVAL"] = "5 minutes"
        result = subprocess.run(
            [str(source / "install.sh")], text=True, capture_output=True, env=env
        )
        self.assertNotEqual(result.returncode, 0)

    def test_uninstall_refuses_symlinked_bin_directory(self):
        import installer

        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        real = self.tmp / "real-bin"
        self.bin.rename(real)
        self.bin.symlink_to(real)
        with self.assertRaises(MaintenanceError):
            installer.uninstall()
        self.assertTrue((real / "t3-maintenance").exists())
        self.assertTrue((self.systemd / "t3-maintenance.timer").exists())
        self.assertTrue((self.systemd / "t3-maintenance.service").exists())

    def test_uninstall_refuses_symlinked_base(self):
        source = self.source()
        real = self.tmp / "real-install"
        real.mkdir()
        shutil.rmtree(self.base)
        self.base.symlink_to(real)
        result = self.run_script(source, "uninstall.sh")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(real.exists())

    def test_install_wrappers_refuse_unrecognized_files_and_preserve_user_files(self):
        source = self.source()
        agent_bin = self.base / "agent-bin"
        agent_bin.mkdir()
        user_docker = agent_bin / "docker"
        user_docker.write_text("#!/bin/sh\necho user-docker\n")
        blocked = self.run_script(source, "install.sh")
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("refusing to overwrite unrecognized file", blocked.stderr)
        self.assertEqual(user_docker.read_text(), "#!/bin/sh\necho user-docker\n")
        self.assertFalse((agent_bin / "docker-compose").exists())
        user_docker.unlink()
        unrelated = agent_bin / "my-agent-tool"
        unrelated.write_text("keep me")
        installed = self.run_script(source, "install.sh")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        for name in ("docker", "docker-compose"):
            wrapper = agent_bin / name
            self.assertTrue(wrapper.exists(), name)
            self.assertEqual(wrapper.stat().st_mode & 0o777, 0o755)
            self.assertIn(provenance.WRAPPER_MARKER, wrapper.read_text())
        self.assertEqual(unrelated.read_text(), "keep me")
        removed = self.run_script(source, "uninstall.sh")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse((agent_bin / "docker").exists())
        self.assertFalse((agent_bin / "docker-compose").exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual(unrelated.read_text(), "keep me")

    def test_rollback_removes_managed_wrappers_and_preserves_post_backup_files(self):
        source = self.source()
        self.base.mkdir(parents=True, exist_ok=True)
        (self.base / "t3-maintenance.py").write_text("# baseline\n")
        (self.base / "config.json").write_text(
            json.dumps(
                {
                    "cleanup_threshold": 70,
                    "critical_threshold": 85,
                    "target_threshold": 60,
                }
            )
        )
        installed = self.run_script(source, "install.sh")
        self.assertEqual(installed.returncode, 0, installed.stderr)
        agent_bin = self.base / "agent-bin"
        self.assertTrue((agent_bin / "docker").exists())
        added = agent_bin / "operator-tool"
        added.write_text("post-install")
        backup_id = sorted((self.base / "backups").iterdir())[0].name
        rollback = self.run_script(source, "rollback.sh", "--backup", backup_id)
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertIn("# baseline", (self.base / "t3-maintenance.py").read_text())
        self.assertFalse((agent_bin / "docker").exists())
        self.assertFalse((agent_bin / "docker-compose").exists())
        self.assertTrue(added.exists())
        self.assertEqual(added.read_text(), "post-install")

    def test_rollback_merges_backup_agent_bin_without_clobbering_later_files(self):
        source = self.source()
        self.assertEqual(self.run_script(source, "install.sh").returncode, 0)
        agent_bin = self.base / "agent-bin"
        (agent_bin / "backup-tool").write_text("from-first-install")
        second = self.run_script(source, "install.sh")
        self.assertEqual(second.returncode, 0, second.stderr)
        backup_id = sorted((self.base / "backups").iterdir())[-1].name
        (agent_bin / "later-tool").write_text("added-after-second-install")
        rollback = self.run_script(source, "rollback.sh", "--backup", backup_id)
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertTrue((agent_bin / "backup-tool").exists())
        self.assertEqual((agent_bin / "backup-tool").read_text(), "from-first-install")
        self.assertTrue((agent_bin / "later-tool").exists())
        self.assertEqual(
            (agent_bin / "later-tool").read_text(), "added-after-second-install"
        )
        self.assertIn(provenance.WRAPPER_MARKER, (agent_bin / "docker").read_text())


class CliTests(BaseCase):
    def run_cli(self, *args):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT)
        return subprocess.run(
            [sys.executable, str(ROOT / "t3-maintenance.py"), *args],
            text=True,
            capture_output=True,
            env=env,
        )

    def test_version_commands(self):
        result = self.run_cli("version")
        self.assertEqual(result.returncode, 0)
        self.assertRegex(result.stdout.strip(), r"^\d+\.\d+\.\d+$")
        result = self.run_cli("--version")
        self.assertEqual(result.returncode, 0)

    def test_status_and_resources_json(self):
        cfg = self.write_config()
        (self.base / "config.json").write_text(json.dumps(cfg))
        result = self.run_cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertIn("disk", payload)
        self.assertIn("warnings", payload)
        result = self.run_cli("resources")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("registry", json.loads(result.stdout))

    def test_registry_reading_commands_hold_the_lock(self):
        cfg = self.write_config()
        (self.base / "config.json").write_text(json.dumps(cfg))
        handle = reporting.acquire_lock()
        try:
            for command in ("status", "audit", "resources"):
                result = self.run_cli(command)
                self.assertEqual(result.returncode, 2, command)
                self.assertIn("holds the lock", result.stderr, command)
            monitor = self.run_cli("monitor")
            self.assertEqual(monitor.returncode, 1)
            self.assertIn("holds the lock", monitor.stdout)
        finally:
            reporting.close_lock(handle)


def use_isolated_proc(test):
    # Exercise the real scanner without depending on runner ptrace permissions.
    proc_root = test.tmp / "isolated-proc"
    proc_root.mkdir()
    patcher = mock.patch.object(host, "PROC_ROOT", proc_root)
    patcher.start()
    test.addCleanup(patcher.stop)


class DedicatedHostTests(BaseCase):
    def setUp(self):
        super().setUp()
        use_isolated_proc(self)
        # Keep all cache paths inside the isolated HOME so cache-root guards
        # can be exercised realistically.
        self.runner.npm_cache = self.home / ".npm"
        self.runner.uv_cache = self.home / "uv-cache"
        self.runner.pip_cache = self.home / "pip-cache"
        self.runner.pnpm_store = self.home / "pnpm-store"

    def dcfg(self, stages=(), **overrides):
        cfg = copy.deepcopy(config.DEFAULT_CONFIG)
        cfg["host_mode"] = "dedicated"
        cfg["dedicated"]["allow_unsynchronized_volume_removal"] = True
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

    def test_unlabelled_worktree_container_is_attributed_but_protected(self):
        cfg = self.dcfg(["abandoned-containers"])
        worktree = self.project / "worktrees" / "task-done"
        source = worktree / "src"
        source.mkdir(parents=True)
        snapshot = self.make_snapshot(
            self.completed_thread("task-done", worktree_path=str(worktree))
        )
        self.runner.add_container(
            "c" * 64,
            "worker",
            mounts=[{"Type": "bind", "Source": str(source), "Destination": "/work"}],
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        action = next(
            row for row in report["skipped"] if row.get("resource") == "c" * 64
        )
        self.assertEqual(action["task_id"], "task-done")
        self.assertIn("not proven disposable", " ".join(action["reasons"]))

    def test_active_or_recently_completed_task_protects_container(self):
        cfg = self.dcfg(["abandoned-containers"])
        self.runner.add_container(
            "a" * 64, "active", labels=self.discard_labels("task-active")
        )
        active = self.make_snapshot(self.active_thread("task-active"))
        report = self.cleanup_with(cfg, snapshot=active)
        self.assertFalse(
            any(
                call[:2] in (["docker", "rm"], ["docker", "stop"])
                for call in self.runner.calls
            )
        )
        self.assertTrue(
            any(
                action.get("resource") == "a" * 64
                and action.get("status") == "protected"
                and any(
                    "task protection" in reason for reason in action.get("reasons", [])
                )
                for action in report["skipped"]
            )
        )
        self.runner.containers = []
        self.runner.add_container(
            "b" * 64, "recent", labels=self.discard_labels("task-recent")
        )
        recent = self.make_snapshot(self.completed_thread("task-recent", age_hours=0.1))
        report = self.cleanup_with(cfg, snapshot=recent)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("resource") == "b" * 64
                and "task completed too recently" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )

    def test_running_container_requires_old_start_and_uses_graceful_stop(self):
        cfg = self.dcfg(["abandoned-containers"])
        cfg["dedicated"]["allow_unsynchronized_container_stop"] = True
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        self.runner.add_container(
            "d" * 64,
            "restarted",
            running=True,
            started_at=iso(utcnow() - timedelta(minutes=5)),
            labels=self.discard_labels("task-old"),
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(
                call[:2] in (["docker", "rm"], ["docker", "stop"])
                for call in self.runner.calls
            )
        )
        self.assertTrue(
            any(
                "abandoned-running grace" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )
        self.runner.containers = []
        self.runner.calls.clear()
        self.runner.add_container(
            "e" * 64,
            "abandoned",
            running=True,
            started_at=iso(utcnow() - timedelta(hours=2)),
            labels=self.discard_labels("task-old"),
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        stop_calls = [
            call for call in self.runner.calls if call[:2] == ["docker", "stop"]
        ]
        rm_calls = [call for call in self.runner.calls if call[:2] == ["docker", "rm"]]
        self.assertEqual(len(stop_calls), 1, report)
        self.assertEqual(stop_calls[0][:4], ["docker", "stop", "--time", "10"])
        self.assertNotIn("--force", stop_calls[0])
        self.assertEqual(len(rm_calls), 1, report)
        self.assertLess(
            self.runner.calls.index(stop_calls[0]),
            self.runner.calls.index(rm_calls[0]),
        )
        self.assertTrue(
            any(action.get("graceful_stop") for action in report["executed"])
        )

    def test_graceful_stop_failure_blocks_container_removal(self):
        cfg = self.dcfg(["abandoned-containers"])
        cfg["dedicated"]["allow_unsynchronized_container_stop"] = True
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        self.runner.command_failures.add("docker stop")
        self.runner.add_container(
            "f" * 64,
            "stuck",
            running=True,
            started_at=iso(utcnow() - timedelta(hours=2)),
            labels=self.discard_labels("task-old"),
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("status") == "failed"
                and "graceful stop failed" in action.get("error", "")
                for action in report["failed"]
            )
        )

    def test_unassociated_container_protected_while_active(self):
        cfg = self.dcfg(["abandoned-containers"])
        self.runner.add_container("1" * 64, "orphan")
        active = self.make_snapshot(self.active_thread("task-live"))
        report = self.cleanup_with(cfg, snapshot=active)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("resource") == "1" * 64
                and "no reliable task association"
                in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )

    def test_idle_host_reconciles_explicit_disposable_unassociated_resources(self):
        cfg = self.dcfg(["abandoned-containers", "unused-networks", "unused-images"])
        snapshot = self.make_snapshot(self.completed_thread("task-idle"))
        self.assertFalse(snapshot.has_live_activity())
        self.runner.add_container(
            "2" * 64, "test-orphan", labels={"io.t3code.role": "test"}
        )
        self.runner.add_network("3" * 64, "orphan-net", age_hours=3)
        self.runner.add_image("sha256:" + "b" * 64, age_hours=48, tags=["old:1"])
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertTrue(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls), report
        )
        self.assertFalse(
            any(call[:3] == ["docker", "network", "rm"] for call in self.runner.calls)
        )
        self.assertFalse(
            any(call[:3] == ["docker", "image", "rm"] for call in self.runner.calls)
        )

    def test_unassociated_network_and_image_protected_while_active(self):
        cfg = self.dcfg(["unused-networks", "unused-images"])
        active = self.make_snapshot(self.active_thread("task-live"))
        self.runner.add_network("4" * 64, "live-net", age_hours=3)
        image_id = "sha256:" + "c" * 64
        self.runner.add_image(image_id, age_hours=48, tags=["live:1"])
        report = self.cleanup_with(cfg, snapshot=active)
        self.assertFalse(
            any(call[:3] == ["docker", "network", "rm"] for call in self.runner.calls)
        )
        self.assertFalse(
            any(call[:3] == ["docker", "image", "rm"] for call in self.runner.calls)
        )
        protected_ids = {
            action.get("resource")
            for action in report["skipped"]
            if action.get("status") == "protected"
        }
        self.assertIn("4" * 64, protected_ids)
        self.assertIn(image_id, protected_ids)

    def test_postgres_style_persistent_volume_and_restart_policy_protect(self):
        cfg = self.dcfg(["abandoned-containers", "disposable-volumes"])
        snapshot = self.make_snapshot(self.completed_thread("task-db"))
        self.runner.add_volume("pgdata")
        self.runner.add_container(
            "5" * 64,
            "postgres",
            labels=self.discard_labels("task-db"),
            mounts=[
                {
                    "Type": "volume",
                    "Name": "pgdata",
                    "Destination": "/var/lib/postgresql/data",
                }
            ],
            restart_policy="unless-stopped",
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(
                call[:2] in (["docker", "rm"], ["docker", "stop"])
                for call in self.runner.calls
            )
        )
        self.assertFalse(
            any(call[:3] == ["docker", "volume", "rm"] for call in self.runner.calls)
        )
        reasons = " ".join(
            reason
            for action in report["skipped"]
            for reason in action.get("reasons", [])
        )
        self.assertIn("unclassified named volume", reasons)
        self.assertIn("restart policy", reasons)

    def test_disposable_volumes_removed_after_container_removal(self):
        cfg = self.dcfg(["abandoned-containers", "disposable-volumes"])
        snapshot = self.make_snapshot(self.completed_thread("task-test"))
        self.runner.add_volume("anon-test", labels={"com.docker.volume.anonymous": ""})
        self.runner.add_volume("test-vol", labels=self.discard_labels("task-test"))
        self.runner.add_container(
            "6" * 64,
            "test-db",
            labels=self.discard_labels("task-test"),
            mounts=[
                {"Type": "volume", "Name": "anon-test", "Destination": "/tmp"},
                {"Type": "volume", "Name": "test-vol", "Destination": "/data"},
            ],
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        container_rm = [
            call for call in self.runner.calls if call[:2] == ["docker", "rm"]
        ]
        volume_rm = [
            call for call in self.runner.calls if call[:3] == ["docker", "volume", "rm"]
        ]
        self.assertEqual(len(container_rm), 1, report)
        self.assertEqual(
            sorted(call[3] for call in volume_rm), ["anon-test", "test-vol"], report
        )
        self.assertLess(
            self.runner.calls.index(container_rm[0]),
            min(self.runner.calls.index(call) for call in volume_rm),
        )
        self.assertFalse(
            any(call[:2] in (["docker", "stop"],) for call in self.runner.calls)
        )

    def test_shared_and_survive_completion_resources_are_protected(self):
        cfg = self.dcfg(["abandoned-containers", "unused-networks"])
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        self.runner.add_container(
            "7" * 64,
            "shared",
            labels=self.discard_labels("task-old", shared="true"),
        )
        self.runner.add_container(
            "8" * 64,
            "survivor",
            labels=self.discard_labels("task-old", **{"survive-completion": "true"}),
        )
        self.runner.add_network(
            "9" * 64,
            "shared-net",
            age_hours=3,
            labels={"io.t3code.shared": "true"},
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertFalse(
            any(call[:3] == ["docker", "network", "rm"] for call in self.runner.calls)
        )
        reasons = " ".join(
            reason
            for action in report["skipped"]
            for reason in action.get("reasons", [])
        )
        self.assertIn("shared", reasons)
        self.assertIn("survive-completion", reasons)

    def test_concurrent_task_resume_after_plan_blocks_cleanup(self):
        cfg = self.dcfg(["abandoned-containers"])
        initial = self.make_snapshot(self.completed_thread("task-resume"))
        active = self.make_snapshot(self.active_thread("task-resume"))
        self.runner.add_container(
            "aa" * 32, "resumable", labels=self.discard_labels("task-resume")
        )
        ctx = engine.Context(
            cfg=cfg,
            runner=self.runner,
            session=self.session(cfg),
            registry=Registry.load(),
            snapshot=initial,
            registry_loader=lambda: Registry.load(self.state / "ownership.json"),
            snapshot_loader=lambda: active,
        )
        report = self.cleanup_with(cfg, ctx=ctx)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("resource") == "aa" * 32
                and action.get("status") == "protected"
                and any(
                    "task protection" in reason for reason in action.get("reasons", [])
                )
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_revalidation_failure_blocks_remaining_docker_actions(self):
        cfg = self.dcfg(["abandoned-containers"])
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        for letter in ("bb", "cc"):
            self.runner.add_container(
                letter * 32,
                "worker-" + letter,
                labels=self.discard_labels("task-old"),
            )

        def fail_snapshot():
            raise MaintenanceError("T3 state vanished during cleanup")

        ctx = engine.Context(
            cfg=cfg,
            runner=self.runner,
            session=self.session(cfg),
            registry=Registry.load(),
            snapshot=snapshot,
            registry_loader=lambda: Registry.load(self.state / "ownership.json"),
            snapshot_loader=fail_snapshot,
        )
        report = self.cleanup_with(cfg, ctx=ctx)
        self.assertFalse(
            any(
                call[:2] in (["docker", "rm"], ["docker", "stop"])
                for call in self.runner.calls
            )
        )
        self.assertTrue(report["failed"])
        self.assertTrue(
            any(action.get("status") == "skipped" for action in report["skipped"])
        )

    def test_buildkit_budget_and_critical_retention_in_dedicated_mode(self):
        self.runner.build_cache = [{"Size": "3GiB", "InUse": False, "Shared": False}]
        cfg = self.dcfg(["docker-build-cache"], capabilities={"buildkit": True})
        self.cleanup_with(cfg)
        prune_calls = [
            call
            for call in self.runner.calls
            if call[:3] == ["docker", "buildx", "prune"] and "--help" not in call
        ]
        self.assertEqual(len(prune_calls), 1, self.runner.calls)
        self.assertIn("--filter", prune_calls[0])
        self.assertIn("until=24h", prune_calls[0])
        self.assertIn("--max-used-space", prune_calls[0])
        self.assertIn("2048MiB", prune_calls[0])
        self.runner.calls.clear()
        critical = self.cleanup_with(cfg, disk=make_disk(90, 100 * 1024), force=True)
        prune_calls = [
            call
            for call in self.runner.calls
            if call[:3] == ["docker", "buildx", "prune"] and "--help" not in call
        ]
        self.assertIn("until=6h", prune_calls[0])
        self.assertIn("2048MiB", prune_calls[0])
        # Pressure never eases here, so every smaller budget is tried, down to
        # zero. Only these later passes ignore the age filter.
        self.assertEqual(
            [call[4:-2] for call in prune_calls[1:]],
            [
                ["--max-used-space", "1024MiB"],
                ["--max-used-space", "512MiB"],
                ["--all"],
            ],
        )
        self.assertTrue(critical.get("critical_pressure"))

    def test_pressure_staging_stops_when_target_is_met(self):
        cfg = self.dcfg(["abandoned-containers"])
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        for letter in ("dd", "ee"):
            self.runner.add_container(
                letter * 32,
                "worker-" + letter,
                labels=self.discard_labels("task-old"),
            )
        values = disk_values(
            make_disk(80, 4 * 1024 * 1024),
            make_disk(80, 4 * 1024 * 1024),
            make_disk(55, 10 * 1024 * 1024),
            make_disk(55, 10 * 1024 * 1024),
        )
        report = engine.cleanup(
            cfg, use_lock=False, ctx=self.ctx(cfg, snapshot=snapshot), disk_fn=values
        )
        self.assertTrue(report["target_reached"], report)
        self.assertEqual(len(report["executed"]), 1, report)
        self.assertTrue(
            any(
                action.get("status") == "skipped"
                and "recovery target met" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )
        self.assertEqual(len(self.runner.containers), 1)

    def test_dry_run_reports_full_state_without_mutating_or_persisting_inventory(self):
        cfg = self.dcfg(["abandoned-containers", "package-caches", "logs"])
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        self.runner.add_container(
            "ff" * 32, "dry", labels=self.discard_labels("task-old")
        )
        cache = self.home / ".npm" / "_cacache"
        old = cache / "old"
        old.mkdir(parents=True)
        (old / "data").write_text("x", encoding="utf-8")
        old_time = (utcnow() - timedelta(days=10)).timestamp()
        os.utime(old, (old_time, old_time))
        os.utime(cache, (old_time, old_time))
        self.runner.du[str(cache)] = 64 * 1024 * 1024
        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        active_log = logs / "server.log"
        active_log.write_text("active", encoding="utf-8")
        report = self.cleanup_with(cfg, snapshot=snapshot, dry_run=True)
        self.assertEqual(report["result"], "dry-run")
        self.assertTrue(report["dry_run"])
        self.assertFalse(
            any(
                call[:2] in (["docker", "rm"], ["docker", "stop"])
                for call in self.runner.calls
            )
        )
        self.assertTrue(old.exists())
        self.assertTrue(active_log.exists())
        self.assertFalse(inventory_mod.inventory_path().exists())
        self.assertTrue(Path(report["report_path"]).exists())
        for key in (
            "host_mode",
            "disk",
            "inventory",
            "lifecycle",
            "reclaimable_by_category",
            "active_task_protections",
            "budgets",
            "planned_actions",
            "planned",
            "unreachable_reasons",
            "service_health",
            "last_successful_maintenance",
        ):
            self.assertIn(key, report)
        self.assertTrue(
            any(
                action.get("stage") == "abandoned-containers"
                for action in report["planned"]
            )
        )
        self.assertIn(
            ["npm", "cache", "clean"],
            [
                action["command"][:3]
                for action in report["planned"]
                if action.get("stage") == "package-caches"
            ],
        )
        self.assertFalse(
            any(call[:3] == ["npm", "cache", "clean"] for call in self.runner.calls)
        )

    def test_inventory_persistence_restart_history_and_fail_closed(self):
        path = self.state / "inventory.json"
        store = inventory_mod.ResourceInventory(path)
        store.observe(
            [
                {
                    "kind": "volume",
                    "id": "vol",
                    "name": "vol",
                    "category": "docker-volumes",
                    "instance_token": "volume:t1",
                    "task_id": "task-a",
                    "details": {"verified_disposable": True},
                }
            ],
            complete_categories={"docker-volumes"},
        )
        store.record_outcome(
            "volume", "vol", action="test", result="protected", reason="held"
        )
        first_seen = store.resources["volume:vol"]["first_seen_at"]
        store.save()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        reloaded = inventory_mod.ResourceInventory.load(path)
        self.assertFalse(reloaded.load_failed)
        self.assertEqual(
            reloaded.resources["volume:vol"]["previous_outcomes"][0]["result"],
            "protected",
        )
        # Incomplete/other-category scan never marks unobserved records missing.
        reloaded.observe(
            [
                {
                    "kind": "image",
                    "id": "img",
                    "name": "img",
                    "category": "docker-images",
                    "instance_token": "image:t1",
                }
            ],
            complete_categories={"docker-images"},
        )
        self.assertTrue(reloaded.resources["volume:vol"]["present"])
        # Complete scan of the category marks missing but preserves history.
        reloaded.observe([], complete_categories={"docker-volumes"})
        self.assertFalse(reloaded.resources["volume:vol"]["present"])
        self.assertIsNotNone(reloaded.resources["volume:vol"]["last_missing_at"])
        # Reappearance after observed absence resets tracking even with the same token.
        reloaded.observe(
            [
                {
                    "kind": "volume",
                    "id": "vol",
                    "name": "vol",
                    "category": "docker-volumes",
                    "instance_token": "volume:t1",
                    "task_id": "task-a",
                    "details": {"verified_disposable": True},
                }
            ],
            complete_categories={"docker-volumes"},
        )
        record = reloaded.resources["volume:vol"]
        self.assertTrue(record["present"])
        self.assertNotEqual(record["first_seen_at"], first_seen)
        self.assertEqual(record["previous_outcomes"], [])
        # A recreated instance resets metadata and never inherits history.
        reloaded.observe(
            [
                {
                    "kind": "volume",
                    "id": "vol",
                    "name": "vol",
                    "category": "docker-volumes",
                    "instance_token": "volume:t2",
                    "task_id": "task-a",
                    "details": {"verified_disposable": True},
                }
            ],
            complete_categories={"docker-volumes"},
        )
        record = reloaded.resources["volume:vol"]
        self.assertEqual(record["instance_token"], "volume:t2")
        self.assertEqual(record["previous_outcomes"], [])
        self.assertNotEqual(record["first_seen_at"], first_seen)
        reloaded.save()
        path.write_text('{"schema": 999, "resources": {}}', encoding="utf-8")
        broken = inventory_mod.ResourceInventory.load(path)
        self.assertTrue(broken.load_failed)
        with self.assertRaises(MaintenanceError):
            broken.save()

    def test_changed_volume_instance_never_reuses_history_and_corrupt_inventory_blocks(
        self,
    ):
        from t3maintenance.docker import Volume

        cfg = self.dcfg(["abandoned-containers", "disposable-volumes"])
        snapshot = self.make_snapshot(self.completed_thread("task-a"))
        now = utcnow()
        volume = Volume(
            name="vol",
            driver="local",
            created=iso(now - timedelta(days=2)),
            labels={},
            attached=[],
            anonymous=True,
            instance_token="volume:new",
        )
        previous = {
            "instance_token": "volume:old",
            "details": {"verified_disposable": True},
            "task_id": "task-a",
        }
        assessment = lifecycle.assess_volume(
            volume, cfg, snapshot, inventory_record=previous, now=now
        )
        self.assertFalse(assessment["cleanup_eligible"])
        self.assertTrue(
            any("unreferenced" in reason for reason in assessment["protected_reasons"])
        )
        # Corrupt persisted inventory fails closed before any Docker mutation.
        self.runner.add_container(
            "12" * 32, "worker", labels=self.discard_labels("task-a")
        )
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "inventory.json").write_text(
            '{"schema": 999, "resources": {}}', encoding="utf-8"
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(
                call[:2] in (["docker", "rm"], ["docker", "stop"])
                for call in self.runner.calls
            )
        )
        self.assertIn("inventory", report.get("blockers", {}))
        self.assertTrue(
            any(
                "persisted inventory could not be loaded" in reason
                for reasons in report["blockers"].values()
                for reason in reasons
            )
        )

    def test_apt_is_only_cleaned_by_its_own_locking_command(self):
        cfg = self.dcfg(
            ["package-caches"],
            dedicated={"cache_budgets_mib": {"apt": 100}},
        )
        apt = self.home / "apt-archives"
        apt.mkdir(parents=True)
        lock = apt / "lock"
        lock.write_text("", encoding="utf-8")
        partial = apt / "partial"
        partial.mkdir()
        partial_file = partial / "download.deb"
        partial_file.write_text("partial", encoding="utf-8")
        package = apt / "old.deb"
        package.write_text("package", encoding="utf-8")
        old_time = (utcnow() - timedelta(days=10)).timestamp()
        for path in (lock, partial_file, package, partial, apt):
            os.utime(path, (old_time, old_time))
        data = host.cache_inventory(cfg, self.runner)
        self.assertTrue(data["ok"], data)
        self.assertEqual(host.plan_cache_actions(data, cfg, self.runner), [])
        self.runner.du[str(apt)] = 200 * 1024
        data = host.cache_inventory(cfg, self.runner)
        actions = host.plan_cache_actions(data, cfg, self.runner)
        self.assertEqual(
            [(action["action"], action["command"]) for action in actions],
            [
                (
                    "command",
                    [
                        "apt-get",
                        "-o",
                        f"Dir::Cache::archives={caches.APT_CACHE_PATH}",
                        "-o",
                        "Debug::NoLocking=false",
                        "-o",
                        "Dir::State::lists=",
                        "-o",
                        "Dir::Cache::pkgcache=",
                        "-o",
                        "Dir::Cache::srcpkgcache=",
                        "clean",
                    ],
                )
            ],
        )

    def test_cache_within_budget_is_kept_whatever_its_entry_age(self):
        cfg = self.dcfg(
            ["package-caches"],
            dedicated={"cache_budgets_mib": {"npm": 100}},
        )
        cache = self.home / ".npm" / "_cacache"
        old = cache / "old-entry"
        new = cache / "new-entry"
        old.mkdir(parents=True)
        new.mkdir(parents=True)
        (old / "blob").write_text("old", encoding="utf-8")
        (new / "blob").write_text("new", encoding="utf-8")
        old_time = (utcnow() - timedelta(days=10)).timestamp()
        os.utime(old, (old_time, old_time))
        os.utime(cache, (old_time, old_time))
        self.runner.du[str(old)] = 4096
        self.runner.du[str(new)] = 1024
        report = self.cleanup_with(cfg)
        self.assertTrue(old.exists())
        self.assertTrue(new.exists())
        self.assertFalse(report["executed"])
        npm = next(row for row in report["cache_budgets"] if row["cache"] == "npm")
        self.assertEqual(npm["reasons"], ["within the configured budget"])

    def test_excluded_cache_is_protected_without_blocking_unrelated_cache(self):
        npm_cache = self.home / ".npm" / "_cacache"
        old = npm_cache / "old-entry"
        old.mkdir(parents=True)
        (old / "blob").write_text("old", encoding="utf-8")
        old_time = (utcnow() - timedelta(days=10)).timestamp()
        os.utime(old, (old_time, old_time))
        os.utime(npm_cache, (old_time, old_time))
        uv_cache = self.home / "uv-cache"
        uv_cache.mkdir(parents=True)
        os.utime(uv_cache, (old_time, old_time))
        cfg = self.dcfg(
            ["package-caches"],
            dedicated={"cache_budgets_mib": {"npm": 100, "uv": 100}},
            exclusions={
                "paths": [str(npm_cache)],
                "containers": [],
                "volumes": [],
                "images": [],
                "networks": [],
            },
        )
        data = host.cache_inventory(cfg, self.runner)
        self.assertTrue(data["ok"], data)
        npm = next(entry for entry in data["entries"] if entry.get("key") == "npm")
        self.assertTrue(npm.get("excluded"))
        self.assertTrue(npm.get("protected"))
        self.assertFalse(npm.get("cleanup_eligible"))
        report = self.cleanup_with(cfg)
        self.assertTrue(old.exists())
        self.assertTrue(
            any(call[:2] == ["uv", "cache"] for call in self.runner.calls),
            self.runner.calls,
        )
        self.assertFalse(
            any(
                action.get("stage") == "package-caches"
                and action.get("status") == "skipped"
                and "cache inventory is incomplete"
                in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )

    def test_log_cleanup_is_report_only_even_for_old_rotated_logs(self):
        cfg = self.dcfg(["logs"])
        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        active = logs / "server.log"
        active.write_text("active-log-data", encoding="utf-8")
        rotated = logs / "server.log.1"
        rotated.write_text("rotated-log-data" * 100, encoding="utf-8")
        expired = logs / "server.log.2.gz"
        expired.write_bytes(b"expired-gzip-data" * 20)
        recent = logs / "server.log.3"
        recent.write_text("recent", encoding="utf-8")
        now = utcnow()
        old_active = (now - timedelta(days=30)).timestamp()
        os.utime(active, (old_active, old_active))
        old_rotated = (now - timedelta(hours=48)).timestamp()
        os.utime(rotated, (old_rotated, old_rotated))
        old_expired = (now - timedelta(days=8)).timestamp()
        os.utime(expired, (old_expired, old_expired))
        os.utime(recent, None)
        report = self.cleanup_with(cfg)
        for path in (active, rotated, expired, recent):
            self.assertTrue(path.exists())
        self.assertFalse((logs / "server.log.1.gz").exists())
        self.assertFalse(report["executed"])
        self.assertIn(host.HOST_REPORT_ONLY, report["blockers"]["logs"])

    def test_excluded_logs_do_not_create_budget_pressure_for_managed_logs(self):
        logs = self.tmp / "t3" / "userdata" / "logs"
        protected_dir = logs / "archive"
        protected_dir.mkdir(parents=True, exist_ok=True)
        protected_file = protected_dir / "server.log.1"
        protected_file.write_bytes(b"p" * (2 * 1024 * 1024))
        managed = logs / "server.log"
        managed.write_bytes(b"m" * 1024)
        cfg = self.dcfg(
            ["logs"],
            dedicated={"log_max_total_mib": 1},
            exclusions={
                "paths": [str(protected_dir)],
                "containers": [],
                "volumes": [],
                "images": [],
                "networks": [],
            },
        )
        data = host.log_inventory(cfg, self.runner)
        self.assertTrue(data["ok"])
        self.assertGreaterEqual(data["protected_bytes"], 2 * 1024 * 1024)
        self.assertLess(data["managed_bytes"], 1024 * 1024)
        actions = host.plan_log_actions(data, cfg)
        self.assertEqual(actions, [], actions)
        self.assertFalse(
            any(
                item.get("path") == str(protected_file) and not item.get("protected")
                for item in data["files"]
            )
        )
        report = self.cleanup_with(cfg)
        self.assertTrue(protected_file.exists())
        self.assertTrue(managed.exists())
        self.assertTrue(
            any(
                "excluded by configured path rule" in reason
                for reasons in report.get("blockers", {}).values()
                for reason in reasons
            )
        )

    def test_over_budget_managed_non_rotated_log_reports_blocker(self):
        cfg = self.dcfg(["logs"], dedicated={"log_max_total_mib": 1})
        logs = self.tmp / "t3" / "userdata" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        current = logs / "custom.ndjson"
        current.write_bytes(b"c" * (2 * 1024 * 1024))
        report = self.cleanup_with(cfg)
        self.assertTrue(current.exists())
        self.assertFalse(
            any(
                action.get("kind") == "log" and action.get("status") == "executed"
                for action in report["actions"]
            )
        )
        self.assertTrue(
            any(
                "still exceed" in reason and "budget" in reason
                for reasons in report.get("blockers", {}).values()
                for reason in reasons
            ),
            report.get("blockers"),
        )

    def test_dedicated_audit_reuses_single_cache_inventory_scan(self):
        cfg = self.dcfg([])
        self.runner.set_disk(80, 4 * 1024 * 1024)
        from t3maintenance import caches as caches_mod

        with mock.patch.object(
            caches_mod, "cache_inventory", wraps=caches_mod.cache_inventory
        ) as scanned:
            audit = engine.audit_report(cfg, self.runner)
        self.assertEqual(scanned.call_count, 1)
        self.assertEqual(audit["caches"], audit["host_caches"])

    def test_runtime_versions_keep_current_and_rollback_and_unknown_current_fails_closed(
        self,
    ):
        cfg = self.dcfg(["runtime-versions"])
        versions = self.home / ".t3" / "runtime" / "versions"
        for name in ("1.0.0", "1.1.0", "2.0.0"):
            (versions / name).mkdir(parents=True)
        metadata = config.t3_base_dir() / "userdata" / "server-runtime.json"
        metadata.parent.mkdir(parents=True, exist_ok=True)
        metadata.write_text(json.dumps({"serverVersion": "2.0.0"}), encoding="utf-8")
        old_time = (utcnow() - timedelta(days=40)).timestamp()
        for child in versions.iterdir():
            os.utime(child, (old_time, old_time))
        report = self.cleanup_with(cfg)
        self.assertTrue(
            all((versions / name).exists() for name in ("1.0.0", "1.1.0", "2.0.0"))
        )
        self.assertIn(engine.LIFECYCLE_NOTE, report["blockers"]["runtime-versions"])
        # Unknown current version fails closed and protects all versions.
        probe = self.tmp / "runtime-probe"
        for name in ("1.0.0", "2.0.0"):
            (probe / name).mkdir(parents=True)
        empty_proc = self.tmp / "empty-proc"
        empty_proc.mkdir()
        with mock.patch.object(
            host.config, "t3_base_dir", return_value=self.tmp / "probe-base"
        ):
            unknown = host.runtime_inventory(
                cfg, self.runner, runtime_root=probe, proc_root=empty_proc
            )
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["candidate_versions"], [])
        self.assertTrue(
            all(not entry["cleanup_eligible"] for entry in unknown["entries"])
        )
        # Critical retention reevaluates only age-protected entries; current
        # and retained rollback versions stay protected.
        extra = versions / "0.9.0"
        extra.mkdir(parents=True)
        recent_time = (utcnow() - timedelta(days=2)).timestamp()
        os.utime(extra, (recent_time, recent_time))
        normal = host.runtime_inventory(
            cfg, self.runner, runtime_root=versions, proc_root=empty_proc
        )
        self.assertTrue(normal["ok"])
        self.assertEqual(
            [a["id"] for a in host.plan_runtime_actions(normal, cfg)], ["1.0.0"]
        )
        critical_actions = host.plan_runtime_actions(normal, cfg, critical=True)
        self.assertEqual(
            {action.get("id") for action in critical_actions}, {"1.0.0", "0.9.0"}
        )

    def test_playwright_browser_cleanup_respects_manifests_and_unresolved_links(self):
        cfg = self.dcfg(["browser-caches"])
        root = self.home / ".cache" / "ms-playwright"
        old_browser = root / "chromium-100"
        referenced = root / "firefox-200"
        old_browser.mkdir(parents=True)
        referenced.mkdir(parents=True)
        old_time = (utcnow() - timedelta(days=40)).timestamp()
        for child in (old_browser, referenced):
            os.utime(child, (old_time, old_time))
        manifest = self.project / "node_modules" / "playwright-core" / "browsers.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(
            json.dumps({"browsers": [{"name": "firefox", "revision": "200"}]}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(root)}):
            report = self.cleanup_with(cfg)
        self.assertTrue(old_browser.exists())
        self.assertTrue(referenced.exists())
        self.assertIn(engine.LIFECYCLE_NOTE, report["blockers"]["browser-caches"])
        # A symlinked/unreadable .links entry fails closed for all browsers.
        unresolved_root = self.home / ".cache" / "ms-playwright-unresolved"
        browser = unresolved_root / "chromium-300"
        browser.mkdir(parents=True)
        os.utime(browser, (old_time, old_time))
        links = unresolved_root / ".links"
        links.mkdir()
        target = self.tmp / "missing-link-target"
        (links / "abc").symlink_to(target)
        with mock.patch.dict(
            os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(unresolved_root)}
        ):
            inv = host.playwright_inventory(cfg, self.runner, worktree_paths=[])
        self.assertTrue(inv["unresolved_references"])
        self.assertFalse(inv["browsers"][0]["cleanup_eligible"])
        self.assertTrue(
            any(
                "unresolved" in reason
                for reason in inv["browsers"][0]["protected_reasons"]
            )
        )
        self.assertEqual(host.plan_browser_actions(inv, cfg, critical=True), [])
        # Duplicate normalized browser names/revisions are reported.
        duplicate_root = self.home / ".cache" / "ms-playwright-dup"
        for name in ("chromium_headless_shell-400", "chromium-headless-shell-400"):
            (duplicate_root / name).mkdir(parents=True)
        with mock.patch.dict(
            os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(duplicate_root)}
        ):
            dup_inventory = host.playwright_inventory(
                cfg, self.runner, worktree_paths=[]
            )
        self.assertTrue(dup_inventory["browsers"])
        self.assertTrue(all(item["duplicate"] for item in dup_inventory["browsers"]))

    def test_redis_style_persistent_and_disposable_volumes_are_separated(self):
        cfg = self.dcfg(["abandoned-containers", "disposable-volumes"])
        snapshot = self.make_snapshot(self.completed_thread("task-redis"))
        self.runner.add_volume("redis-data")
        self.runner.add_volume(
            "redis-test-tmp", labels=self.discard_labels("task-redis")
        )
        self.runner.add_container(
            "21" * 32,
            "redis-prod",
            labels=self.discard_labels("task-redis"),
            mounts=[
                {
                    "Type": "volume",
                    "Name": "redis-data",
                    "Destination": "/data",
                }
            ],
            restart_policy="always",
        )
        self.runner.add_container(
            "22" * 32,
            "redis-test",
            labels=self.discard_labels("task-redis"),
            mounts=[
                {
                    "Type": "volume",
                    "Name": "redis-test-tmp",
                    "Destination": "/tmp/redis-test",
                }
            ],
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        container_rm = [
            call for call in self.runner.calls if call[:2] == ["docker", "rm"]
        ]
        volume_rm = [
            call for call in self.runner.calls if call[:3] == ["docker", "volume", "rm"]
        ]
        self.assertEqual([call[2] for call in container_rm], ["22" * 32], report)
        self.assertEqual([call[3] for call in volume_rm], ["redis-test-tmp"], report)
        self.assertTrue(
            any(item.get("Name") == "redis-data" for item in self.runner.volumes)
        )
        self.assertTrue(
            any(item.get("Name") == "/redis-prod" for item in self.runner.containers)
        )
        reasons = " ".join(
            reason
            for action in report["skipped"]
            for reason in action.get("reasons", [])
        )
        self.assertIn("unclassified named volume", reasons)

    def test_shared_scratch_bind_mount_is_protected_even_with_disposable_labels(self):
        cfg = self.dcfg(["abandoned-containers"])
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        shared = self.scratch / "shared-cache"
        shared.mkdir(parents=True)
        self.runner.add_container(
            "23" * 32,
            "scratch-user",
            labels=self.discard_labels("task-old"),
            mounts=[
                {
                    "Type": "bind",
                    "Source": str(shared),
                    "Destination": "/shared",
                }
            ],
        )
        report = self.cleanup_with(cfg, snapshot=snapshot)
        self.assertFalse(
            any(call[:2] == ["docker", "rm"] for call in self.runner.calls)
        )
        reasons = " ".join(
            reason
            for action in report["skipped"]
            for reason in action.get("reasons", [])
        )
        self.assertIn("scratch outside a verified task scratch folder", reasons)

    def test_pending_volume_is_reported_protected_when_container_stage_is_disabled(
        self,
    ):
        cfg = self.dcfg(["disposable-volumes"], automatic_cleanup=True)
        snapshot = self.make_snapshot(self.completed_thread("task-test"))
        self.runner.add_volume(
            "pending-test-vol", labels=self.discard_labels("task-test")
        )
        self.runner.add_container(
            "24" * 32,
            "test-owner",
            labels=self.discard_labels("task-test"),
            mounts=[
                {
                    "Type": "volume",
                    "Name": "pending-test-vol",
                    "Destination": "/data",
                }
            ],
        )
        report = self.cleanup_with(cfg, snapshot=snapshot, automatic=True)
        self.assertFalse(
            any(call[:3] == ["docker", "volume", "rm"] for call in self.runner.calls)
        )
        self.assertTrue(
            any(
                action.get("kind") == "volume"
                and action.get("resource") == "pending-test-vol"
                and action.get("status") == "protected"
                and "still referenced" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            ),
            report["skipped"],
        )

    def test_dedicated_stage_order_and_symlinked_playwright_links_fail_closed(self):
        cfg = self.dcfg(
            ["abandoned-containers", "package-caches"],
            automatic_stages={"uv-cache": True},
        )
        snapshot = self.make_snapshot(self.completed_thread("task-old"))
        self.runner.add_container(
            "25" * 32, "ordered", labels=self.discard_labels("task-old")
        )
        cache = self.home / ".npm" / "_cacache"
        old = cache / "old"
        old.mkdir(parents=True)
        (old / "data").write_text("x", encoding="utf-8")
        old_time = (utcnow() - timedelta(days=10)).timestamp()
        os.utime(old, (old_time, old_time))
        os.utime(cache, (old_time, old_time))
        self.runner.du[str(old)] = 4096
        self.runner.uv_cache.mkdir(exist_ok=True)
        os.utime(self.runner.uv_cache, (old_time, old_time))
        browser_cfg = self.dcfg(["browser-caches"])
        report = self.cleanup_with(cfg, snapshot=snapshot)
        stages = [
            action.get("stage")
            for action in report["executed"]
            if action.get("stage") in {"abandoned-containers", "package-caches"}
        ]
        self.assertEqual(
            stages, ["abandoned-containers", "package-caches"], report["executed"]
        )
        self.assertTrue(
            any(
                action.get("stage") == "uv-cache"
                and action.get("status") == "skipped"
                and "legacy shared-mode stage" in " ".join(action.get("reasons", []))
                for action in report["skipped"]
            )
        )
        root = self.home / ".cache" / "ms-playwright"
        browser = root / "chromium-500"
        browser.mkdir(parents=True)
        os.utime(browser, (old_time, old_time))
        real_links = self.tmp / "real-links"
        real_links.mkdir()
        (root / ".links").symlink_to(real_links)
        with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(root)}):
            inv = host.playwright_inventory(browser_cfg, self.runner, worktree_paths=[])
        self.assertTrue(inv["unresolved_references"])
        self.assertFalse(inv["browsers"][0]["cleanup_eligible"])
        self.assertTrue(
            any(
                ".links metadata path is not a real directory" in item.get("reason", "")
                for item in inv["references"]["unresolved_links"]
            )
        )
        with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(root)}):
            blocked = self.cleanup_with(browser_cfg, snapshot=snapshot)
        self.assertFalse(any(call[:2] == ["rm"] for call in self.runner.calls))
        self.assertTrue(browser.exists())
        self.assertTrue(
            any(
                "unresolved Playwright" in reason
                for reasons in blocked.get("blockers", {}).values()
                for reason in reasons
            )
        )

    def test_v2_migration_never_enables_dedicated_mode_and_validates_new_config(self):
        raw = {
            "config_version": 2,
            "cleanup_threshold": 72,
            "critical_threshold": 88,
            "target_threshold": 58,
            "min_free_gib": 4.0,
            "automatic_cleanup": True,
            "lifecycle_dry_run": False,
            "automatic_stages": {
                "owned-containers": True,
                "owned-networks": False,
                "owned-images": False,
                "docker-build-cache": False,
                "uv-cache": True,
            },
            "allow_host_buildkit_prune": False,
            "retention_hours": {
                "containers": 12,
                "networks": 12,
                "images": 24,
                "build_cache": 24,
            },
            "build_cache_keep_mib": 512,
            "critical_cooldown_minutes": 60,
            "recent_protection_hours": 24,
            "retired_task_grace_hours": 24,
            "docker": {
                "allowed_endpoints": [
                    "unix:///var/run/docker.sock",
                    "unix:///run/docker.sock",
                ]
            },
            "ownership": {"label_prefix": "io.t3code", "owner": "t3code"},
            "protected_paths": [],
        }
        cfg, notes = config.validate_config(raw)
        self.assertEqual(cfg["config_version"], 3)
        self.assertEqual(cfg["host_mode"], "shared")
        self.assertEqual(cfg["cleanup_threshold"], 72)
        self.assertTrue(cfg["automatic_stages"]["owned-containers"])
        self.assertTrue(cfg["automatic_stages"]["uv-cache"])
        self.assertFalse(cfg["automatic_stages"]["abandoned-containers"])
        self.assertFalse(cfg["automatic_stages"]["disposable-volumes"])
        self.assertTrue(any("v2" in note for note in notes))
        with self.assertRaises(MaintenanceError):
            config.validate_config(
                {
                    "host_mode": "shared",
                    "automatic_stages": {"abandoned-containers": True},
                }
            )
        cfg, _ = config.validate_config(
            {
                "host_mode": "dedicated",
                "maintenance_interval_minutes": 10,
                "automatic_stages": {"abandoned-containers": True},
            }
        )
        self.assertEqual(cfg["host_mode"], "dedicated")
        self.assertEqual(cfg["maintenance_interval_minutes"], 10)
        with self.assertRaises(MaintenanceError):
            config.validate_config({"maintenance_interval_minutes": 0})
        with self.assertRaises(MaintenanceError):
            config.validate_config({"dedicated": {"runtime_versions_keep": 1}})
        with self.assertRaises(MaintenanceError):
            config.validate_config({"config_version": 2, "host_mode": "dedicated"})

    def test_status_audit_and_cleanup_reports_include_required_json_fields(self):
        cfg = self.dcfg([])
        self.runner.set_disk(80, 4 * 1024 * 1024)
        status = engine.status_report(cfg, self.runner)
        for key in (
            "host_mode",
            "disk",
            "pressure",
            "target",
            "inventory",
            "lifecycle",
            "reclaimable_by_category",
            "active_task_protections",
            "budgets",
            "planned_actions",
            "last_successful_maintenance",
            "service_health",
            "warnings",
        ):
            self.assertIn(key, status)
        self.assertEqual(status["host_mode"], "dedicated")
        self.assertEqual(status["budgets"]["buildkit_budget_mib"], 2048)
        audit = engine.audit_report(cfg, self.runner)
        for key in (
            "host_mode",
            "caches",
            "host_caches",
            "logs",
            "runtime_versions",
            "playwright",
            "inventory",
            "lifecycle",
            "budgets",
            "last_cleanup",
            "service_health",
        ):
            self.assertIn(key, audit)
        cleanup = self.cleanup_with(cfg, dry_run=True)
        for key in (
            "host_mode",
            "disk_before",
            "disk_after",
            "inventory",
            "lifecycle",
            "reclaimable_by_category",
            "active_task_protections",
            "budgets",
            "planned_actions",
            "unreachable_reasons",
            "last_successful_maintenance",
            "service_health",
            "report_path",
        ):
            self.assertIn(key, cleanup)
        from t3maintenance import cli

        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(["status"])
        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["host_mode"], "dedicated")
        self.assertIn("inventory", payload)


class PrivacyTests(unittest.TestCase):
    def test_ignored_runtime_files_and_no_personal_defaults(self):
        gitignore = (ROOT / ".gitignore").read_text()
        for pattern in (
            ".env",
            "config.json",
            "maintenance.lock",
            "state/",
            "backups/",
        ):
            self.assertIn(pattern, gitignore)
        source = (ROOT / "t3maintenance" / "config.py").read_text()
        self.assertNotIn("2026-12-03-register", source)
        self.assertTrue((ROOT / "LICENSE").read_text().startswith("MIT License"))
        self.assertTrue((ROOT / "config.example.json").exists())
        for path in ROOT.rglob("*"):
            if any(part in {".git", "__pycache__"} for part in path.parts):
                continue
            if path.is_file() and path.suffix in {".sqlite", ".db", ".lock", ".log"}:
                self.fail(f"runtime file present in repository tree: {path}")

    def test_no_secret_like_material_in_source(self):
        import re

        patterns = [
            re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
            re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
            re.compile(r"AKIA[A-Z0-9]{16}"),
            re.compile("2026-12-03-" + "register-and-configure"),
        ]
        for path in ROOT.rglob("*"):
            if not path.is_file() or any(
                part in {".git", "__pycache__"} for part in path.parts
            ):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for pattern in patterns:
                self.assertIsNone(pattern.search(text), f"sensitive material in {path}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
