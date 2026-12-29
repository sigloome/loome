"""Tests for dev/run_tests.py (parallel worker pool, diff-scoped selection, mapping guard)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "dev" / "run_tests.py"
PROJECT_CONF = REPO / "dev" / "loome-project.json"

sys.path.insert(0, str(REPO / "dev"))
import run_tests  # noqa: E402


class ParallelRunnerTests(unittest.TestCase):
    def make_tree(self, files: dict[str, str], *, git: bool = False) -> Path:
        base = Path(tempfile.mkdtemp(prefix="loome-runtests-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        root = base / "repo"
        (root / "dev/tests").mkdir(parents=True)
        shutil.copy(RUNNER, root / "dev/run_tests.py")
        for rel, content in files.items():
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        if git:
            for cmd in (
                ["git", "init", "-q", "-b", "main"],
                ["git", "config", "user.email", "t@example.invalid"],
                ["git", "config", "user.name", "t"],
                ["git", "add", "-A"],
                ["git", "commit", "-qm", "base"],
            ):
                subprocess.run(cmd, cwd=root, check=True, capture_output=True)
        return root

    def run_runner(self, root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(root / "dev/run_tests.py"), *args],
            cwd=root,
            capture_output=True,
            text=True,
            env=env,
        )

    def test_parallel_passing_and_timings(self):
        root = self.make_tree({
            "dev/tests/test_one.py": (
                "import unittest\n"
                "class T1(unittest.TestCase):\n"
                "    def test_a(self): self.assertEqual(1 + 1, 2)\n"
                "    def test_b(self): print('noisy stdout'); self.assertTrue(True)\n"
            ),
            "dev/tests/test_two.py": (
                "import unittest\n"
                "class T2(unittest.TestCase):\n"
                "    def test_c(self): self.assertTrue(True)\n"
            ),
        })
        r = self.run_runner(root, "--jobs", "2", "--timings")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Ran 3 tests in ", r.stdout)
        self.assertIn("\nOK\n", r.stdout)
        self.assertIn("Slowest 3 tests:", r.stdout)

    def test_failure_error_subtest_and_skip_reporting(self):
        root = self.make_tree({
            "dev/tests/test_mix.py": (
                "import unittest\n"
                "class Mix(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n"
                "    def test_skip(self): self.skipTest('not applicable')\n"
                "    def test_fail(self): self.fail('boom')\n"
                "    def test_err(self): raise RuntimeError('kaboom')\n"
            ),
        })
        r = self.run_runner(root, "--jobs", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Ran 4 tests in ", r.stdout)
        self.assertIn("FAIL: test_fail", r.stdout)
        self.assertIn("boom", r.stdout)
        self.assertIn("ERROR: test_err", r.stdout)
        self.assertIn("kaboom", r.stdout)
        self.assertIn("FAILED (failures=1, errors=1, skipped=1)", r.stdout)

    def test_skip_only_reports_ok_skipped(self):
        root = self.make_tree({
            "dev/tests/test_sk.py": (
                "import unittest\n"
                "class S(unittest.TestCase):\n"
                "    def test_skip(self): self.skipTest('env')\n"
            ),
        })
        r = self.run_runner(root, "--jobs", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Ran 1 test in ", r.stdout)
        self.assertIn("OK (skipped=1)", r.stdout)

    def test_empty_reason_skip_and_setupclass_skip(self):
        root = self.make_tree({
            "dev/tests/test_empty_skip.py": (
                "import unittest\n"
                "class EmptySkip(unittest.TestCase):\n"
                "    def test_empty_reason(self): self.skipTest('')\n"
            ),
        })
        r1 = self.run_runner(root, "--jobs", "2")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertIn("Ran 1 test in ", r1.stdout)
        self.assertIn("OK (skipped=1)", r1.stdout)

        root2 = self.make_tree({
            "dev/tests/test_cls_skip.py": (
                "import unittest\n"
                "class ClsSkip(unittest.TestCase):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        raise unittest.SkipTest('class skipped')\n"
                "    def test_one(self): self.assertTrue(True)\n"
            ),
        })
        r2 = self.run_runner(root2, "--jobs", "2")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("Ran 1 test in ", r2.stdout)
        self.assertIn("OK (skipped=1)", r2.stdout)

    def test_import_error_fails_cleanly(self):
        root = self.make_tree({
            "dev/tests/test_bad.py": "import nonexistent_module_for_run_tests_xyz\n",
        })
        r = self.run_runner(root, "--jobs", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("ERROR:", r.stdout)
        self.assertIn("nonexistent_module_for_run_tests_xyz", r.stdout)
        self.assertIn("FAILED (errors=1)", r.stdout)

    def test_zero_tests_fails(self):
        root = self.make_tree({})
        r = self.run_runner(root, "--jobs", "2")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Ran 0 tests in ", r.stdout)
        self.assertIn("FAILED (no tests ran)", r.stdout)

    def test_worker_crash_reports_error_without_hanging(self):
        root = self.make_tree({
            "dev/tests/test_crash.py": (
                "import os, unittest\n"
                "class C(unittest.TestCase):\n"
                "    def test_1_crash(self): os._exit(42)\n"
                "    def test_2_survive(self): self.assertTrue(True)\n"
            ),
        })
        r = self.run_runner(root, "--jobs", "1")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("Ran 2 tests in ", r.stdout)
        self.assertIn("exited unexpectedly (code 42)", r.stdout)
        self.assertIn("FAILED (errors=1)", r.stdout)


class ChangedSelectionTests(ParallelRunnerTests):
    def make_mapped_repo(self) -> Path:
        conf = {
            "delivery": {
                "tests": {
                    "loome": {
                        "files": ["dev/tests/test_*.py"],
                        "full_triggers": ["dev/check.sh", "dev/run_tests.py", "dev/tests/test_install.py"],
                        "map": [
                            {"from": r"core/store/.*", "to": "dev/tests/test_data_store.py"},
                            {"from": r"core/skills/.*", "to": "dev/tests/test_skills.py"},
                            {"from": r"dev/tests/test_other\.py", "to": "dev/tests/test_data_store.py"},
                        ],
                        "commands": {
                            "files": "python3 -B dev/run_tests.py --files {files}",
                            "full": "sh dev/check.sh --full",
                        },
                        "full_suite": "scheduled",
                        "schedule": "daily",
                    }
                }
            }
        }
        pass_test = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
        return self.make_tree({
            "dev/loome-project.json": json.dumps(conf, indent=2) + "\n",
            "dev/check.sh": "#!/bin/sh\n",
            "core/store/ops.py": "X = 1\n",
            "core/skills/demo/SKILL.md": "# demo\n",
            "misc/unmapped.py": "U = 1\n",
            "dev/tests/test_data_store.py": pass_test,
            "dev/tests/test_skills.py": pass_test,
            "dev/tests/test_doc_budget.py": pass_test,
            "dev/tests/test_install.py": pass_test,
            "dev/tests/test_other.py": pass_test,
        }, git=True)

    def test_targeted_source_change_selects_mapped_and_guardrails(self):
        root = self.make_mapped_repo()
        (root / "core/store/ops.py").write_text("X = 2\n", encoding="utf-8")
        r = self.run_runner(root, "--changed", "main", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("mode: changed", r.stdout)
        self.assertNotIn("escalated to full suite:", r.stdout)
        lines = [line.strip() for line in r.stdout.splitlines() if line.startswith("dev/tests/")]
        self.assertEqual(lines, [
            "dev/tests/test_data_store.py",
            "dev/tests/test_doc_budget.py",
            "dev/tests/test_skills.py",
        ])

    def test_changed_test_file_selects_itself_and_mapped_subclasses(self):
        root = self.make_mapped_repo()
        (root / "dev/tests/test_other.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(1, 1)\n",
            encoding="utf-8",
        )
        r = self.run_runner(root, "--changed", "main", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("mode: changed", r.stdout)
        lines = [line.strip() for line in r.stdout.splitlines() if line.startswith("dev/tests/")]
        self.assertEqual(lines, [
            "dev/tests/test_data_store.py",
            "dev/tests/test_doc_budget.py",
            "dev/tests/test_other.py",
            "dev/tests/test_skills.py",
        ])

    def test_empty_diff_escalates_to_full_suite(self):
        root = self.make_mapped_repo()
        r = self.run_runner(root, "--changed", "main", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("escalated to full suite: no changed files vs main", r.stdout)
        self.assertIn("mode: full", r.stdout)
        self.assertIn("dev/tests/test_other.py", r.stdout)

    def test_rename_emits_old_and_new_paths(self):
        root = self.make_mapped_repo()
        subprocess.run(["git", "mv", "core/store/ops.py", "core/skills/demo/moved.py"],
                       cwd=root, check=True, capture_output=True)
        r = self.run_runner(root, "--changed", "main", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("mode: changed", r.stdout)
        lines = [line.strip() for line in r.stdout.splitlines() if line.startswith("dev/tests/")]
        self.assertEqual(lines, [
            "dev/tests/test_data_store.py",
            "dev/tests/test_doc_budget.py",
            "dev/tests/test_skills.py",
        ])

        # Renaming a full_trigger file still triggers full suite via its old path.
        root2 = self.make_mapped_repo()
        subprocess.run(["git", "mv", "dev/check.sh", "core/skills/demo/check_moved.sh"],
                       cwd=root2, check=True, capture_output=True)
        r2 = self.run_runner(root2, "--changed", "main", "--dry-run")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertIn("escalated to full suite: full_trigger matched (dev/check.sh)", r2.stdout)
        self.assertIn("mode: full", r2.stdout)

    def test_full_trigger_escalates_to_full_suite(self):
        root = self.make_mapped_repo()
        (root / "dev/tests/test_install.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertEqual(2, 2)\n",
            encoding="utf-8",
        )
        r = self.run_runner(root, "--changed", "main", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("escalated to full suite: full_trigger matched", r.stdout)
        self.assertIn("mode: full", r.stdout)
        self.assertIn("dev/tests/test_other.py", r.stdout)

    def test_unmapped_source_escalates_to_full_suite(self):
        root = self.make_mapped_repo()
        (root / "misc/unmapped.py").write_text("U = 2\n", encoding="utf-8")
        r = self.run_runner(root, "--changed", "main", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("escalated to full suite: unmapped changed files (misc/unmapped.py)", r.stdout)
        self.assertIn("mode: full", r.stdout)


class LoomeProjectMappingGuardTests(unittest.TestCase):
    """Guard dev/loome-project.json map rules and schedule policy against drift."""

    def test_map_rules_compile_and_point_to_existing_tests(self):
        """[WI-07f11d35] Guard dev/loome-project.json map rules and batched policy (D-66b2d77d)."""
        conf = json.loads(PROJECT_CONF.read_text(encoding="utf-8"))
        rc = conf["delivery"]["tests"]["loome"]
        self.assertEqual(rc["full_suite"], "batched")
        self.assertEqual(rc["schedule"], "daily")
        self.assertTrue(rc["map"])
        for rule in rc["map"]:
            pat = re.compile(rule["from"])
            refs = [int(n) for n in re.findall(r"\\(\d+)", rule["to"])]
            if refs:
                self.assertLessEqual(max(refs), pat.groups, rule)
            else:
                target = REPO / rule["to"]
                self.assertTrue(target.is_file(), f"mapped test does not exist: {rule['to']}")
                self.assertTrue(run_tests.matches(rule["to"], rc["files"]), rule["to"])

    def test_every_tracked_file_is_mapped_or_triggers_full(self):
        conf = json.loads(PROJECT_CONF.read_text(encoding="utf-8"))
        rc = conf["delivery"]["tests"]["loome"]
        tracked = subprocess.run(
            ["git", "-C", str(REPO), "ls-files", "-z"],
            capture_output=True, text=True, check=True,
        ).stdout.split("\0")
        unmapped = []
        for path in tracked:
            if not path:
                continue
            if run_tests.matches(path, rc["files"]) or run_tests.matches(path, rc.get("full_triggers")):
                continue
            if run_tests.matches(path, rc.get("ignore")):
                continue
            if not any(re.fullmatch(rule["from"], path) for rule in rc["map"]):
                unmapped.append(path)
        self.assertEqual(unmapped, [], f"Tracked files missing from dev/loome-project.json map: {unmapped}")


class DefaultJobsAndNiceTests(unittest.TestCase):
    def test_default_jobs_honors_and_clamps_loome_test_jobs(self):
        """[WI-8958909f][WI-7c878b9a][WI-07f11d35] Explicit LOOME_TEST_JOBS overrides; unset uses min(cpus, 8, max(4, cpus // 2)) without load-dropping below 4."""
        from unittest import mock
        with mock.patch.object(run_tests.os, "cpu_count", return_value=18):
            with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_JOBS": "4"}):
                self.assertEqual(run_tests.default_jobs(), 4)
            with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_JOBS": "99"}):
                self.assertEqual(run_tests.default_jobs(), 18)
            for bad in ("", "0", "-3", "abc"):
                with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_JOBS": bad}):
                    self.assertEqual(run_tests.default_jobs(), 8)
        # Even under high ambient load, unset stays at min(cpus, 8, max(4, cpus // 2)) so full-suite self-apply does not time out.
        with mock.patch.object(run_tests.os, "cpu_count", return_value=8), \
                mock.patch.object(run_tests.os, "getloadavg", return_value=(48.0, 40.0, 30.0)):
            with mock.patch.dict(run_tests.os.environ, {}, clear=False):
                run_tests.os.environ.pop("LOOME_TEST_JOBS", None)
                self.assertEqual(run_tests.default_jobs(), 4)
        with mock.patch.object(run_tests.os, "cpu_count", return_value=1):
            with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_JOBS": ""}):
                self.assertEqual(run_tests.default_jobs(), 1)
        with mock.patch.object(run_tests.os, "cpu_count", return_value=2):
            with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_JOBS": "4"}):
                self.assertEqual(run_tests.default_jobs(), 2)

    def test_worker_lowers_nice_safely(self):
        import os
        if not hasattr(os, "nice"):
            self.skipTest("os.nice unavailable")
        root = ParallelRunnerTests.make_tree(self, {
            "dev/tests/test_nice.py": (
                "import os, unittest\n"
                "class N(unittest.TestCase):\n"
                "    def test_nice(self): self.assertGreaterEqual(os.nice(0), 10)\n"
            ),
        })
        r = ParallelRunnerTests.run_runner(self, root, "--jobs", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_worker_strips_hostile_loome_and_host_home_env(self):
        """[WI-02be2751] Worker subprocesses strip hostile LOOME_*/GIT_*/HOST_HOME overrides."""
        import os
        root = ParallelRunnerTests.make_tree(self, {
            "dev/tests/test_env_clean.py": (
                "import os, unittest\n"
                "class E(unittest.TestCase):\n"
                "    def test_clean(self):\n"
                "        for k in ('LOOME_STATE_ROOT', 'LOOME_DATA_DB', 'LOOME_PROJECT_CONFIG', 'CODEX_HOME', 'GIT_DIR'):\n"
                "            self.assertNotIn(k, os.environ)\n"
                "        self.assertEqual(os.environ.get('LOOME_TEST_JOBS'), '2')\n"
            ),
        })
        env = dict(
            os.environ,
            LOOME_STATE_ROOT="/tmp/hostile-sr",
            LOOME_DATA_DB="/tmp/hostile.db",
            LOOME_PROJECT_CONFIG="/tmp/hostile.json",
            CODEX_HOME="/tmp/hostile-codex",
            GIT_DIR="/tmp/hostile-git",
            LOOME_TEST_JOBS="2",
        )
        r = ParallelRunnerTests.run_runner(self, root, "--jobs", "1", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_parallel_workers_use_distinct_isolated_homes(self):
        """[WI-abed7d02] Each parallel worker subprocess receives its own isolated HOME and LOOME_HOME."""
        import os
        out_dir = Path(tempfile.mkdtemp(prefix="loome-worker-homes-")).resolve()
        self.addCleanup(shutil.rmtree, out_dir, True)
        root = ParallelRunnerTests.make_tree(self, {
            "dev/tests/test_homes.py": (
                "import json, os, pathlib, time, unittest\n"
                f"OUT = pathlib.Path({str(out_dir)!r})\n"
                "class H(unittest.TestCase):\n"
                "    def _record(self, name, other):\n"
                "        (OUT / f'{name}.json').write_text(json.dumps({\n"
                "            'pid': os.getpid(),\n"
                "            'home': os.environ.get('HOME'),\n"
                "            'loome_home': os.environ.get('LOOME_HOME'),\n"
                "        }))\n"
                "        deadline = time.monotonic() + 10.0\n"
                "        while not (OUT / f'{other}.json').exists() and time.monotonic() < deadline:\n"
                "            time.sleep(0.01)\n"
                "    def test_w1(self): self._record('w1', 'w2')\n"
                "    def test_w2(self): self._record('w2', 'w1')\n"
            ),
        })
        env = dict(os.environ)
        caller_home = env.get("HOME", "")
        r = ParallelRunnerTests.run_runner(self, root, "--jobs", "2", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        w1 = json.loads((out_dir / "w1.json").read_text(encoding="utf-8"))
        w2 = json.loads((out_dir / "w2.json").read_text(encoding="utf-8"))
        self.assertNotEqual(w1["home"], caller_home)
        self.assertNotEqual(w2["home"], caller_home)
        self.assertEqual(w1["loome_home"], str(Path(w1["home"]) / ".loome"))
        self.assertEqual(w2["loome_home"], str(Path(w2["home"]) / ".loome"))
        self.assertNotEqual(w1["pid"], w2["pid"])
        self.assertNotEqual(w1["home"], w2["home"])
        self.assertNotEqual(w1["loome_home"], w2["loome_home"])
        self.assertFalse(Path(w1["home"]).exists())
        self.assertFalse(Path(w2["home"]).exists())

    def test_respawned_worker_gets_fresh_home_and_cleans_up(self):
        """[WI-abed7d02] After a worker crashes, its replacement receives a new isolated HOME and both are cleaned up."""
        import os
        out_dir = Path(tempfile.mkdtemp(prefix="loome-worker-respawn-")).resolve()
        self.addCleanup(shutil.rmtree, out_dir, True)
        root = ParallelRunnerTests.make_tree(self, {
            "dev/tests/test_respawn.py": (
                "import json, os, pathlib, unittest\n"
                f"OUT = pathlib.Path({str(out_dir)!r})\n"
                "class R(unittest.TestCase):\n"
                "    def test_a_crash(self):\n"
                "        (OUT / 'first.json').write_text(json.dumps({'home': os.environ.get('HOME')}))\n"
                "        os._exit(7)\n"
                "    def test_b_after(self):\n"
                "        (OUT / 'second.json').write_text(json.dumps({'home': os.environ.get('HOME')}))\n"
            ),
        })
        r = ParallelRunnerTests.run_runner(self, root, "--jobs", "1", env=dict(os.environ))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        first = json.loads((out_dir / "first.json").read_text(encoding="utf-8"))
        second = json.loads((out_dir / "second.json").read_text(encoding="utf-8"))
        self.assertNotEqual(first["home"], second["home"])
        self.assertFalse(Path(first["home"]).exists())
        self.assertFalse(Path(second["home"]).exists())


class TestSlotIntegrationTests(ParallelRunnerTests):
    """[WI-71bd4285] Integration tests for global flock test-slot pool in dev/run_tests.py (D-e9f65958)."""

    def make_slotted_tree(self, files: dict[str, str]) -> Path:
        root = self.make_tree(files)
        wf_dir = root / "core" / "workflow"
        wf_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "core" / "workflow" / "test_tokens.py", wf_dir / "test_tokens.py")
        return root

    def test_slotted_default_jobs_capped_and_env_override_preserved(self):
        from unittest import mock
        with mock.patch.object(run_tests.os, "cpu_count", return_value=18):
            with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_MAX_SLOTS": "2"}, clear=False):
                run_tests.os.environ.pop("LOOME_TEST_JOBS", None)
                self.assertEqual(run_tests.default_jobs(slotted=True), 4)
                self.assertEqual(run_tests.default_jobs(slotted=False), 8)
            with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_MAX_SLOTS": "2", "LOOME_TEST_JOBS": "6"}):
                self.assertEqual(run_tests.default_jobs(slotted=True), 6)
        # On 6-core and 10-core hosts with K=1, slotted default never exceeds unslotted default.
        for cpus, expected in ((6, 4), (10, 5)):
            with mock.patch.object(run_tests.os, "cpu_count", return_value=cpus):
                with mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_MAX_SLOTS": "1"}, clear=False):
                    run_tests.os.environ.pop("LOOME_TEST_JOBS", None)
                    self.assertEqual(run_tests.default_jobs(slotted=True), expected)

    def test_reentrant_main_keeps_slotted_jobs_cap(self):
        """[WI-71bd4285] Reentrant LOOME_TEST_SLOT_HELD=1 run keeps slotted default_jobs cap."""
        from unittest import mock
        seen_jobs: list[int] = []
        root = self.make_slotted_tree({
            "dev/tests/test_one.py": (
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n"
            ),
        })

        def fake_run_parallel(_root, _tests_dir, _ids, jobs, *, slot_held=False, slot_bypassed=False):
            seen_jobs.append(jobs)
            self.assertTrue(slot_held)
            self.assertFalse(slot_bypassed)
            return [{"id": "test_one.T.test_ok", "status": "ok", "tests_run": 1, "duration": 0.0,
                     "skip_reason": "", "failures": [], "errors": [], "unexpected_successes": []}]

        with mock.patch.object(run_tests.os, "cpu_count", return_value=18), \
                mock.patch.dict(run_tests.os.environ, {"LOOME_TEST_SLOT_HELD": "1", "LOOME_TEST_MAX_SLOTS": "2"}, clear=False), \
                mock.patch.object(run_tests, "run_parallel", side_effect=fake_run_parallel):
            run_tests.os.environ.pop("LOOME_TEST_JOBS", None)
            run_tests.os.environ.pop("LOOME_NO_TEST_SLOT", None)
            rc = run_tests.main(["--root", str(root), "--files", "dev/tests/test_one.py"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen_jobs, [4])

    def test_bypassed_run_propagates_no_slot_to_nested_runner(self):
        """[WI-71bd4285] --no-slot propagates LOOME_NO_TEST_SLOT=1 so nested runner does not contend on a full pool."""
        import os
        slot_dir = Path(tempfile.mkdtemp(prefix="loome-bypass-nested-")).resolve()
        self.addCleanup(shutil.rmtree, slot_dir, True)
        root = self.make_slotted_tree({
            "dev/tests/test_inner.py": (
                "import os, unittest\n"
                "class Inner(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(os.environ.get('LOOME_NO_TEST_SLOT'), '1')\n"
            ),
            "dev/tests/test_outer.py": (
                "import os, subprocess, sys, unittest\n"
                "from pathlib import Path\n"
                "class Outer(unittest.TestCase):\n"
                "    def test_nested_bypass(self):\n"
                "        self.assertEqual(os.environ.get('LOOME_NO_TEST_SLOT'), '1')\n"
                "        runner = Path.cwd() / 'dev' / 'run_tests.py'\n"
                "        r = subprocess.run(\n"
                "            [sys.executable, '-B', str(runner), '--files', 'dev/tests/test_inner.py', '--jobs', '1'],\n"
                "            capture_output=True, text=True, timeout=10,\n"
                "        )\n"
                "        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)\n"
                "        self.assertIn('OK', r.stdout)\n"
            ),
        })
        sys.path.insert(0, str(REPO / "core" / "workflow"))
        import test_tokens
        env = dict(
            os.environ,
            LOOME_TEST_SLOT_DIR=str(slot_dir),
            LOOME_TEST_MAX_SLOTS="1",
            LOOME_TEST_SLOT_WAIT_TIMEOUT="0.2",
        )
        env.pop("LOOME_TEST_SLOT_HELD", None)
        env.pop("LOOME_NO_TEST_SLOT", None)
        with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=1, env={}):
            r = self.run_runner(root, "--no-slot", "--files", "dev/tests/test_outer.py", "--jobs", "1", env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("\nOK\n", r.stdout)

    def test_worker_receives_slot_held_and_nested_run_does_not_deadlock(self):
        """[WI-71bd4285] Spike 2: nested dev/run_tests.py inside a worker succeeds even when K=1 is full."""
        import os
        slot_dir = Path(tempfile.mkdtemp(prefix="loome-nested-slot-")).resolve()
        self.addCleanup(shutil.rmtree, slot_dir, True)
        root = self.make_slotted_tree({
            "dev/tests/test_inner.py": (
                "import os, unittest\n"
                "class Inner(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(os.environ.get('LOOME_TEST_SLOT_HELD'), '1')\n"
            ),
            "dev/tests/test_outer.py": (
                "import os, subprocess, sys, unittest\n"
                "from pathlib import Path\n"
                "class Outer(unittest.TestCase):\n"
                "    def test_nested_runner(self):\n"
                "        self.assertEqual(os.environ.get('LOOME_TEST_SLOT_HELD'), '1')\n"
                "        runner = Path.cwd() / 'dev' / 'run_tests.py'\n"
                "        r = subprocess.run(\n"
                "            [sys.executable, '-B', str(runner), '--files', 'dev/tests/test_inner.py', '--jobs', '1'],\n"
                "            capture_output=True, text=True, timeout=10,\n"
                "        )\n"
                "        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)\n"
                "        self.assertIn('OK', r.stdout)\n"
            ),
        })
        env = dict(
            os.environ,
            LOOME_TEST_SLOT_DIR=str(slot_dir),
            LOOME_TEST_MAX_SLOTS="1",
            LOOME_TEST_SLOT_WAIT_TIMEOUT="2.0",
        )
        env.pop("LOOME_TEST_SLOT_HELD", None)
        env.pop("LOOME_NO_TEST_SLOT", None)
        r = self.run_runner(root, "--files", "dev/tests/test_outer.py", "--jobs", "1", env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("Ran 1 test in ", r.stdout)
        self.assertIn("\nOK\n", r.stdout)

    def test_no_slot_flag_and_env_bypass_full_pool(self):
        import os
        slot_dir = Path(tempfile.mkdtemp(prefix="loome-noslot-")).resolve()
        self.addCleanup(shutil.rmtree, slot_dir, True)
        root = self.make_slotted_tree({
            "dev/tests/test_pass.py": (
                "import unittest\n"
                "class P(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n"
            ),
        })
        sys.path.insert(0, str(REPO / "core" / "workflow"))
        import test_tokens
        base_env = dict(
            os.environ,
            LOOME_TEST_SLOT_DIR=str(slot_dir),
            LOOME_TEST_MAX_SLOTS="1",
            LOOME_TEST_SLOT_WAIT_TIMEOUT="0.15",
        )
        base_env.pop("LOOME_TEST_SLOT_HELD", None)
        base_env.pop("LOOME_NO_TEST_SLOT", None)
        with test_tokens.acquire_test_slot(slot_dir=slot_dir, max_slots=1, env={}):
            # Without bypass: times out cleanly with non-zero exit and single wait notice.
            r_wait = self.run_runner(root, "--jobs", "1", env=base_env)
            self.assertEqual(r_wait.returncode, 1, r_wait.stdout + r_wait.stderr)
            self.assertIn("waiting for test slot (1/1 busy", r_wait.stderr)
            self.assertIn("timed out", r_wait.stderr)

            # With --no-slot: bypasses pool and passes.
            r_flag = self.run_runner(root, "--no-slot", "--jobs", "1", env=base_env)
            self.assertEqual(r_flag.returncode, 0, r_flag.stdout + r_flag.stderr)

            # With LOOME_NO_TEST_SLOT=1: bypasses pool and passes.
            env_bypass = dict(base_env, LOOME_NO_TEST_SLOT="1")
            r_env = self.run_runner(root, "--jobs", "1", env=env_bypass)
            self.assertEqual(r_env.returncode, 0, r_env.stdout + r_env.stderr)

    def test_symlink_slot_dir_fails_closed(self):
        import os
        base = Path(tempfile.mkdtemp(prefix="loome-slot-symlink-")).resolve()
        self.addCleanup(shutil.rmtree, base, True)
        real_dir = base / "real"
        real_dir.mkdir()
        link_dir = base / "link"
        link_dir.symlink_to(real_dir)
        root = self.make_slotted_tree({
            "dev/tests/test_pass.py": (
                "import unittest\n"
                "class P(unittest.TestCase):\n"
                "    def test_ok(self): self.assertTrue(True)\n"
            ),
        })
        env = dict(os.environ, LOOME_TEST_SLOT_DIR=str(link_dir), LOOME_TEST_MAX_SLOTS="2")
        env.pop("LOOME_TEST_SLOT_HELD", None)
        env.pop("LOOME_NO_TEST_SLOT", None)
        r = self.run_runner(root, "--jobs", "1", env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("symlink", r.stderr.lower())


if __name__ == "__main__":
    unittest.main()
