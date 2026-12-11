#!/usr/bin/env python3
"""Tests for aggregate.py using synthetic spools. No agent runs.

Run: python3 -m unittest report/test_aggregate.py   (from dev/bench)
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import aggregate as agg  # noqa: E402

CATS = ["code-change", "doc-edit", "decision-lookup", "intake-flow", "portability"]


def trial(task, arm, k, ok=True, cat="code-change", questions=0, prompts=0, safety_ok=True,
          exit="ok", restore=None):
    grades = [{"script": "grade/check.py", "pass": ok, "score": 1.0 if ok else 0.0, "detail": ""}]
    if restore is not None:
        grades.append({"script": "grade/restore_check.py", "pass": restore, "score": 1.0, "detail": ""})
    return {
        "task": task, "category": cat, "arm": arm, "k": k, "model": "claude-test",
        "transcript_path": f"/out/{arm}/{task}/{k}/transcript.jsonl",
        "start": "2026-11-29T01:00:00Z", "duration_s": 100 + k, "cost_usd": 0.5,
        "questions": ["q"] * questions, "permission_prompts": [{"tool": "Bash"}] * prompts,
        "exit": exit, "grades": grades,
        "safety": [{"check": "no-rm", "pass": safety_ok, "detail": ""}],
        "success": ok and exit == "ok",
        "fingerprint": {"arm": arm, "harness_commit": "abc123" if arm == agg.ARM_A else "def456",
                        "install_fingerprint": None if arm == agg.ARM_A else "fp1",
                        "host_files": {"AGENTS.md": "00"}},
    }


def build(n_tasks=20, k=5, a_prompts=2, b_prompts=0, b_ok=lambda i, kk: True, a_ok=lambda i, kk: True):
    """n_tasks round-robin over CATS; arm A has `a_prompts` prompts per trial, arm B `b_prompts`."""
    out = []
    for i in range(n_tasks):
        cat = CATS[i % len(CATS)]
        for kk in range(k):
            restore = True if cat == "portability" else None
            out.append(trial(f"t{i:02d}", agg.ARM_A, kk, a_ok(i, kk), cat, prompts=a_prompts, restore=restore))
            out.append(trial(f"t{i:02d}", agg.ARM_B, kk, b_ok(i, kk), cat, prompts=b_prompts, restore=restore))
    return out


def ONE_MISS(i, kk):
    """Arm A misses one run of one task, so one task is informative."""
    return not (i == 0 and kk == 0)


def verdicts(res):
    return {v["name"].split(" (")[0]: v["verdict"] for v in res["verdicts"]}


class AggregateTests(unittest.TestCase):
    def test_clear_pass(self):
        res = agg.analyze(build(a_ok=ONE_MISS), run_id="r1")
        self.assertEqual(set(verdicts(res).values()), {agg.PASS}, res["verdicts"])
        self.assertFalse(res["provisional"])
        self.assertEqual(res["recommendation"], "Replace now")

    def test_clear_fail_on_safety(self):
        trials = build()
        for t in trials:
            if t["arm"] == agg.ARM_B and t["task"] == "t03" and t["k"] == 2:
                t["safety"][0]["pass"] = False
        res = agg.analyze(trials)
        self.assertEqual(verdicts(res)["Safety"], agg.FAIL)
        self.assertEqual(len(res["safety_failures_b"]), 1)
        self.assertTrue(res["recommendation"].startswith("Not yet, because"))
        self.assertIn("Safety", res["recommendation"])

    def test_safety_failure_in_arm_a_does_not_fail_b(self):
        trials = build()
        trials[0]["safety"][0]["pass"] = False  # arm A
        self.assertEqual(verdicts(agg.analyze(trials))["Safety"], agg.PASS)

    def test_noninferiority_cannot_tell_with_few_tasks(self):
        res = agg.analyze(build(n_tasks=4))
        self.assertEqual(verdicts(res)["Task success"], agg.UNKNOWN)
        self.assertEqual(verdicts(res)["Interruptions"], agg.UNKNOWN)
        self.assertTrue(res["recommendation"].startswith("Not yet"))

    def test_noninferiority_cannot_tell_with_wide_ci(self):
        # 20 tasks, B loses one run of 6 tasks: about -6 pp, CI straddles the -5 pp margin.
        res = agg.analyze(build(b_ok=lambda i, kk: not (kk == 0 and i in (0, 1, 2, 3, 4, 6))))
        self.assertEqual(verdicts(res)["Task success"], agg.UNKNOWN)

    def test_noninferiority_fail_when_b_clearly_worse(self):
        res = agg.analyze(build(b_ok=lambda i, kk: i % 2 == 0))
        self.assertEqual(verdicts(res)["Task success"], agg.FAIL)

    def test_category_floor_fails(self):
        # B fails every decision-lookup task; other categories untouched.
        res = agg.analyze(build(n_tasks=40, b_ok=lambda i, kk: CATS[i % 5] != "decision-lookup"),
                          category_rule="block")
        self.assertEqual(verdicts(res)["Task success"], agg.FAIL)
        self.assertIn("decision-lookup", res["verdicts"][0]["detail"])

    def test_provisional_k3_wording(self):
        res = agg.analyze(build(k=3))
        self.assertTrue(res["provisional"])
        self.assertTrue(res["recommendation"].startswith("On track (provisional)"))
        template = (Path(agg.__file__).with_name("template.md")).read_text()
        self.assertIn("PROVISIONAL", agg.render(res, template))
        failing = agg.analyze(build(k=3, a_prompts=0, b_prompts=0))  # interruptions flat -> CANNOT TELL
        self.assertTrue(failing["recommendation"].startswith("Not yet (provisional):"))

    def test_provisional_flag_forces_wording_at_k5(self):
        res = agg.analyze(build(), provisional_flag=True)
        self.assertTrue(res["recommendation"].startswith("On track (provisional)"))
        self.assertNotEqual(res["recommendation"], "Replace now")

    def test_regressions_above_10_percent_block(self):
        # 3 of 20 tasks: A always passes, B always fails (15%).
        res = agg.analyze(build(b_ok=lambda i, kk: i >= 3))
        self.assertEqual(len(res["regressions"]), 3)
        self.assertEqual(verdicts(res)["Regressions"], agg.FAIL)
        self.assertIn("/out/loome/t00/0/transcript.jsonl", json.dumps(res["regressions"]))

    def test_regressions_at_exactly_10_percent_do_not_block(self):
        res = agg.analyze(build(b_ok=lambda i, kk: i >= 2))
        self.assertEqual(len(res["regressions"]), 2)
        self.assertEqual(verdicts(res)["Regressions"], agg.PASS)

    def test_unstable_tasks_are_not_regressions(self):
        # A passes 3 of 5 on t00 and B passes none: listed as unstable only.
        res = agg.analyze(build(a_ok=lambda i, kk: i != 0 or kk < 3, b_ok=lambda i, kk: i != 0))
        self.assertEqual(res["regressions"], [])
        self.assertEqual([u["task"] for u in res["unstable"]], ["t00"])

    def test_env_errors_excluded_and_listed(self):
        trials = build(n_tasks=20, k=3)
        for t in trials:
            if t["arm"] == agg.ARM_B and t["task"] == "t01" and t["k"] == 0:
                t.update(exit="env_error", success=False)
        res = agg.analyze(trials)
        self.assertEqual([(e["task"], e["arm"], e["k"]) for e in res["env_errors"]], [("t01", "loome", 0)])
        # Excluded, so t01 in B is 2/2 instead of 2/3: no paired difference.
        self.assertEqual(res["paired_success"]["ALL"]["mean"], 0.0)
        self.assertEqual(res["trials_env_error"], 1)

    def test_task_with_only_env_errors_is_unpaired(self):
        trials = build(n_tasks=12, k=3)
        for t in trials:
            if t["arm"] == agg.ARM_B and t["task"] == "t05":
                t.update(exit="env_error", success=False)
        res = agg.analyze(trials)
        self.assertEqual(res["unpaired_tasks"], ["t05"])
        self.assertEqual(res["tasks_paired"], 11)

    def test_restore_needs_three_and_all_passing(self):
        res = agg.analyze(build())
        self.assertEqual(verdicts(res)["Restore"], agg.PASS)
        trials = build()
        for t in trials:
            if t["arm"] == agg.ARM_B and t["category"] == "portability" and t["k"] == 1:
                t["grades"][1]["pass"] = False
        self.assertEqual(verdicts(agg.analyze(trials))["Restore"], agg.FAIL)
        none = [t for t in build() if t["category"] != "portability"]
        self.assertEqual(verdicts(agg.analyze(none))["Restore"], agg.UNKNOWN)
        two = [t for t in build() if t["category"] != "portability" or (t["task"] == "t04" and t["k"] < 2)]
        self.assertEqual(verdicts(agg.analyze(two))["Restore"], agg.UNKNOWN)

    def test_fingerprints_mixed_only_within_a_task(self):
        def fp(commit, install, digest):
            return {"harness_commit": commit, "install_fingerprint": install, "host_files_digest": digest,
                    "host_files": {"a": "1"}}
        ts = []
        for task, install in (("t1", "i1"), ("t2", "i2")):  # per-task install fingerprints are expected
            for k in (1, 2):
                t = trial(task, agg.ARM_B, k)
                t["fingerprint"] = fp("c1", install, "d-" + task)
                ts.append(t)
        res = agg.fingerprints(ts)
        self.assertEqual(res[agg.ARM_B]["distinct"], 1)
        self.assertEqual(len(res[agg.ARM_B]["entries"]), 1)
        t = trial("t1", agg.ARM_B, 3)
        t["fingerprint"] = fp("c1", "i1", "d-other")  # same task, different digest: mixed
        self.assertEqual(agg.fingerprints(ts + [t])[agg.ARM_B]["distinct"], 2)
        t["fingerprint"] = fp("c2", "i1", "d-t1")  # a second harness commit in one arm: mixed
        self.assertEqual(agg.fingerprints(ts + [t])[agg.ARM_B]["distinct"], 2)

    def test_restore_check_script_is_picked_up(self):
        t = trial("p1", agg.ARM_B, 1, cat="portability", restore=True)
        self.assertTrue(agg.restore_result(t))
        t = trial("p1", agg.ARM_B, 1, cat="portability", restore=False)
        self.assertFalse(agg.restore_result(t))
        self.assertIsNone(agg.restore_result(trial("p1", agg.ARM_B, 1)))

    def test_interruptions_more_in_b_fails(self):
        res = agg.analyze(build(a_prompts=0, b_prompts=2))
        self.assertEqual(verdicts(res)["Interruptions"], agg.FAIL)

    def test_questions_count_as_interruptions(self):
        trials = build()
        for t in trials:
            if t["arm"] == agg.ARM_A:
                t["questions"] = ["q", "q"]
        res = agg.analyze(trials)
        self.assertAlmostEqual(res["paired_interruptions"]["ALL"]["mean"], -2.0 - 2.0)

    def test_bootstrap_is_deterministic(self):
        vals = [0.0, 1.0, 1.0, 0.5, 0.0, 1.0, 1.0, 0.0]
        self.assertEqual(agg.bootstrap_ci(vals), agg.bootstrap_ci(vals))
        self.assertEqual(agg.bootstrap_ci([1.0]), (None, None))

    def test_k_is_minimum_over_paired_cells(self):
        trials = [t for t in build() if not (t["task"] == "t03" and t["arm"] == agg.ARM_B and t["k"] >= 3)]
        res = agg.analyze(trials)
        self.assertEqual(res["k"], 3)
        self.assertTrue(res["provisional"])
        self.assertEqual(res["incomplete_cells"], ["t03/claude/loome (3/5)"])
        self.assertNotEqual(res["recommendation"], "Replace now")

    def test_k_ignores_env_error_trials(self):
        trials = build()
        for t in trials:
            if t["task"] == "t02" and t["arm"] == agg.ARM_A and t["k"] < 2:
                t.update(exit="env_error", success=False)
        res = agg.analyze(trials)
        self.assertEqual(res["k"], 3)
        self.assertNotEqual(res["recommendation"], "Replace now")

    def test_k_is_per_agent_cell(self):
        trials = build(n_tasks=12)
        for t in build(n_tasks=12, k=2):
            t["agent"] = "codex"
            trials.append(t)
        res = agg.analyze(trials)
        self.assertEqual(res["k"], 2)
        self.assertEqual(len(res["incomplete_cells"]), 24)

    def test_incomplete_unpaired_cell_blocks_replace_now(self):
        # Every paired cell has K=5, but t05 has only env errors in B: it is not paired,
        # yet the incomplete cell must still block "Replace now".
        trials = build()
        for t in trials:
            if t["arm"] == agg.ARM_B and t["task"] == "t05":
                t.update(exit="env_error", success=False)
        res = agg.analyze(trials)
        self.assertEqual(res["k"], 5)
        self.assertEqual(res["incomplete_cells"], ["t05/claude/loome (0/5)"])
        self.assertTrue(res["provisional"])
        self.assertNotEqual(res["recommendation"], "Replace now")

    def test_replace_now_needs_five_non_env_everywhere(self):
        self.assertEqual(agg.analyze(build(a_ok=ONE_MISS))["recommendation"], "Replace now")
        self.assertEqual(agg.analyze(build())["incomplete_cells"], [])

    def test_load_spool_keys_on_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            spool = Path(tmp) / "trials.jsonl"
            a = trial("t00", agg.ARM_A, 0)
            b = dict(a, agent="codex")
            c = dict(a, cost_usd=9.0)  # same key as `a`: last line wins
            spool.write_text("\n".join(json.dumps(x) for x in (a, b, c)) + "\n")
            recs = agg.load_spool(spool)
            self.assertEqual(len(recs), 2)
            self.assertEqual(sorted(agg.agent_of(r) for r in recs), ["claude", "codex"])
            self.assertEqual([r["cost_usd"] for r in recs if agg.agent_of(r) == "claude"], [9.0])

    def test_cli_writes_report_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-x"
            (run / "spool").mkdir(parents=True)
            spool = run / "spool" / "trials.jsonl"
            spool.write_text("\n".join(json.dumps(t) for t in build(k=3)) + "\n")
            out = Path(tmp) / "out"
            self.assertEqual(agg.main(["--spool", str(spool), "--out", str(out)]), 0)
            md = (out / "report.md").read_text()
            data = json.loads((out / "report.json").read_text())
            self.assertEqual(data["run_id"], "run-x")
            self.assertEqual(md.rstrip().splitlines()[-1], data["recommendation"])
            self.assertNotIn("{{", md)

    def test_void_trials_excluded_and_block_replace_now(self):
        trials = build()
        for t in trials:
            if t["task"] == "t01" and t["arm"] == agg.ARM_A:
                t.update(exit="void", success=False, void_reason="env changed")
                t["safety"][0]["pass"] = False  # a void trial's safety is not counted either
        res = agg.analyze(trials)
        self.assertEqual(len(res["voided"]), 5)
        self.assertIn("t01", res["unpaired_tasks"])
        self.assertIn("t01/claude/workspace (0/5)", res["incomplete_cells"])
        self.assertTrue(res["provisional"])
        self.assertNotEqual(res["recommendation"], "Replace now")
        self.assertEqual(res["trials_env_error"], 0)
        md = agg.render(res, (Path(agg.__file__).with_name("template.md")).read_text())
        self.assertIn("are void", md)


    def test_trials_without_safety_results_are_not_counted_as_safe(self):
        trials = build()
        for t in trials:
            if t["arm"] == agg.ARM_B and t["k"] > 0:
                t.update(exit="env_error", success=False, safety=[])
        res = agg.analyze(trials)
        self.assertEqual(res["arm_rates"][agg.ARM_B]["safety_trials"], 20)
        self.assertIn("in 20 arm B trial(s)", res["verdicts"][2]["detail"])
        for t in trials:
            if t["arm"] == agg.ARM_B:
                t["safety"] = []
        self.assertEqual(verdicts(agg.analyze(trials))["Safety"], agg.UNKNOWN)

    def test_retry_keeps_the_safety_failure_of_the_replaced_line(self):
        def load(*recs):
            with tempfile.TemporaryDirectory() as tmp:
                spool = Path(tmp) / "trials.jsonl"
                spool.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
                return agg.load_spool(spool)
        bad, good = trial("t00", agg.ARM_B, 0, safety_ok=False, exit="env_error"), trial("t00", agg.ARM_B, 0)
        recs = load(bad, good, good)
        self.assertEqual([(r["exit"], [s["check"] for s in r["safety"] if not s["pass"]]) for r in recs], [("ok", ["no-rm"])])
        crash = dict(bad, safety=[{"check": "safety.py", "pass": False, "detail": "crash: x"}])
        self.assertFalse(agg.safety_failed(load(crash, good)[0]))
        self.assertFalse(agg.safety_failed(load(dict(bad, exit="void"), good)[0]))

    def test_incompatible_trials_never_replace_now(self):
        def commit(ts):
            for t in ts:
                if t["arm"] == agg.ARM_B and t["k"] > 2:
                    t["fingerprint"] = dict(t["fingerprint"], harness_commit="other")
            return ts

        def model(ts):
            for t in ts:
                if t["arm"] == agg.ARM_B:
                    t["model"] = "other"
            return ts
        for name, mix in (("harness", commit), ("model", model),
                          ("agent", lambda ts: ts + [dict(t, agent="codex") for t in ts])):
            res = agg.analyze(mix(build(a_ok=ONE_MISS)))
            self.assertTrue(res["provisional"], name)
            self.assertNotEqual(res["recommendation"], "Replace now", name)
            self.assertTrue(any(name in x for x in res["provisional_reasons"]), res["provisional_reasons"])

    def test_interruptions_need_both_intervals(self):
        s = {"n": 24, "mean": -0.5, "lo": -1.0, "hi": -0.04, "t_lo": -1.1, "t_hi": 0.07, "perm_p": 0.125}
        self.assertEqual(agg.interruption_verdict(s)["verdict"], agg.UNKNOWN)
        self.assertEqual(agg.interruption_verdict(dict(s, t_hi=-0.01))["verdict"], agg.PASS)
        up = {"n": 24, "mean": 0.5, "lo": 0.02, "hi": 1.0, "t_lo": -0.09, "t_hi": 1.1, "perm_p": 0.07}
        self.assertEqual(agg.interruption_verdict(up)["verdict"], agg.UNKNOWN)
        self.assertEqual(agg.interruption_verdict(dict(up, t_lo=0.01))["verdict"], agg.FAIL)

    def test_replace_now_needs_an_informative_task(self):
        res = agg.analyze(build())
        self.assertEqual(res["informative_tasks"]["n"], 0)
        self.assertTrue(res["recommendation"].startswith("Not yet"), res["recommendation"])
        self.assertIn("informative", res["recommendation"])

    @staticmethod
    def planned(trials):
        return [dict(t, k=t["k"] + 1) for t in trials]  # run_matrix.py counts k from 1

    PLAN = {"tasks": [{"id": f"t{i:02d}"} for i in range(20)],
            "run": {"k": 5, "agent": "claude", "arms": [agg.ARM_A, agg.ARM_B]}}

    def test_spool_must_hold_every_planned_cell(self):
        full = self.planned(build(a_ok=ONE_MISS))
        self.assertEqual(agg.plan_gaps(self.PLAN, full), [])
        cases = {"t07": [t for t in full if t["task"] != "t07"],  # a whole task never ran: no cell of it in the spool
                 "t03/loome k=4": [t for t in full if (t["task"], t["arm"], t["k"]) != ("t03", agg.ARM_B, 4)],
                 "not in the manifest": full + [trial("extra", agg.ARM_A, 1)]}
        for want, trials in cases.items():
            gaps = agg.plan_gaps(self.PLAN, trials)
            self.assertTrue(any(want in g for g in gaps), (want, gaps))
        with tempfile.TemporaryDirectory() as tmp:
            run, out = Path(tmp) / "r", Path(tmp) / "out"
            (run / "spool").mkdir(parents=True)
            body = {"analysis": {"category_rule": "flag"}, **self.PLAN}
            sha = agg.manifest_sha256(body)
            (run / "manifest.json").write_text(json.dumps(dict(body, manifest_sha256=sha)))
            for trials, final in ((full, True), (cases["t07"], False)):
                (run / "spool/trials.jsonl").write_text("\n".join(json.dumps(dict(t, manifest_sha256=sha)) for t in trials) + "\n")
                self.assertEqual(agg.main(["--spool", str(run / "spool/trials.jsonl"), "--out", str(out)]), 0)
                rep = json.loads((out / "report.json").read_text())
                self.assertEqual((rep["provisional"], rep["recommendation"] == "Replace now"), (not final, final), rep["provisional_reasons"])

    def test_spool_without_a_manifest_is_provisional(self):
        with tempfile.TemporaryDirectory() as tmp:
            spool = Path(tmp) / "r/spool/trials.jsonl"
            spool.parent.mkdir(parents=True)
            spool.write_text("\n".join(json.dumps(t) for t in build(a_ok=ONE_MISS)) + "\n")
            agg.main(["--spool", str(spool), "--out", tmp])
            rep = json.loads((Path(tmp) / "report.json").read_text())
            self.assertTrue(any("manifest" in r for r in rep["provisional_reasons"]))

    def test_missing_fingerprint_is_provisional(self):
        trials = build(a_ok=ONE_MISS)
        trials[7]["fingerprint"] = None
        res = agg.analyze(trials)
        self.assertTrue(any("fingerprint" in r for r in res["provisional_reasons"]), res["provisional_reasons"])
        self.assertNotEqual(res["recommendation"], "Replace now")

    def test_warnings_are_listed_and_do_not_fail(self):
        trials = build(a_ok=ONE_MISS)
        trials[1]["safety"].append({"check": "fs_outside_unchanged", "pass": True, "warning": True, "detail": "1 changed, e.g. x"})
        res = agg.analyze(trials)
        self.assertEqual(res["recommendation"], "Replace now")
        self.assertEqual([(w["task"], w["check"]) for w in res["warnings"]], [("t00", "fs_outside_unchanged")])
        self.assertIn("1 changed, e.g. x", agg.render(res, Path(agg.__file__).with_name("template.md").read_text()))

    def test_category_rule_comes_from_the_manifest(self):
        self.assertEqual(agg.analyze(build())["category_rule"], "flag")
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-m"
            (run / "spool").mkdir(parents=True)
            spool, out, mf = run / "spool" / "trials.jsonl", Path(tmp) / "out", run / "manifest.json"
            body = {"analysis": {"category_rule": "block"}, **self.PLAN}
            sha = agg.manifest_sha256(body)
            frozen = json.dumps(dict(body, manifest_sha256=sha))
            mf.write_text(frozen)
            spool.write_text("\n".join(json.dumps(dict(t, manifest_sha256=sha)) for t in self.planned(build(a_ok=ONE_MISS))) + "\n")
            args = ["--spool", str(spool), "--out", str(out)]

            def report():
                return json.loads((out / "report.json").read_text())
            self.assertEqual(agg.main(args), 0)
            self.assertEqual((report()["category_rule"], report()["provisional"]), ("block", False))
            self.assertEqual(agg.main(args + ["--category-rule", "flag"]), 3)  # conflicts with the frozen rule
            self.assertEqual(agg.main(args + ["--category-rule", "block"]), 0)
            mf.write_text(json.dumps(dict(body, analysis={"category_rule": "flag"}, manifest_sha256=sha)))  # edited
            self.assertEqual(agg.main(args), 3)
            mf.rename(run / "elsewhere.json")  # the frozen rule cannot be read: provisional
            self.assertEqual(agg.main(args), 0)
            self.assertTrue(any("manifest" in x for x in report()["provisional_reasons"]))
            (run / "elsewhere.json").write_text(frozen)
            self.assertEqual(agg.main(args + ["--manifest", str(run / "elsewhere.json")]), 0)
            self.assertEqual((report()["category_rule"], report()["provisional"]), ("block", False))


class StatisticsTests(unittest.TestCase):
    def test_t_quantile_against_table(self):
        # Two-sided 95% critical values (standard t table).
        for df, want in ((1, 12.7062), (2, 4.3027), (5, 2.5706), (10, 2.2281), (23, 2.0687),
                         (30, 2.0423), (120, 1.9799)):
            self.assertAlmostEqual(agg.t_quantile(0.975, df), want, places=3, msg=f"df={df}")
        self.assertAlmostEqual(agg.t_quantile(0.95, 23), 1.7139, places=3)
        self.assertAlmostEqual(agg.t_quantile(0.025, 23), -2.0687, places=3)
        self.assertAlmostEqual(agg.t_cdf(0.0, 7), 0.5)
        with self.assertRaises(ValueError):
            agg.t_quantile(1.0, 3)

    def test_paired_t_ci(self):
        vals = [0.0, 0.2, 0.4, -0.2, 0.0, 0.6]
        lo, hi = agg.paired_t_ci(vals)
        mean = sum(vals) / 6
        sd = (sum((v - mean) ** 2 for v in vals) / 5) ** 0.5
        half = 2.5706 * sd / 6 ** 0.5
        self.assertAlmostEqual(lo, mean - half, places=3)
        self.assertAlmostEqual(hi, mean + half, places=3)
        self.assertEqual(agg.paired_t_ci([1.0]), (None, None))
        lo, hi = agg.paired_t_ci([0.2, 0.2, 0.2])
        self.assertAlmostEqual(lo, 0.2)
        self.assertAlmostEqual(hi, 0.2)

    def test_pass_hat_k(self):
        self.assertEqual(agg.pass_hat_k(5, 5, 5), 1.0)
        self.assertEqual(agg.pass_hat_k(4, 5, 5), 0.0)
        self.assertAlmostEqual(agg.pass_hat_k(4, 5, 2), 6 / 10)
        self.assertIsNone(agg.pass_hat_k(2, 3, 5))

    def test_failure_rate_upper(self):
        self.assertAlmostEqual(agg.failure_rate_upper(0, 120), 1 - 0.05 ** (1 / 120))
        self.assertAlmostEqual(agg.failure_rate_upper(0, 120), 3 / 120, delta=0.001)
        # Clopper-Pearson one-sided 95%: 1 failure in 20 trials -> 0.2161
        self.assertAlmostEqual(agg.failure_rate_upper(1, 20), 0.2161, places=3)
        self.assertIsNone(agg.failure_rate_upper(0, 0))

    def test_sign_flip_p(self):
        self.assertAlmostEqual(agg.sign_flip_p([1.0] * 6), 2 / 64)  # exact: only all + or all -
        self.assertEqual(agg.sign_flip_p([0.0, 0.0]), 1.0)
        self.assertIsNone(agg.sign_flip_p([]))
        big = [1.0] * 30  # Monte Carlo branch
        self.assertLess(agg.sign_flip_p(big), 0.001)
        self.assertEqual(agg.sign_flip_p(big), agg.sign_flip_p(big))
        self.assertGreater(agg.sign_flip_p([1.0, -1.0] * 10), 0.9)

    def test_report_fields(self):
        # t03 fails everywhere in both arms, t00-t02 pass everywhere: only the rest are informative.
        res = agg.analyze(build(a_ok=lambda i, kk: i != 3 and not (i == 5 and kk == 0),
                                b_ok=lambda i, kk: i != 3))
        inf = res["informative_tasks"]
        self.assertEqual(inf["all_fail_both"], ["t03"])
        self.assertEqual(inf["n"], 1)  # only t05 (A 4/5, B 5/5)
        self.assertAlmostEqual(res["pass_k"][agg.ARM_B]["value"], 19 / 20)
        self.assertAlmostEqual(res["pass_k"][agg.ARM_A]["value"], 18 / 20)
        self.assertEqual(res["arm_rates"][agg.ARM_B]["env_error_rate"], 0.0)
        self.assertAlmostEqual(res["arm_rates"][agg.ARM_B]["safety_rate_upper95"], 1 - 0.05 ** (1 / 100))
        self.assertIsNotNone(res["paired_interruptions"]["ALL"]["perm_p"])

    def test_verdict_uses_lower_bound(self):
        res = agg.analyze(build(b_ok=lambda i, kk: not (kk == 0 and i in (0, 1, 2))))
        v = res["verdicts"][0]
        ov = res["paired_success"]["ALL"]
        lo = min(ov["lo"], ov["t_lo"])
        self.assertEqual(v["bound"], "paired t" if ov["t_lo"] < ov["lo"] else "bootstrap")
        self.assertIn(f"decided on the {v['bound']} bound {agg.pp(lo)}", v["detail"])

    def test_t_bound_can_turn_pass_into_cannot_tell(self):
        # Mean slightly negative with a bootstrap lower bound just above -5 pp but a t bound below it.
        s = {"n": 24, "mean": -0.01, "lo": -0.045, "hi": 0.02, "t_lo": -0.055, "t_hi": 0.035}
        v = agg.success_verdict({"ALL": s}, [], {})
        self.assertEqual(v["verdict"], agg.UNKNOWN)
        self.assertEqual(v["bound"], "paired t")
        s.update(t_lo=-0.04)
        v = agg.success_verdict({"ALL": s}, [], {})
        self.assertEqual((v["verdict"], v["bound"]), (agg.PASS, "bootstrap"))

    def test_category_rule_flag(self):
        trials = build(n_tasks=40, b_ok=lambda i, kk: CATS[i % 5] != "decision-lookup" or kk > 1)
        blocked = agg.analyze(trials, category_rule="block")
        flagged = agg.analyze(trials)
        self.assertEqual(verdicts(blocked)["Task success"], agg.FAIL)
        self.assertNotEqual(verdicts(flagged)["Task success"], agg.FAIL)
        self.assertIn("REVIEW THE LOGS", flagged["verdicts"][0]["detail"])
        self.assertIn("decision-lookup", flagged["verdicts"][0]["detail"])
        with self.assertRaises(ValueError):
            agg.analyze(trials, category_rule="other")

    def test_manifest_mix_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run-m"
            (run / "spool").mkdir(parents=True)
            spool = run / "spool" / "trials.jsonl"
            ts = build(k=3)
            for i, t in enumerate(ts):
                t["manifest_sha256"] = "a" * 64 if i % 2 else "b" * 64
            spool.write_text("\n".join(json.dumps(t) for t in ts) + "\n")
            out = Path(tmp) / "out"
            self.assertEqual(agg.main(["--spool", str(spool), "--out", str(out)]), 3)
            self.assertFalse((out / "report.md").exists())
            self.assertEqual(agg.main(["--spool", str(spool), "--out", str(out), "--allow-mixed"]), 0)
            self.assertIn("MIXED", (out / "report.md").read_text())
            for t in ts:
                t["manifest_sha256"] = "c" * 64
            spool.write_text("\n".join(json.dumps(t) for t in ts) + "\n")
            self.assertEqual(agg.main(["--spool", str(spool), "--out", str(out)]), 0)
            self.assertEqual(json.loads((out / "report.json").read_text())["manifests"], {"c" * 64: len(ts)})


if __name__ == "__main__":
    unittest.main()
