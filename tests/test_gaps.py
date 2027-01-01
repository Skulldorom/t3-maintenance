"""Registry proofs, other package managers, resuming, tools and host limits."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from test_maintenance import BaseCase, proc
from test_workspaces import WorkspaceCase, add_distribution

import installer
from t3maintenance import (
    caches,
    config,
    content,
    duplicates,
    engine,
    host,
    images,
    resources,
    workspaces,
)
from t3maintenance.util import MaintenanceError, iso, load_json, utcnow

SHIM = (
    # Written by pnpm 9.
    "#!/bin/sh\n"
    'basedir=$(dirname "$(echo "$0" | sed -e \'s,\\\\,/,g\')")\n'
    "\n"
    "case `uname` in\n"
    '    *CYGWIN*) basedir=`cygpath -w "$basedir"`;;\n'
    "esac\n"
    "\n"
    'if [ -z "$NODE_PATH" ]; then\n'
    '  export NODE_PATH="/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/semver@7.8.6/node_modules/semver/bin/node_modules:/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/semver@7.8.6/node_modules/semver/node_modules:/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/semver@7.8.6/node_modules:/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/node_modules"\n'
    "else\n"
    '  export NODE_PATH="/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/semver@7.8.6/node_modules/semver/bin/node_modules:/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/semver@7.8.6/node_modules/semver/node_modules:/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/semver@7.8.6/node_modules:/root/t3-maintenance-private/e2e/old9.15.0/node_modules/.pnpm/node_modules:$NODE_PATH"\n'
    "fi\n"
    'if [ -x "$basedir/node" ]; then\n'
    '  exec "$basedir/node"  "$basedir/../semver/bin/semver.js" "$@"\n'
    "else\n"
    '  exec node  "$basedir/../semver/bin/semver.js" "$@"\n'
    "fi\n"
)


class Registry:
    """What the public registry would serve."""

    def __init__(self):
        self.files = {}
        self.requests = []

    def publish(self, name, version, files):
        files = {
            "package.json": json.dumps({"name": name, "version": version}),
            **files,
        }
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as archive:
            for path, text in files.items():
                member = tarfile.TarInfo("package/" + path)
                member.size = len(text.encode())
                archive.addfile(member, io.BytesIO(text.encode()))
        short = name.rpartition("/")[2]
        url = f"{content.REGISTRY}{name}/-/{short}-{version}.tgz"
        self.files[url] = data.getvalue()
        return files

    def fetch(self, url, handle, _limit):
        self.requests.append(url)
        if url not in self.files:
            raise content.Unproven(f"{url} is not published")
        handle.write(self.files[url])


def write(folder, files):
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


class ProofCase(WorkspaceCase):
    lock = "package-lock.json"
    marker = ".package-lock.json"

    def setUp(self):
        super().setUp()
        self.cfg["workspaces"]["compare_with_registry"] = True
        self.registry = Registry()
        patcher = mock.patch.object(content, "download", self.registry.fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = self.checkout(self.root / "repo" / "task")
        self.modules = self.path / "node_modules"
        shutil.rmtree(self.modules)
        self.thread("a", self.path)

    def put(self, name, version="1.0.0", files=None, where=None):
        published = self.registry.publish(name, version, files or {"index.js": name})
        write(where or self.modules / name, published)

    def record(self, *names, **rows):
        """What npm notes about its own installation."""
        rows = {
            **{name: {"resolved": content.REGISTRY + name} for name in names},
            **rows,
        }
        (self.modules / ".package-lock.json").write_text(
            json.dumps({"packages": {f"node_modules/{k}": v for k, v in rows.items()}})
        )

    def check(self):
        return content.check(
            self.modules, self.path / "package-lock.json", self.registry.fetch
        )

    def use_lock(self, name, marker, text):
        self.git(self.path, "rm", "-qf", "package-lock.json")
        (self.path / name).write_text(text)
        self.git(self.path, "add", name)
        self.git(self.path, "commit", "-qm", "lock")
        self.modules.mkdir(exist_ok=True)
        (self.modules / marker).write_text("")


class ContentProofTests(ProofCase):
    """Nothing but published files may pass, whatever wrote the tree."""

    def setUp(self):
        super().setUp()
        self.put("dep")
        self.put("@scope/tool", "2.0.0", {"lib/a.js": "a"})
        # Another version than the lockfile names, as after a later install.
        self.record("@scope/tool", dep={"version": "9", "resolved": content.REGISTRY})

    def test_changed_installation_is_removed_once_every_file_is_published(self):
        preview = self.sweep(apply=False)
        self.assertEqual(preview["eligible"], [])
        self.assertEqual(self.registry.requests, [])
        reason = preview["protected"][0]["reason"]
        self.assertTrue(reason.endswith(workspaces.UNCHECKED), reason)
        self.sweep()
        self.assertFalse(self.modules.exists())
        self.assertTrue((self.path / "app.js").exists())
        self.assertEqual(len(self.registry.requests), 2)

    def test_local_work_of_every_kind_is_kept(self):
        outside = self.tmp / "original"
        outside.mkdir()
        cases = {
            "patched file": lambda: (self.modules / "dep/index.js").write_text("fix"),
            "added file": lambda: (self.modules / "dep/notes.md").write_text("mine"),
            "nested work": lambda: write(
                self.modules / "dep/node_modules/mine", {"work.js": "only copy"}
            ),
            "loose file": lambda: (self.modules / "todo.txt").write_text("mine"),
            "own package": lambda: write(
                self.modules / "mine",
                {"package.json": '{"name": "mine", "version": "1.0.0"}'},
            ),
            "scope file": lambda: (self.modules / "@scope/x.js").write_text("mine"),
            "command": lambda: write(self.modules / ".bin", {"run": "#!/bin/sh\nmy"}),
            "edited shim": lambda: write(
                self.modules / ".bin", {"run": SHIM + "echo mine\n"}
            ),
            "edited shim header": lambda: write(
                self.modules / ".bin", {"run": SHIM.replace("esac", "esac; mine")}
            ),
            "hidden folder": lambda: write(self.modules / ".work", {"a": "mine"}),
            "link": lambda: (self.modules / "linked").symlink_to(outside),
            "credential in a cache": lambda: write(
                self.modules / ".vite", {".env": "TOKEN=x"}
            ),
            "credential in a nested cache": lambda: write(
                self.modules / "dep/node_modules/.cache", {".env": "TOKEN=x"}
            ),
            "folder named like a cache": lambda: write(
                self.modules / ".bin-mine", {"deploy.sh": "mine"}
            ),
            "link to a folder in a package": lambda: (
                self.modules / "dep/lib"
            ).symlink_to(outside),
        }
        original = self.tmp / "copy"
        shutil.copytree(self.modules, original, symlinks=True)
        for name, change in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.modules)
                shutil.copytree(original, self.modules, symlinks=True)
                change()
                report = self.sweep()
                self.assertTrue(self.modules.exists(), report)
                self.assertEqual(report["removed"], [])
                # The answer is remembered; nothing is downloaded again.
                count = len(self.registry.requests)
                self.assertEqual(self.sweep()["removed"], [])
                self.assertEqual(len(self.registry.requests), count)

    def test_a_change_after_the_proof_invalidates_it(self):
        self.assertIsNone(self.check())
        edited = self.modules / "dep/index.js"
        info = edited.stat()
        edited.write_text("fix")
        os.utime(edited, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(content.recorded(self.modules), (False, None))
        self.sweep()
        self.assertEqual(edited.read_text(), "fix")

    def test_a_proof_survives_the_eviction_rename(self):
        self.check()
        moved = self.path / "elsewhere"
        self.modules.rename(moved)
        self.assertEqual(content.recorded(moved), (True, None))

    def test_a_change_during_the_comparison_is_not_recorded(self):
        def fetch(url, handle, limit):
            (self.modules / "dep/index.js").write_text("fix")
            self.registry.fetch(url, handle, limit)

        with self.assertRaises(MaintenanceError):
            content.check(self.modules, self.path / "package-lock.json", fetch)
        self.assertEqual(content.recorded(self.modules)[0], False)

    def test_offline_keeps_the_tree_without_an_alert(self):
        with mock.patch.object(content, "download", side_effect=OSError("offline")):
            report = self.sweep()
        self.assertTrue(self.modules.exists())
        self.assertEqual(report["errors"], [])
        self.assertIn("offline", report["deferred"][0])
        # Other trees get their turn before this one is tried again.
        self.sweep()
        self.assertTrue(self.modules.exists())
        content.atomic_write_json(content.attempts_path(), {str(self.modules): 1})
        self.sweep()
        self.assertFalse(self.modules.exists())

    def test_nothing_is_sent_unless_it_is_turned_on(self):
        self.assertFalse(
            config.DEFAULT_CONFIG["workspaces"]["compare_with_registry"]
            or config.DEFAULT_CONFIG["workspaces"]["restore_on_resume"]
        )
        self.cfg["workspaces"]["compare_with_registry"] = False
        self.sweep()
        self.assertTrue(self.modules.exists())
        self.assertEqual(self.registry.requests, [])

    def test_a_cache_with_its_own_name_needs_evidence(self):
        index = {"optimized": {"a": {"file": "a.js"}}, "chunks": {}}
        vite = self.modules / ".vite-mine"
        write(
            vite / "deps",
            {"_metadata.json": json.dumps(index), "a.js": "x", "a.js.map": "x"},
        )
        index.update(hash="1", browserHash="2")
        (vite / "deps/_metadata.json").write_text(json.dumps(index))
        vitest = self.modules / ".vitest-cache"
        tag = "Signature: 8a477f597d28d172789f06886806bc55\n"
        write(vitest, {"CACHEDIR.TAG": tag, "a" * 40: "x", "_metadata.json": "{}"})
        self.assertIsNone(self.check())
        for path in (vite / "deps/mine.js", vite / "notes.md", vitest / "notes.md"):
            with self.subTest(path.name):
                path.write_text("work")
                self.assertIn(path.relative_to(self.modules).parts[0], self.check())
                path.unlink()
        # uv puts this tag in every environment. It says nothing about the rest.
        for name in (".venv", ".work"):
            write(self.modules / name, {"CACHEDIR.TAG": tag, "app.py": "work"})
            self.assertIn(name, self.check())
            shutil.rmtree(self.modules / name)
        (vitest / "CACHEDIR.TAG").unlink()
        (vitest / "CACHEDIR.TAG").symlink_to("_metadata.json")
        self.assertIn(".vitest-cache", self.check())

    def test_damaged_files_stop_neither_the_comparison_nor_other_trees(self):
        for path in (content.proofs_path(), content.attempts_path()):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[broken")
        other = self.checkout(self.root / "repo" / "other")
        self.thread("b", other)
        deep = "[" * 200000
        for text in ('{"packages": []}', deep):
            (self.modules / ".package-lock.json").write_text(text)
            report = self.sweep()
            self.assertTrue(self.modules.exists(), report)
        self.assertFalse((other / "node_modules").exists())

    def test_private_names_are_never_sent(self):
        lock = self.path / "package-lock.json"
        original = lock.read_text()
        npmrc = self.path.parent / ".npmrc"
        cases = {
            "scoped registry": lambda: npmrc.write_text(
                "@scope:registry=https://npm.example.com/\n"
            ),
            "private lock entry": lambda: lock.write_text(
                '{"resolved": "https://npm.example.com/dep/-/dep-1.0.0.tgz"}'
            ),
            "private record": lambda: self.record(
                "@scope/tool", dep={"resolved": "https://npm.example.com/dep"}
            ),
            "private tarball": lambda: lock.write_text(
                "  dep@1.0.0:\n    resolution: {integrity: x, tarball: "
                "https://npm.pkg.github.com/download/dep/1.0.0/abc}"
            ),
            "git package": lambda: self.record(
                "@scope/tool", dep={"resolved": "git+ssh://git@example.com/dep"}
            ),
            "unrecorded package": lambda: self.record("@scope/tool"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                change()
                self.assertIsNotNone(self.check())
                self.assertEqual(self.registry.requests, [])
                content.proofs_path().unlink()
                npmrc.unlink(missing_ok=True)
                lock.write_text(original)
                self.record("dep", "@scope/tool")
        with mock.patch.dict(os.environ, {"NPM_CONFIG_REGISTRY": "https://x.example"}):
            self.assertIn("environment", self.check())
        content.proofs_path().unlink()
        npmrc.write_text("registry = https://registry.npmjs.org/\nfund=false\n")
        self.assertIsNone(self.check())

    def test_each_tree_gets_a_turn(self):
        trees = [Path(f"/{name}") for name in "abc"]
        seen = []
        for _ in range(3):
            for tree in content.next_trees(trees, 1):
                content.note_attempt(tree)
                seen.append(tree)
        self.assertEqual(sorted(seen), trees)
        self.assertEqual(content.next_trees(trees, 1), [])

    def test_hostile_archives_are_refused(self):
        def archive(build):
            data = io.BytesIO()
            with tarfile.open(
                fileobj=data, mode="w:gz", format=tarfile.PAX_FORMAT
            ) as f:
                build(f)
            return data.getvalue()

        def many(file):
            for number in range(30):
                file.addfile(tarfile.TarInfo(f"package/{number}"))

        def header(file):
            member = tarfile.TarInfo("package/x")
            member.pax_headers = {"comment": "x" * (content.HEADER_LIMIT + 1)}
            file.addfile(member)

        for build, reason in ((many, "too many files"), (header, "oversized header")):
            with self.subTest(reason), mock.patch.object(content, "MEMBER_LIMIT", 20):
                with self.assertRaisesRegex(content.Unproven, reason):
                    content._published(
                        ("dep", "1.0.0"),
                        lambda _u, handle, _l, b=build: handle.write(archive(b)),
                    )

    def test_a_busy_host_postpones_the_comparison(self):
        with mock.patch.object(resources, "shortage", return_value="busy"):
            report = self.sweep()
        self.assertTrue(self.modules.exists())
        self.assertEqual(self.registry.requests, [])
        self.assertIn("busy", report["deferred"][0])

    def test_unsettled_work_is_never_downloaded_or_removed(self):
        self.resume("a")
        self.sweep()
        self.assertTrue(self.modules.exists())
        self.assertEqual(self.registry.requests, [])

    def test_install_script_may_copy_a_published_binary(self):
        self.put("tool", files={"bin/tool": "placeholder"})
        self.put("tool-linux", files={"bin/tool": "real program"})
        self.record("dep", "@scope/tool", "tool", "tool-linux")
        (self.modules / "tool/bin/tool").write_text("real program")
        # Bytes of an unrelated package are somebody's change.
        self.assertIn("tool/bin/tool", self.check())
        published = self.registry.publish(
            "tool",
            "1.0.0",
            {
                "bin/tool": "placeholder",
                "package.json": json.dumps(
                    {
                        "name": "tool",
                        "version": "1.0.0",
                        "optionalDependencies": {"tool-linux": "1.0.0"},
                    }
                ),
            },
        )
        write(self.modules / "tool", {"package.json": published["package.json"]})
        self.assertIsNone(self.check())

    def test_requests_go_only_to_the_public_registry(self):
        (self.modules / "dep/package.json").write_text(
            '{"name": "../../evil", "version": "1.0.0"}'
        )
        problem = self.check()
        self.assertIn("no usable name", problem)
        with self.assertRaises(content.Unproven):
            # The function itself, not the stand-in these tests install.
            REAL_DOWNLOAD("https://example.invalid/x", io.BytesIO(), 10)


REAL_DOWNLOAD = content.download


class OtherManagerTests(ProofCase):
    def pnpm_tree(self):
        self.use_lock("pnpm-lock.yaml", ".modules.yaml", "  a@1.0.0:\n  b@1.0.0:\n")
        store = self.modules / ".pnpm"
        self.put("a", files={"cli.js": "a"}, where=store / "a@1.0.0/node_modules/a")
        self.put("b", files={"index.js": "b"}, where=store / "b@1.0.0/node_modules/b")
        (store / "a@1.0.0/node_modules/b").symlink_to("../../b@1.0.0/node_modules/b")
        (store / "node_modules").mkdir()
        (store / "node_modules/b").symlink_to("../b@1.0.0/node_modules/b")
        (store / "lock.yaml").write_text("x")
        (self.modules / "a").symlink_to(".pnpm/a@1.0.0/node_modules/a")
        write(self.modules / ".bin", {"a": SHIM})

    def test_pnpm_tree_is_verified_and_removed(self):
        self.pnpm_tree()
        report = self.sweep()
        self.assertFalse(self.modules.exists(), report)
        plan = workspaces.restore(self.path, self.run_command, apply=False)
        self.assertEqual(
            plan["dependencies"][0]["commands"],
            [["pnpm", "install", "--frozen-lockfile"]],
        )

    def test_patched_pnpm_package_is_kept(self):
        self.pnpm_tree()
        (self.modules / "a/cli.js").write_text("fix")
        self.sweep()
        self.assertEqual((self.modules / "a/cli.js").read_text(), "fix")

    def test_pnpm_packages_from_elsewhere_are_kept_and_not_named(self):
        self.pnpm_tree()
        lock = self.path / "pnpm-lock.yaml"
        for text in ("a@git+ssh://git@example.com/a:", "a@file:../a:", "aa@1.0.0:"):
            with self.subTest(text):
                lock.write_text(f"  {text}\n  b@1.0.0:\n")
                problem = content.check(self.modules, lock, self.registry.fetch)
                self.assertIn("not installed from the registry", problem)
                self.assertEqual(self.registry.requests, [])
                content.proofs_path().unlink()
        lock.write_text("  a@1.0.0:\n  b@1.0.0:\n")
        (self.path / "lib").mkdir()
        (self.modules / "lib").symlink_to("../lib")
        problem = content.check(self.modules, lock, self.registry.fetch)
        self.assertIn("linked to a local folder", problem)

    def test_work_beside_a_pnpm_package_is_kept(self):
        self.pnpm_tree()
        (self.modules / ".pnpm/a@1.0.0/notes.md").write_text("mine")
        self.sweep()
        self.assertTrue(self.modules.exists())

    def test_yarn_tree_is_verified_and_removed(self):
        for text, flag in (("# v1", "--frozen-lockfile"), ("__metadata:", "")):
            with self.subTest(flag):
                self.assertEqual(
                    workspaces.install_command(self.write_yarn(text))[-1],
                    flag or "--immutable",
                )
        self.use_lock("yarn.lock", ".yarn-integrity", "dep@^1.0.0:\n")
        self.put("dep")
        self.sweep()
        self.assertFalse(self.modules.exists())

    def write_yarn(self, text):
        lock = self.tmp / "yarn.lock"
        lock.write_text(text)
        return lock

    def test_tree_of_another_manager_than_the_lockfile_is_kept(self):
        self.use_lock("pnpm-lock.yaml", ".package-lock.json", "  dep@1.0.0:\n")
        self.put("dep")
        self.assertKept(self.modules, "no completed pnpm installation")

    def test_tree_nothing_could_reinstall_is_kept(self):
        self.pnpm_tree()
        with mock.patch.object(caches, "resolve_tool", return_value=None):
            self.assertKept(self.modules, "pnpm is not available")


class RequirementsTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.path = self.checkout(self.root / "repo" / "task")
        shutil.rmtree(self.path / "node_modules")
        (self.path / ".gitignore").write_text(".venv\nvenv\n")
        (self.path / "requirements.txt").write_text("thing>=1\n")
        self.git(self.path, "add", ".")
        self.git(self.path, "commit", "-qm", "python")
        self.venv = self.path / "venv"
        self.site = add_distribution(self.venv, "thing", "1.2", {"thing.py": "code"})
        (self.venv / "pyvenv.cfg").write_text("home = /x\nversion_info = 3.14\n")
        self.age(self.path, 100)
        self.thread("a", self.path)

    def test_exact_versions_are_recorded_and_restored(self):
        self.sweep()
        self.assertFalse(self.venv.exists())
        plan = workspaces.restore(self.path, self.run_command, apply=False)
        rows = {row["path"]: row for row in plan["dependencies"]}
        create, install = rows[str(self.venv)]["commands"]
        self.assertEqual(create, ["uv", "venv", str(self.venv), "--python", "3.14"])
        self.assertEqual(install[-2:], ["--no-deps", "thing==1.2"])

    def test_edits_local_builds_and_other_sources_are_kept(self):
        (self.site / "thing.py").write_text("fix")
        self.assertKept(self.venv, "changed after installation")
        (self.site / "thing.py").write_text("code")
        (self.site / "mine.py").write_text("only copy")
        self.assertKept(self.venv, "was not installed by a package")
        (self.site / "mine.py").unlink()
        origin = self.site / "thing-1.2.dist-info/direct_url.json"
        origin.write_text('{"url": "file:///root/fork", "dir_info": {}}')
        self.assertKept(self.venv, "was installed from")
        origin.unlink()
        add_distribution(self.venv, "gpu", "1.0+local", {"gpu.py": "x"})
        self.assertKept(self.venv, "is a local build")

    def test_private_index_is_kept_even_behind_an_include(self):
        for text in ("--index-url https://x", "-r base.txt", "-c limits.txt"):
            with self.subTest(text):
                (self.path / "requirements.txt").write_text(f"{text}\nthing\n")
                self.git(self.path, "commit", "-qam", "index")
                self.age(self.path, 100)
                self.assertKept(self.venv, "options or other files")

    def test_environment_using_system_packages_is_kept(self):
        with (self.venv / "pyvenv.cfg").open("a") as handle:
            handle.write("include-system-site-packages = true\n")
        self.assertKept(self.venv, "system's packages")

    def test_environments_are_not_restored_automatically(self):
        self.sweep()
        self.cfg["workspaces"]["restore_on_resume"] = True
        self.resume("a")
        report = workspaces.resume(self.cfg, self.run_command)
        self.assertIn("own files", report["errors"][0])
        self.assertFalse(self.venv.exists())

    def test_environment_stays_when_its_versions_cannot_be_recorded(self):
        with mock.patch.object(workspaces, "_record", return_value="disk full"):
            report = self.sweep()
        self.assertTrue(self.venv.exists())
        self.assertIn("disk full", report["errors"])

    def test_record_is_dropped_when_the_environment_stays(self):
        def kept(cfg, space, artifacts, runner=None):
            return {item: ("protected", "resumed") for item in artifacts}

        with mock.patch.object(workspaces, "evict", kept):
            self.sweep()
        self.assertEqual(load_json(workspaces.records_path()), [])


class ResumeTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.cfg["workspaces"]["restore_on_resume"] = True
        self.path = self.checkout(self.root / "repo" / "task")
        self.modules = self.path / "node_modules"
        self.thread("a", self.path)
        self.sweep()
        self.assertFalse(self.modules.exists())
        self.installs = []

    def npm(self, args, timeout=60, env=None, cwd=None):
        if args[0] != "npm":
            return self.run_command(args, timeout, env, cwd)
        self.installs.append(cwd)
        super().install(Path(cwd))
        return proc(args, 0)

    def test_dependencies_return_when_the_task_continues(self):
        self.assertEqual(workspaces.resume(self.cfg, self.npm)["restored"], [])
        self.assertEqual(self.installs, [])
        self.resume("a")
        report = workspaces.resume(self.cfg, self.npm)
        self.assertEqual(report["restored"], [str(self.modules)])
        self.assertTrue((self.modules / "dep/index.js").exists())
        # Built aside, so an agent never sees half an installation.
        self.assertNotIn(str(self.path), self.installs[0])
        workspaces.resume(self.cfg, self.npm)
        self.assertEqual(len(self.installs), 1)

    def test_an_installation_by_the_agent_wins(self):
        self.resume("a")

        def racing(args, timeout=60, env=None, cwd=None):
            result = self.npm(args, timeout, env, cwd)
            write(self.modules, {"agent.txt": "the agent's own"})
            return result

        workspaces.resume(self.cfg, racing)
        self.assertEqual(os.listdir(self.modules), ["agent.txt"])

    def test_failure_is_reported_once_and_restore_still_works(self):
        self.resume("a")

        def broken(args, timeout=60, env=None, cwd=None):
            return proc(args, 1, "", "no network")

        self.assertIn("no network", workspaces.resume(self.cfg, broken)["errors"][0])
        self.assertEqual(workspaces.resume(self.cfg, broken)["errors"], [])
        report = workspaces.restore(self.path, self.npm, apply=True)
        self.assertTrue(report["ok"], report)

    def test_a_killed_run_is_not_repeated_and_a_stopped_one_is(self):
        self.resume("a")

        def killed(args, timeout=60, env=None, cwd=None):
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            workspaces.resume(self.cfg, killed)
        self.assertEqual(workspaces.resume(self.cfg, self.npm)["restored"], [])
        self.assertEqual(self.installs, [])
        rows = load_json(workspaces.records_path())
        rows[0].pop("gave_up")
        content.atomic_write_json(workspaces.records_path(), rows)
        self.addCleanup(setattr, resources, "_stopping", False)

        def stopped(args, timeout=60, env=None, cwd=None):
            resources._stopping = True
            return proc(args, 143)

        report = workspaces.resume(self.cfg, stopped)
        self.assertEqual(report["errors"], [])
        resources._stopping = False
        report = workspaces.resume(self.cfg, self.npm)
        self.assertEqual(report["restored"], [str(self.modules)])

    def test_packages_with_install_scripts_are_left_to_the_agent(self):
        lock = self.path / "package-lock.json"
        value = json.loads(lock.read_text())
        value["packages"]["node_modules/dep"]["hasInstallScript"] = True
        lock.write_text(json.dumps(value))
        self.resume("a")
        self.assertIn("own files", workspaces.resume(self.cfg, self.npm)["errors"][0])
        self.assertEqual(self.installs, [])

    def test_projects_with_their_own_install_steps_are_left_to_the_agent(self):
        (self.path / "package.json").write_text('{"scripts": {"postinstall": "x"}}')
        self.resume("a")
        report = workspaces.resume(self.cfg, self.npm)
        self.assertIn("own files", report["errors"][0])
        self.assertEqual(self.installs, [])

    def test_short_memory_delays_it_and_the_setting_turns_it_off(self):
        self.resume("a")
        with mock.patch.object(resources, "shortage", return_value="low memory"):
            self.assertIn(
                "low memory", workspaces.resume(self.cfg, self.npm)["deferred"][0]
            )
        self.cfg["workspaces"]["restore_on_resume"] = False
        workspaces.resume(self.cfg, self.npm)
        self.assertEqual(self.installs, [])


class DuplicateToolTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.npm = self.tmp / "npm"
        self.package = self.npm / "@opencode" / "cli"
        self.names = [
            f"@opencode/cli-linux-x64{end}"
            for end in ("", "-musl", "-baseline", "-baseline-musl")
        ]
        write(
            self.package,
            {
                "package.json": json.dumps(
                    {
                        "name": "@opencode/cli",
                        "version": "2.6.6",
                        "bin": {"opencode": "./bin/opencode.exe"},
                        "optionalDependencies": dict.fromkeys(self.names, "2.6.6"),
                    }
                )
            },
        )
        for name in self.names:
            write(
                self.package / "node_modules" / name,
                {"package.json": json.dumps({"name": name}), "bin/opencode": name},
            )
        (self.package / "bin").mkdir()
        self.started = self.package / "bin/opencode.exe"
        os.link(self.build(0) / "bin/opencode", self.started)
        for target, name, value in (
            (duplicates, "_npm_root", lambda runner: self.npm),
            (duplicates, "LINK_MINIMUM", 1),
            (caches, "resolve_tool", lambda name: None),
            (host, "package_manager_activity", lambda key: []),
            (host, "path_activity", self.activity),
            (Path, "home", lambda: self.tmp),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.active = []
        self.cfg = self.write_config()

    def build(self, index):
        return self.package / "node_modules" / self.names[index]

    def activity(self, paths, **_options):
        return {"known": True, "error": None, "active": self.active}

    def sweep(self, apply=True):
        return duplicates.sweep(self.cfg, self.runner, apply=apply)

    def test_only_builds_nothing_starts_are_removed(self):
        self.assertEqual(len(self.sweep(apply=False)["eligible"]), 3)
        self.assertTrue(self.build(1).exists())
        report = self.sweep()
        self.assertEqual(len(report["removed"]), 3, report)
        self.assertEqual(
            report["removed"][0]["undo"], "npm install -g @opencode/cli@2.6.6"
        )
        self.assertTrue(self.build(0).exists())
        self.assertEqual(self.started.read_text(), self.names[0])
        self.assertEqual(self.sweep()["removed"], [])

    def test_unclear_installations_are_kept(self):
        cases = {
            "launcher picks at run time": lambda: (
                self.started.unlink(),
                self.started.write_text("launcher"),
            ),
            "different tool": lambda: [
                (self.build(i) / "bin/opencode").rename(self.build(i) / "bin/other")
                for i in (1, 2, 3)
            ],
            "extra files": lambda: [
                (self.build(i) / "data.bin").write_text("x") for i in (1, 2, 3)
            ],
        }
        copy = self.tmp / "copy"
        for name, change in cases.items():
            with self.subTest(name):
                subprocess.run(["cp", "-a", str(self.npm), str(copy)], check=True)
                change()
                self.assertEqual(self.sweep()["removed"], [])
                shutil.rmtree(self.npm)
                copy.rename(self.npm)

    def test_running_or_updating_tools_are_kept(self):
        self.active = [{"pid": 7}]
        self.assertEqual(self.sweep()["removed"], [])
        self.active = []
        with mock.patch.object(
            host, "package_manager_activity", return_value=["npm is active (pid 9)"]
        ):
            report = self.sweep()
        self.assertEqual(report["removed"], [])
        self.assertTrue(self.build(1).exists())

    def grok(self):
        package = self.npm / "@xai-official/grok"
        manifest = json.dumps({"name": "@xai-official/grok", "version": "1.0"})
        write(package, {"package.json": manifest, "bin/grok-native": "program"})
        folder = self.tmp / ".grok/bin"
        write(folder, {"grok-1.0": "program", "backup": "program"})
        paths = package / "bin/grok-native", folder / "grok-1.0", folder / "backup"
        for path in paths:
            path.chmod(0o755)
        return paths

    def test_grok_keeps_one_copy_under_both_names(self):
        native, versioned, backup = self.grok()
        self.sweep()
        self.assertTrue(versioned.samefile(native))
        # Anything else with the same content may be a deliberate copy.
        self.assertFalse(backup.samefile(native))
        self.assertEqual(len(list(versioned.parent.iterdir())), 2)
        # An update replaces one name and leaves the other alone.
        update = self.tmp / "new"
        update.write_text("newer")
        update.replace(native)
        self.assertEqual(versioned.read_text(), "program")

    def test_grok_copies_that_differ_or_are_protected_stay_apart(self):
        native, versioned, _backup = self.grok()
        attributes = {native: ["user.a"], versioned: []}
        with (
            mock.patch.object(
                os, "listxattr", lambda path, **_o: attributes.get(path, [])
            ),
            mock.patch.object(os, "getxattr", lambda *_a, **_o: b"x"),
        ):
            self.sweep()
        self.assertFalse(versioned.samefile(native))
        for key, value in (
            ("protected_paths", [str(versioned.parent)]),
            ("exclusions", {**self.cfg["exclusions"], "paths": [str(native)]}),
        ):
            with self.subTest(key), mock.patch.dict(self.cfg, {key: value}):
                self.sweep()
                self.assertFalse(versioned.samefile(native))
        versioned.write_text("changed")
        self.sweep()
        self.assertEqual(versioned.read_text(), "changed")


class UnusedPythonTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.pythons = self.tmp / "uv" / "python"
        self.uninstalled = []
        for version in ("3.9.1", "3.11.2", "3.12.3", "3.14.4"):
            write(self.folder(version), {"bin/python3": "x"})
        home = self.tmp / "home-data"
        home.mkdir()
        patcher = mock.patch.dict(
            os.environ, {"XDG_DATA_HOME": str(home), "XDG_CACHE_HOME": str(home)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def folder(self, version):
        return self.pythons / f"cpython-{version}-linux-x86_64-gnu"

    def uv(self, args, timeout=60, env=None, cwd=None):
        if args[:3] == ["uv", "python", "list"]:
            rows = [
                {
                    "key": path.name,
                    "path": str(path / "bin/python3"),
                    "version_parts": dict(
                        zip(
                            ("major", "minor", "patch"),
                            map(int, path.name.split("-")[1].split(".")),
                        )
                    ),
                }
                for path in self.pythons.iterdir()
            ]
            return proc(args, 0, json.dumps(rows))
        if args[:3] == ["uv", "python", "uninstall"]:
            self.uninstalled.append(args[3].split("-")[1])
            return proc(args, 0)
        return proc(args, 127)

    def sweep(self, apply=True):
        with mock.patch.object(duplicates, "_npm_root", return_value=None):
            return duplicates.sweep(self.cfg, self.uv, apply=apply)

    def test_pythons_are_listed_with_their_users_and_never_removed(self):
        space = self.root / "repo" / "task"
        write(
            space,
            {
                ".venv/pyvenv.cfg": f"home = {self.folder('3.12.3') / 'bin'}\n",
                "app/.python-version": "3.11\n",
            },
        )
        report = self.sweep()
        self.assertEqual(self.uninstalled, [])
        self.assertEqual(report["removed"] + report["eligible"], [])
        reasons = {
            Path(row["path"]).name.split("-")[1]: row["reason"]
            for row in report["protected"]
        }
        self.assertIn("used by", reasons["3.12.3"])
        self.assertIn("requested by", reasons["3.11.2"])
        self.assertIn("uv python uninstall cpython-3.9.1", reasons["3.9.1"])

    def test_unreadable_state_keeps_everything(self):
        self.database.unlink()
        report = self.sweep()
        self.assertEqual(self.uninstalled, [])
        self.assertTrue(report["errors"])


class ImageTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.sql(
            "CREATE TABLE orchestration_v2_projection_turn_items "
            "(thread_id TEXT, payload_json TEXT)"
        )
        self.removed = []
        self.container_image = "sha256:used"
        self.labels = {}
        self.created = iso(utcnow() - timedelta(hours=100))

    def command(self, thread, text):
        self.sql(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?)",
            thread,
            json.dumps({"type": "command_execution", "input": text}),
        )

    def docker(self, args, timeout=60, env=None, cwd=None):
        rows = {
            "sha256:app": ["app:test"],
            "sha256:used": ["used:1"],
            "sha256:other": ["app:test-2"],
        }
        if args[1:3] == ["image", "ls"]:
            return proc(args, 0, "\n".join(rows))
        if args[1] == "ps":
            return proc(args, 0, "c1")
        if args[1:3] == ["container", "inspect"]:
            return proc(
                args, 0, json.dumps([{"Image": self.container_image, "Name": "/db"}])
            )
        if args[1:3] == ["image", "inspect"]:
            return proc(
                args,
                0,
                json.dumps(
                    [
                        {
                            "Id": key,
                            "RepoTags": tags,
                            "Created": self.created,
                            "Config": {"Labels": self.labels},
                        }
                        for key, tags in rows.items()
                    ]
                ),
            )
        if args[1:3] == ["image", "rm"]:
            self.removed.append(args[3:])
            return proc(args, 0)
        return proc(args, 1)

    def test_images_are_traced_to_tasks_and_retired_only_when_finished(self):
        self.thread("done", None)
        self.command("done", "SECRET=hunter2 docker build -t app:test .")
        self.command("done", "docker images | grep used:1")
        rows = {
            row["tags"][0]: row
            for row in images.report(self.cfg, self.docker)["images"]
        }
        self.assertEqual(rows["app:test"]["named_by"][0]["task_id"], "done")
        self.assertNotIn("hunter2", json.dumps(rows))
        self.assertTrue(rows["app:test"]["retirable"])
        self.assertIn("used by container", rows["used:1"]["reason"])
        # A longer tag is another image.
        self.assertIn("no recorded task", rows["app:test-2"]["reason"])
        images.retire(self.cfg, "app:test", self.docker, apply=False)
        self.assertEqual(self.removed, [])
        images.retire(self.cfg, "app:test", self.docker, apply=True)
        self.assertEqual(self.removed, [["--no-prune", "app:test"]])
        for name in ("used:1", "app:test-2", "missing:1"):
            with self.assertRaises(MaintenanceError):
                images.retire(self.cfg, name, self.docker, apply=True)

    def assertImageKept(self, reason):
        with self.assertRaisesRegex(MaintenanceError, reason):
            images.retire(self.cfg, "app:test", self.docker, apply=True)
        self.assertEqual(self.removed, [])

    def test_configuration_and_labels_protect_images(self):
        self.thread("done", None)
        self.command("done", "docker build . \\\n  --tag=app:test")
        prefix = self.cfg["ownership"]["label_prefix"]
        for label, value in (("role", "keep"), ("disposable", "false"), ("pinned", "")):
            with self.subTest(label):
                self.labels = {f"{prefix}.{label}": value}
                self.assertImageKept("protect")
        self.labels = {}
        with mock.patch.dict(self.cfg["exclusions"], {"images": ["app:*"]}):
            self.assertImageKept("excluded")
        images.retire(self.cfg, "app:test", self.docker, apply=True)

    def test_only_a_build_or_tag_argument_makes_an_author(self):
        self.thread("done", None)
        for text in (
            "docker build -t new . && docker run app:test",
            "docker compose up # app:test",
            "docker tag app:test other:1",
        ):
            self.command("done", text)
        self.assertImageKept("no recorded task")
        self.command("done", "docker tag other:1 app:test")
        images.retire(self.cfg, "app:test", self.docker, apply=True)

    def test_open_tasks_from_the_time_of_the_build_protect_images(self):
        self.thread("done", None)
        self.command("done", "docker build -t app:test .")
        self.thread("open", None, settled=None, created=150)
        self.assertImageKept("was open when")
        self.created = None
        self.assertImageKept("no creation time")
        self.created = "1970-01-01T00:00:00Z"
        self.assertImageKept("older than")

    def test_open_task_that_only_mentions_the_image_protects_it(self):
        self.thread("done", None)
        self.command("done", "docker build -t app:test .")
        self.thread("open", None, settled=None, created=1)
        self.command("open", "docker run app:test")
        self.assertImageKept("task open")

    def test_image_of_an_unfinished_task_is_kept(self):
        self.thread("open", None, settled=None)
        self.command("open", "docker build -t app:test .")
        with self.assertRaises(MaintenanceError):
            images.retire(self.cfg, "app:test", self.docker, apply=True)
        self.assertEqual(self.removed, [])


class ResourceTests(BaseCase):
    def setUp(self):
        super().setUp()
        self.proc_root = self.tmp / "proc"
        self.memory(8192, 6000)
        write(self.proc_root, {"self/mountinfo": ""})
        for target, name, value in (
            (host, "PROC_ROOT", self.proc_root),
            (resources, "CGROUP_ROOT", self.tmp / "cgroup"),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cfg = self.write_config()

    def memory(self, total, available):
        write(
            self.proc_root,
            {
                "meminfo": f"MemTotal: {total * 1024} kB\n"
                f"MemAvailable: {available * 1024} kB\n"
            },
        )

    def test_shortages_postpone_heavy_work(self):
        self.assertIsNone(resources.shortage(self.cfg, disk_path=self.tmp))
        self.memory(8192, 800)
        self.assertIn("800 MiB of memory", resources.shortage(self.cfg))
        self.memory(8192, 6000)
        write(
            self.proc_root,
            {"pressure/io": "some avg10=90.00 avg60=75.50 avg300=1 total=1\n"},
        )
        self.assertIn("io pressure is 76%", resources.shortage(self.cfg))
        (self.proc_root / "meminfo").unlink()
        self.assertIn("could not be read", resources.shortage(self.cfg))

    def test_memory_held_by_tmpfs_is_reported(self):
        write(
            self.proc_root,
            {"self/mountinfo": "1 2 0:30 / /tmp rw - tmpfs tmpfs rw\n"},
        )
        usage = os.statvfs_result((4096, 4096, 4 << 20, 3 << 20, 3 << 20) + (0,) * 5)
        with mock.patch.object(resources.os, "statvfs", return_value=usage):
            state = resources.report(self.cfg)
        self.assertEqual(state["tmpfs_used_bytes"], 4 * 1024**3)
        self.assertTrue(state["tmpfs_high"])
        self.assertEqual(state["tmpfs_larger_than_memory"], ["/tmp"])

    def test_service_and_operator_commands_share_the_limits(self):
        unit = installer._service_units(self.cfg)[0]
        for line in ("MemoryMax=2048M", "OOMPolicy=continue", "CPUQuota=200%"):
            self.assertIn(line, unit.splitlines())
        command = resources.scope_command(self.cfg, ["x"], "/usr/bin/systemd-run")
        self.assertIn("--property=MemoryMax=2048M", command)
        self.assertEqual(command[-2:], ["--", "x"])

    def test_invalid_limits_are_refused(self):
        for limits in (
            {"memory_max_mib": 0},
            {"memory_high_mib": 4096},
            {"tmpfs_alert_percent": 101},
            {"unknown": 1},
        ):
            with self.subTest(limits), self.assertRaises(MaintenanceError):
                config.validate_config({**self.cfg, "safeguards": limits})

    def test_freeing_space_never_waits_for_optional_work(self):
        cfg = self.write_config(
            host_mode="dedicated",
            automatic_cleanup=True,
            lifecycle_dry_run=False,
            automatic_stages={"workspace-artifacts": True},
            workspaces={"compare_with_registry": True, "restore_on_resume": True},
            monitoring={"capacity_policy": True},
        )
        nothing = {"restored": [], "deferred": [], "errors": []}
        for percent, resumed, compared in ((95, 0, False), (80, 1, True)):
            self.runner.set_disk(percent, 8 * 1024 * 1024 if percent < 90 else 1024)
            with (
                self.subTest(percent),
                mock.patch.object(engine.telemetry, "load_state", return_value={}),
                mock.patch.object(workspaces, "resume", return_value=nothing) as resume,
                mock.patch.object(
                    engine, "_run_lifecycle", side_effect=lambda _c, _r, d, _e: ({}, d)
                ) as sweep,
                mock.patch("builtins.print"),
            ):
                engine.monitor(cfg, self.runner)
                self.assertEqual(resume.call_count, resumed)
                used = sweep.call_args.args[0]["workspaces"]
                self.assertEqual(used["compare_with_registry"], compared)

    def test_stop_signal_ends_between_steps(self):
        code = (
            "import os, signal, sys\n"
            "from t3maintenance import resources\n"
            "resources.handle_stop_signals()\n"
            "os.kill(os.getpid(), signal.SIGTERM)\n"
            "print('step finished', flush=True)\n"
            "try:\n    resources.check_stop()\n"
            "except Exception as exc:\n    print(exc)\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            cwd=Path(__file__).parent.parent,
        )
        self.assertIn("step finished", done.stdout)
        self.assertIn("stopped on request", done.stdout)
        self.assertEqual(done.returncode, 0, done.stderr)


class StopDuringSweepTests(WorkspaceCase):
    def test_a_stopped_sweep_keeps_the_remaining_workspaces(self):
        first = self.checkout(self.root / "repo" / "a")
        second = self.checkout(self.root / "repo" / "b")
        self.thread("a", first)
        self.thread("b", second)
        real = workspaces.evict

        def evict(*args):
            result = real(*args)
            resources._stopping = True
            return result

        self.addCleanup(setattr, resources, "_stopping", False)
        with mock.patch.object(workspaces, "evict", evict):
            report = engine.lifecycle_sweep(self.cfg, self.run_command, apply=True)
        self.assertIn("stopped on request", " ".join(report["errors"]))
        left = [path for path in (first, second) if (path / "node_modules").exists()]
        self.assertEqual(len(left), 1)
        resources._stopping = False
        self.sweep()
        self.assertFalse((left[0] / "node_modules").exists())
