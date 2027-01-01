"""Isolated real-Docker integration tests for dedicated-host reclamation.

These tests require Linux, root, a native local ``dockerd``, the Docker CLI,
and locally available ``redis:7-alpine`` / ``postgres:16-alpine`` images. They
start private Docker and containerd daemons in a separate network namespace
with temporary Unix sockets and data/exec roots. They never read or mutate the host daemon's resources after exporting
the base image tarballs in ``setUpClass``.

When any prerequisite is unavailable (for example a hosted CI runner without
Docker), tests skip cleanly instead of falling back to mocked runners.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from test_maintenance import make_disk, proc  # noqa: E402

from t3maintenance import (  # noqa: E402
    adoption,
    config,
    engine,
    event_history,
    provenance,
    taskdocker,
)
from t3maintenance import (  # noqa: E402
    docker as docker_module,
)
from t3maintenance.docker import DockerSession  # noqa: E402
from t3maintenance.registry import Registry  # noqa: E402
from t3maintenance.t3state import load_t3_snapshot  # noqa: E402
from t3maintenance.util import iso, run, utcnow  # noqa: E402

DOCKER = "/usr/bin/docker"
DOCKERD = "/usr/bin/dockerd"
CONTAINERD = "/usr/bin/containerd"
UNSHARE = "/usr/bin/unshare"
NSENTER = "/usr/bin/nsenter"
REDIS = "redis:7-alpine"
POSTGRES = "postgres:16-alpine"
BASE_IMAGES = (REDIS, POSTGRES)


# These tests store whole images and run daemons. On tmpfs that is memory.
DISK = "/var/tmp"
MEMORY_NEEDED = 2 * 1024**3


def available_memory() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    return 0


class _DockerIntegrationBase(unittest.TestCase):
    @staticmethod
    def unavailable(reason):
        if os.environ.get("T3_MAINT_REQUIRE_REAL_DOCKER") == "1":
            raise RuntimeError(reason)
        raise unittest.SkipTest(reason)

    @classmethod
    def setUpClass(cls):
        if not sys.platform.startswith("linux"):
            cls.unavailable("real isolated Docker tests require Linux")
        if os.geteuid() != 0:
            cls.unavailable("real isolated Docker tests require root")
        if not all(
            Path(binary).is_file()
            for binary in (DOCKER, DOCKERD, CONTAINERD, UNSHARE, NSENTER)
        ):
            cls.unavailable(
                "Docker, containerd or network namespace tools are unavailable"
            )
        if available_memory() < MEMORY_NEEDED:
            cls.unavailable("real isolated Docker tests need 2 GiB of free memory")
        cls._image_dir = Path(tempfile.mkdtemp(prefix="t3m-docker-images-", dir=DISK))
        cls.addClassCleanup(shutil.rmtree, cls._image_dir, True)
        cls._image_tars = {}
        for image in BASE_IMAGES:
            inspect = subprocess.run(
                [DOCKER, "image", "inspect", image],
                text=True,
                capture_output=True,
                timeout=60,
            )
            if inspect.returncode != 0:
                continue
            target = cls._image_dir / (image.replace(":", "-") + ".tar")
            save = subprocess.run(
                [DOCKER, "image", "save", "-o", str(target), image],
                text=True,
                capture_output=True,
                timeout=300,
            )
            if save.returncode == 0 and target.is_file():
                cls._image_tars[image] = target
        if len(cls._image_tars) != len(BASE_IMAGES):
            cls.unavailable("both local redis and postgres fixture images are required")

    def setUp(self):
        self._old_environ = os.environ.copy()
        self.tmp = Path(tempfile.mkdtemp(prefix="t3m-docker-int-", dir=DISK))
        self.base = self.tmp / "opt" / "t3-maintenance"
        self.state = self.base / "state"
        self.project = self.tmp / "project"
        self.scratch = self.project / "scratch"
        self.home = self.tmp / "home"
        self.t3_base = self.tmp / "t3"
        self.t3_userdata = self.t3_base / "userdata"
        self.runtime = self.tmp / "t3-runtime"
        self.agent_bin = self.tmp / "agent-bin"
        self.bin = self.tmp / "bin"
        for path in (
            self.base,
            self.state,
            self.project,
            self.scratch,
            self.home,
            self.t3_userdata,
            self.runtime,
            self.agent_bin,
            self.bin,
            self.tmp / "run",
        ):
            path.mkdir(parents=True, exist_ok=True)
        # Keep host package-manager probes (corepack/pnpm/npm) out of the
        # integration environment while retaining the real Docker/git/system
        # commands the engine and wrappers need.
        for name in ("docker", "git", "du", "df", "systemctl", "journalctl", "sh"):
            candidate = Path("/usr/bin") / name
            if candidate.exists():
                (self.bin / name).symlink_to(candidate)
        (self.bin / "python3").symlink_to(sys.executable)
        self._write_t3_schema()
        self._write_wrappers()
        self.socket = self.tmp / "run" / "docker.sock"
        self._daemon = None
        self._containerd = None
        self._daemon_log = self.tmp / "dockerd.log"
        self._loaded_images = set()
        try:
            self._start_daemon()
        except Exception:
            self._stop_daemon()
            os.environ.clear()
            os.environ.update(self._old_environ)
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise
        test_env = dict(self._old_environ)
        test_env.pop("DOCKER_CONTEXT", None)
        test_env.pop("T3CODE_THREAD_ID", None)
        for name in provenance.PROVIDER_SESSION_VARIABLES:
            test_env.pop(name, None)
        test_env.update(
            {
                "HOME": str(self.home),
                "DOCKER_HOST": f"unix://{self.socket}",
                "T3_MAINT_BASE": str(self.base),
                "T3_MAINT_STATE": str(self.state),
                "T3_MAINT_CONFIG": str(self.base / "config.json"),
                "T3_MAINT_PROJECT_ROOT": str(self.project),
                "T3_MAINT_SCRATCH_ROOT": str(self.scratch),
                "T3_MAINT_T3_BASE": str(self.t3_base),
                "T3_MAINT_T3_RUNTIME": str(self.runtime),
                "T3_MAINT_LOCK": str(self.base / "maintenance.lock"),
                "T3_MAINT_ALLOW_NONROOT": "1",
                "T3_MAINT_PYTHON": sys.executable,
                "PATH": str(self.bin),
            }
        )
        os.environ.clear()
        os.environ.update(test_env)
        self._write_config()

    def tearDown(self):
        try:
            self._stop_daemon()
        finally:
            os.environ.clear()
            os.environ.update(self._old_environ)
            shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------
    # Isolated daemon lifecycle
    # ------------------------------------------------------------------
    def _start_daemon(self):
        data_root = self.tmp / "docker-data"
        exec_root = self.tmp / "docker-exec"
        pidfile = self.tmp / "run" / "dockerd.pid"
        data_root.mkdir()
        exec_root.mkdir()
        daemon_config = self.tmp / "daemon.json"
        daemon_config.write_text("{}\n", encoding="utf-8")
        containerd_socket = self.tmp / "run" / "containerd.sock"
        containerd_config = self.tmp / "containerd.toml"
        containerd_config.write_text("version = 2\n", encoding="utf-8")
        with (self.tmp / "containerd.log").open("wb") as log:
            self._containerd = subprocess.Popen(
                [
                    UNSHARE,
                    "--net",
                    "--",
                    CONTAINERD,
                    "--config",
                    str(containerd_config),
                    "--address",
                    str(containerd_socket),
                    "--root",
                    str(self.tmp / "containerd-data"),
                    "--state",
                    str(self.tmp / "containerd-state"),
                ],
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=self._old_environ,
            )
        # A private dockerd alone still allocates bridges in our network
        # namespace. Use containerd's new namespace for both test daemons.
        host_net = Path("/proc/self/ns/net").stat()
        private_net = Path(f"/proc/{self._containerd.pid}/ns/net")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self._containerd.poll() is None:
            if not os.path.samestat(host_net, private_net.stat()):
                break
            time.sleep(0.05)
        else:
            self.unavailable(
                "containerd could not start in a private network namespace"
            )
        command = [
            NSENTER,
            f"--net={private_net}",
            "--",
            DOCKERD,
            "--containerd",
            str(containerd_socket),
            "--config-file",
            str(daemon_config),
            "--data-root",
            str(data_root),
            "--exec-root",
            str(exec_root),
            "--pidfile",
            str(pidfile),
            "--host",
            f"unix://{self.socket}",
            "--bridge=none",
            "--iptables=false",
            "--ip6tables=false",
            "--ip-masq=false",
            "--log-level",
            "error",
        ]
        with open(self._daemon_log, "wb") as log:
            self._daemon = subprocess.Popen(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=self._old_environ,
            )
        probe_env = dict(self._old_environ)
        probe_env.pop("DOCKER_CONTEXT", None)
        probe_env["DOCKER_HOST"] = f"unix://{self.socket}"
        deadline = time.monotonic() + 15
        ready = False
        while time.monotonic() < deadline:
            if self._daemon.poll() is not None:
                break
            if self.socket.exists():
                probe = subprocess.run(
                    [DOCKER, "info", "--format", "{{.ID}}"],
                    text=True,
                    capture_output=True,
                    timeout=10,
                    env=probe_env,
                )
                if probe.returncode == 0 and probe.stdout.strip():
                    ready = True
                    break
            time.sleep(0.15)
        if not ready:
            self._stop_daemon()
            log_text = ""
            try:
                log_text = self._daemon_log.read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                pass
            self.unavailable("isolated dockerd could not start: " + log_text[-800:])

    def _stop_daemon(self):
        self._stop_process(self._daemon)
        self._stop_process(self._containerd)
        self._stop_shims()
        self._daemon = None
        self._containerd = None

    def _stop_shims(self):
        """A shim outlives its daemon by design. Stop only this test's own."""
        address = os.fsencode(str(self.tmp / "run" / "containerd.sock"))
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                arguments = (entry / "cmdline").read_bytes().split(b"\0")
                if b"containerd-shim" in arguments[0] and address in arguments:
                    children = (entry / f"task/{entry.name}/children").read_text()
                    for pid in (*children.split(), entry.name):
                        os.kill(int(pid), signal.SIGKILL)
            except (OSError, ValueError):
                continue
        for line in Path("/proc/self/mounts").read_text().splitlines():
            target = line.split()[1]
            if target.startswith(f"{self.tmp}/"):
                subprocess.run(["/usr/bin/umount", "-l", target], capture_output=True)

    @staticmethod
    def _stop_process(proc_handle):
        if proc_handle is None:
            return
        try:
            if proc_handle.poll() is None:
                try:
                    os.killpg(proc_handle.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc_handle.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc_handle.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        proc_handle.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Subprocess helpers
    # ------------------------------------------------------------------
    def _run(self, command, *, check=True, timeout=180, env=None, cwd=None):
        result = subprocess.run(
            list(command),
            text=True,
            capture_output=True,
            timeout=timeout,
            env=env,
            cwd=cwd,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                f"command failed ({result.returncode}): {' '.join(map(str, command))}\n"
                f"stdout: {result.stdout[-1200:]}\nstderr: {result.stderr[-1200:]}"
            )
        return result

    def _docker(self, *args, check=True, timeout=180, cwd=None):
        return self._run([DOCKER, *args], check=check, timeout=timeout, cwd=cwd)

    def _docker_ok(self, *args):
        return self._docker(*args, check=False).returncode == 0

    def _require_image(self, image):
        if image not in self._image_tars:
            self.unavailable(f"required image {image!r} is unavailable locally")
        if image not in self._loaded_images:
            self._docker("image", "load", "-i", str(self._image_tars[image]))
            self._loaded_images.add(image)

    def _write_wrappers(self):
        for name, text in provenance.wrapper_scripts("io.t3code", ROOT).items():
            target = self.agent_bin / name
            target.write_text(text, encoding="utf-8")
            target.chmod(0o755)

    def _wrapper_env(self, task_id=None, opencode_session=None):
        env = dict(os.environ)
        env.pop("T3CODE_THREAD_ID", None)
        for name in provenance.PROVIDER_SESSION_VARIABLES:
            env.pop(name, None)
        if task_id:
            env["T3CODE_THREAD_ID"] = task_id
        if opencode_session:
            env["OPENCODE_SESSION_ID"] = opencode_session
        env["T3_MAINT_REAL_DOCKER"] = DOCKER
        return env

    def _run_wrapper(
        self,
        mode,
        args,
        *,
        task_id=None,
        opencode_session=None,
        cwd=None,
        check=True,
        timeout=180,
        disposable_task=None,
    ):
        env = self._wrapper_env(task_id, opencode_session)
        if disposable_task:
            env["T3_MAINT_DISPOSABLE_TASK"] = disposable_task
        script = self.agent_bin / ("docker" if mode == "docker" else "docker-compose")
        return self._run(
            [str(script), *args],
            check=check,
            timeout=timeout,
            env=env,
            cwd=cwd,
        )

    # ------------------------------------------------------------------
    # Docker inspection helpers
    # ------------------------------------------------------------------
    def _container_exists(self, name):
        return self._docker_ok("container", "inspect", name)

    def _volume_exists(self, name):
        return self._docker_ok("volume", "inspect", name)

    def _network_exists(self, name):
        return self._docker_ok("network", "inspect", name)

    def _image_exists(self, reference):
        return self._docker_ok("image", "inspect", reference)

    def _container_id(self, name):
        return self._docker(
            "container", "inspect", "--format", "{{.Id}}", name
        ).stdout.strip()

    def _container_running(self, name):
        value = self._docker(
            "container", "inspect", "--format", "{{.State.Running}}", name
        ).stdout.strip()
        return value == "true"

    def _container_labels(self, name):
        raw = self._docker(
            "container", "inspect", "--format", "{{json .Config.Labels}}", name
        ).stdout.strip()
        return json.loads(raw) if raw and raw != "null" else {}

    def _volume_labels(self, name):
        raw = self._docker(
            "volume", "inspect", "--format", "{{json .Labels}}", name
        ).stdout.strip()
        return json.loads(raw) if raw and raw != "null" else {}

    def _image_labels(self, reference):
        raw = self._docker(
            "image", "inspect", "--format", "{{json .Config.Labels}}", reference
        ).stdout.strip()
        return json.loads(raw) if raw and raw != "null" else {}

    def _container_volume_names(self, name):
        raw = self._docker(
            "container",
            "inspect",
            "--format",
            '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}',
            name,
        ).stdout
        return [item for item in raw.split() if item]

    def _inspect_one(self, kind, reference):
        raw = self._docker(kind, "inspect", reference).stdout
        values = json.loads(raw)
        self.assertIsInstance(values, list)
        self.assertEqual(len(values), 1)
        return values[0]

    # ------------------------------------------------------------------
    # T3 state fixture
    # ------------------------------------------------------------------
    def _write_t3_schema(self):
        database = self.t3_userdata / "statev2.sqlite"
        conn = sqlite3.connect(database)
        try:
            conn.executescript(
                """
                CREATE TABLE orchestration_v2_projection_threads (
                  thread_id TEXT, project_id TEXT, updated_at TEXT, archived_at TEXT,
                  deleted_at TEXT, payload_json TEXT);
                CREATE TABLE orchestration_v2_projection_runs (
                  run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT,
                  completed_at TEXT);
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
        finally:
            conn.close()

    def _create_thread(
        self,
        task_id,
        *,
        completed_age_hours=2.0,
        worktree_path=None,
        opencode_id=None,
        status="completed",
    ):
        stamp = iso(utcnow() - timedelta(hours=completed_age_hours))
        worktree = str(worktree_path or (self.project / "worktrees" / task_id))
        thread_payload = {
            "worktreePath": worktree,
            "archivedAt": None,
            "deletedAt": None,
        }
        provider_payload = {
            "nativeThreadRef": {"nativeId": opencode_id or f"opencode-{task_id}"},
            "pendingBackgroundTasks": [],
        }
        conn = sqlite3.connect(self.t3_userdata / "statev2.sqlite")
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads "
                "(thread_id, project_id, updated_at, archived_at, deleted_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, "project-int", stamp, None, None, json.dumps(thread_payload)),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs "
                "(run_id, thread_id, ordinal, status, completed_at) VALUES (?, ?, ?, ?, ?)",
                (
                    f"run-{task_id}",
                    task_id,
                    1,
                    status,
                    stamp if status == "completed" else None,
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_sessions "
                "(provider_session_id, thread_id, status) VALUES (?, ?, ?)",
                (f"ps-{task_id}", task_id, "stopped"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_provider_threads "
                "(provider_thread_id, thread_id, status, payload_json) VALUES (?, ?, ?, ?)",
                (f"pt-{task_id}", task_id, "idle", json.dumps(provider_payload)),
            )
            conn.commit()
        finally:
            conn.close()
        return Path(worktree)

    def _set_thread_active(self, task_id):
        stamp = iso(utcnow())
        conn = sqlite3.connect(self.t3_userdata / "statev2.sqlite")
        try:
            conn.execute(
                "UPDATE orchestration_v2_projection_threads SET updated_at = ? "
                "WHERE thread_id = ?",
                (stamp, task_id),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_runs SET status = 'running', "
                "completed_at = NULL WHERE thread_id = ?",
                (task_id,),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_sessions SET status = 'running' "
                "WHERE thread_id = ?",
                (task_id,),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET status = 'active' "
                "WHERE thread_id = ?",
                (task_id,),
            )
            conn.commit()
        finally:
            conn.close()

    def _set_thread_completed(self, task_id, *, age_hours=2.0, status="completed"):
        stamp = iso(utcnow() - timedelta(hours=age_hours))
        conn = sqlite3.connect(self.t3_userdata / "statev2.sqlite")
        try:
            conn.execute(
                "UPDATE orchestration_v2_projection_threads SET updated_at = ? "
                "WHERE thread_id = ?",
                (stamp, task_id),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_runs SET status = ?, completed_at = ? "
                "WHERE thread_id = ?",
                (status, stamp if status == "completed" else None, task_id),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_sessions SET status = 'stopped' "
                "WHERE thread_id = ?",
                (task_id,),
            )
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET status = 'idle' "
                "WHERE thread_id = ?",
                (task_id,),
            )
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Config / cleanup helpers
    # ------------------------------------------------------------------
    def _write_config(
        self,
        *,
        host_mode="dedicated",
        retention=None,
        critical_retention=None,
        stages=(),
        capabilities=None,
        exclusions=None,
        lifecycle_dry_run=False,
        stop_timeout_seconds=2,
        allow_stop=False,
        allow_volume_removal=True,
    ):
        cfg = copy.deepcopy(config.DEFAULT_CONFIG)
        cfg["host_mode"] = host_mode
        cfg["lifecycle_dry_run"] = lifecycle_dry_run
        cfg["docker"]["allowed_endpoints"] = [f"unix://{self.socket}"]
        cfg["exclusions"] = {
            "containers": [],
            "volumes": [],
            "images": list(BASE_IMAGES),
            "networks": [],
            "paths": [],
        }
        if exclusions:
            for key, value in exclusions.items():
                cfg["exclusions"][key] = list(value)
        for stage in stages:
            cfg["automatic_stages"][stage] = True
        cfg["capabilities"] = {
            "docker": True,
            "buildkit": False,
            "package_caches": False,
            "logs": False,
            "runtime_versions": False,
            "browser_caches": False,
        }
        if capabilities:
            cfg["capabilities"].update(capabilities)
        cfg["dedicated"]["stop_timeout_seconds"] = stop_timeout_seconds
        cfg["dedicated"]["allow_unsynchronized_container_stop"] = allow_stop
        cfg["dedicated"]["allow_unsynchronized_volume_removal"] = allow_volume_removal
        if retention:
            cfg["dedicated"]["retention_minutes"].update(retention)
        if critical_retention:
            cfg["dedicated"]["critical_retention_minutes"].update(critical_retention)
        (self.base / "config.json").write_text(
            json.dumps(cfg, indent=2), encoding="utf-8"
        )
        return config.load_config()

    def _zero_retention(self):
        return {
            "completed_task_grace": 0,
            "stopped_containers": 0,
            "volumes": 0,
            "networks": 0,
            "images": 0,
            "build_cache": 0,
        }

    def _cleanup(
        self,
        cfg,
        *,
        disk_percent=80,
        ctx=None,
        runner=None,
        dry_run=False,
        disk_fn=None,
    ):
        disk = make_disk(percent=disk_percent, available_kib=4 * 1024 * 1024)
        return engine.cleanup(
            cfg,
            dry_run=dry_run,
            automatic=False,
            runner=runner,
            disk_fn=disk_fn or (lambda: disk),
            use_lock=False,
            ctx=ctx,
        )

    def _actions_for(self, report, kind, resource):
        return [
            action
            for action in report["actions"]
            if action.get("kind") == kind and action.get("resource") == resource
        ]

    def _test_volume(self, name, task):
        self._docker(
            "volume",
            "create",
            "--label",
            "io.t3code.disposable=true",
            "--label",
            f"io.t3code.task-id={task}",
            name,
        )

    def _wrapped_run(self, name, task_id, *, image=REDIS, extra=(), opencode=None):
        args = ["run", "-d", "--name", name, *extra, image]
        if not any(arg.startswith("io.t3code.disposable=") for arg in extra):
            args[1:1] = ["--label", "io.t3code.disposable=true"]
        if image == REDIS:
            args.extend(["redis-server", "--save", "", "--appendonly", "no"])
        if opencode:
            return self._run_wrapper(
                "docker", args, opencode_session=opencode, check=True
            )
        return self._run_wrapper("docker", args, task_id=task_id, check=True)


class TaskLifecycleIntegrationTests(_DockerIntegrationBase):
    """The whole path with real Docker, Compose, BuildKit and the wrapper."""

    COMPOSE = """
services:
  app:
    build: .
    command: redis-server --port 7001
    volumes: [data:/data]
    depends_on: [db]
  db:
    image: redis:7-alpine
volumes:
  data:
"""

    def setUp(self):
        super().setUp()
        self._require_image(REDIS)
        with sqlite3.connect(self.t3_userdata / "statev2.sqlite") as conn:
            conn.execute(
                f"CREATE TABLE {taskdocker.ITEMS} (thread_id TEXT, type TEXT, "
                "updated_at TEXT, payload_json TEXT)"
            )
        conn.close()
        self.cfg = self._write_config(capabilities={"buildkit": True})
        self.cfg["exclusions"]["images"] = []
        self.cfg["docker"]["settled_grace_minutes"] = 0
        # Docker gives volume times in whole seconds, so start the policy earlier.
        with taskdocker.lock():
            state = {
                **taskdocker.load_state(),
                "since": iso(utcnow() - timedelta(days=1)),
            }
            taskdocker._save(state)
        self.context = self.tmp / "shop"
        self.context.mkdir()
        (self.context / "Dockerfile").write_text(f"FROM {REDIS}\nCOPY . /built\n")
        (self.context / "docker-compose.yml").write_text(self.COMPOSE)

    def _sweep(self):
        return taskdocker.sweep(self.cfg, run, apply=True)

    def _removed(self):
        """BuildKit lets go of the last few KiB of its cache a run later."""
        rows = self._sweep()["removed"]
        return [row["path"] for row in rows if row["kind"] != "build-cache"]

    def _settle(self, task, settled=True):
        """What T3 stores when a task settles or continues."""
        stamp = iso(utcnow() - timedelta(hours=2 if settled else 0))
        with sqlite3.connect(self.t3_userdata / "statev2.sqlite") as conn:
            conn.execute(
                "UPDATE orchestration_v2_projection_threads SET updated_at = ?, "
                "payload_json = json_set(payload_json, '$.settledOverride', ?, "
                "'$.settledAt', ?) WHERE thread_id = ?",
                (
                    stamp,
                    "settled" if settled else "active",
                    stamp if settled else None,
                    task,
                ),
            )
        conn.close()
        if settled:
            # The commands of this test ran seconds ago. Let the grace pass.
            with taskdocker.lock():
                state = taskdocker.load_state()
                done = taskdocker._absorb_notes(state)
                state["active"].pop(task, None)
                taskdocker._save(state, done)

    def _wrapped(self, *args, task, **options):
        return self._run_wrapper("docker", list(args), task_id=task, **options)

    def _everything(self):
        lists = (
            ("ps", "-aq"),
            ("volume", "ls", "-q"),
            ("network", "ls", "-q", "--filter", "type=custom"),
            ("image", "ls", "-aq"),
        )
        return [len(set(self._docker(*args).stdout.split())) for args in lists]

    def test_a_stack_follows_its_task_through_settling_and_resuming(self):
        self._create_thread("shop")
        self._settle("shop", settled=False)
        up = ("compose", "-p", "shop", "up", "-d", "--build")
        self._wrapped(*up, task="shop", cwd=self.context)
        full = self._everything()
        # The redis image declares a volume of its own.
        self.assertEqual(full, [2, 2, 1, 2])
        self.assertEqual(self._removed(), [])
        self.assertEqual(self._everything(), full)

        self._settle("shop")
        report = self._sweep()
        self.assertEqual(report["errors"], [])
        # As empty as before the task, build cache included. This test loaded the
        # base image itself, so that one is nobody's.
        self.assertEqual(self._everything(), [0, 0, 0, 1], report)
        self.assertEqual(self._removed(), [])
        usage = docker_module.disk_usage(taskdocker.connect(self.cfg))
        self.assertEqual(usage["build_cache_bytes"], 0)

        # The task continues and brings its own stack back with one command.
        self._settle("shop", settled=False)
        self._wrapped(*up, task="shop", cwd=self.context)
        self.assertEqual(self._everything(), full)
        self.assertTrue(self._container_running("shop-app-1"))
        self.assertEqual(self._removed(), [])
        self._settle("shop")
        self._sweep()
        self.assertEqual(self._everything(), [0, 0, 0, 1])

    def test_only_what_finished_tasks_own_alone_is_removed(self):
        for task in ("done", "open"):
            self._create_thread(task)
        self._settle("open", settled=False)
        server = ("redis-server", "--save", "")
        # Anonymous volume, started and already stopped.
        self._wrapped("run", "-d", "--name", "d1", REDIS, *server, task="done")
        self._wrapped("run", "--name", "d2", REDIS, "true", task="done")
        self._wrapped("run", "-d", "--name", "o1", REDIS, *server, task="open")
        self._wrapped("volume", "create", "scratch", task="done")
        keep = "io.t3code.persistent=true"
        self._wrapped("volume", "create", "--label", keep, "precious", task="done")
        self._docker("run", "-d", "--name", "foreign", REDIS, *server)
        built = self._wrapped("build", "-q", str(self.context), task="done")
        image = built.stdout.strip()
        self.assertTrue(self._image_exists(image))
        self._settle("done")

        report = self._sweep()
        self.assertEqual(report["errors"], [])
        for name, exists in (("d1", 0), ("d2", 0), ("o1", 1), ("foreign", 1)):
            self.assertEqual(self._container_exists(name), bool(exists), (name, report))
        self.assertFalse(self._volume_exists("scratch"))
        self.assertTrue(self._volume_exists("precious"))
        # One volume each for o1 and foreign, and the precious one.
        self.assertEqual(self._everything()[1], 3)
        self.assertFalse(self._image_exists(image))
        self.assertTrue(self._image_exists(REDIS))
        waiting = {row["path"] for row in report["needs_approval"]}
        self.assertIn("container:foreign", waiting)

        self._settle("open")
        self._sweep()
        self.assertFalse(self._container_exists("o1"))
        self.assertTrue(self._container_exists("foreign"))

    def test_builds_that_export_files_still_work(self):
        self._create_thread("done")
        for option in (["-o", "out"], ["--output=type=tar,dest=out.tar"]):
            self._wrapped("build", *option, ".", task="done", cwd=self.context)
        self.assertTrue((self.context / "out" / "built").exists())
        self.assertTrue((self.context / "out.tar").exists())

    def test_what_a_person_made_survives_a_task_that_used_its_name(self):
        for task in ("done", "open"):
            self._create_thread(task)
        self._settle("open", settled=False)
        # A volume made by hand, which the task only mounts.
        self._docker("volume", "create", "precious")
        # Docker gives volume times in whole seconds.
        time.sleep(taskdocker.TOGETHER + 2)
        mount = ("-v", "precious:/d", "-v", "cache:/c")
        self._wrapped("run", "--name", "d1", *mount, REDIS, "true", task="done")
        self._wrapped("run", "--rm", "-v", "shared:/c", REDIS, "true", task="done")
        self._wrapped("run", "--rm", "-v", "shared:/c", REDIS, "true", task="open")
        # An image saved by hand, and a container that inherits its labels.
        self._docker("commit", "d1", "saved:1")
        self._docker("run", "--name", "mine", "saved:1", "true")
        # The task's project is gone; a person starts one of the same name.
        up = ("compose", "-p", "shop", "up", "-d", "--build")
        self._wrapped(*up, task="done", cwd=self.context)
        self._docker("compose", "-p", "shop", "down", "-v", cwd=self.context)
        mine = self.tmp / "mine"
        shutil.copytree(self.context, mine)
        self._sweep()  # Now the end of the task's command is known.
        time.sleep(2)
        self._docker(*up, cwd=mine)
        self._settle("done")

        report = self._sweep()
        self.assertEqual(report["errors"], [])
        for name in ("mine", "shop-app-1", "shop-db-1"):
            self.assertTrue(self._container_exists(name), (name, report))
        self.assertFalse(self._container_exists("d1"), report)
        for name in ("precious", "shared", "shop_data"):
            self.assertTrue(self._volume_exists(name), (name, report))
        self.assertFalse(self._volume_exists("cache"), report)
        self.assertTrue(self._image_exists("saved:1"))

    def test_a_forgotten_foreground_stack_goes_with_its_task(self):
        self._create_thread("done")
        self._settle("done", settled=False)
        command = [str(self.agent_bin / "docker"), "compose", "-p", "shop", "up"]
        child = subprocess.Popen(
            [*command, "--build"],
            env=self._wrapper_env("done", None),
            cwd=self.context,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(150):
                if self._docker_ok("container", "inspect", "shop-app-1"):
                    break
                time.sleep(0.2)
            time.sleep(1)
            self.assertEqual(self._removed(), [])
            # The agent's task settles, and its client keeps running.
            with sqlite3.connect(self.t3_userdata / "statev2.sqlite") as conn:
                conn.execute(
                    "UPDATE orchestration_v2_projection_threads SET updated_at = ?, "
                    "payload_json = json_set(payload_json, '$.settledOverride', "
                    "'settled', '$.settledAt', ?) WHERE thread_id = 'done'",
                    (iso(), iso()),
                )
            conn.close()
            time.sleep(1)
            report = self._sweep()
            self.assertEqual(report["errors"], [])
            self.assertEqual(self._everything()[:3], [0, 0, 0], report)
            child.wait(30)
        finally:
            child.kill()
            child.wait(30)
        self.assertEqual(self._sweep()["errors"], [])

    def test_a_running_command_protects_and_then_releases(self):
        self._create_thread("done")
        self._settle("done")
        script = str(self.agent_bin / "docker")
        command = [script, "run", "--rm", "--name", "busy", REDIS, "sleep", "300"]
        child = subprocess.Popen(
            command, env=self._wrapper_env("done", None), stdout=subprocess.DEVNULL
        )
        try:
            for _ in range(100):
                if self._container_exists("busy"):
                    break
                time.sleep(0.2)
            report = self._sweep()
            reasons = {row["path"]: row["reason"] for row in report["protected"]}
            self.assertIn("command is running", reasons["container:busy"])
        finally:
            self._docker("stop", "--time", "1", "busy")
            child.wait(30)
        self._settle("done")
        notes = taskdocker.load_state()["notes"].values()
        self.assertEqual([row["live"] for row in notes], [False])


class DockerIncidentIntegrationTests(_DockerIntegrationBase):
    def test_incident_reclaims_abandoned_test_resources_with_defaults_and_override(
        self,
    ):
        self._require_image(POSTGRES)
        self._require_image(REDIS)
        self._create_thread("tec-ci709", opencode_id="opencode-ci709")
        self._create_thread("tec-pr703")
        self._create_thread("task-prod")

        # Explicit named test volumes are created by the caller, not the wrapper.
        self._test_volume("tec-ci709-pgdata", "tec-ci709")
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "tec-ci709-pg",
                "--label",
                "io.t3code.disposable=true",
                "--label",
                "io.t3code.role=test",
                "-e",
                "POSTGRES_PASSWORD=test",
                "-v",
                "tec-ci709-pgdata:/var/lib/postgresql/data",
                POSTGRES,
            ],
            task_id="tec-ci709",
        )
        # Raw Redis created through OpenCode session mapping, with a Docker
        # anonymous volume and a command-scoped disposal declaration.
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "tec-ci709-redis",
                "-v",
                "/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            opencode_session="opencode-ci709",
            disposable_task="tec-ci709",
        )
        redis_anon = self._container_volume_names("tec-ci709-redis")
        self.assertEqual(len(redis_anon), 1, redis_anon)
        redis_anon = redis_anon[0]

        # Compose PostgreSQL test database created through the Compose wrapper.
        project_dir = self.project / "compose-pr703"
        project_dir.mkdir(parents=True)
        (project_dir / "compose.yaml").write_text(
            """
services:
  db:
    image: postgres:16-alpine
    container_name: tec-pr703-pg
    environment:
      POSTGRES_PASSWORD: test
    volumes:
      - pgtest:/var/lib/postgresql/data
    labels:
      io.t3code.disposable: "true"
      io.t3code.role: test
      io.t3code.task-id: tec-pr703
networks:
  default:
    labels:
      io.t3code.disposable: "true"
      io.t3code.task-id: tec-pr703
volumes:
  pgtest:
    labels:
      io.t3code.task-id: tec-pr703
      io.t3code.disposable: "true"
      io.t3code.role: test
""".lstrip(),
            encoding="utf-8",
        )
        self._run_wrapper(
            "compose",
            [
                "-f",
                "compose.yaml",
                "-p",
                "tec-pr703-pg",
                "up",
                "-d",
            ],
            task_id="tec-pr703",
            cwd=project_dir,
        )
        compose_volume = "tec-pr703-pg_pgtest"
        compose_network = "tec-pr703-pg_default"

        # Persistent PostgreSQL infrastructure created by a completed task via
        # the wrapper without a restart policy: unclassified named data protects
        # both the service and its data even though the task completed.
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "prod-postgres",
                "-e",
                "POSTGRES_PASSWORD=prod",
                "-v",
                "prod-pgdata:/var/lib/postgresql/data",
                POSTGRES,
            ],
            task_id="task-prod",
        )

        self.assertEqual(
            {self._container_labels("tec-ci709-pg").get("io.t3code.task-id")},
            {"tec-ci709"},
        )
        self.assertEqual(
            {self._container_labels("tec-ci709-redis").get("io.t3code.provenance")},
            {"cli-wrapper"},
        )
        self.assertIn("io.t3code.disposable", self._volume_labels("tec-ci709-pgdata"))
        self.assertEqual(
            self._volume_labels(compose_volume).get("io.t3code.task-id"),
            "tec-pr703",
        )
        self.assertNotIn("io.t3code.disposable", self._volume_labels("prod-pgdata"))
        self.assertNotIn("io.t3code.provenance", self._volume_labels("prod-pgdata"))

        # 1) Default retention/grace must protect freshly created running
        # containers and freshly created volumes even though the task completed
        # two hours ago.
        default_cfg = self._write_config(
            retention={
                "completed_task_grace": 30,
                "stopped_containers": 60,
                "volumes": 60,
            }
        )
        report = self._cleanup(default_cfg)
        self.assertTrue(report["critical_pressure"] is False)
        for name in (
            "tec-ci709-pg",
            "tec-ci709-redis",
            "tec-pr703-pg",
            "prod-postgres",
        ):
            self.assertTrue(self._container_exists(name), name)
            self.assertTrue(self._container_running(name), name)
            actions = self._actions_for(report, "container", self._container_id(name))
            self.assertTrue(actions, name)
            self.assertTrue(
                any(
                    action.get("status") != "executed"
                    and "container activity age" in " ".join(action.get("reasons", []))
                    for action in actions
                ),
                actions,
            )
        for volume in (
            "tec-ci709-pgdata",
            redis_anon,
            compose_volume,
            "prod-pgdata",
        ):
            self.assertTrue(self._volume_exists(volume), volume)
        self.assertFalse(
            any(
                action.get("status") == "executed"
                and action.get("kind") in {"container", "volume"}
                for action in report["actions"]
            ),
            report["executed"],
        )

        # 2) Past explicit retention override: gracefully stop and remove the
        # abandoned test containers, then remove their now-unreferenced volumes.
        zero = self._zero_retention()
        protected_cfg = self._write_config(retention=zero, allow_volume_removal=False)
        self._cleanup(protected_cfg)
        self.assertTrue(self._container_running("tec-ci709-redis"))
        fast_cfg = self._write_config(retention=zero, allow_stop=True)
        report = self._cleanup(fast_cfg)
        for name in ("tec-ci709-pg", "tec-ci709-redis", "tec-pr703-pg"):
            self.assertFalse(self._container_exists(name), name)
        for volume in ("tec-ci709-pgdata", redis_anon, compose_volume):
            self.assertFalse(self._volume_exists(volume), volume)
        executed = [
            (action.get("kind"), action.get("resource"))
            for action in report["executed"]
        ]
        self.assertGreaterEqual(
            sum(1 for kind, _ in executed if kind == "container"), 3, report["executed"]
        )
        self.assertGreaterEqual(
            sum(1 for kind, _ in executed if kind == "volume"), 3, report["executed"]
        )
        container_positions = [
            index for index, (kind, _) in enumerate(executed) if kind == "container"
        ]
        volume_positions = [
            index for index, (kind, _) in enumerate(executed) if kind == "volume"
        ]
        self.assertLess(max(container_positions), min(volume_positions), executed)
        running_actions = [
            action for action in report["executed"] if action.get("kind") == "container"
        ]
        self.assertTrue(
            all(action.get("graceful_stop") is True for action in running_actions),
            running_actions,
        )
        self.assertTrue(
            any(
                "stopped gracefully before removal" in warning
                for warning in report["warnings"]
            ),
            report["warnings"],
        )

        # Persistent PostgreSQL and its data must remain running and intact.
        self.assertTrue(self._container_exists("prod-postgres"))
        self.assertTrue(self._container_running("prod-postgres"))
        self.assertTrue(self._volume_exists("prod-pgdata"))
        mountpoint = self._docker(
            "volume",
            "inspect",
            "--format",
            "{{.Mountpoint}}",
            "prod-pgdata",
        ).stdout.strip()
        self.assertTrue(mountpoint and Path(mountpoint).is_dir(), mountpoint)
        self.assertTrue(
            any(
                "prod-pgdata" in " ".join(action.get("reasons", []))
                or "prod-pgdata" in json.dumps(action)
                for action in report["skipped"] + report["actions"]
            )
        )

        # 3) A subsequent sweep removes the now-unattached Compose network
        # (attributed to the completed task), while built-in networks stay.
        report = self._cleanup(fast_cfg)
        self.assertFalse(self._network_exists(compose_network))
        self.assertTrue(self._network_exists("none"))
        self.assertTrue(self._container_exists("prod-postgres"))
        self.assertTrue(self._volume_exists("prod-pgdata"))

    def test_unlabelled_raw_docker_container_attributed_by_worktree_mount(self):
        self._require_image(REDIS)
        worktree = self._create_thread("task-bind")
        worktree.mkdir(parents=True, exist_ok=True)
        self._docker(
            "run",
            "-d",
            "--name",
            "raw-unlabelled",
            "-v",
            f"{worktree}:/workspace",
            "-v",
            "/data",
            REDIS,
            "redis-server",
            "--save",
            "",
            "--appendonly",
            "no",
        )
        anon = self._container_volume_names("raw-unlabelled")
        self.assertEqual(len(anon), 1, anon)
        self.assertEqual(self._container_labels("raw-unlabelled"), {})
        container_id = self._container_id("raw-unlabelled")
        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)
        report = self._cleanup(cfg)
        self.assertTrue(self._container_exists("raw-unlabelled"))
        self.assertTrue(self._volume_exists(anon[0]))
        action = self._actions_for(report, "container", container_id)[0]
        self.assertEqual(action["task_id"], "task-bind")
        self.assertEqual(action["status"], "protected")


class DockerProtectionIntegrationTests(_DockerIntegrationBase):
    def test_scoped_intent_leaves_auto_remove_and_reused_anonymous_mount_running(self):
        self._require_image(REDIS)
        self._create_thread("task-scoped")
        self._docker("create", "--name", "original", REDIS)
        (volume,) = self._container_volume_names("original")
        self._docker("rm", "original")
        for name, options in (
            ("auto", ["--rm"]),
            ("reused", ["-v", f"{volume}:/data"]),
        ):
            self._run_wrapper(
                "docker",
                ["run", "-d", "--name", name, *options, REDIS],
                task_id="task-scoped",
                disposable_task="task-scoped",
            )
        report = self._cleanup(
            self._write_config(retention=self._zero_retention(), allow_stop=True)
        )
        for name, reason in (
            ("auto", "AutoRemove"),
            ("reused", "volume is not proven disposable"),
        ):
            self.assertTrue(self._container_running(name), report)
            actions = self._actions_for(report, "container", self._container_id(name))
            self.assertTrue(
                any(reason in " ".join(row.get("reasons", [])) for row in actions),
                actions,
            )
        self.assertTrue(self._volume_exists(volume))

    def test_shared_restart_unknown_and_excluded_resources_protected(self):
        self._require_image(REDIS)
        self._create_thread("task-a")
        self._create_thread("task-b")

        # Wrapper-labelled container explicitly marked shared.
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "shared-redis",
                "--label",
                "io.t3code.shared=true",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-a",
        )
        # Shared named volume referenced by containers of two completed tasks.
        self._docker(
            "volume",
            "create",
            "--label",
            "io.t3code.task-id=task-a",
            "--label",
            "io.t3code.disposable=true",
            "--label",
            "io.t3code.role=test",
            "shared-vol",
        )
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "shared-a",
                "--label",
                "io.t3code.shared=true",
                "-v",
                "shared-vol:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-a",
        )
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "shared-b",
                "--label",
                "io.t3code.shared=true",
                "-v",
                "shared-vol:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-b",
        )
        # Restart policy protects a task-labelled service.
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "restart-redis",
                "--restart",
                "always",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-a",
        )
        # Completely unlabelled/unmounted resources have no reliable attribution.
        self._docker(
            "run",
            "-d",
            "--name",
            "unknown-redis",
            REDIS,
            "redis-server",
            "--save",
            "",
            "--appendonly",
            "no",
        )
        self._docker("volume", "create", "unknown-vol")

        # Excluded anonymous volume + explicitly pinned named volume.
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "excluded-anon",
                "-v",
                "/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-a",
        )
        excluded_anon = self._container_volume_names("excluded-anon")
        self.assertEqual(len(excluded_anon), 1)
        excluded_anon = excluded_anon[0]
        self._docker(
            "volume",
            "create",
            "--label",
            "io.t3code.pinned=true",
            "pinned-vol",
        )
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "pinned-user",
                "-v",
                "pinned-vol:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-a",
        )

        cfg = self._write_config(
            retention=self._zero_retention(),
            exclusions={"volumes": [excluded_anon]},
        )
        report = self._cleanup(cfg)
        for name in (
            "shared-redis",
            "shared-a",
            "shared-b",
            "restart-redis",
            "unknown-redis",
            "excluded-anon",
            "pinned-user",
        ):
            self.assertTrue(self._container_exists(name), name)
        for volume in (
            "shared-vol",
            "unknown-vol",
            excluded_anon,
            "pinned-vol",
        ):
            self.assertTrue(self._volume_exists(volume), volume)
        self.assertFalse(
            any(
                action.get("status") == "executed"
                and action.get("kind") in {"container", "volume"}
                for action in report["actions"]
            ),
            report["executed"],
        )
        reasons = " ".join(
            reason
            for action in report["skipped"]
            for reason in action.get("reasons", [])
        )
        self.assertIn("shared", reasons)
        self.assertIn("restart policy", reasons)
        self.assertIn("no reliable task association", reasons)
        self.assertIn("excluded by configured", reasons)
        self.assertIn("pinned", reasons)

    def test_resume_during_cleanup_and_recreated_resources_protection(self):
        self._require_image(REDIS)
        self._create_thread("task-resume")
        self._wrapped_run("resume-plan", "task-resume")

        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)
        # First sweep: resume after planning but before the pre-stop refresh.
        base_disk = make_disk(percent=80, available_kib=4 * 1024 * 1024)
        calls = {"count": 0}

        def resume_on_pre_action_disk():
            calls["count"] += 1
            if calls["count"] == 2:
                self._set_thread_active("task-resume")
            return base_disk

        report = self._cleanup(cfg, disk_fn=resume_on_pre_action_disk)
        self.assertTrue(self._container_exists("resume-plan"))
        self.assertTrue(self._container_running("resume-plan"))
        actions = self._actions_for(
            report, "container", self._container_id("resume-plan")
        )
        self.assertTrue(
            any(
                action.get("status") == "protected"
                and "task" in " ".join(action.get("reasons", [])).lower()
                for action in actions
            ),
            actions,
        )

        # Second sweep: task completes again; container is gracefully stopped,
        # then resumes between post-stop validation and final removal check.
        self._set_thread_completed("task-resume")
        original_reassess = engine._reassess_stopped_container

        def reassess_then_resume(*args, **kwargs):
            fresh = original_reassess(*args, **kwargs)
            self._set_thread_active("task-resume")
            return fresh

        with mock.patch.object(
            engine,
            "_reassess_stopped_container",
            side_effect=reassess_then_resume,
        ):
            report = self._cleanup(cfg)
        self.assertTrue(self._container_exists("resume-plan"))
        self.assertFalse(self._container_running("resume-plan"))
        actions = self._actions_for(
            report, "container", self._container_id("resume-plan")
        )
        self.assertTrue(
            any(
                action.get("status") == "protected"
                and "task protection" in " ".join(action.get("reasons", []))
                for action in actions
            ),
            actions,
        )
        # Recreate while the conversation is active: the replacement is still
        # protected. Once completed again, maintenance can reclaim it.
        self._docker("rm", "resume-plan")
        self._set_thread_completed("task-resume", age_hours=0.0)
        self._wrapped_run("resume-recreated", "task-resume")
        self._set_thread_active("task-resume")
        report = self._cleanup(cfg)
        self.assertTrue(self._container_exists("resume-recreated"))
        self._set_thread_completed("task-resume", age_hours=0.0)
        report = self._cleanup(cfg)
        self.assertFalse(self._container_exists("resume-recreated"))

    def test_resume_after_container_removal_blocks_volume_cleanup(self):
        self._require_image(REDIS)
        self._create_thread("task-resume-vol")
        self._test_volume("resume-vol-data", "task-resume-vol")
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "resume-vol-container",
                "--label",
                "io.t3code.disposable=true",
                "--label",
                "io.t3code.role=test",
                "-v",
                "resume-vol-data:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-resume-vol",
        )
        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)
        original_remove_container = engine.remove_container

        def remove_then_resume(session, identity):
            ok, error = original_remove_container(session, identity)
            if ok:
                self._set_thread_active("task-resume-vol")
            return ok, error

        with mock.patch.object(
            engine,
            "remove_container",
            side_effect=remove_then_resume,
        ):
            report = self._cleanup(cfg)
        self.assertFalse(self._container_exists("resume-vol-container"))
        self.assertTrue(self._volume_exists("resume-vol-data"))
        self.assertTrue(
            any(
                "concurrent task resume was detected" in warning
                or "remaining destructive Docker actions blocked" in warning
                for warning in report["warnings"]
            ),
            report["warnings"],
        )
        volume_actions = self._actions_for(report, "volume", "resume-vol-data")
        self.assertTrue(volume_actions)
        self.assertFalse(
            any(action.get("status") == "executed" for action in volume_actions)
        )

    def test_identity_changes_protect_recreated_container_and_volume(self):
        self._require_image(REDIS)
        self._create_thread("task-identity")
        self._create_thread("task-identity-container")
        self._test_volume("identity-vol", "task-identity")
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "identity-container",
                "--label",
                "io.t3code.disposable=true",
                "--label",
                "io.t3code.role=test",
                "-v",
                "identity-vol:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-identity",
        )
        self._wrapped_run("identity-original", "task-identity-container")
        original_id = self._container_id("identity-original")
        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)

        # Replace the container between planning and its action.
        base_disk = make_disk(percent=80, available_kib=4 * 1024 * 1024)
        calls = {"count": 0}

        def replace_container_hook():
            calls["count"] += 1
            if calls["count"] == 2:
                self._docker("rm", "-f", "identity-original")
                self._run_wrapper(
                    "docker",
                    [
                        "run",
                        "-d",
                        "--name",
                        "identity-original",
                        REDIS,
                        "redis-server",
                        "--save",
                        "",
                        "--appendonly",
                        "no",
                    ],
                    task_id="task-identity-container",
                )
            return base_disk

        report = self._cleanup(cfg, disk_fn=replace_container_hook)
        new_id = self._container_id("identity-original")
        self.assertNotEqual(new_id, original_id)
        self.assertTrue(self._container_exists("identity-original"))
        self.assertTrue(self._container_running("identity-original"))
        actions = self._actions_for(report, "container", original_id)
        self.assertTrue(
            any(
                action.get("status") == "skipped"
                and "no longer exists" in " ".join(action.get("reasons", []))
                for action in actions
            ),
            actions,
        )

        # Release the first test container's reference before setting up the volume race.
        if self._container_exists("identity-container"):
            self._docker("stop", "identity-container")
            self._docker("rm", "identity-container")
        if not self._volume_exists("identity-vol"):
            self._test_volume("identity-vol", "task-identity")

        # Replace the named volume after the container is removed. The planned
        # volume action must fail its instance-token check and leave the new
        # volume untouched.
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "identity-volume-container",
                "--label",
                "io.t3code.disposable=true",
                "--label",
                "io.t3code.role=test",
                "-v",
                "identity-vol:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-identity",
        )
        target_id = self._container_id("identity-volume-container")
        original_remove_container = engine.remove_container

        def remove_and_replace_volume(session, identity):
            ok, error = original_remove_container(session, identity)
            if ok and identity == target_id:
                self._docker("volume", "rm", "identity-vol")
                self._docker("volume", "create", "identity-vol")
            return ok, error

        with mock.patch.object(
            engine,
            "remove_container",
            side_effect=remove_and_replace_volume,
        ):
            report = self._cleanup(cfg)
        self.assertFalse(self._container_exists("identity-volume-container"))
        self.assertTrue(self._volume_exists("identity-vol"))
        volume_actions = self._actions_for(report, "volume", "identity-vol")
        self.assertTrue(
            any(
                action.get("status") == "failed"
                and "instance identity changed" in str(action.get("error", ""))
                for action in volume_actions
            ),
            volume_actions,
        )
        self.assertIn(
            "resource instance identity changed since planning",
            " ".join(report["failures"]),
        )

    def test_critical_pressure_honors_default_grace_and_retention(self):
        self._require_image(REDIS)
        self._create_thread("task-critical", completed_age_hours=0.2)
        self._wrapped_run("critical-default", "task-critical")

        default_cfg = self._write_config(
            stages=["abandoned-containers", "disposable-volumes"]
        )
        report = self._cleanup(default_cfg, disk_percent=90)
        self.assertTrue(report["critical_pressure"])
        self.assertTrue(self._container_exists("critical-default"))
        self.assertTrue(self._container_running("critical-default"))
        actions = self._actions_for(
            report, "container", self._container_id("critical-default")
        )
        self.assertTrue(
            any(
                "container activity age" in " ".join(action.get("reasons", []))
                and "5m" in " ".join(action.get("reasons", []))
                for action in actions
            ),
            actions,
        )

        critical_zero = {
            key: 0
            for key in config.DEFAULT_CONFIG["dedicated"]["critical_retention_minutes"]
        }
        fast_cfg = self._write_config(
            stages=["abandoned-containers", "disposable-volumes"],
            critical_retention=critical_zero,
            allow_stop=True,
        )
        report = self._cleanup(fast_cfg, disk_percent=90)
        self.assertTrue(report["critical_pressure"])
        self.assertFalse(self._container_exists("critical-default"))
        self.assertTrue(
            any(
                action.get("kind") == "container" and action.get("status") == "executed"
                for action in report["executed"]
            ),
            report["executed"],
        )

    def test_incomplete_discovery_and_remote_endpoint_fail_closed(self):
        self._require_image(REDIS)
        self._create_thread("task-discovery")
        self._wrapped_run("discovery-protected", "task-discovery")
        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)
        calls = []

        def failing_docker(args, timeout=60, env=None, cwd=None):
            calls.append(list(args))
            if len(args) >= 2 and args[0] == "docker" and args[1] == "ps":
                return proc(args, 1, "", "injected discovery failure")
            return run(args, timeout=timeout, env=env)

        ctx = engine.Context.build(cfg, runner=failing_docker)
        report = self._cleanup(cfg, ctx=ctx, runner=failing_docker)
        self.assertTrue(self._container_exists("discovery-protected"))
        self.assertTrue(self._container_running("discovery-protected"))
        self.assertIn("Docker inventory failed", " ".join(report["failures"]))
        for command in calls:
            self.assertNotIn("rm", command, command)
            self.assertNotIn("stop", command, command)
            self.assertNotIn("prune", command, command)

        # Remote endpoints are rejected before any Docker API call.
        old_host = os.environ.get("DOCKER_HOST")
        try:
            os.environ["DOCKER_HOST"] = "tcp://127.0.0.1:2375"
            remote_cfg = config.load_config()
            server = DockerSession(remote_cfg)
            status = server.verify()
            self.assertFalse(status["verified"])
            self.assertTrue(
                any(
                    "refusing non-local Docker endpoint" in error
                    for error in status["errors"]
                ),
                status,
            )
            report = self._cleanup(remote_cfg)
            self.assertEqual(report["result"], "blocked")
            self.assertTrue(
                any(
                    "refusing non-local Docker endpoint" in warning
                    for warning in report["warnings"]
                ),
                report["warnings"],
            )
            self.assertEqual(report["executed"], [])
        finally:
            if old_host is None:
                os.environ.pop("DOCKER_HOST", None)
            else:
                os.environ["DOCKER_HOST"] = old_host
        self.assertTrue(self._container_exists("discovery-protected"))
        self.assertTrue(self._container_running("discovery-protected"))

    def test_wrapper_preserves_unclassified_local_build_and_prunes_buildkit(self):
        self._require_image(REDIS)
        self._create_thread("task-build")
        context = self.tmp / "build-context"
        context.mkdir()
        (context / "Dockerfile").write_text(
            "FROM redis:7-alpine\nLABEL t3.integration=1\n", encoding="utf-8"
        )
        self._run_wrapper(
            "docker",
            ["build", "-t", "task-build-image:1", str(context)],
            task_id="task-build",
        )
        labels = self._image_labels("task-build-image:1")
        self.assertNotIn("io.t3code.task-id", labels)
        self.assertNotIn("io.t3code.provenance", labels)
        image_id = self._docker(
            "image", "inspect", "--format", "{{.Id}}", "task-build-image:1"
        ).stdout.strip()

        # Default 24h image retention protects the fresh image; disabled
        # BuildKit capability is reported as skipped without pruning.
        default_cfg = self._write_config()
        report = self._cleanup(default_cfg)
        self.assertTrue(self._image_exists("task-build-image:1"))
        image_actions = self._actions_for(report, "image", image_id)
        self.assertTrue(
            any(
                "below 24.0h disposable retention"
                in " ".join(action.get("reasons", []))
                for action in image_actions
            ),
            image_actions,
        )
        self.assertTrue(
            any(
                action.get("stage") == "docker-build-cache"
                and action.get("status") == "skipped"
                and "capability 'buildkit' is disabled"
                in " ".join(action.get("reasons", []))
                for action in report["actions"]
            )
        )

        fast_cfg = self._write_config(
            retention=self._zero_retention(),
            capabilities={"buildkit": True},
        )
        # A caller's selected builder/config must not influence maintenance.
        with mock.patch.dict(
            os.environ,
            {
                "BUILDX_BUILDER": "not-the-local-default",
                "BUILDX_CONFIG": str(self.tmp / "invalid-builder-state"),
                "DOCKER_CONFIG": str(self.tmp / "caller-cli-state"),
            },
        ):
            report = self._cleanup(fast_cfg)
        self.assertTrue(self._image_exists("task-build-image:1"))
        self.assertTrue(self._image_exists(REDIS))
        prune_actions = [
            action
            for action in report["executed"]
            if action.get("stage") == "docker-build-cache"
        ]
        self.assertTrue(prune_actions, report["executed"])
        self.assertIn("docker buildx prune --force", prune_actions[0]["command"])
        self.assertIn("--filter until=0h", prune_actions[0]["command"])
        self.assertIn("--max-used-space 2048MiB", prune_actions[0]["command"])
        self.assertEqual(prune_actions[0]["builder"].get("driver"), "docker")

    def test_compose_named_volume_requires_explicit_role_and_manual_adoption(self):
        self._require_image(REDIS)
        self._create_thread("task-compose")
        self._create_thread("task-adopt")
        project_dir = self.project / "compose-labels"
        project_dir.mkdir(parents=True)
        (project_dir / "compose.yaml").write_text(
            """
services:
  testredis:
    image: redis:7-alpine
    command: ["redis-server", "--save", "", "--appendonly", "no"]
    container_name: compose-testredis
    volumes:
      - testdata:/data
    labels:
      io.t3code.disposable: "true"
      io.t3code.role: test
      io.t3code.task-id: task-compose
  keepredis:
    image: redis:7-alpine
    command: ["redis-server", "--save", "", "--appendonly", "no"]
    container_name: compose-keepredis
    volumes:
      - keepdata:/data
volumes:
  testdata:
    labels:
      io.t3code.task-id: task-compose
      io.t3code.disposable: "true"
      io.t3code.role: test
  keepdata: {}
""".lstrip(),
            encoding="utf-8",
        )
        self._run_wrapper(
            "docker",
            [
                "compose",
                "-f",
                "compose.yaml",
                "-p",
                "compose-labels",
                "up",
                "-d",
            ],
            task_id="task-compose",
            cwd=project_dir,
        )
        self.assertEqual(
            self._volume_labels("compose-labels_testdata").get("io.t3code.disposable"),
            "true",
        )
        self.assertNotIn(
            "io.t3code.disposable",
            self._volume_labels("compose-labels_keepdata"),
        )
        self.assertNotIn(
            "io.t3code.provenance", self._volume_labels("compose-labels_keepdata")
        )
        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)
        report = self._cleanup(cfg)
        self.assertFalse(self._container_exists("compose-testredis"))
        self.assertFalse(self._volume_exists("compose-labels_testdata"))
        self.assertTrue(self._container_exists("compose-keepredis"))
        self.assertTrue(self._volume_exists("compose-labels_keepdata"))
        reasons = " ".join(
            reason
            for action in report["skipped"]
            for reason in action.get("reasons", [])
        )
        self.assertIn("named volume", reasons)

        # Manually adopted unlabelled container + volume are exact and can be
        # reclaimed through the audited registry path.
        self._docker("volume", "create", "adopt-vol")
        self._docker(
            "run",
            "-d",
            "--name",
            "adopt-redis",
            "-v",
            "adopt-vol:/data",
            REDIS,
            "redis-server",
            "--save",
            "",
            "--appendonly",
            "no",
        )
        container_id = self._container_id("adopt-redis")
        session = DockerSession(cfg)
        status = session.verify()
        self.assertTrue(status["verified"], status)
        snapshot = load_t3_snapshot(cfg=cfg)
        self.assertTrue(snapshot.verified, snapshot.warnings)
        registry = Registry.load()
        volume_result = adoption.adopt(
            "volume",
            "adopt-vol",
            "task-adopt",
            "test",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        container_result = adoption.adopt(
            "container",
            container_id,
            "task-adopt",
            "test",
            cfg,
            registry,
            session,
            snapshot,
            apply=True,
        )
        self.assertTrue(volume_result["applied"])
        self.assertTrue(container_result["applied"])
        report = self._cleanup(cfg)
        self.assertFalse(self._container_exists("adopt-redis"))
        self.assertFalse(self._volume_exists("adopt-vol"))
        self.assertTrue(self._container_exists("compose-keepredis"))
        self.assertTrue(self._volume_exists("compose-labels_keepdata"))

    def test_concurrent_tasks_reclaim_only_completed_task_resources(self):
        self._require_image(REDIS)
        self._create_thread("task-one")
        self._create_thread("task-two")
        self._create_thread("task-live")
        self._set_thread_active("task-live")
        self._test_volume("task-one-data", "task-one")
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "task-one-redis",
                "--label",
                "io.t3code.disposable=true",
                "--label",
                "io.t3code.role=test",
                "-v",
                "task-one-data:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-one",
        )
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "task-two-redis",
                "-v",
                "/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-two",
            disposable_task="task-two",
        )
        task_two_anon = self._container_volume_names("task-two-redis")
        self.assertEqual(len(task_two_anon), 1, task_two_anon)
        self._wrapped_run("task-live-redis", "task-live")
        cfg = self._write_config(retention=self._zero_retention(), allow_stop=True)
        report = self._cleanup(cfg)
        self.assertFalse(self._container_exists("task-one-redis"))
        self.assertFalse(self._container_exists("task-two-redis"))
        self.assertFalse(self._volume_exists("task-one-data"))
        self.assertFalse(self._volume_exists(task_two_anon[0]))
        self.assertTrue(self._container_exists("task-live-redis"))
        self.assertTrue(self._container_running("task-live-redis"))
        executed_tasks = {
            action.get("task_id")
            for action in report["executed"]
            if action.get("kind") in {"container", "volume"}
        }
        self.assertTrue({"task-one", "task-two"} <= executed_tasks, executed_tasks)
        self.assertNotIn("task-live", executed_tasks)

    def test_shared_host_mode_remains_conservative(self):
        self._require_image(REDIS)
        self._create_thread("task-shared-mode")
        self._run_wrapper(
            "docker",
            [
                "run",
                "-d",
                "--name",
                "shared-mode-test",
                "--label",
                "io.t3code.disposable=true",
                "--label",
                "io.t3code.role=test",
                "-v",
                "shared-mode-data:/data",
                REDIS,
                "redis-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            task_id="task-shared-mode",
        )
        cfg = self._write_config(
            host_mode="shared",
            retention=self._zero_retention(),
        )
        report = self._cleanup(cfg)
        self.assertEqual(report["host_mode"], "shared")
        self.assertTrue(self._container_exists("shared-mode-test"))
        self.assertTrue(self._volume_exists("shared-mode-data"))
        self.assertFalse(
            any(
                action.get("status") == "executed"
                and action.get("kind") in {"container", "volume", "network", "image"}
                for action in report["actions"]
            ),
            report["executed"],
        )
        self.assertEqual(report["executed"], [])


class DockerRecoveryIntegrationTests(_DockerIntegrationBase):
    """Unattributed anonymous volumes and BuildKit on a real private daemon."""

    STAGE = "anonymous-volumes"

    def setUp(self):
        super().setUp()
        self._require_image(REDIS)

    def _config(self, *, stages=("anonymous-volumes",), minutes=0, **kwargs):
        return self._write_config(
            stages=stages,
            retention={"anonymous_volumes": minutes},
            critical_retention={"anonymous_volumes": minutes},
            **kwargs,
        )

    def _leave_volume(self, mib=1):
        """Run a container whose image declares VOLUME, then drop it."""
        container = self._docker(
            "run",
            "-d",
            "--network",
            "none",
            REDIS,
            "sh",
            "-c",
            f"head -c {mib * 1024 * 1024} /dev/urandom > /data/blob",
        ).stdout.strip()
        self._docker("wait", container)
        (volume,) = self._container_volume_names(container)
        self._docker("rm", container)
        self.assertTrue(self._volume_exists(volume))
        return volume

    def _allocated_bytes(self, *directories):
        # Read allocated filesystem blocks under the disposable daemons. A
        # host-wide free-space delta also includes traffic from unrelated jobs.
        paths = [
            str(self.tmp / path) for path in directories if (self.tmp / path).is_dir()
        ]
        output = self._run(["/usr/bin/du", "-s", "-x", "-B1", *paths]).stdout
        return sum(int(line.split()[0]) for line in output.splitlines())

    def test_storage_pressure_from_orphaned_volumes_is_recovered(self):
        self._create_thread("task-live")
        self._set_thread_active("task-live")
        orphans = [self._leave_volume(8) for _index in range(8)]
        self._docker("volume", "create", "pgdata")
        self._docker("volume", "create", "--label", "keep=yes")
        kept = set(self._docker("volume", "ls", "-q").stdout.split()) - set(orphans)
        stopped = self._docker("create", "--network", "none", REDIS).stdout.strip()
        (stopped_volume,) = self._container_volume_names(stopped)
        running = self._docker(
            "run", "-d", "--network", "none", REDIS, "sleep", "300"
        ).stdout.strip()
        (running_volume,) = self._container_volume_names(running)

        cfg = self._config(minutes=60)
        report = self._cleanup(cfg, disk_percent=96)
        self.assertEqual(report["anonymous_volumes"]["removed"]["count"], 0)
        waiting = report["anonymous_volumes"]["waiting_for_retention"]
        self.assertEqual(waiting["count"], len(orphans))

        cfg = self._config()
        dry = self._cleanup(cfg, disk_percent=96, dry_run=True)
        self.assertEqual(
            {row["resource"] for row in dry["planned"] if row["stage"] == self.STAGE},
            set(orphans),
        )
        self.assertTrue(all(self._volume_exists(name) for name in orphans))
        eligible = dry["anonymous_volumes"]["eligible"]
        self.assertGreater(eligible["size_bytes"], 60 * 10**6)

        before = self._allocated_bytes("docker-data/volumes")
        report = self._cleanup(cfg, disk_percent=96)
        self.assertEqual(report["failures"], [])
        self.assertEqual(
            set(self._docker("volume", "ls", "-q").stdout.split()),
            kept | {stopped_volume, running_volume},
        )
        removed = report["anonymous_volumes"]["removed"]
        self.assertEqual(removed["count"], len(orphans))
        self.assertEqual(removed["size_bytes"], eligible["size_bytes"])
        freed = before - self._allocated_bytes("docker-data/volumes")
        self.assertGreater(freed, 50 * 10**6)
        self.assertTrue(self._container_running(running))
        self.assertTrue(self._container_exists(stopped))
        # The fixed fake disk never improves, so the report must say so.
        self.assertIn("CRITICAL", report["unresolved_pressure"])

    def test_event_collector_bridges_a_busy_docker_ring(self):
        volume = self._leave_volume()
        cfg = self._config(minutes=60)
        backend = self._docker(
            "run", "-d", "--network", "none", REDIS, "sleep", "300"
        ).stdout.strip()
        frontend = self._docker(
            "run", "-d", "--network", "none", REDIS, "sleep", "300"
        ).stdout.strip()
        session = DockerSession(cfg)
        session.verify()
        covered = event_history.poll(session)
        self._cleanup(cfg)
        start = utcnow()
        for _ in range(6):
            for container in (backend, frontend) * 8:
                self._docker("exec", container, "true")
            covered = event_history.poll(session, covered)
        self.assertTrue(
            docker_module.recent_events(session, start)["possibly_truncated"]
        )
        event_history.atomic_write_json(event_history.history_path(), covered)
        cfg = self._config()
        report = self._cleanup(cfg)
        self.assertTrue(
            report["docker_events"]["collector_coverage"], report["docker_events"]
        )
        self.assertFalse(self._volume_exists(volume), report["anonymous_volumes"])
        self.assertTrue(self._container_running(backend))
        self.assertTrue(self._container_running(frontend))

    def test_ancestor_bind_keeps_volume_on_real_daemon(self):
        volume = self._leave_volume()
        ancestor = self.tmp / "docker-data"
        alias = self.tmp / "alias"
        alias.symlink_to(ancestor)
        stopped = self._docker(
            "create", "--network", "none", "-v", f"{alias}:/host:ro", REDIS
        ).stdout.strip()
        cfg = self._config()
        self._cleanup(cfg)
        report = self._cleanup(cfg)
        self.assertTrue(self._volume_exists(volume), report)
        self.assertTrue(self._container_exists(stopped))

    def test_container_created_during_cleanup_keeps_its_volume(self):
        volume = self._leave_volume()
        other = self._leave_volume()
        cfg = self._config()
        self._cleanup(cfg, dry_run=True)
        created = []

        def racing(args, **kwargs):
            # The latest possible moment: after every check, before Docker acts.
            if list(args[:4]) == ["docker", "volume", "rm", volume] and not created:
                created.append(
                    self._docker(
                        "create", "--network", "none", "-v", f"{volume}:/data", REDIS
                    ).stdout.strip()
                )
            return run(args, **kwargs)

        report = self._cleanup(cfg, runner=racing)
        self.assertTrue(created, report)
        self.assertTrue(self._volume_exists(volume))
        self.assertFalse(self._volume_exists(other))
        self.assertEqual(report["failures"], [])

    def test_short_reuse_between_sweeps_restarts_retention(self):
        volume = self._leave_volume()
        cfg = self._config(minutes=60)
        # The event query overlaps the previous sweep by up to two seconds.
        time.sleep(2.1)
        self._cleanup(cfg)
        path = self.state / "inventory.json"

        def since():
            record = json.loads(path.read_text())["resources"][f"volume:{volume}"]
            return record["details"]["unreferenced_since"]

        data = json.loads(path.read_text())
        old = iso(utcnow() - timedelta(minutes=59))
        data["resources"][f"volume:{volume}"]["details"]["unreferenced_since"] = old
        data["resources"][f"volume:{volume}"]["first_seen_at"] = old
        path.write_text(json.dumps(data))
        self._cleanup(cfg)
        self.assertEqual(since(), old)
        self._docker(
            "run", "--rm", "--network", "none", "-v", f"{volume}:/x", REDIS, "true"
        )
        self._cleanup(cfg)
        self.assertNotEqual(since(), old)
        self.assertTrue(self._volume_exists(volume))

    def test_shared_host_keeps_orphaned_volumes(self):
        volume = self._leave_volume()
        cfg = self._config(stages=(), host_mode="shared")
        self._cleanup(cfg, disk_percent=96)
        self._cleanup(cfg, disk_percent=96)
        self.assertTrue(self._volume_exists(volume))

    def _build(self, name, command, *, background=False):
        context = self.tmp / f"context-{name}"
        context.mkdir()
        (context / "Dockerfile").write_text(
            f"FROM {REDIS}\nRUN {command}\n", encoding="utf-8"
        )
        args = [DOCKER, "build", "--network", "none", "-t", name, str(context)]
        if not background:
            self._run(args)
            return None
        return subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )

    def _build_cache_bytes(self):
        session = DockerSession(config.load_config())
        session.verify()
        return docker_module.disk_usage(session)["build_cache_bytes"]

    def test_critical_pressure_empties_build_cache_but_not_an_active_build(self):
        # 40 MiB is far below the budget: the case that recovered nothing.
        self._build("big", "head -c 41943040 /dev/urandom > /blob")
        self._docker("image", "rm", "big")
        cfg = self._config(stages=(), capabilities={"buildkit": True})
        self.assertGreater(self._build_cache_bytes(), 35 * 10**6)
        self._cleanup(cfg, disk_percent=80)
        self.assertGreater(self._build_cache_bytes(), 35 * 10**6)

        started = self.tmp / "context-live"
        live = self._build(
            "live",
            "head -c 1048576 /dev/urandom > /a && sleep 12 && sha256sum /a",
            background=True,
        )
        self.addCleanup(live.kill)
        self.assertTrue(started.is_dir())
        time.sleep(4)
        self.assertIsNone(live.poll())
        before = self._allocated_bytes("docker-data", "containerd-data")
        report = self._cleanup(cfg, disk_percent=96)
        action = next(
            row for row in report["executed"] if row["stage"] == "docker-build-cache"
        )
        self.assertEqual(
            [row["budget_mib"] for row in action["passes"]], [2048, 1024, 512, 0]
        )
        freed = before - self._allocated_bytes("docker-data", "containerd-data")
        output, _ = live.communicate(timeout=120)
        self.assertEqual(live.returncode, 0, output)
        self.assertTrue(self._image_exists("live"))
        self.assertLess(self._build_cache_bytes(), 35 * 10**6)
        self.assertGreater(freed, 30 * 10**6)


if __name__ == "__main__":
    unittest.main()
