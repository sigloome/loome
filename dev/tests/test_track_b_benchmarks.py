"""Tests for Track B benchmark-gated prototypes (B3 doc_read_telemetry & B5 decisions_squash)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
B3_DIR = REPO / "dev" / "bench" / "doc_read_telemetry"
B5_DIR = REPO / "dev" / "bench" / "decisions_squash"


def _load_module(name: str, path: Path):
    """Load a standalone benchmark module by path without colliding in sys.modules."""
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load module {name!r} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return mod


class TrackBB3DocReadTelemetryTest(unittest.TestCase):
    def test_runner_cli_table_and_json(self):
        script = B3_DIR / "run_bench.py"
        p_table = subprocess.run(
            [sys.executable, "-B", str(script), "--repeats", "3"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_table.returncode, 0, p_table.stderr)
        self.assertIn("Winner: V2_shell_ast", p_table.stdout)

        p_json = subprocess.run(
            [sys.executable, "-B", str(script), "--json", "--repeats", "3"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        report = json.loads(p_json.stdout)

        self.assertEqual(report["winner"], "V2_shell_ast")
        self.assertGreaterEqual(report["event_count"], 60)

        by_name = {r["pipeline"]: r for r in report["results"]}
        self.assertEqual(set(by_name), {"V1_regex", "V2_shell_ast", "V3_hybrid_allowlist"})

        # Winning pipeline clears every pass gate across all 4 hosts.
        v2 = by_name["V2_shell_ast"]
        self.assertTrue(v2["passed_gates"], v2)
        self.assertGreaterEqual(v2["f1"], 0.95)
        self.assertEqual(v2["fpr_negatives"], 0.0)
        self.assertEqual(v2["write_confusion_rate"], 0.0)
        self.assertEqual(v2["dedup_error_rate"], 0.0)
        for host in ("codex", "claude-code", "antigravity", "bot"):
            self.assertIn(host, v2["per_host"])
            self.assertGreaterEqual(v2["per_host"][host]["f1"], 0.95)

        # Competing variants genuinely differentiate on real edge cases.
        v1 = by_name["V1_regex"]
        v3 = by_name["V3_hybrid_allowlist"]
        self.assertFalse(v1["passed_gates"])
        self.assertFalse(v3["passed_gates"])
        self.assertGreater(v2["f1"], v1["f1"])
        self.assertGreater(v2["f1"], v3["f1"])
        self.assertGreater(v1["write_confusion_rate"], 0.0)
        self.assertGreater(v3["fpr_negatives"], 0.0)

    def test_v2_shell_ast_edge_cases_and_dedup(self):
        b3_pipelines = _load_module("b3_doc_read_telemetry_pipelines", B3_DIR / "pipelines.py")

        reg = b3_pipelines.ManagedDocRegistry(
            managed_docs=[
                "project/local-dev/foo.md",
                "project/local-dev/my setup guide.md",
                "docs/architecture.md",
                ".loome/config/rules.md",
            ],
            workspace_root="/workspace",
        )

        # Chained cd + relative traversal + quoted spaces
        ev_cd = {
            "host": "codex",
            "session_id": "s1",
            "call_id": "c1",
            "cwd": "/workspace",
            "tool": "exec_command",
            "args": {"cmd": 'cd project/local-dev && cat "my setup guide.md" && head -n 5 ../../docs/architecture.md'},
        }
        hits = b3_pipelines.extract_v2_shell_ast(ev_cd, reg)
        self.assertEqual(
            {h.canonical_path for h in hits},
            {"project/local-dev/my setup guide.md", "docs/architecture.md"},
        )

        # Dotfile managed doc read via sed -n (not stripped by lstrip bug)
        ev_dot = {
            "host": "claude-code",
            "session_id": "s1",
            "call_id": "c2",
            "cwd": "/workspace",
            "tool": "Bash",
            "args": {"command": "sed -n '1,20p' .loome/config/rules.md"},
        }
        self.assertEqual(
            [h.canonical_path for h in b3_pipelines.extract_v2_shell_ast(ev_dot, reg)],
            [".loome/config/rules.md"],
        )

        # Write traps must produce zero reads
        for trap_cmd in (
            "sed -i 's/a/b/g' project/local-dev/foo.md",
            "echo x >> project/local-dev/foo.md",
            "rm -f project/local-dev/foo.md",
            "rg 'project/local-dev/foo.md' src/app.py",
        ):
            ev_trap = {
                "host": "codex",
                "session_id": "s1",
                "call_id": "c3",
                "cwd": "/workspace",
                "tool": "exec_command",
                "args": {"cmd": trap_cmd},
            }
            self.assertEqual(b3_pipelines.extract_v2_shell_ast(ev_trap, reg), [], trap_cmd)

        # Hook + Transcript idempotent dedup_key matches identically
        ev_hook = {
            "host": "antigravity",
            "session_id": "agy-1",
            "call_id": "step_9",
            "cwd": "/workspace",
            "tool": "Read",
            "args": {"file_path": "/workspace/docs/architecture.md"},
        }
        ev_tx = {
            "host": "antigravity",
            "session_id": "agy-1",
            "call_id": "step_9",
            "cwd": "/workspace",
            "tool": "view_file",
            "args": {"AbsolutePath": "/workspace/docs/architecture.md"},
        }
        h1 = b3_pipelines.extract_v2_shell_ast(ev_hook, reg)
        h2 = b3_pipelines.extract_v2_shell_ast(ev_tx, reg)
        self.assertEqual(len(h1), 1)
        self.assertEqual(h1[0].dedup_key, h2[0].dedup_key)

    def test_results_doc_names_winner(self):
        results_md = (B3_DIR / "RESULTS.md").read_text(encoding="utf-8")
        self.assertIn("V2_shell_ast", results_md)
        self.assertIn("V1_regex", results_md)
        self.assertIn("V3_hybrid_allowlist", results_md)


class TrackBB5DecisionsSquashTest(unittest.TestCase):
    def test_runner_cli_table_and_json(self):
        script = B5_DIR / "run_bench.py"
        p_table = subprocess.run(
            [sys.executable, "-B", str(script), "--repeats", "5"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_table.returncode, 0, p_table.stderr)
        self.assertIn("Winner: V2_madr_lineage_fold", p_table.stdout)

        p_json = subprocess.run(
            [sys.executable, "-B", str(script), "--json", "--repeats", "5"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_json.returncode, 0, p_json.stderr)
        report = json.loads(p_json.stdout)

        self.assertEqual(report["winner"], "V2_madr_lineage_fold")
        self.assertGreaterEqual(report["scenario_count"], 7)

        by_name = {r["algorithm"]: r for r in report["results"]}
        self.assertEqual(
            set(by_name),
            {"V1_latest_wins", "V2_madr_lineage_fold", "V3_conservative_append_only"},
        )

        # Winning algorithm passes every hard safety and fidelity gate.
        v2 = by_name["V2_madr_lineage_fold"]
        self.assertTrue(v2["passed_gates"], v2)
        self.assertEqual(v2["broken_links"], 0)
        self.assertEqual(v2["immutable_violations"], 0)
        self.assertEqual(v2["duplicate_candidates"], 0)
        self.assertEqual(v2["remaining_intra_conflicts"], 0)
        self.assertEqual(v2["option_fidelity_pct"], 100.0)
        self.assertEqual(v2["verbatim_quote_fidelity_pct"], 100.0)
        self.assertEqual(v2["constraint_fidelity_pct"], 100.0)
        self.assertTrue(v2["decided_by_preserved"])
        self.assertGreaterEqual(v2["active_noise_reduction_pct"], 50.0)
        self.assertGreaterEqual(v2["pre_push_branch_reduction_pct"], 50.0)

        # Competing algorithms genuinely differentiate and fail their respective gates.
        v1 = by_name["V1_latest_wins"]
        v3 = by_name["V3_conservative_append_only"]
        self.assertFalse(v1["passed_gates"])
        self.assertGreater(v1["broken_links"], 0)
        self.assertGreater(v1["immutable_violations"], 0)
        self.assertLess(v1["option_fidelity_pct"], 50.0)

        self.assertFalse(v3["passed_gates"])
        self.assertEqual(v3["broken_links"], 0)
        self.assertEqual(v3["immutable_violations"], 0)
        self.assertLess(v3["pre_push_branch_reduction_pct"], 0.0)
        self.assertGreater(v3["remaining_intra_conflicts"], 0)

    def test_v2_manual_archive_preserves_originals_and_audit_lineage(self):
        # run_bench.py imports its sibling `algorithms` module and inserts HERE into sys.path.
        b5_algos = _load_module("b5_decisions_squash_algorithms", B5_DIR / "algorithms.py")
        prev_algorithms = sys.modules.get("algorithms")
        had_b5_dir = str(B5_DIR) in sys.path
        sys.modules["algorithms"] = b5_algos
        try:
            b5_runner = _load_module("b5_decisions_squash_run_bench", B5_DIR / "run_bench.py")
        finally:
            if prev_algorithms is None:
                sys.modules.pop("algorithms", None)
            else:
                sys.modules["algorithms"] = prev_algorithms
            if not had_b5_dir and str(B5_DIR) in sys.path:
                sys.path.remove(str(B5_DIR))

        _, scenarios = b5_runner.load_corpus()
        archive_sc = next(s for s in scenarios if s["mode"] == "manual_archive")
        out = b5_algos.squash_v2_madr_lineage_fold(archive_sc)
        by_id = {r["id"]: r for r in out["records"]}

        # Every original decision remains intact and unmutated.
        for orig in archive_sc["records"]:
            self.assertIn(orig["id"], by_id)
            self.assertEqual(by_id[orig["id"]], orig)

        # Synthesized archive decision carries `squashed_from` and outgoing `supersedes` links.
        archive_nodes = [r for r in out["records"] if r.get("squashed_from")]
        self.assertEqual(len(archive_nodes), 1)
        an = archive_nodes[0]
        self.assertEqual(set(an["squashed_from"]), set(archive_sc["expected"]["squashable_ids"]))
        sup_targets = {lk["dst"] for lk in out["links"] if lk["src"] == an["id"] and lk["rel"] == "supersedes"}
        self.assertEqual(sup_targets, set(archive_sc["expected"]["squashable_ids"]))
        # Immutable online and active-check-locked records are NOT superseded.
        for imm_id in archive_sc["expected"]["immutable_ids"]:
            self.assertNotIn(imm_id, sup_targets)

    def test_results_doc_names_winner(self):
        results_md = (B5_DIR / "RESULTS.md").read_text(encoding="utf-8")
        self.assertIn("V2_madr_lineage_fold", results_md)
        self.assertIn("V1_latest_wins", results_md)
        self.assertIn("V3_conservative_append_only", results_md)


class TrackBBenchmarkImportIsolationTest(unittest.TestCase):
    def test_shared_process_import_isolation_with_rule_attribution(self):
        """[WI-23ece5f6] Regression test: loading B1 test_rule_attribution and B3/B5 loaders
        in the same Python process must not collide on or leak generic module names
        (`pipelines`, `run_bench`, `algorithms`), and must restore pre-existing entries.
        """
        probe = """
import sys, types, unittest
from pathlib import Path

repo = Path(sys.argv[1])
sys.path.insert(0, str(repo))

# Pre-seed sentinels to verify restoration of pre-existing sys.modules entries.
p_sentinel = types.ModuleType("pipelines")
a_sentinel = types.ModuleType("algorithms")
sys.modules["pipelines"] = p_sentinel
sys.modules["algorithms"] = a_sentinel

import dev.tests.test_rule_attribution as b1_test
import dev.tests.test_track_b_benchmarks as tb_test

assert sys.modules.get("pipelines") is p_sentinel, "pipelines sentinel clobbered by B1"
assert sys.modules.get("algorithms") is a_sentinel, "algorithms sentinel clobbered by B1"
assert "run_bench" not in sys.modules, "run_bench leaked into sys.modules by B1"
assert str(b1_test.BENCH_DIR) not in sys.path, "B1 BENCH_DIR leaked into sys.path"

suite = unittest.TestSuite([
    tb_test.TrackBB3DocReadTelemetryTest("test_v2_shell_ast_edge_cases_and_dedup"),
    tb_test.TrackBB5DecisionsSquashTest("test_v2_manual_archive_preserves_originals_and_audit_lineage"),
])
res = unittest.TextTestRunner(verbosity=0).run(suite)
assert res.wasSuccessful(), f"B3/B5 failed with B1 loaded: {res.errors} {res.failures}"

assert sys.modules.get("pipelines") is p_sentinel, "pipelines sentinel clobbered by B3/B5"
assert sys.modules.get("algorithms") is a_sentinel, "algorithms sentinel clobbered by B3/B5"
assert "run_bench" not in sys.modules, "run_bench leaked into sys.modules by B3/B5"
assert str(tb_test.B3_DIR) not in sys.path, "B3_DIR leaked into sys.path"
assert str(tb_test.B5_DIR) not in sys.path, "B5_DIR leaked into sys.path"

# Also verify clean state when no sentinels were pre-seeded.
del sys.modules["pipelines"]
del sys.modules["algorithms"]
del sys.modules["dev.tests.test_rule_attribution"]
del sys.modules["b1_rule_attribution_pipelines"]
del sys.modules["b1_rule_attribution_run_bench"]
import dev.tests.test_rule_attribution as b1_clean
assert "pipelines" not in sys.modules, "pipelines leaked into sys.modules"
assert "run_bench" not in sys.modules, "run_bench leaked into sys.modules"
assert "algorithms" not in sys.modules, "algorithms leaked into sys.modules"
assert str(b1_clean.BENCH_DIR) not in sys.path, "B1 BENCH_DIR leaked into sys.path"
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe, str(REPO)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")


if __name__ == "__main__":
    unittest.main()
