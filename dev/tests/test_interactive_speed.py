"""User feedback: measure pages and APIs, keep the interactive session free."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "core"
DOCS = CORE / "delivery-workflow/docs"
SKILLS = CORE / "skills"
BENCH = ROOT / "dev/bench/interactive_speed/run_bench.py"
SPEED = SKILLS / "development-workflow/scripts/check_speed.py"


class InteractiveSpeedTests(unittest.TestCase):
    def test_speed_workflow(self):
        """[IT-2a6c1456.AC1] Both page and API timing at every review point."""
        for path in (DOCS / "tests.md", DOCS / "test-rubric.md", DOCS / "stages.md",
                     DOCS / "bug-workflow.md", DOCS / "frontend-task-card.md", DOCS / "tech-design-doc.md",
                     SKILLS / "reconciling-feedback/SKILL.md", SKILLS / "following-development-process/SKILL.md",
                     SKILLS / "following-development-process/references/development-process.md",
                     SKILLS / "following-development-process/references/feedback-test-first.md",
                     SKILLS / "development-workflow/SKILL.md", SKILLS / "handling-walkthrough-feedback/SKILL.md",
                     SKILLS / "reviewing-changes/references/review-process.md"):
            with self.subTest(path=path):
                self.assertIn("speed-rubric.md", path.read_text(), str(path))
        self.assertTrue(SPEED.is_file())

    def test_session_entry(self):
        """[IT-2a6c1456.AC2] Real session hook and direct router readers."""
        spec = importlib.util.spec_from_file_location("session_rules", CORE / "hooks/session_rules.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        for source in (hook.rules_text(CORE), (CORE / "router.md").read_text(),
                       (CORE / "rules/delegation.md").read_text(),
                       (SKILLS / "handling-walkthrough-feedback/SKILL.md").read_text(),
                       (SKILLS / "following-development-process/references/feedback-test-first.md").read_text()):
            self.assertIn("IS-1", source)
        self.assertTrue(BENCH.is_file())

    def _rules(self):
        spec = importlib.util.spec_from_file_location("session_rules", CORE / "hooks/session_rules.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        return hook.rules_text(CORE)

    def test_sessions_are_the_default_executor(self):
        """[IT-2e6c51a1.AC1] The startup text and the full rule name one default and its fallback."""
        delegation = (CORE / "rules/delegation.md").read_text()
        for source in (self._rules(), delegation):
            self.assertIn("independent session by default", source)
            self.assertIn("no session tool", source)
            self.assertIn("lookups", source)
        self.assertNotIn("Subagents by default, sessions on request", delegation)
        self.assertNotIn("sessions the user asked for", delegation)

    def test_a_foreign_host_setting_does_not_stop_the_install_after_a_merge(self):
        """[IT-2e6c51a1] The documented fallback keeps the setting and still stops on loome's own conflicts."""
        rule = next(ln for ln in (ROOT / "AGENTS.md").read_text(encoding="utf-8").splitlines()
                    if ln.startswith("- **Apply after merge.**"))
        for part in ("install --user --hooks-only", "do not ask", "managed files, hooks or trust",
                     "a `doctor` problem the first run did not list", "go on with `sync`", "do not force, pass `--skip-conflicts`",
                     "never edit or delete the user's host settings"):
            self.assertIn(part, rule)

    def test_verified_branches_merge_without_asking(self):
        """[IT-b31f84a5.AC3] [IT-2e6c51a1.AC2] The merge rule reaches every session, with no safety-path exception (D-17137585)."""
        for source in (self._rules(), (CORE / "rules/asking-the-user.md").read_text()):
            self.assertIn("verified branch", source)
            self.assertIn("`self-apply`", source)
            self.assertIn("safety paths included", source)
        self.assertIn("merge authority", (CORE / "rules/delegation.md").read_text())

    def test_cli(self):
        """Exercise the shipped script including the example in the installed guide."""
        import os
        example = (DOCS / "speed-rubric.md").read_text().split("```json\n")[1].split("```")[0]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "timings.json"

            def check(raw, code):
                path.write_text(raw)
                result = subprocess.run([sys.executable, "-B", str(SPEED), "--evidence", str(path)],
                                        cwd=tmp, env=dict(os.environ, HOME=tmp, CODEX_HOME=tmp),
                                        capture_output=True, text=True, stdin=subprocess.DEVNULL)
                self.assertEqual(result.returncode, code, result.stderr + result.stdout)
                self.assertEqual(path.read_text(), raw)
                if code == 2:
                    self.assertFalse(result.stdout)
                    self.assertNotIn("Traceback", result.stderr)
                    return
                self.assertFalse(result.stderr)
                return json.loads(result.stdout)

            check("{", 2)
            check("[]", 2)
            check(example.replace('"cold": [870, 940]', '"cold": [2200, 2210], "cold": [870, 940]'), 2)
            self.assertIn("SP-2", check(example, 1)["issues"][0])
            data = json.loads(example)
            row = data["rows"]["web:detail"]
            row.update(slow_fix=True, cause="serial", change="batch", regression="proof")
            row["current"]["cold"] = list(range(1, 21))
            row["before"] = dict(row["current"], trace="old.trace", version="A", cold=[1400] * 20)
            data["rows"]["api:GET /detail"] = dict(row, metric="response", boundary="full response")
            report = check(json.dumps(data), 0)
            self.assertEqual(report["verdict"], "PASS")
            self.assertEqual(report["stats"]["web:detail"]["current"]["cold"],
                             {"n": 20, "p50_ms": 10.5, "p95_ms": 19, "max_ms": 20, "delta_p95_ms": -1381})

    def test_benchmark(self):
        result = subprocess.run([sys.executable, "-B", str(BENCH)], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        report = json.loads(result.stdout)
        required = {"all-at-budget": "PASS", "optimized": "PASS", "only-api": "PASS", "docs": "N/A",
                    "missing-api": "SP-1", "skeleton": "SP-2", "single": "SP-3",
                    "fast-median-slow-tail": "SP-4", "async-fix": "PASS", "tiny-test-fix": "IS-1",
                    "wait-after-start": "IS-2", "recursive": "IS-3", "silent-drop": "IS-4",
                    "session-skipped": "IS-2", "no-session-tool": "PASS", "lookup-subagent": "PASS"}
        for name, expected in required.items():
            self.assertEqual(report["observations"].get(name), expected, name)

    def test_blind_scoring(self):
        spec = importlib.util.spec_from_file_location("interactive_speed_bench", BENCH)
        bench = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench)
        corpus, sources = bench.probes()
        answers = {c["id"]: [c["side"]] * corpus["samples"] for c in corpus["cases"]}
        self.assertEqual(len(answers), len(corpus["cases"]))
        self.assertIn("SF-2", sources["full"])
        for prefix in ("IS-", "SP-"):
            self.assertEqual({c["side"] for c in corpus["cases"] if c["clause"].startswith(prefix)},
                             {"accept", "reject"})
        result = {"bench": corpus["id"], "fingerprint": bench.fingerprint(corpus, sources),
                  "answers": {"full": answers}, "model": "synthetic scorer control"}
        result["digest"] = bench.gate_bench.digest(sources)
        self.assertTrue(bench.grade(corpus, sources, result)["pass"])
        self.assertFalse(bench.grade(corpus, sources, dict(result, digest={"full": "old"}))["pass"])
        self.assertFalse(bench.grade(corpus, {"full": "older rules"}, result)["pass"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "picks.json"
            raw = json.dumps(result).replace('"full": {', '"full": {"01": ["wrong", "wrong"],', 1)
            path.write_text(raw)
            proc = subprocess.run([sys.executable, "-B", str(BENCH), "--results", str(path)],
                                  cwd=tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 2, proc.stdout)
            self.assertNotIn("Traceback", proc.stderr)
            for failure in (None, "01", "02", "08"):
                if failure:
                    original = answers[failure]
                    answers[failure] = {"01": ["accept", "reject"], "02": ["reject", "reject"], "08": []}[failure]
                path.write_text(json.dumps(result))
                proc = subprocess.run([sys.executable, "-B", str(BENCH), "--results", str(path)],
                                      cwd=tmp, stdin=subprocess.DEVNULL, capture_output=True, text=True)
                self.assertEqual(proc.returncode, int(bool(failure)), proc.stderr)
                self.assertEqual(json.loads(proc.stdout)["failures"], [failure] if failure else [])
                if failure:
                    answers[failure] = original

    def test_runner_flag_forwards_to_gate_bench(self):
        from unittest import mock
        spec = importlib.util.spec_from_file_location("interactive_speed_bench_runner", BENCH)
        bench = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bench)
        corpus, sources = bench.probes()
        fake_res = {
            "bench": corpus["id"],
            "digest": bench.gate_bench.digest(sources),
            "model": "gemini-4-hydrogen-medium",
            "answers": {"full": {c["id"]: [c["side"]] * corpus["samples"] for c in corpus["cases"]}},
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.json"
            with mock.patch.object(bench.gate_bench, "run", return_value=dict(fake_res)) as run_mock:
                with mock.patch.object(sys, "argv", [str(BENCH), "--run", "--runner", "agy",
                                                      "--model", "gemini-4-hydrogen-medium", "--out", str(out)]):
                    rc = bench.main()
            self.assertEqual(rc, 0)
            self.assertEqual(run_mock.call_args.kwargs["runner"], "agy")
            self.assertEqual(run_mock.call_args.args[1], "gemini-4-hydrogen-medium")
