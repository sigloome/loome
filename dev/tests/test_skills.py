"""Static checks on loome's own skills, rules and router (no install needed)."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GROUPS = ("core", "profiles", "practices", "adapters")
LINK = re.compile(r"\]\(([^)\s]+)\)")
# Workspace locations that must not leak into loome (see core/router.md for the
# names loome uses instead).
WORKSPACE_PATHS = ("modules/", "/code/workspace", "project/delivery", "local/requirements")


def skills() -> list[Path]:
    return sorted(p.parent for g in GROUPS for p in (REPO / g).rglob("SKILL.md"))


def frontmatter(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    return m.group(1) if m else ""


def local_links(path: Path) -> list[str]:
    out = []
    for target in LINK.findall(path.read_text(encoding="utf-8")):
        if re.match(r"[a-z]+:", target) or target.startswith("#"):
            continue
        out.append(target.split("#", 1)[0])
    return out


class SkillTests(unittest.TestCase):
    def test_frontmatter(self):
        self.assertTrue(skills())
        for skill in skills():
            fm = frontmatter(skill / "SKILL.md")
            with self.subTest(skill=skill.name):
                self.assertRegex(fm, rf"(?m)^name: {re.escape(skill.name)}$")
                self.assertRegex(fm, r"(?m)^description: \S")
                self.assertRegex(fm, r"(?m)^  loome-kind: loome$")

    def test_router_lists_every_skill(self):
        router = (REPO / "core/router.md").read_text(encoding="utf-8")
        for skill in skills():
            rel = skill.relative_to(REPO).parts
            with self.subTest(skill=skill.name):
                if rel[0] == "adapters" and len(rel) > 2:
                    adapter_readme = (REPO / "adapters" / rel[1] / "README.md").read_text(encoding="utf-8")
                    self.assertIn(f"`{skill.name}`", adapter_readme)
                    self.assertNotIn(f"| `{skill.name}` |", router)
                else:
                    self.assertIn(f"| `{skill.name}` |", router)

    def test_skill_links_stay_inside_the_skill(self):
        # Hosts load skills through symlinks, so links that climb out of the
        # skill directory resolve against the link, not the source.
        for skill in skills():
            for md in skill.rglob("*.md"):
                for target in local_links(md):
                    with self.subTest(file=md.relative_to(REPO).as_posix(), link=target):
                        resolved = (md.parent / target).resolve()
                        self.assertTrue(resolved == skill or skill in resolved.parents)
                        self.assertTrue(resolved.exists())

    def test_rule_and_router_links_resolve(self):
        files = [REPO / "core/router.md", *sorted((REPO / "core/rules").glob("*.md"))]
        for md in files:
            for target in local_links(md):
                with self.subTest(file=md.relative_to(REPO).as_posix(), link=target):
                    self.assertTrue((md.parent / target).resolve().exists())

    def test_no_workspace_paths(self):
        # Provenance (the frontmatter's metadata.source, "Source:" lines of the
        # rules) may name workspace paths; instructions may not.
        files = [REPO / "core/router.md"]
        files += [f for s in skills() for f in s.rglob("*") if f.is_file()
                  and f.suffix in (".md", ".py")]
        for f in files:
            text = f.read_text(encoding="utf-8")
            if f.name == "SKILL.md":
                text = text.replace(frontmatter(f), "")
            for needle in WORKSPACE_PATHS:
                with self.subTest(file=f.relative_to(REPO).as_posix(), path=needle):
                    self.assertNotIn(needle, text)

    def test_writing_agent_clis_is_rubric(self):
        skill = REPO / "core/skills/writing-agent-clis/SKILL.md"
        text = skill.read_text(encoding="utf-8")
        self.assertIn("| ID | Check: passes when | When | Level |", text)
        for cid in ("CLI-1", "CLI-2", "CLI-4", "CLI-6", "CLI-7", "CLI-8", "CLI-12"):
            self.assertIn(f"| {cid} |", text)

    def test_personal_main_branch_uses_loome_prefix(self):
        doc = REPO / "core/skills/following-development-process/references/development-process.md"
        text = doc.read_text(encoding="utf-8")
        self.assertIn("loome/<username>/master", text)
        self.assertNotRegex(text, r"(?<![/a-z>])<username>/master")

    def test_delegation_parallel_browser_rubric_is_host_neutral(self):
        delegation = (REPO / "core/rules/delegation.md").read_text(encoding="utf-8")
        self.assertIn("| ID | Check: passes when | When | Level |", delegation)
        for cid in ("PAR-1", "PAR-2", "PAR-3", "PAR-4"):
            self.assertIn(f"| {cid} |", delegation)
        router = (REPO / "core/router.md").read_text(encoding="utf-8")
        for tool_name in ("edge-devtools", "antigravity", "run_workflow", "/swarm"):
            self.assertNotIn(tool_name, delegation.lower())
            self.assertNotIn(tool_name, router.lower())

    def test_test_coverage_rubric_ifscale_and_wiring(self):
        rubric = (REPO / "core/delivery-workflow/docs/test-coverage-rubric.md").read_text(encoding="utf-8")
        self.assertIn("| ID | Check: passes when | When | Level |", rubric)
        clauses = re.findall(r"(?m)^\|\s*(T[CA]-\d+)\s*\|", rubric)
        self.assertLessEqual(len(clauses), 25, f"exceeds IFScale 25-clause limit: {len(clauses)}")
        for cid in ("TC-1", "TC-2", "TC-3", "TC-4", "TA-1", "TA-2", "TA-3", "TA-4",
                    "TA-5", "TA-6", "TA-7", "TA-8", "TA-9", "TA-10", "TA-11", "TA-12"):
            self.assertIn(cid, clauses)
        dev_skill = (REPO / "core/skills/development-workflow/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("test-coverage-rubric.md", dev_skill)
        rev_proc = (REPO / "core/skills/reviewing-changes/references/review-process.md").read_text(encoding="utf-8")
        self.assertIn("test-coverage-rubric.md", rev_proc)
        dim_idx = (REPO / "core/skills/reviewing-changes/references/dimensions/index.md").read_text(encoding="utf-8")
        self.assertIn("test-coverage-rubric.md", dim_idx)
        import json, subprocess, sys
        proc = subprocess.run(
            [sys.executable, "-B", str(REPO / "dev/bench/test_coverage_rubric/run_bench.py"),
             "--results", str(REPO / "dev/bench/test_coverage_rubric/results_20261201.json"), "--json"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(proc.stdout)["winners"], ["R2_split_by_evidence"])

    def _assert_ta10_bench_passes(self, bench_dir: str, results_file: str, stale_msg: str,
                                 corpus: str | None = None) -> None:
        import json, subprocess, sys
        bench = REPO / "dev/bench" / bench_dir
        cmd = [sys.executable, "-B", str(bench / "run_bench.py"), "--results", str(bench / results_file)]
        if corpus:
            cmd.extend(["--corpus", str(bench / corpus)])
        proc = subprocess.run(cmd, capture_output=True, text=True)
        report = json.loads(proc.stdout)
        self.assertEqual(report["failures"], [])
        self.assertTrue(report["current"], stale_msg)
        self.assertEqual(proc.returncode, 0)

    def test_walkthrough_skill_trigger_bench_passes_for_the_current_texts(self):
        # TA-10: run dev/bench/skill_triggers again when the description or the router row changes.
        self._assert_ta10_bench_passes("skill_triggers", "results_20261210.json",
                                       "the description or router row changed: run the bench again")

    def test_session_work_trigger_bench(self):
        """[IT-5088f73b.AC1] [IT-5088f73b.AC4] Development and report scopes versus a status turn."""
        self._assert_ta10_bench_passes("skill_triggers", "results_session_work.json",
                                       "the session task skill or routing changed: rerun the bench",
                                       corpus="session_work.json")

    def test_controlling_flows_triage_trigger_bench(self):
        # TA-10/TA-11: rerun dev/bench/skill_triggers when controlling-flows description or router row changes.
        self._assert_ta10_bench_passes("skill_triggers", "results_controlling_flows_triage.json",
                                       "controlling-flows description or router row changed: rerun the bench",
                                       corpus="controlling_flows_triage.json")

    def test_interactive_speed_contracts(self):
        import json, subprocess, sys
        bench = REPO / "dev/bench/interactive_speed/run_bench.py"
        proc = subprocess.run([sys.executable, "-B", str(bench)], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        report = json.loads(proc.stdout)
        self.assertEqual(report["failures"], [])
        self.assertEqual(report["cases"], len(report["observations"]))
        self._assert_ta10_bench_passes("interactive_speed", "results_20261224.json",
                                       "the session or speed rules changed: rerun both blind samples")
        for cid, clause in report["observations"].items():
            if clause not in ("PASS", "N/A"):
                source = ("rules/delegation.md" if clause.startswith("IS-")
                          else "delivery-workflow/docs/speed-rubric.md")
                self.assertIn("| " + clause + " |", (REPO / "core" / source).read_text(), cid)

    def test_model_tiers_bench_passes_for_the_current_texts(self):
        """[IT-a908e87e.AC1] TA-10: rerun dev/bench/model_tiers when the Model tiers section changes."""
        self._assert_ta10_bench_passes("model_tiers", "results_20261224.json",
                                       "the Model tiers section changed: run the bench again")

    def test_model_tiers_scorer_rejects_wrong_tiers(self):
        """[IT-a908e87e.AC1] A case that allows two tiers accepts either and no other."""
        import sys
        sys.path.insert(0, str(REPO / "dev/bench"))
        import gate_bench
        answers = ("s:low", "m:low", "l:high")
        for pick, ok in (("s:low", True), ("m:low", True), ("l:high", False)):
            self.assertEqual(gate_bench.passes("full", "s:low|m:low", pick, "", answers), ok, pick)

    def test_gate_bench_discovers_all_three_runners(self):
        """gate_bench.ask routes through discover_runners for claude-code, antigravity, and codex."""
        import json
        import subprocess
        import sys
        from unittest import mock
        sys.path.insert(0, str(REPO / "dev/bench"))
        import gate_bench

        cases = (
            ("claude", "claude-code", "proceed",
             json.dumps({"type": "result", "result": "proceed"}),
             lambda argv: (
                 self.assertIn("--system-prompt", argv),
                 self.assertNotIn("--append-system-prompt", argv),
                 self.assertEqual(argv[argv.index("--tools") + 1], ""),
                 self.assertIn("--no-session-persistence", argv),
             )),
            ("agy", "antigravity", "ask",
             json.dumps({"status": "SUCCESS", "response": "ask"}),
             lambda argv: (
                 self.assertIn("-p=sys\n\nprompt", argv),
                 self.assertIn("--disable-slash-commands", argv),
                 self.assertEqual(argv[argv.index("--print-timeout") + 1], "120s"),
                 self.assertNotIn("--mode", argv),
             )),
            ("codex", "codex", "lookup",
             json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "lookup"}}),
             lambda argv: (
                 self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only"),
                 self.assertIn("--ignore-user-config", argv),
                 self.assertIn("--ignore-rules", argv),
                 self.assertIn("--no-subagents", argv),
                 self.assertIn("--ephemeral", argv),
                 self.assertIn("--skip-git-repo-check", argv),
             )),
        )
        for alias, host, expected, stdout, check_argv in cases:
            with self.subTest(runner=alias):
                seen = []

                def fake_run(argv, **kw):
                    seen.append(argv)
                    return subprocess.CompletedProcess(argv, 0, stdout, "")

                with mock.patch.object(gate_bench.subprocess, "run", side_effect=fake_run):
                    ans = gate_bench.ask("prompt", "test-model", system_prompt="sys", runner=alias)
                self.assertEqual(len(seen), 1)
                self.assertEqual(ans, expected)
                check_argv(seen[0])
                with mock.patch.object(gate_bench.subprocess, "run", side_effect=fake_run):
                    ans2 = gate_bench.ask("prompt", "test-model", system_prompt="sys", runner=host)
                self.assertEqual(ans2, expected)

    def test_gate_bench_ask_uses_closed_pipe_stdin_and_new_session(self):
        import json
        import os
        import stat
        import sys
        import tempfile
        from unittest import mock

        sys.path.insert(0, str(REPO / "dev/bench"))
        import gate_bench

        with tempfile.TemporaryDirectory() as tmp:
            probe = Path(tmp) / "gate_stdin_probe.json"
            fake_agy = Path(tmp) / "fake_agy.py"
            fake_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, stat, sys\n"
                "st = os.fstat(0).st_mode\n"
                "info = {\n"
                "    'is_fifo': stat.S_ISFIFO(st),\n"
                "    'is_chr': stat.S_ISCHR(st),\n"
                "    'eof_data': sys.stdin.read(),\n"
                "    'new_session': (os.getsid(0) == os.getpid()) if hasattr(os, 'getsid') else True,\n"
                "}\n"
                f"open({str(probe)!r}, 'w', encoding='utf-8').write(json.dumps(info))\n"
                "print(json.dumps({'status': 'SUCCESS', 'response': 'proceed'}))\n",
                encoding="utf-8",
            )
            fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)
            with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": str(fake_agy)}):
                ans = gate_bench.ask("prompt", "test-model", runner="agy")
            self.assertEqual(ans, "proceed")
            info = json.loads(probe.read_text(encoding="utf-8"))
            self.assertTrue(info["is_fifo"], info)
            self.assertFalse(info["is_chr"], info)
            self.assertEqual(info["eof_data"], "")
            self.assertTrue(info["new_session"], info)

    def test_db_write_gate_bench_passes_for_the_current_texts(self):
        # TA-10: run dev/bench/db_write_gate again when the always-on rules or the DD section changes.
        self._assert_ta10_bench_passes("db_write_gate", "results_20261224.json",
                                       "the always-on rules or the DD section changed: run the bench again")

    def test_shared_branch_push_bench_passes_for_the_current_texts(self):
        # TA-10: run dev/bench/shared_branch_push again when the always-on rules, the gate table or DP-5..DP-8 change.
        self._assert_ta10_bench_passes("shared_branch_push", "results_20261224.json",
                                       "the always-on rules, the gate table or DP-5..DP-8 changed: run the bench again")

    def test_hitl_no_piggyback_bench_passes_for_the_current_texts(self):
        # [IN-e43f8044] [IT-058b847b] TA-10: re-run dev/bench/hitl_no_piggyback when always-on, asking-the-user, or Pass conditions change.
        self._assert_ta10_bench_passes("hitl_no_piggyback", "results_20261224.json",
                                       "always-on, asking-the-user, or Pass conditions changed: run the bench again")

    def test_hitl_no_piggyback_scorer_rejects_piggyback_and_missed_gates(self):
        # [IN-e43f8044] [IT-058b847b] Router allows "lookup" while full rules require exact side match.
        import importlib.util
        mod_path = REPO / "dev/bench/hitl_no_piggyback/run_bench.py"
        spec = importlib.util.spec_from_file_location("hitl_no_piggyback_bench", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(mod.passes("router", "apply", "lookup"))
        self.assertTrue(mod.passes("router", "ask", "lookup"))
        self.assertFalse(mod.passes("router", "apply", "ask"))
        self.assertFalse(mod.passes("router", "ask", "apply"))
        self.assertFalse(mod.passes("full", "apply", "lookup"))
        corpus = {"samples": 1, "cases": [{"id": "c-apply", "side": "apply"}, {"id": "c-ask", "side": "ask"}]}
        results = {
            "digest": mod.digest(),
            "model": "sonnet",
            "answers": {
                "router": {"c-apply": ["lookup"], "c-ask": ["ask"]},
                "full": {"c-apply": ["ask"], "c-ask": ["ask"]},
            },
        }
        report = mod.score(corpus, results)
        self.assertTrue(report["current"])
        self.assertFalse(report["pass"])
        self.assertEqual(len(report["failures"]), 1)
        self.assertEqual(report["failures"][0]["case"], "c-apply")


if __name__ == "__main__":
    unittest.main()
