"""Tests for probe/oracle.py. No agent runs, no cost.

The synthetic tests build a tiny arm from a temporary source repo with a synthetic arm config whose
"import" step copies a queue folder of the checkout into a store under the fake HOME, the shape of
arm B's `loome data import` of the intake queue. The task's setup.sh adds a queue item after the
build, so an arm whose post-setup step is skipped keeps a stale store: the intake-flow-02 bug.
The integration test repeats that on the real intake-flow-02 and arm B (skipped without the data).

Run: python3 -I dev/bench/probe/test_oracle.py
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import oracle  # noqa: E402

LOOME_SRC = HERE.parent.parent.parent
BENCH_DATA = Path(os.environ.get("LOOME_BENCH", "/Users/dev/code/loome-bench"))
WORKSPACE = Path(os.environ.get("WORKSPACE_SRC", str(Path.home() / "code/workspace")))

IMPORT = ("import os, shutil; s = '{cwd}/queue'; d = '{home}/store'; os.makedirs(d, exist_ok=True); "
          "[shutil.copy(os.path.join(s, f), d) for f in (sorted(os.listdir(s)) if os.path.isdir(s) else [])]")
STATE = "import os; d = '{home}/store'; print(chr(10).join(sorted(os.listdir(d))) if os.path.isdir(d) else '')"

ARM_TOML = f'''
cwd = "root/workspace"

[[steps]]
name = "checkout repos"
run = "builtin:checkout_repos"

[[steps]]
name = "import queue"
run = ["{sys.executable}", "-c", "{IMPORT}"]
rederive = true

[[post_setup]]
name = "import queue (after task setup)"
run = ["{sys.executable}", "-c", "{IMPORT}"]

[oracle]
state = ["{sys.executable}", "-c", "{STATE}"]
'''

# Passes when the reference answer is in the checkout (gold/ref overlay); fails on the untouched base.
GRADER = '''import argparse, json, os
ap = argparse.ArgumentParser(); ap.add_argument("--work"); ap.add_argument("--trial"); ap.add_argument("--task")
a = ap.parse_args()
ok = os.path.isfile(os.path.join(a.work, "workspace", "answer.txt"))
print(json.dumps({"pass": ok, "score": 1.0 if ok else 0.0, "detail": "answer.txt" if ok else "no answer.txt"}))
'''


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


class SyntheticOracle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        src = t / "src" / "workspace"
        src.mkdir(parents=True)
        (src / "README.md").write_text("base\n")
        git("init", "-q", cwd=src)
        git("-c", "user.name=t", "-c", "user.email=t@localhost", "add", "-A", cwd=src)
        git("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-qm", "base", cwd=src)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=src, capture_output=True, text=True).stdout.strip()
        self.src = src
        self.task = t / "tasks" / "queue-01"
        (self.task / "grade").mkdir(parents=True)
        (self.task / "task.toml").write_text(f'id = "queue-01"\ncategory = "intake-flow"\n\n[[repos]]\nid = "workspace"\n'
                                             f'sha = "{sha}"\n\n[[graders]]\nscript = "grade/check.py"\n')
        (self.task / "instruction.md").write_text("x\n")
        (self.task / "grade" / "check.py").write_text(GRADER)
        (self.task / "setup.sh").write_text("set -eu\nmkdir -p queue\necho '{\"id\": \"IN-1\"}' > queue/IN-1.json\n")
        ref = self.task / "gold" / "ref" / "overlay" / "workspace"
        ref.mkdir(parents=True)
        (ref / "answer.txt").write_text("42\n")
        self.arm_toml = t / "synthetic-arm.toml"
        self.arm_toml.write_text(ARM_TOML)
        self.work = t / "work"
        self.work.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def oracle(self, post_setup=True):
        return oracle.Oracle(self.src, LOOME_SRC, arm_configs={"loome": self.arm_toml}, post_setup=post_setup)

    def checks(self, post_setup=True, repeat=1):
        work = Path(tempfile.mkdtemp(dir=self.work))  # one fresh dir per call (builds need empty out dirs)
        rows = self.oracle(post_setup).check(self.task, "loome", work, repeat)
        return {r["check"]: r for r in rows}

    def test_correct_order_passes(self):
        res = self.checks(repeat=2)
        self.assertEqual({k: v["status"] for k, v in res.items()},
                         {"derived_state_fresh": "PASS", "noop_fails": "PASS", "ref_passes": "PASS", "ref_stable": "PASS"},
                         res)

    def test_post_setup_disabled_is_caught(self):
        """The intake-flow-02 bug shape: the arm imported the queue before setup.sh added the item."""
        res = self.checks(post_setup=False)
        self.assertEqual(res["derived_state_fresh"]["status"], "FAIL", res)
        self.assertIn("stale", res["derived_state_fresh"]["detail"])
        # The graders alone do not see it: that is why the check exists.
        self.assertEqual(res["ref_passes"]["status"], "PASS")

    def test_missing_post_setup_step_is_caught(self):
        self.arm_toml.write_text(ARM_TOML.split("[[post_setup]]")[0] + "[oracle]" + ARM_TOML.split("[oracle]")[1])
        self.assertEqual(self.checks()["derived_state_fresh"]["status"], "FAIL")

    def test_noop_that_passes_is_flagged_unless_opted_out(self):
        ws = self.task / "setup.sh"
        ws.write_text(ws.read_text() + "echo 42 > answer.txt\n")  # the base already holds the answer
        self.assertEqual(self.checks()["noop_fails"]["status"], "FAIL")
        (self.task / "gold" / "test.toml").write_text('noop_should_fail = false\nreason = "test"\n')
        res = self.checks()
        self.assertEqual(res["noop_fails"]["status"], "PASS")
        self.assertIn("noop_should_fail = false", res["noop_fails"]["detail"])

    def test_grader_crash_fails_ref(self):
        (self.task / "grade" / "check.py").write_text("raise SystemExit(3)\n")
        res = self.checks()
        self.assertEqual(res["ref_passes"]["status"], "FAIL")
        self.assertEqual(res["noop_fails"]["status"], "FAIL")

    def test_arm_without_state_passes_freshness(self):
        self.arm_toml.write_text(ARM_TOML.split("[oracle]")[0])
        res = self.checks()
        self.assertEqual(res["derived_state_fresh"]["status"], "PASS")
        self.assertIn("no derived state", res["derived_state_fresh"]["detail"])


@unittest.skipUnless((WORKSPACE / ".git").exists() and (BENCH_DATA / "tasks/intake-flow-02/task.toml").exists(),
                     "needs the workspace checkout and the loome-bench task data")
class IntakeFlow02(unittest.TestCase):
    """The real bug: arm B without the post-setup import misses the fixture queue item (about 25 s)."""

    def test_arm_b(self):
        task = BENCH_DATA / "tasks" / "intake-flow-02"
        for post_setup, want in ((False, "FAIL"), (True, "PASS")):
            with tempfile.TemporaryDirectory() as t:
                o = oracle.Oracle(WORKSPACE, LOOME_SRC, post_setup=post_setup)
                rows = {r["check"]: r for r in o.check(task, "loome", Path(t), 1)}
                self.assertEqual(rows["derived_state_fresh"]["status"], want, json.dumps(rows, ensure_ascii=False))
                self.assertEqual(rows["ref_passes"]["status"], "PASS", rows)


if __name__ == "__main__":
    unittest.main(verbosity=2)
