"""Tests for run/freeze_manifest.py and the manifest and arm-order parts of run/run_matrix.py.
No agent runs, no cost: run_matrix.py is only started on paths that refuse before building an arm.

Run: python3 -I dev/bench/run/test_manifest.py
"""
import collections
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import freeze_manifest as fm  # noqa: E402
import run_matrix  # noqa: E402

LOOME_SRC = HERE.parent.parent.parent


def git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args], cwd=cwd, check=True,
                   capture_output=True, text=True)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.data = t / "loome-bench"
        for tid in ("alpha-01", "beta-01"):
            d = self.data / "tasks" / tid
            (d / "grade").mkdir(parents=True)
            (d / "task.toml").write_text(f'id = "{tid}"\ncategory = "doc-edit"\nsplit = "screen"\n\n'
                                         '[[graders]]\nscript = "grade/check.py"\n')
            (d / "instruction.md").write_text("do it\n")
            (d / "grade" / "check.py").write_text("print('{}')\n")
        git("init", "-q", cwd=self.data)
        git("add", "-A", cwd=self.data)
        git("commit", "-qm", "tasks", cwd=self.data)
        self.ws = t / "workspace"
        self.ws.mkdir()
        (self.ws / "AGENTS.md").write_text("rules\n")
        git("init", "-q", cwd=self.ws)
        git("add", "-A", cwd=self.ws)
        git("commit", "-qm", "ws", cwd=self.ws)
        self.user_settings = t / "user-claude-settings.json"
        self.user_settings.write_text(json.dumps({"permissions": {"allow": ["Bash(git status *)"], "ask": [], "deny": []}}))
        self.env = {**os.environ, "LOOME_BENCH": str(self.data),
                    "BENCH_USER_CLAUDE_SETTINGS": str(self.user_settings)}
        self.old = os.environ.get("LOOME_BENCH")
        self.old_user_settings = os.environ.get("BENCH_USER_CLAUDE_SETTINGS")
        os.environ["LOOME_BENCH"] = str(self.data)
        os.environ["BENCH_USER_CLAUDE_SETTINGS"] = str(self.user_settings)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("LOOME_BENCH", None)
        else:
            os.environ["LOOME_BENCH"] = self.old
        if self.old_user_settings is None:
            os.environ.pop("BENCH_USER_CLAUDE_SETTINGS", None)
        else:
            os.environ["BENCH_USER_CLAUDE_SETTINGS"] = self.old_user_settings
        self.tmp.cleanup()

    def freeze(self, name="m.json", extra=()):
        out = Path(self.tmp.name) / name
        rc = fm.main(["--tasks", "*", "--k", "5", "--model", "claude-test", "--out", str(out),
                      "--workspace-src", str(self.ws), "--loome-src", str(LOOME_SRC), *extra])
        self.assertEqual(rc, 0)
        return out

    def tds(self):
        return fm.task_dirs("*")

    def test_manifest_content_and_hash(self):
        m = fm.load_manifest(self.freeze())
        self.assertEqual([t["id"] for t in m["tasks"]], ["alpha-01", "beta-01"])
        self.assertEqual(len(m["manifest_sha256"]), 64)
        self.assertIn("alpha-01/grade/check.py", m["graders"])
        self.assertIn("bench/graders/lib.py", m["graders"])
        self.assertEqual(m["run"]["k"], 5)
        self.assertEqual(m["run"]["arms"], ["workspace", "loome"])
        self.assertEqual(m["analysis"]["category_rule"], "flag")
        self.assertTrue(m["loome_harness"]["commit"])
        self.assertTrue(m["bench"]["tree_sha256"])
        self.assertEqual(len(m["user_permissions"]["sha256"]), 64)
        self.assertEqual(m["user_permissions"]["counts"], {"allow": 1, "ask": 0, "deny": 0})
        self.assertNotIn("Bash(git status *)", json.dumps(m["user_permissions"]))
        self.assertTrue(m["exclusions"] and m["retries"] and m["decision"])
        # Same inputs, same hash (the timestamp aside).
        m2 = fm.load_manifest(self.freeze("m2.json"))
        strip = lambda x: {k: v for k, v in x.items() if k not in ("created", "manifest_sha256")}
        self.assertEqual(strip(m), strip(m2))
        self.assertEqual(fm.drift(m, self.tds(), LOOME_SRC, self.ws), ([], []))

    def test_manifest_pins_judge(self):
        m = fm.load_manifest(self.freeze())
        self.assertIn("judge_fingerprint", m["run"])
        p = self.run_matrix("--manifest", str(Path(self.tmp.name) / "m.json"), "--judge-model", "different")
        self.assertEqual(p.returncode, 2)
        self.assertIn("judge", p.stderr)
        self.assertFalse((Path(self.tmp.name) / "arms").exists())

    def test_refuses_overwrite_and_edited_manifest(self):
        out = self.freeze()
        self.assertEqual(fm.main(["--tasks", "*", "--k", "5", "--model", "x", "--out", str(out), "--workspace-src", str(self.ws)]), 2)
        m = json.loads(out.read_text())
        m["run"]["k"] = 3
        out.write_text(json.dumps(m))
        with self.assertRaises(ValueError):
            fm.load_manifest(out)

    def test_drift(self):
        m = fm.load_manifest(self.freeze())
        (self.data / "tasks" / "beta-01" / "grade" / "check.py").write_text("print('{\"pass\": true}')\n")
        stop, _ = fm.drift(m, self.tds(), LOOME_SRC, self.ws)
        self.assertTrue(any("beta-01" in s and s.startswith("tasks") for s in stop), stop)
        self.assertTrue(any("beta-01/grade/check.py" in s for s in stop), stop)
        # A change in arm A's working tree harness is a warning, not a stop.
        m = fm.load_manifest(self.freeze("m3.json"))
        (self.ws / "AGENTS.md").write_text("new rules\n")
        git("commit", "-qam", "ws2", cwd=self.ws)
        stop, warn = fm.drift(m, self.tds(), LOOME_SRC, self.ws)
        self.assertEqual(stop, [])
        self.assertTrue(any(w.startswith("workspace_harness") for w in warn), warn)
        # Changing user permission rules triggers a stop drift.
        self.user_settings.write_text(json.dumps({"permissions": {"allow": ["Bash(git diff *)"], "ask": [], "deny": []}}))
        stop, _ = fm.drift(m, self.tds(), LOOME_SRC, self.ws)
        self.assertTrue(any(s.startswith("user_permissions") for s in stop), stop)

    def test_uncommitted_harness_edit_is_drift(self):
        src = Path(self.tmp.name) / "loome"
        (src / "core").mkdir(parents=True)
        (src / "dev").mkdir()
        (src / "core/x").write_text("a")
        git("init", "-q", cwd=src)
        git("add", "-A", cwd=src)
        git("commit", "-qm", "x", cwd=src)
        m = fm.build_manifest(self.tds(), 5, "m", "claude", ["workspace", "loome"], 0, "block", src, self.ws)
        (src / "dev/y").write_text("bench only")
        self.assertEqual(fm.drift(m, self.tds(), src, self.ws), ([], []))
        (src / "core/x").write_text("changed")
        self.assertTrue(any(s.startswith("loome_harness") for s in fm.drift(m, self.tds(), src, self.ws)[0]))
        (src / "core/x").write_text("a")
        (src / "core/new").write_text("untracked")
        self.assertTrue(fm.drift(m, self.tds(), src, self.ws)[0])
        (src / "core/new").unlink()
        (self.ws / "AGENTS.md").write_text("uncommitted\n")
        stop, warn = fm.drift(m, self.tds(), src, self.ws)
        self.assertEqual(stop, [])
        self.assertTrue(any(w.startswith("workspace_harness") for w in warn), warn)

    def run_matrix(self, *args):
        return subprocess.run([sys.executable, str(HERE / "run_matrix.py"), *args, "--out", str(Path(self.tmp.name) / "out"),
                               "--workspace-src", str(self.ws), "--arms-root", str(Path(self.tmp.name) / "arms")],
                              capture_output=True, text=True, env=self.env, timeout=120)

    def test_run_matrix_refuses_drift_and_mismatch(self):
        out = self.freeze()
        p = self.run_matrix("--manifest", str(out), "--k", "3")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("differ from the manifest", p.stderr)
        (self.data / "tasks" / "alpha-01" / "instruction.md").write_text("do something else\n")
        p = self.run_matrix("--manifest", str(out))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("refusing to run", p.stderr)
        self.assertIn("alpha-01", p.stderr)
        self.assertFalse((Path(self.tmp.name) / "arms").exists(), "no arm may be built")
        p = self.run_matrix("--manifest", str(out), "--tasks", "alpha-*")
        self.assertEqual(p.returncode, 2)
        self.assertIn("task set differs", p.stderr)


class ArmOrderTests(unittest.TestCase):
    def test_deterministic_and_balanced(self):
        arms = ["workspace", "loome"]
        self.assertEqual(run_matrix.arm_order(arms, 7, "t1", 1), run_matrix.arm_order(arms, 7, "t1", 1))
        firsts = collections.Counter(run_matrix.arm_order(arms, 7, f"t{i}", k)[0] for i in range(24) for k in range(1, 6))
        self.assertEqual(set(firsts), set(arms))
        self.assertGreater(min(firsts.values()), 40)  # 120 cells, about 60 each
        for i in range(24):
            self.assertEqual(sorted(run_matrix.arm_order(arms, 7, f"t{i}", 1)), sorted(arms))
        self.assertNotEqual([run_matrix.arm_order(arms, 1, f"t{i}", 1) for i in range(24)],
                            [run_matrix.arm_order(arms, 2, f"t{i}", 1) for i in range(24)])
        self.assertEqual(run_matrix.arm_order(["loome"], 7, "t1", 1), ["loome"])

    def test_file_sha256(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "g.py"
            f.write_text("x")
            self.assertEqual(run_matrix.file_sha256(f), "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881")
            self.assertIsNone(run_matrix.file_sha256(Path(t) / "missing.py"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
