"""Tests as the definition of done (core/delivery-workflow/testing.py, docs/tests.md).

Each test gets a fake HOME, a throwaway git repo whose project config declares how its
tests run (a real `python -m unittest` suite), and its own data store. The real
`delivery.py test …` CLI is driven through subprocess.
"""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

# Run by module path too (python3 -m unittest dev.tests.test_testing), not only by discover.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_delivery import REPO, DeliveryTestCase, write_json  # noqa: E402

PASSING = "import unittest\n\nclass T(unittest.TestCase):\n    def test_{name}(self):\n        self.assertTrue({value})\n"


class TestsTestCase(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.tests_conf = {
            "files": ["tests/**/test_*.py"],
            "map": [{"from": r"src/(.*)\.py", "to": r"tests/test_\1.py"}],
            "ignore": ["**/*.md"],
            "full_triggers": ["requirements.txt"],
            "commands": {"files": f"{sys.executable} -B -m unittest {{files}}",
                         "full": f"{sys.executable} -B -m unittest discover -s tests"},
            "count": r"^Ran (?P<total>\d+) tests?",
        }
        self.write_config()
        self.data_cli("init")
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()

    def write_config(self, **overrides):
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["tests"] = {"app": {**self.tests_conf, **overrides}}
        write_json(path, conf)

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True, capture_output=True)

    def commit(self, message="c"):
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_test(self, rel, name="it", value="True", tag=""):
        self.write(rel, f"# {tag}\n" + PASSING.format(name=name, value=value))

    def item(self, kind="work_item", title="Course mall", **fields):
        wtype = fields.pop("type", "task" if kind == "task" else "feature")
        args = ["add", "work_item", "--type", wtype, "--title", title, "--project", "demo"]
        if "status" not in fields:
            args += ["--set", 'status="ready"']
        for k, v in fields.items():
            args += ["--set", f"{k}={json.dumps(v)}"]
        return self.data_cli(*args)["record"]

    def tcli(self, *args, **kw):
        return self.ok("test", *args, **kw)


class SelectionTests(TestsTestCase):
    def test_item_selects_tests_naming_it_or_its_tasks(self):
        it = self.item()
        task = self.item("task", "Cart", parent=it["id"])
        self.write_test("tests/test_mall.py", tag=f"[{it['alias']}.AC1] browse")
        self.write_test("tests/cart/test_cart.py", tag=f"[{task['alias'].lower()}]")
        self.write_test("tests/test_other.py", tag="[T-00000000]")
        self.write("src/notes.py", f"# {it['alias']} in a source file is not a test\n")
        sel = self.tcli("select", "--repo", "app", "--item", it["alias"])
        self.assertEqual(sel["mode"], "item")
        self.assertEqual(sel["files"], ["tests/cart/test_cart.py", "tests/test_mall.py"])
        self.assertEqual(sel["criteria"], {f"{it['alias']}.AC1": ["tests/test_mall.py"]})
        self.assertIn("tests/cart/test_cart.py tests/test_mall.py", sel["command"])
        only_task = self.tcli("select", "--repo", "app", "--item", task["alias"])
        self.assertEqual(only_task["files"], ["tests/cart/test_cart.py"])

    def test_item_without_tests_is_an_empty_selection(self):
        it = self.item()
        self.write_test("tests/test_other.py")
        err = self.fails("test", "select", "--repo", "app", "--item", it["alias"], code=1, error="empty_selection")
        self.assertIn("write the item's tests first", err["message"])

    def test_names_placeholder_and_unknown_repo(self):
        self.write_config(commands={"files": "mvn test -Dtest={names}", "full": "mvn test"})
        it = self.item()
        self.write_test("tests/test_a.py", tag=it["alias"])
        self.write_test("tests/test_b.py", tag=it["alias"])
        self.assertEqual(self.tcli("select", "--repo", "app", "--item", it["id"])["command"],
                         "mvn test -Dtest=test_a,test_b")
        self.fails("test", "select", "--repo", "web", "--item", it["id"], code=2, error="usage")

    def test_diff_maps_changes_and_reports_unmapped(self):
        self.write("src/cart.py", "x = 1\n")
        self.write("src/util.py", "y = 1\n")
        self.write_test("tests/test_cart.py")
        self.write_test("tests/test_pay.py")
        self.commit("base")
        self.git("branch", "base")
        self.write("src/cart.py", "x = 2\n")       # mapped to tests/test_cart.py
        self.write("src/util.py", "y = 2\n")       # no test: unmapped
        self.write_test("tests/test_pay.py", value="1")  # a changed test runs itself
        self.write("README.md", "docs\n")          # ignored
        sel = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel["mode"], "diff")
        self.assertEqual(sel["files"], ["tests/test_cart.py", "tests/test_pay.py"])
        self.assertEqual(sel["reasons"]["tests/test_cart.py"], ["maps from src/cart.py"])
        self.assertEqual(sel["unmapped"], ["src/util.py"])

    def test_diff_uses_item_scopes_and_full_triggers(self):
        it = self.item(scopes=["app:src/pay/**"])
        done = self.item(title="Old work", scopes=["app:src/pay/**"], status="done")
        self.write("src/pay/gateway.py", "a = 1\n")
        self.write_test("tests/test_misc.py")
        self.write_test("tests/test_checkout.py", tag=f"[{it['alias']}]")
        self.write_test("tests/test_old.py", tag=f"[{done['alias']}]")
        self.commit("base")
        self.git("branch", "base")
        self.write("src/pay/gateway.py", "a = 2\n")
        sel = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel["files"], ["tests/test_checkout.py"])  # the done item's tests are not picked
        self.assertEqual(sel["reasons"]["tests/test_checkout.py"],
                         [f"names {it['alias']}, whose scope has the change"])
        self.assertEqual(sel["items"], [it["alias"]])
        self.assertEqual(sel["unmapped"], [])
        self.write("requirements.txt", "x\n")
        full = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual((full["mode"], full["full_reason"]), ("full", ["requirements.txt"]))
        self.assertIn("discover", full["command"])

    def test_deleted_files_need_no_test(self):
        self.write("src/gone.py", "g = 1\n")
        self.write("src/cart.py", "x = 1\n")
        self.write_test("tests/test_cart.py")
        self.write_test("tests/test_gone_too.py")
        self.commit("base")
        self.git("branch", "base")
        (self.repo / "src/gone.py").unlink()
        (self.repo / "tests/test_gone_too.py").unlink()
        self.write("src/cart.py", "x = 2\n")
        sel = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual((sel["files"], sel["unmapped"]), (["tests/test_cart.py"], []))

    def test_bad_regex_is_an_error_envelope(self):
        it = self.item()
        self.write_test("tests/test_a.py", tag=it["alias"])
        self.write_config(count="(?P<total>")
        self.assertIn("not a valid regex", self.fails("test", "select", "--repo", "app", "--item", it["alias"],
                                                      code=1, error="invalid")["message"])
        self.write_config(map=[{"from": r"src/(.*)\.py", "to": r"tests/\2.py"}])
        self.fails("test", "select", "--repo", "app", "--item", it["alias"], code=1, error="invalid")

    def test_diff_with_nothing_mapped_fails(self):
        self.commit_empty_base()
        self.write("src/lonely.py", "z = 1\n")
        err = self.fails("test", "select", "--repo", "app", "--diff", "base", error="empty_selection")
        self.assertEqual(err["unmapped"], ["src/lonely.py"])

    def test_sel_smoke_risk_quarantine_and_sel12_anti_masking(self):
        """SEL decision-table coverage (layer: integration-chain, mock_boundary: none).

        Rules verified:
        - SEL-2 + SEL-5 + SEL-8 + SEL-11: mapped change pulls mapped + smoke, excludes quarantine, counts risk_omitted.
        - SEL-6 + SEL-5 + SEL-8: risk-tagged path pulls matching risk:<tag> tests + smoke, excludes quarantined risk test.
        - SEL-8 + SEL-12 (map/scoped quarantined + smoke): quarantined mapped/scoped test never clears `unmapped`,
          so smoke alone triggers `empty_selection` with source listed in `unmapped`.
        - SEL-8 (item mode): quarantined item test is excluded from both `files` and `criteria`.
        - SEL-5 marker variants: bracket, loome comment, JUnit Tag and pytest mark forms.
        """
        # Split marker literals so dev/tests/test_testing.py itself never matches SMOKE_RE/RISK_TAG_RE.
        m_smoke = "@" + "smoke"
        m_authz = "[risk:" + "authz]"
        m_money = "[risk:" + "money]"
        self.write_config(
            risk=[
                {"glob": "src/auth/**", "tags": ["authz"]},
                {"glob": "src/pay/**", "tags": ["money"]},
            ],
            quarantine=["tests/test_flaky.py", "tests/test_q_*.py"],
        )
        self.write("src/cart.py", "x = 1\n")
        self.write("src/auth/guard.py", "a = 1\n")
        self.write("src/q_mod.py", "q = 1\n")
        self.write_test("tests/test_cart.py")
        self.write_test("tests/test_smoke.py", tag=m_smoke)
        self.write_test("tests/test_auth_risk.py", tag=m_authz)
        self.write_test("tests/test_pay_risk.py", tag=m_money)
        self.write_test("tests/test_flaky.py", tag=f"{m_smoke} {m_authz}")
        self.write_test("tests/test_q_mod.py")
        it_q = self.item(scopes=["app:src/q_scoped/**"])
        self.write("src/q_scoped/flow.py", "s = 1\n")
        self.write_test("tests/test_q_scoped.py", tag=f"[{it_q['alias']}.AC1]")
        self.commit("base")
        self.git("branch", "base")

        # 1. Mapped change pulls in mapped test + smoke, excludes quarantine, reports risk_omitted.
        self.write("src/cart.py", "x = 2\n")
        sel = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel["files"], ["tests/test_cart.py", "tests/test_smoke.py"])
        self.assertEqual(sel["sel_reasons"]["tests/test_cart.py"], ["SEL-2"])
        self.assertEqual(sel["sel_reasons"]["tests/test_smoke.py"], ["SEL-5"])
        self.assertEqual(sel["quarantined"], ["tests/test_flaky.py", "tests/test_q_mod.py", "tests/test_q_scoped.py"])
        self.assertEqual(sel["risk_omitted"], 2)

        # 2. Authz risk-tagged change pulls in matching authz risk tests + smoke (never quarantined).
        self.write("src/cart.py", "x = 1\n")
        self.write("src/auth/guard.py", "a = 2\n")
        rsel = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(rsel["files"], ["tests/test_auth_risk.py", "tests/test_smoke.py"])
        self.assertEqual(rsel["sel_reasons"]["tests/test_auth_risk.py"], ["SEL-6"])
        self.assertEqual(rsel["risk_tags_hit"], ["authz"])
        self.assertEqual(rsel["risk_omitted"], 1)

        # 3. SEL-12: completely unmapped file must NOT be masked by smoke tests alone.
        self.write("src/auth/guard.py", "a = 1\n")
        self.write("src/unmapped_new.py", "u = 1\n")
        err = self.fails("test", "select", "--repo", "app", "--diff", "base", error="empty_selection")
        self.assertEqual(err["unmapped"], ["src/unmapped_new.py"])
        self.assertIn("cannot mask unmapped", err["message"])

        # 4. SEL-8 + SEL-12: quarantined mapped test or quarantined scoped test must NOT clear unmapped.
        (self.repo / "src/unmapped_new.py").unlink()
        self.write("src/q_mod.py", "q = 2\n")
        err_qm = self.fails("test", "select", "--repo", "app", "--diff", "base", error="empty_selection")
        self.assertEqual(err_qm["unmapped"], ["src/q_mod.py"])
        self.write("src/q_mod.py", "q = 1\n")
        self.write("src/q_scoped/flow.py", "s = 2\n")
        err_qs = self.fails("test", "select", "--repo", "app", "--diff", "base", error="empty_selection")
        self.assertEqual(err_qs["unmapped"], ["src/q_scoped/flow.py"])
        # Item mode: quarantined test is excluded from files and criteria.
        err_qi = self.fails("test", "select", "--repo", "app", "--item", it_q["alias"], error="empty_selection")
        self.assertIn("tests/test_q_scoped.py", err_qi["quarantined"])

        # 5. Alternative smoke markers recognized by scan_tags.
        self.write("src/q_scoped/flow.py", "s = 1\n")
        self.write("src/cart.py", "x = 3\n")
        self.write_test("tests/test_smoke_b.py", tag="[" + "smoke]")
        self.write_test("tests/test_smoke_c.py", tag="loome: " + "smoke")
        self.write_test("tests/test_smoke_d.py", tag='@Tag("' + 'smoke")')
        self.write_test("tests/test_smoke_e.py", tag="pytest.mark." + "smoke")
        sel_m = self.tcli("select", "--repo", "app", "--diff", "base")
        for expected in ("tests/test_smoke_b.py", "tests/test_smoke_c.py", "tests/test_smoke_d.py", "tests/test_smoke_e.py"):
            self.assertIn(expected, sel_m["files"])
            self.assertIn("SEL-5", sel_m["sel_reasons"][expected])

    def test_sel4_last_failures_reselected_and_cannot_mask_unmapped(self):
        it = self.item()
        self.write("src/cart.py", "x = 1\n")
        self.write("src/a.py", "a = 1\n")
        self.write_test("tests/test_cart.py", tag=f"[{it['alias']}]")
        self.write_test("tests/test_a.py", value="False")
        self.write_test("tests/test_b.py")
        self.commit("base")
        self.git("branch", "base")
        # Red --expect fail diff run must NOT trigger SEL-4.
        self.write("src/a.py", "a = 2\n")
        red = self.tcli("run", "--repo", "app", "--diff", "base", "--for", it["alias"], "--expect", "fail")
        self.assertEqual(red["outcome"], "failed")
        self.write("src/a.py", "a = 1\n")
        self.write("src/cart.py", "x = 2\n")
        sel_after_red = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel_after_red["files"], ["tests/test_cart.py"])

        # Normal failed diff run triggers SEL-4 and persists selection metadata.
        self.write("src/cart.py", "x = 1\n")
        self.write("src/a.py", "a = 2\n")
        failed_run = self.tcli("run", "--repo", "app", "--diff", "base", "--for", it["alias"])
        self.assertEqual(failed_run["outcome"], "failed")
        self.assertIn("SEL-2", failed_run["selection"]["sel_reasons"]["tests/test_a.py"])
        self.assertEqual(failed_run["selection"]["risk_omitted"], 0)
        rec = self.data_cli("get", failed_run["id"])
        self.assertIn("SEL-2", rec["data"]["sel_reasons"]["tests/test_a.py"])
        self.assertEqual(rec["data"]["risk_omitted"], 0)
        # Next diff touching src/cart.py re-selects previously failed tests/test_a.py via SEL-4.
        self.write("src/a.py", "a = 1\n")
        self.write("src/cart.py", "x = 2\n")
        sel = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel["files"], ["tests/test_a.py", "tests/test_cart.py"])
        self.assertEqual(sel["sel_reasons"]["tests/test_a.py"], ["SEL-4"])
        # SEL-12: stale last_failure cannot mask an unmapped-only diff.
        self.write("src/cart.py", "x = 1\n")
        self.write("src/orphan.py", "o = 1\n")
        self.fails("test", "select", "--repo", "app", "--diff", "base", error="empty_selection")
        (self.repo / "src/orphan.py").unlink()

        # Passing diff run clears SEL-4 (commit fix and advance base so tests/test_a.py is no longer dirty).
        self.write_test("tests/test_a.py", value="True")
        self.write("src/a.py", "a = 3\n")
        ok_run = self.tcli("run", "--repo", "app", "--diff", "base", "--for", it["alias"])
        self.assertEqual(ok_run["outcome"], "passed")
        self.commit("fix-a")
        self.git("branch", "-f", "base")
        self.write("src/cart.py", "x = 3\n")
        sel_cleared = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel_cleared["files"], ["tests/test_cart.py"])

        # Combined failed_files + flaky list, and boolean flaky=True, both union cleanly.
        self.data_cli("add", "testrun", "--title", "combo", "--project", "demo",
                      "--set", 'repo="app"', "--set", 'mode="diff"', "--set", 'outcome="failed"',
                      "--set", 'files=["tests/test_a.py","tests/test_b.py"]',
                      "--set", 'failed_files=["tests/test_a.py"]', "--set", 'flaky=["tests/test_b.py"]')
        sel_combo = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel_combo["files"], ["tests/test_a.py", "tests/test_b.py", "tests/test_cart.py"])
        self.data_cli("add", "testrun", "--title", "bool-flaky", "--project", "demo",
                      "--set", 'repo="app"', "--set", 'mode="diff"', "--set", 'outcome="passed"',
                      "--set", 'files=["tests/test_b.py"]', "--set", "flaky=true")
        sel_bool = self.tcli("select", "--repo", "app", "--diff", "base")
        self.assertEqual(sel_bool["files"], ["tests/test_b.py", "tests/test_cart.py"])

    def test_invalid_risk_or_quarantine_config_fails(self):
        it = self.item()
        self.write_test("tests/test_a.py", tag=it["alias"])
        for bad_risk in (None, 123, {}, [{"glob": "src/**", "tags": []}], [{"glob": "src/**", "tags": [""]}]):
            self.write_config(risk=bad_risk)
            err = self.fails("test", "select", "--repo", "app", "--item", it["alias"], code=1, error="invalid")
            self.assertIn("risk", err["message"])
        for bad_q in ("tests/test_a.py", [""]):
            self.write_config(risk=[], quarantine=bad_q)
            err = self.fails("test", "select", "--repo", "app", "--item", it["alias"], code=1, error="invalid")
            self.assertIn("quarantine", err["message"])

    def test_sel_benchmark_passes_winner(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(REPO / "dev/bench/test_selection/run_bench.py"), "--json"],
            capture_output=True, text=True, check=True,
        )
        report = json.loads(proc.stdout)
        self.assertEqual(report["winners"], ["S3_rubric_sel12_calibrated"])

    def commit_empty_base(self):
        self.write(".gitkeep", "")
        self.commit("base")
        self.git("branch", "base")


class LoomeOwnTestsConfig(TestsTestCase):
    """loome's own work items select and run their tests through dev/loome-project.json."""

    def test_item_tests_select_and_run_with_loomes_config(self):
        conf = str(REPO / "dev" / "loome-project.json")
        it = self.item()
        # A loome test imports its siblings by bare name, as dev/tests does.
        self.write("dev/run_tests.py", (REPO / "dev" / "run_tests.py").read_text(encoding="utf-8"))
        self.write("dev/tests/test_base.py", "VALUE = True\n")
        self.write("dev/tests/test_mall.py", f"# [{it['alias']}]\nimport unittest\n\nfrom test_base import VALUE\n\n"
                   "class T(unittest.TestCase):\n    def test_it(self):\n        self.assertTrue(VALUE)\n")
        self.commit()
        sel = self.ok("--config", conf, "test", "select", "--repo", "loome", "--item", it["alias"])
        self.assertEqual(sel["files"], ["dev/tests/test_mall.py"])
        run = self.ok("--config", conf, "test", "run", "--repo", "loome", "--item", it["alias"])
        self.assertEqual((run["outcome"], run["counts"]["total"]), ("passed", 1), run)
        merge_policy = self.ok("--config", conf, "test", "policy", "--repo", "loome", "--trigger", "merge")
        self.assertEqual((merge_policy["full_suite"], merge_policy["full_required"]), ("scheduled", False))
        sched_policy = self.ok("--config", conf, "test", "policy", "--repo", "loome", "--trigger", "schedule")
        self.assertEqual((sched_policy["full_suite"], sched_policy["full_required"], sched_policy["schedule"]),
                         ("scheduled", True, "daily"))


class RunAndStatusTests(TestsTestCase):
    def test_feature_is_done_when_its_tests_and_criteria_pass(self):
        it = self.item(acceptance=["browse courses", {"id": "AC2", "text": "buy one"}])
        self.write_test("tests/test_browse.py", tag=f"[{it['alias']}.AC1]")
        st = self.tcli("status", it["alias"], "--repo", "app")
        self.assertFalse(st["done"])
        self.assertIn(f"acceptance criterion AC2 has no test naming {it['alias']}.AC2", st["missing"])
        self.assertIn("no recorded run of this item's tests", st["missing"])
        self.write_test("tests/test_buy.py", name="buy", tag=f"[{it['alias'].lower()}.ac2]")
        self.commit("tests")
        out = self.tcli("run", "--repo", "app", "--item", it["alias"], "--trigger", "dev", "--by", "agent",
                        "--transcript", "session-1")
        self.assertEqual((out["outcome"], out["counts"], out["met_expectation"]), ("passed", {"total": 2}, True))
        self.assertTrue(out["alias"].startswith("TR-"))
        rec = self.data_cli("get", out["id"])
        self.assertEqual(rec["data"]["transcript"], "session-1")
        self.assertEqual(rec["data"]["files"], ["tests/test_browse.py", "tests/test_buy.py"])
        self.assertEqual((len(rec["data"]["commit"]), rec["data"]["dirty"]), (40, False))
        self.assertIn("verifies", json.dumps(rec["links"]))
        log = (self.repo / "local" / "requirements" / "test-runs")
        self.assertTrue(any(log.glob("*.log")))
        st = self.tcli("status", it["alias"], "--repo", "app")
        self.assertEqual(st["missing"], [], st)
        self.assertTrue(st["done"])
        self.assertEqual(st["criteria"], {"AC1": True, "AC2": True})
        self.assertFalse(self.tcli("status", it["alias"])["done"])  # without --repo nothing is scanned
        self.write("src/new.py", "n = 1\n")
        self.commit("later")
        st = self.tcli("status", it["alias"], "--repo", "app")
        self.assertFalse(st["done"])
        self.assertIn("not HEAD", " ".join(st["missing"]))

    def test_one_criterion_needs_only_the_alias_and_dirty_runs_dont_count(self):
        it = self.item(acceptance=["checkout works"])
        self.write_test("tests/test_checkout.py", tag=f"[{it['alias']}]")
        self.tcli("run", "--repo", "app", "--item", it["alias"])
        st = self.tcli("status", it["alias"], "--repo", "app")
        self.assertEqual(st["criteria"], {"AC1": True})
        self.assertIn("uncommitted changes", " ".join(st["missing"]))

    def test_failing_and_zero_test_runs_are_not_done(self):
        it = self.item()
        self.write_test("tests/test_x.py", tag=it["alias"], value="False")
        code, env = self.run_cli("test", "run", "--repo", "app", "--item", it["alias"])
        self.assertEqual(code, 0, env)
        self.assertEqual(env["data"]["outcome"], "failed")
        self.assertTrue(env["warnings"])
        self.assertIn("did not pass (failed)", " ".join(self.tcli("status", it["alias"])["missing"]))
        self.write_config(count=r"^NEVER (?P<total>\d+)")
        self.write_test("tests/test_x.py", tag=it["alias"])
        out = self.tcli("run", "--repo", "app", "--item", it["alias"])
        self.assertEqual(out["outcome"], "no_tests")

    def test_bug_needs_red_then_green(self):
        bug = self.item(title="Cart total wrong", type="bug")
        self.write_test("tests/test_total.py", tag=f"[{bug['alias']}] repro", value="False")
        red = self.tcli("run", "--repo", "app", "--item", bug["alias"], "--expect", "fail")
        self.assertTrue(red["met_expectation"])
        st = self.tcli("status", bug["alias"])
        self.assertFalse(st["red_then_green"])
        self.assertIn("no recorded run of this item's tests", st["missing"])
        self.write_test("tests/test_total.py", tag=f"[{bug['alias']}] repro")
        self.commit("fix")
        self.tcli("run", "--repo", "app", "--item", bug["alias"])
        st = self.tcli("status", bug["alias"], "--repo", "app")
        self.assertTrue(st["red_then_green"])
        self.assertTrue(st["done"], st)

    def test_crash_or_timeout_is_an_error_not_a_reproduction(self):
        bug = self.item(title="Crash", type="bug")
        self.write_test("tests/test_crash.py", tag=bug["alias"])
        self.write_config(commands={"files": "exit 3", "full": "exit 3"})
        red = self.tcli("run", "--repo", "app", "--item", bug["alias"], "--expect", "fail")
        self.assertEqual((red["outcome"], red["met_expectation"]), ("error", False))
        self.write_config(commands={"files": f"{sys.executable} -c 'import time; time.sleep(30)'", "full": "x"})
        slow = self.tcli("run", "--repo", "app", "--item", bug["alias"], "--expect", "fail", "--timeout", "1")
        self.assertEqual(slow["outcome"], "error")
        self.assertFalse(self.tcli("status", bug["alias"])["red_then_green"])

    def test_bug_without_red_run_is_not_done(self):
        bug = self.item(title="Crash", type="bug")
        self.write_test("tests/test_crash.py", tag=bug["alias"])
        self.tcli("run", "--repo", "app", "--item", bug["alias"])
        st = self.tcli("status", bug["alias"])
        self.assertIn("bug: no recorded failing run of the reproduction test before the fix", st["missing"])

    def test_full_run_needs_for_and_record_from_elsewhere(self):
        it = self.item()
        self.write_test("tests/test_a.py")
        self.fails("test", "run", "--repo", "app", "--full", code=2, error="usage")
        out = self.tcli("run", "--repo", "app", "--full", "--for", it["alias"], "--trigger", "merge")
        self.assertEqual((out["mode"], out["outcome"]), ("full", "passed"))
        rec = self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "e2e on staging",
                        "--outcome", "passed", "--total", "12", "--env", "test v1.2", "--trigger", "release")
        self.assertEqual(rec["counts"], {"total": 12})
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "by hand", "--outcome", "passed",
                  "--total", "1")
        self.assertIn("names no commit", " ".join(self.tcli("status", it["alias"])["missing"]))
        uncounted = self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "by hand",
                              "--outcome", "passed")
        self.assertEqual(uncounted["outcome"], "no_tests")
        self.assertEqual(len(self.tcli("status", it["alias"])["runs"]), 4)
        self.fails("test", "record", "--repo", "app", "--for", it["alias"], "--command", "x",
                   "--outcome", "maybe", code=2)


class PolicyTests(TestsTestCase):
    def test_full_suite_policy(self):
        p = self.tcli("policy", "--repo", "app", "--trigger", "merge")
        self.assertEqual((p["full_suite"], p["full_required"]), ("on_merge", True))
        self.write_config(full_suite="manual")
        self.assertFalse(self.tcli("policy", "--repo", "app", "--trigger", "merge")["full_required"])
        self.write_config(full_suite="scheduled")
        self.fails("test", "policy", "--repo", "app", error="invalid")
        self.write_config(full_suite="scheduled", schedule="0 2 * * *")
        p = self.tcli("policy", "--repo", "app", "--trigger", "schedule")
        self.assertEqual((p["full_required"], p["schedule"]), (True, "0 2 * * *"))
        self.write_config(full_suite="sometimes")
        self.fails("test", "policy", "--repo", "app", error="invalid")


class TriggerTests(TestsTestCase):
    def test_trigger_all_modes_and_custom_repo_dir(self):
        self.write_config(full_suite="scheduled", schedule="daily")
        # Default mode is agent-cron.
        default_out = self.tcli("trigger", "--repo", "app")
        self.assertEqual(default_out["repo"], "app")
        self.assertEqual(default_out["mode"], "agent-cron")
        self.assertEqual(default_out["schedule"], "daily")
        self.assertEqual(default_out["full_suite"], "scheduled")
        self.assertEqual(default_out["command"], self.tests_conf["commands"]["full"])
        self.assertTrue(default_out["print_only"])
        self.assertIn(self.tests_conf["commands"]["full"], default_out["prompt"])
        self.assertIn("work-item", default_out["prompt"])
        self.assertIn("instructions", default_out)

        # launchd produces valid XML plist (even with XML-special chars in repo_dir) and writes nothing to disk.
        custom_dir = "/tmp/my & repo"
        ld = self.tcli("trigger", "--repo", "app", "--mode", "launchd", "--repo-dir", custom_dir)
        self.assertEqual(ld["mode"], "launchd")
        self.assertEqual(ld["repo_dir"], custom_dir)
        self.assertEqual(ld["path"], "~/Library/LaunchAgents/com.loome.test.app.plist")
        self.assertEqual(ld["load_command"], "launchctl load -w ~/Library/LaunchAgents/com.loome.test.app.plist")
        self.assertTrue(ld["print_only"])
        root = ET.fromstring(ld["content"])
        self.assertEqual(root.tag, "plist")
        strings = [el.text for el in root.iter("string")]
        self.assertIn("com.loome.test.app", strings)
        self.assertIn(custom_dir, strings)
        self.assertIn(self.tests_conf["commands"]["full"], strings)
        self.assertFalse((self.home / "Library" / "LaunchAgents").exists())

        # cron with explicit 5-field schedule and custom repo_dir.
        self.write_config(full_suite="scheduled", schedule="30 2 * * 1")
        cr = self.tcli("trigger", "--repo", "app", "--mode", "cron", "--repo-dir", "/tmp/work/app")
        self.assertEqual(cr["mode"], "cron")
        self.assertTrue(cr["print_only"])
        self.assertTrue(cr["entry"].startswith("30 2 * * 1 "))
        self.assertIn("/tmp/work/app", cr["entry"])
        self.assertIn(self.tests_conf["commands"]["full"], cr["entry"])
        self.assertIn("crontab -e", cr["instructions"])

        # manual mode.
        man = self.tcli("trigger", "--repo", "app", "--mode", "manual", "--repo-dir", "/tmp/work/app")
        self.assertEqual(man["mode"], "manual")
        self.assertTrue(man["print_only"])
        self.assertEqual(man["command"], self.tests_conf["commands"]["full"])
        self.assertIn("/tmp/work/app", man["instructions"])

        # Invalid mode and unknown repo exit 2.
        self.fails("test", "trigger", "--repo", "app", "--mode", "bogus", code=2, error="usage")
        self.fails("test", "trigger", "--repo", "unknown", code=2, error="usage")

    def test_trigger_against_loome_project_json(self):
        conf = str(REPO / "dev" / "loome-project.json")
        out = self.ok("--config", conf, "test", "trigger", "--repo", "loome")
        self.assertEqual(out["repo"], "loome")
        self.assertEqual(out["mode"], "agent-cron")
        self.assertEqual(out["schedule"], "daily")
        self.assertEqual(out["full_suite"], "scheduled")
        self.assertEqual(out["command"], "sh dev/check.sh --full")
        self.assertTrue(out["print_only"])
        self.assertIn("sh dev/check.sh --full", out["prompt"])
        self.assertIn("work-item", out["prompt"])

        ld = self.ok("--config", conf, "test", "trigger", "--repo", "loome", "--mode", "launchd")
        self.assertEqual(ld["path"], "~/Library/LaunchAgents/com.loome.test.loome.plist")
        root = ET.fromstring(ld["content"])
        self.assertEqual(root.tag, "plist")
        self.assertIn("sh dev/check.sh --full", [el.text for el in root.iter("string")])

    def _plist_calendar(self, xml_text: str) -> dict[str, int]:
        root = ET.fromstring(xml_text)
        top = root.find("dict")
        children = list(top)
        for i, el in enumerate(children):
            if el.tag == "key" and el.text == "StartCalendarInterval":
                cal_el = children[i + 1]
                cal_items = list(cal_el)
                return {cal_items[j].text: int(cal_items[j + 1].text)
                        for j in range(0, len(cal_items), 2)}
        raise AssertionError("StartCalendarInterval missing")

    def test_trigger_launchd_xml_escaping_and_safe_repo_sanitization(self):
        # Command with XML-special characters (&&, <, >) produces valid escaped plist.
        cmd = "pytest -q && check < in.txt > out.txt"
        self.write_config(
            full_suite="scheduled",
            schedule="daily",
            commands={"files": "pytest {files}", "full": cmd},
        )
        ld = self.tcli("trigger", "--repo", "app", "--mode", "launchd")
        root = ET.fromstring(ld["content"])
        self.assertIn(cmd, [el.text for el in root.iter("string")])

        # Repo names with '/' and '..' cannot traverse out of LaunchAgents.
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["tests"]["../../etc/passwd"] = {
            **self.tests_conf, "full_suite": "scheduled", "schedule": "daily",
        }
        conf["delivery"]["tests"]["my app"] = {
            **self.tests_conf, "full_suite": "scheduled", "schedule": "daily",
        }
        write_json(path, conf)
        ld_bad = self.tcli("trigger", "--repo", "../../etc/passwd", "--mode", "launchd")
        self.assertEqual(ld_bad["path"], "~/Library/LaunchAgents/com.loome.test.etc-passwd.plist")
        self.assertNotIn("..", ld_bad["path"])
        self.assertEqual(ld_bad["path"].count("/"), 3)
        self.assertIn("--repo 'my app'", self.tcli("trigger", "--repo", "my app")["instructions"])

    def test_trigger_schedule_variants_and_fallbacks(self):
        # weekly
        self.write_config(full_suite="scheduled", schedule="weekly")
        cr_w = self.tcli("trigger", "--repo", "app", "--mode", "cron")
        self.assertTrue(cr_w["entry"].startswith("0 3 * * 0 "))
        self.assertNotIn("schedule_fallback", cr_w)
        ld_w = self.tcli("trigger", "--repo", "app", "--mode", "launchd")
        self.assertEqual(self._plist_calendar(ld_w["content"]), {"Hour": 3, "Minute": 0, "Weekday": 0})
        self.assertNotIn("schedule_fallback", ld_w)

        # hourly
        self.write_config(full_suite="scheduled", schedule="hourly")
        cr_h = self.tcli("trigger", "--repo", "app", "--mode", "cron")
        self.assertTrue(cr_h["entry"].startswith("0 * * * * "))
        self.assertNotIn("schedule_fallback", cr_h)
        ld_h = self.tcli("trigger", "--repo", "app", "--mode", "launchd")
        self.assertEqual(self._plist_calendar(ld_h["content"]), {"Minute": 0})
        self.assertNotIn("schedule_fallback", ld_h)

        # 5-field cron with Day, Month, and extra whitespace normalization.
        self.write_config(full_suite="scheduled", schedule="0   4\t15 6 *")
        cr_dm = self.tcli("trigger", "--repo", "app", "--mode", "cron")
        self.assertTrue(cr_dm["entry"].startswith("0 4 15 6 * "))
        self.assertNotIn("schedule_fallback", cr_dm)
        ld_dm = self.tcli("trigger", "--repo", "app", "--mode", "launchd")
        self.assertEqual(self._plist_calendar(ld_dm["content"]), {"Month": 6, "Day": 15, "Hour": 4, "Minute": 0})
        self.assertNotIn("schedule_fallback", ld_dm)

        # 5-word prose is NOT treated as cron; both cron and launchd report fallback.
        self.write_config(full_suite="scheduled", schedule="every morning at nine sharp")
        cr_prose = self.tcli("trigger", "--repo", "app", "--mode", "cron")
        self.assertTrue(cr_prose["entry"].startswith("0 3 * * * "))
        self.assertTrue(cr_prose["schedule_fallback"])
        self.assertIn("defaulted", cr_prose["instructions"])
        ld_prose = self.tcli("trigger", "--repo", "app", "--mode", "launchd")
        self.assertEqual(self._plist_calendar(ld_prose["content"]), {"Hour": 3, "Minute": 0})
        self.assertTrue(ld_prose["schedule_fallback"])
        self.assertIn("defaulted", ld_prose["instructions"])

        # Non-integer 5-field cron (*/15 * * * *): cron keeps it, launchd falls back with explicit note.
        self.write_config(full_suite="scheduled", schedule="*/15 * * * *")
        cr_step = self.tcli("trigger", "--repo", "app", "--mode", "cron")
        self.assertTrue(cr_step["entry"].startswith("*/15 * * * * "))
        self.assertNotIn("schedule_fallback", cr_step)
        ld_step = self.tcli("trigger", "--repo", "app", "--mode", "launchd")
        self.assertEqual(self._plist_calendar(ld_step["content"]), {"Hour": 3, "Minute": 0})
        self.assertTrue(ld_step["schedule_fallback"])
        self.assertIn("defaulted", ld_step["instructions"])

    def test_trigger_cron_quoting_grouping_and_newline_rejection(self):
        # Spaces/quotes in --repo-dir and compound commands are safely quoted & grouped.
        self.write_config(
            full_suite="scheduled",
            schedule="daily",
            commands={"files": "pytest {files}", "full": "cmd1; cmd2 && cmd3"},
        )
        cr = self.tcli("trigger", "--repo", "app", "--mode", "cron", "--repo-dir", "/tmp/my 'quoted' dir")
        self.assertEqual(
            cr["entry"],
            "0 3 * * * cd '/tmp/my '\"'\"'quoted'\"'\"' dir' && (cmd1; cmd2 && cmd3) >/dev/null 2>&1",
        )

        # Reject CR/LF in --repo-dir, commands.full, or schedule in cron mode.
        self.fails("test", "trigger", "--repo", "app", "--mode", "cron", "--repo-dir", "/tmp/a\n* * * * * evil",
                   code=2, error="usage")
        self.fails("test", "trigger", "--repo", "app", "--mode", "cron", "--repo-dir", "/tmp/a\rb",
                   code=2, error="usage")
        self.write_config(
            full_suite="scheduled",
            schedule="daily",
            commands={"files": "pytest {files}", "full": "echo ok\n* * * * * evil"},
        )
        self.fails("test", "trigger", "--repo", "app", "--mode", "cron", code=2, error="usage")
        self.write_config(full_suite="scheduled", schedule="0 3 * * *\n* * * * * evil")
        self.fails("test", "trigger", "--repo", "app", "--mode", "cron", code=2, error="usage")


if __name__ == "__main__":
    unittest.main()
