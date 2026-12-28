"""Tests for Step 6: `delivery.py feedback reconcile`, `reconciling-feedback` skill, and session-start notices."""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_testing import TestsTestCase, write_json  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SESSION_RULES = REPO / "core" / "hooks" / "session_rules.py"


class ReconcileTests(TestsTestCase):
    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)

    def set_pipeline(self, pipe: dict) -> None:
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = pipe
        write_json(path, conf)

    def test_minimal_preset_is_silent_and_collects_nothing(self):
        self.set_pipeline({"preset": "minimal@1"})
        # Even if a findings file exists, signals=off collects nothing.
        req_dir = self.state_root / "requirements" / "IT-1"
        req_dir.mkdir(parents=True)
        (req_dir / "review.findings.jsonl").write_text(json.dumps({
            "id": "CR-1", "location": "a.py:1", "level": "must-fix",
            "fixed_here": False, "reusable": True,
        }) + "\n", encoding="utf-8")

        res = self.ok("feedback", "reconcile")
        self.assertEqual(res["enabled_stages"], {})
        self.assertEqual(res["signals"]["collected"], 0)
        self.assertEqual(res["next_actions"], [])
        self.assertEqual(res["pending_review_count"], 0)
        self.assertTrue((self.state_root / "feedback" / "last-reconcile.json").is_file())

    def test_reconcile_collects_shared_sources_creates_intake_syncs_checks_and_is_idempotent(self):
        self.set_pipeline({
            "preset": "full@1",
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
        })
        it = self.item("work_item", "Checkout")

        # 1. Two failed testruns (2 sessions) + one passed run on same commit -> test_failure + flake.
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest",
                  "--outcome", "failed", "--commit", "abc111", "--transcript", "s1", "--total", "2", "--failed", "1")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest",
                  "--outcome", "failed", "--commit", "abc111", "--transcript", "s2", "--total", "2", "--failed", "1")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest",
                  "--outcome", "passed", "--commit", "abc111", "--transcript", "s3", "--total", "2", "--passed", "2")

        # 2. Structured findings with one reusable candidate.
        req_dir = self.state_root / "requirements" / "IT-1"
        req_dir.mkdir(parents=True)
        (req_dir / "review.findings.jsonl").write_text(json.dumps({
            "id": "CR-9", "location": "src/pay.py:10", "level": "must-fix",
            "fixed_here": False, "reusable": True, "repo": "app",
            "summary": "Missing timeout on HTTP call",
        }) + "\n", encoding="utf-8")

        # 3. Both bot events must stay inside the configured grouping window.
        now = dt.datetime.now(dt.timezone.utc)
        at = [(now - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ") for h in (2, 1)]
        bot_dir = self.state_root / "bot"
        bot_dir.mkdir()
        (bot_dir / "feedback.jsonl").write_text(
            json.dumps({"at": at[0], "run_id": "run-1", "thumb": "down",
                        "repo": "loome", "detail": "loome delivery.py timeout"}) + "\n"
            + json.dumps({"at": at[1], "run_id": "run-2", "thumb": "down",
                          "repo": "loome", "detail": "loome delivery.py timeout"}) + "\n",
            encoding="utf-8",
        )

        # 4. Active check whose upstream decision changed -> sync marks suspect; plus uncovered decision.
        dec1 = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Use UTC", "status": "decided", "scope": "project",
            "scopes": ["app:src/pay.py"], "project": "demo",
        }))["record"]
        ck = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "UTC check",
            "--statement", "passes when UTC used", "--derived-from", dec1["alias"],
            "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck["alias"], "--status", "active", "--approved-by", "rev-1")
        self.data_cli("update", dec1["id"], "--set", 'decision="UTC everywhere"')

        uncovered = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "No bare except", "status": "decided", "scope": "project",
            "scopes": ["app:src/pay.py"], "project": "demo",
        }))["record"]

        # First reconcile run.
        r1 = self.ok("feedback", "reconcile")
        self.assertGreaterEqual(r1["signals"]["appended"], 5)
        self.assertGreaterEqual(r1["grouping"]["crossing"], 2)
        self.assertGreaterEqual(len(r1["intake"]["created"]), 2)
        self.assertEqual([c["alias"] for c in r1["checks"]["marked_suspect"]], [ck["alias"]])
        self.assertTrue(any(d["alias"] == uncovered["alias"] for d in r1["stalled"]["decisions_without_checks"]))
        # Harness group (loome bot_failure) appears in report_candidates.
        self.assertTrue(any(c["kind"] == "bot_failure" for c in r1["report_candidates"]))

        actions = {a["action"] for a in r1["next_actions"]}
        self.assertIn("resolve_suspect_checks", actions)
        self.assertIn("derive_checks_for_decisions", actions)
        self.assertIn("derive_checks_from_findings", actions)
        self.assertIn("triage_telemetry_intake", actions)
        self.assertIn("draft_harness_issues", actions)

        # Second reconcile run is idempotent: 0 newly appended events, 0 newly created/updated intake items.
        r2 = self.ok("feedback", "reconcile")
        self.assertEqual(r2["signals"]["appended"], 0)
        self.assertEqual(r2["intake"]["created"], [])
        self.assertEqual(r2["intake"]["updated"], 0)
        # Store-level idempotency: seen list on created work item stayed untouched.
        first_in = r1["intake"]["created"][0]
        shown = self.ok("work-item", "show", first_in["alias"])
        self.assertEqual(shown.get("seen", []), [])
        # Summary uses integer session count (not a Python list literal) and includes non-empty detail.
        self.assertIn("across 2 session(s)", shown["summary"])
        self.assertNotIn("['", shown["summary"])
        # Review findings were NOT double-counted when conf.workdir == state_root/requirements.
        rf_action = next(a for a in r1["next_actions"] if a["action"] == "derive_checks_from_findings")
        self.assertEqual(rf_action["count"], 1)

    def test_reconcile_regression_reopen_distinct_fps_dirty_non_flake_and_external_ps5(self):
        self.set_pipeline({
            "preset": "full@1",
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
        })
        it = self.item("work_item", "Payments")
        # Dirty fail + clean pass on same commit must NOT produce a flake.
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest a",
                  "--outcome", "failed", "--commit", "c001", "--transcript", "s1", "--total", "1", "--failed", "1")
        # Mark that run dirty directly to simulate uncommitted edit before commit.
        runs = self.data_cli("q", "--kind", "testrun")
        self.data_cli("update", runs[0]["id"], "--set", "dirty=true")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest a",
                  "--outcome", "passed", "--commit", "c001", "--transcript", "s2", "--total", "1", "--passed", "1")

        # Two distinct test failures in different commands -> two distinct fingerprints.
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest b",
                  "--outcome", "failed", "--commit", "v1.0.0", "--transcript", "s3", "--total", "1", "--failed", "1")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest b",
                  "--outcome", "failed", "--commit", "v1.0.0", "--transcript", "s4", "--total", "1", "--failed", "1")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest c",
                  "--outcome", "failed", "--commit", "v1.0.0", "--transcript", "s5", "--total", "1", "--failed", "1")

        r1 = self.ok("feedback", "reconcile")
        groups_doc = json.loads((self.state_root / "feedback" / "groups.json").read_text(encoding="utf-8"))
        kinds = [g["kind"] for g in groups_doc["groups"]]
        self.assertNotIn("flake", kinds)
        tf_groups = [g for g in groups_doc["groups"] if g["kind"] == "test_failure"]
        self.assertEqual(len(tf_groups), 3)

        # Close the crossing telemetry work item with fixed_in=v1.0.0, then record a newer failure in v1.1.0 -> regressed!
        created = r1["intake"]["created"][0]
        self.ok("work-item", "decide", created["alias"], "--decision", "decline",
                "--by", "alice", "--reason", "fixed", "--fixed-in", "v1.0.0")
        time.sleep(1.1)
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest b",
                  "--outcome", "failed", "--commit", "v1.1.0", "--transcript", "s6", "--total", "1", "--failed", "1")
        r2 = self.ok("feedback", "reconcile")
        self.assertEqual(len(r2["intake"]["regressed"]), 1)
        self.assertEqual(r2["intake"]["regressed"][0]["alias"], created["alias"])
        self.assertEqual(r2["intake"]["regressed"][0]["status"], "intake")

        # PS-5: provider=external on checks skips derive_checks_for_decisions.
        self.data_cli("add", "decision", "--data", json.dumps({
            "title": "External check dec", "status": "decided", "scope": "project",
            "scopes": ["app:src/x.py"], "project": "demo",
        }))
        self.set_pipeline({
            "preset": "standard@1",
            "stages": {"checks": {"mode": "suggest", "provider": "external"}},
        })
        r3 = self.ok("feedback", "reconcile")
        self.assertNotIn("derive_checks_for_decisions", {a["action"] for a in r3["next_actions"]})

    def write_raw_events(self, events: list[dict]) -> None:
        """Write events straight into the log, as an older loome version may have left them."""
        edir = self.state_root / "feedback" / "events"
        edir.mkdir(parents=True, mode=0o700, exist_ok=True)
        (self.state_root / "feedback").chmod(0o700)
        by_month: dict[str, list[str]] = {}
        for ev in events:
            by_month.setdefault(ev["at"][:7], []).append(json.dumps(ev))
        for month, lines in by_month.items():
            path = edir / f"{month}.jsonl"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            path.chmod(0o600)

    def test_reconcile_drops_malformed_repo_and_skips_a_failing_group(self):
        # The loome project's daily reconcile aborted on a logged Antigravity event whose repo was
        # a regex fragment ("\s*|Active Workspaces:...") the transcript reader had taken for a cwd.
        self.set_pipeline({
            "preset": "full@1",
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
        })
        now = dt.datetime.now(dt.timezone.utc)
        at = [(now - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ") for h in (3, 2, 1)]
        bad_repo = '\\s*|Active Workspaces:\\s*\\n\\s*-\\s*)([^\\n]+)")'
        poison = "poison-marker-7f3a"

        def ev(when, session, repo, tool, detail):
            return {"at": when, "host": "antigravity", "session": session, "repo": repo,
                    "kind": "tool_error", "features": {"tool": tool}, "detail": detail}

        self.write_raw_events([
            ev(at[0], "s1", bad_repo, "bash", "regex repo"),
            ev(at[0], "s1", "foo\\bar", "bash", "regex repo"),
            ev(at[1], "s2", "loome", "bash", "regex repo"),
            ev(at[2], "s2", "My Project", "bash", "regex repo"),
            ev(at[0], "s1", "app", "grep", poison),
            ev(at[2], "s2", "app", "grep", poison),
            # Sorts after the failing grep group (fp:8616d96af3c1 > fp:75fa6cf72bff) and drops every repo.
            ev(at[0], "s1", "loome:main", "glob", "later group"),
            ev(at[1], "s1", "a\nb", "glob", "later group"),
            ev(at[1], "s2", "a\x1fb", "glob", "later group"),
            ev(at[2], "s2", "a\x7fb", "glob", "later group"),
        ])
        # A data CLI that refuses any write mentioning the poison marker stands in for a store
        # validation error on one group.
        real_cli = REPO / "core" / "store" / "loome_data.py"
        wrapper = self.tmp / "failing_data_cli.py"
        def write_wrapper(error_code: str) -> None:
            wrapper.write_text(
                "import io, json, runpy, sys\n"
                "args = sys.argv[1:]\n"
                "reads_stdin = '--data=-' in args or any("
                "args[i] == '--data' and i + 1 < len(args) and args[i + 1] == '-' "
                "for i in range(len(args)))\n"
                "data = sys.stdin.read() if reads_stdin else ''\n"
                "if reads_stdin:\n"
                "    sys.stdin = io.StringIO(data)\n"
                f"if {poison!r} in data or any({poison!r} in a for a in args):\n"
                f"    print(json.dumps({{'ok': False, 'error': {{'code': {error_code!r}, "
                "'message': 'refused for test'}}))\n"
                "    sys.exit(2)\n"
                f"sys.argv[0] = {str(real_cli)!r}\n"
                f"runpy.run_path({str(real_cli)!r}, run_name='__main__')\n",
                encoding="utf-8",
            )

        write_wrapper("invalid")
        self.env["LOOME_DATA_CLI"] = str(wrapper)

        code, envelope = self.run_cli("feedback", "reconcile")
        self.assertEqual(code, 0, envelope)
        res = envelope["data"]
        self.assertEqual(res["grouping"]["crossing"], 3)
        self.assertEqual(len(res["intake"]["created"]), 2)
        self.assertTrue(any("skipped signal group" in w and "refused for test" in w
                            for w in envelope["warnings"]), envelope["warnings"])
        groups_doc = json.loads((self.state_root / "feedback" / "groups.json").read_text(encoding="utf-8"))
        bash_group = next(g for g in groups_doc["groups"] if g["sample_details"] == ["regex repo"])
        grep_group = next(g for g in groups_doc["groups"] if poison in g["sample_details"][0])
        glob_group = next(g for g in groups_doc["groups"] if g["sample_details"] == ["later group"])
        self.assertLess(bash_group["fingerprint"], grep_group["fingerprint"])
        self.assertLess(grep_group["fingerprint"], glob_group["fingerprint"])
        self.assertEqual(bash_group["repos"], ["My Project", "loome"])
        self.assertEqual(glob_group["repos"], [])
        created_by_ref = {
            shown["ref"]: shown
            for item in res["intake"]["created"]
            for shown in (self.ok("work-item", "show", item["alias"]),)
        }
        self.assertIn(f"fp:{bash_group['fingerprint']}", created_by_ref)
        self.assertIn(f"fp:{glob_group['fingerprint']}", created_by_ref)
        self.assertNotIn(bad_repo, json.dumps(created_by_ref[f"fp:{bash_group['fingerprint']}"]))
        self.assertEqual(created_by_ref[f"fp:{glob_group['fingerprint']}"]["repos"], [])

        # A storage failure is not a bad group: it still aborts the run.
        write_wrapper("storage")
        code, envelope = self.run_cli("feedback", "reconcile")
        self.assertNotEqual(code, 0, envelope)
        self.assertEqual(envelope["error"]["code"], "storage", envelope)

    def test_session_rules_ps2_downgrade_and_cross_project_isolation(self):
        def run_session(cwd_path: Path):
            proc = subprocess.run(
                [sys.executable, "-B", str(SESSION_RULES)],
                input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(cwd_path)}),
                text=True, capture_output=True, env=self.env, check=True,
            )
            return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

        # Reconcile pending items scoped to self.repo on intake (suggest in full@1, observe in standard@1).
        fb_dir = self.state_root / "feedback"
        fb_dir.mkdir(parents=True, exist_ok=True)
        write_json(fb_dir / "last-reconcile.json", {
            "at": "2026-11-30T12:00:00Z",
            "projects": {
                str(self.repo.resolve()): {
                    "at": "2026-11-30T12:00:00Z",
                    "preset": "full@1",
                    "pending_review_count": 2,
                    "next_actions_summary": [{"action": "triage_telemetry_intake", "stage": "intake", "count": 2}],
                }
            },
        })
        # In full@1 (intake=suggest), notice is shown.
        self.set_pipeline({"preset": "full@1"})
        self.assertIn("Feedback review: 2 item(s)", run_session(self.repo))

        # Downgrading to standard@1 (intake=observe) hides intake pending notice (PS-2).
        self.set_pipeline({"preset": "standard@1"})
        self.assertNotIn("Feedback review:", run_session(self.repo))

        # Another project repo does not see self.repo's pending reviews.
        other = self.tmp / "other-proj"
        other.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=other, env=self.env, check=True)
        write_json(other / ".loome" / "config" / "project.json", {"delivery": {"pipeline": {"preset": "full@1"}}})
        self.assertNotIn("Feedback review:", run_session(other))

    def test_derive_checks_from_signals_for_rule_kinds_without_a_check(self):
        self.set_pipeline({
            "preset": "full@1",
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
        })
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        src = self.tmp / "events.jsonl"
        lines = []
        for kind, fp in (("permission", "permfp01"), ("tool_error", "toolfp01")):
            for sess in ("s1", "s2"):
                lines.append(json.dumps({"at": now, "host": "claude", "session": sess, "kind": kind,
                                         "fingerprint": fp, "detail": f"{kind} sample"}))
        src.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.ok("signals", "import", "--from", str(src))

        def action(res):
            return next((a for a in res["next_actions"] if a["action"] == "derive_checks_from_signals"), None)

        r1 = self.ok("feedback", "reconcile")
        act = action(r1)
        self.assertIsNotNone(act)
        # Only the rule-violation kind is listed; tool_error is not.
        self.assertEqual([i["fingerprint"] for i in act["items"]], ["permfp01"])
        item = act["items"][0]
        self.assertEqual((item["kind"], item["window_count"], item["sessions"], item["hosts"]),
                         ("permission", 2, 2, ["claude"]))

        self.ok("checks", "add", "--kind", "rubric", "--title", "No prompt", "--statement", "passes when no prompt",
                "--derived-from", "fp:permfp01", "--oracle-evidence", "examples")
        self.assertIsNone(action(self.ok("feedback", "reconcile")))

    def _signal_events(self, rows):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        src = self.tmp / "events.jsonl"
        src.write_text("\n".join(json.dumps({"at": now, "host": "claude", "session": sess, "kind": kind,
                                             "fingerprint": fp, "detail": f"{kind} sample"})
                                 for kind, fp in rows for sess in ("s1", "s2")) + "\n", encoding="utf-8")
        self.ok("signals", "import", "--from", str(src))

    def _signal_fps(self, res):
        act = next((a for a in res["next_actions"] if a["action"] == "derive_checks_from_signals"), None)
        return [i["fingerprint"] for i in act["items"]] if act else []

    def test_permission_groups_open_no_intake_but_point_to_the_audit(self):
        """A crossing `permission` group stays recorded and grouped, opens no intake item, and points at the audit."""
        self.set_pipeline({"preset": "full@1",
                           "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14}})
        self._signal_events([("permission", "permfp01"), ("nudge", "nudgefp1"), ("tool_error", "toolfp01")])
        res = self.ok("feedback", "reconcile")
        self.assertEqual(len(res["intake"]["created"]), 2)  # the nudge and tool_error groups only
        self.assertEqual(res["grouping"]["total_groups"], 3)  # the signals are still recorded and grouped
        self.assertEqual(res["grouping"]["crossing"], 3)  # and still grouped
        act = next(a for a in res["next_actions"] if a["action"] == "audit_permission_prompts")
        self.assertEqual([i["fingerprint"] for i in act["items"]], ["permfp01"])
        self.assertEqual(act["skill"], "auditing-permission-prompts")
        self.assertEqual(act["count"], 1)
        # Not repeated as intake on later runs, and the derive-checks action still lists the group.
        again = self.ok("feedback", "reconcile")
        self.assertEqual(again["intake"]["created"], [])
        self.assertIn("permfp01", self._signal_fps(again))

    def test_permission_groups_are_routed_to_audit_in_grouping(self):
        """Signal grouping marks each group with where it goes: permission to the audit, others to intake."""
        sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
        import signals
        events = [{"at": "2026-12-09T10:00:00Z", "host": "claude", "session": s, "kind": k, "fingerprint": fp}
                  for k, fp in (("permission", "pf"), ("tool_error", "tf")) for s in ("a", "b")]
        groups = signals.group_events(events, thresholds={"group_count": 2, "group_sessions": 2, "window_days": 3650})
        self.assertEqual({g["fingerprint"]: g["route"] for g in groups["groups"]},
                         {"pf": "audit", "tf": "intake"})

    def test_derive_checks_from_signals_lists_nudge_kind(self):
        self.set_pipeline({"preset": "full@1",
                           "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14}})
        self._signal_events([("nudge", "nudgefp1")])
        res = self.ok("feedback", "reconcile")
        self.assertEqual(self._signal_fps(res), ["nudgefp1"])

    def test_signal_dismissed_by_expected_retirement_but_not_by_other_retirement(self):
        self.set_pipeline({"preset": "full@1",
                           "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14}})
        self._signal_events([("permission", "expfp01"), ("permission", "otherfp1")])
        self.assertEqual(sorted(self._signal_fps(self.ok("feedback", "reconcile"))), ["expfp01", "otherfp1"])
        for fp, reason in (("expfp01", "expected: the ask rule is intentional"), ("otherfp1", "superseded by a newer check")):
            ck = self.ok("checks", "add", "--kind", "rubric", "--title", f"c {fp}", "--statement", "passes when ok",
                         "--derived-from", f"fp:{fp}", "--oracle-evidence", "examples")
            self.ok("checks", "transition", ck["alias"], "--status", "retired", "--reason", reason)
        self.assertEqual(self._signal_fps(self.ok("feedback", "reconcile")), ["otherfp1"])

    def test_derive_checks_from_signals_silent_when_checks_off_or_external(self):
        for stage in ({"mode": "off"}, {"mode": "suggest", "provider": "external"}):
            self.set_pipeline({"preset": "full@1", "stages": {"checks": stage},
                               "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14}})
            self._signal_events([("permission", "silentfp")])
            self.assertEqual(self._signal_fps(self.ok("feedback", "reconcile")), [], stage)

    def test_observe_intake_does_not_surface_in_next_actions_ps2(self):
        # standard@1 has intake=observe, checks=suggest, report=suggest.
        self.set_pipeline({
            "preset": "standard@1",
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
        })
        it = self.item("work_item", "Obs")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest",
                  "--outcome", "failed", "--commit", "c1", "--transcript", "s1", "--total", "1", "--failed", "1")
        self.tcli("record", "--repo", "app", "--for", it["alias"], "--command", "pytest",
                  "--outcome", "failed", "--commit", "c1", "--transcript", "s2", "--total", "1", "--failed", "1")

        res = self.ok("feedback", "reconcile")
        self.assertEqual(len(res["intake"]["created"]), 1)
        actions = {a["action"] for a in res["next_actions"]}
        # PS-2: intake is observe, so telemetry intake items stay out of next_actions.
        self.assertNotIn("triage_telemetry_intake", actions)

    def test_session_rules_ps4_once_and_pending_feedback_notice(self):
        # 1. Default (no pipeline config -> minimal@1): silent and creates no noticed file (PS-1).
        def run_session():
            proc = subprocess.run(
                [sys.executable, "-B", str(SESSION_RULES)],
                input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(self.repo)}),
                text=True, capture_output=True, env=self.env, check=True,
            )
            return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]

        ctx0 = run_session()
        self.assertNotIn("pipeline (", ctx0)
        self.assertNotIn("Feedback review:", ctx0)
        self.assertFalse((self.state_root / "feedback" / "noticed-pipeline.json").exists())

        # 2. Switch to standard@1 -> PS-4 one-line notice shown ONCE, not on next session.
        self.set_pipeline({"preset": "standard@1"})
        ctx1 = run_session()
        self.assertIn("pipeline (standard@1):", ctx1)
        ctx2 = run_session()
        self.assertNotIn("pipeline (standard@1):", ctx2)

        # 3. Changing preset to full@1 shows the one-line notice once again.
        self.set_pipeline({"preset": "full@1"})
        ctx3 = run_session()
        self.assertIn("pipeline (full@1):", ctx3)
        ctx4 = run_session()
        self.assertNotIn("pipeline (full@1):", ctx4)

        # 4. Pending reconcile review items trigger the one-line feedback notice; turning off silences it.
        fb_dir = self.state_root / "feedback"
        fb_dir.mkdir(parents=True, exist_ok=True)
        write_json(fb_dir / "last-reconcile.json", {
            "at": "2026-11-30T12:00:00Z",
            "preset": "full@1",
            "pending_review_count": 3,
            "next_actions_summary": [{"action": "review_draft_checks", "stage": "checks", "count": 3}],
        })
        ctx5 = run_session()
        self.assertIn("Feedback review: 3 item(s) awaiting review.", ctx5)

        self.set_pipeline({"preset": "minimal@1"})
        ctx6 = run_session()
        self.assertNotIn("Feedback review:", ctx6)

    def test_reconciling_feedback_skill_has_cd_and_rc_rubrics_and_triggers(self):
        skill = (REPO / "core" / "skills" / "reconciling-feedback" / "SKILL.md").read_text(encoding="utf-8")
        for cid in ("CD-1", "CD-2", "CD-3", "CD-4", "CD-5", "CD-6", "CD-7",
                    "RC-1", "RC-2", "RC-3", "RC-4", "RC-5"):
            self.assertIn(f"| {cid} |", skill)
        self.assertIn("launchd", skill)
        self.assertIn("crontab", skill)
        router = (REPO / "core" / "router.md").read_text(encoding="utf-8")
        self.assertIn("| `reconciling-feedback` |", router)
        self.assertIn("pipeline status", router)


class BacklogDigestTests(TestsTestCase):
    """Low-priority (P3) backlog digestion and trigger GC wiring (WI-1aab3d20)."""

    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = {
            "preset": "full@1",
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
        }
        write_json(path, conf)

    def _add_stale_trigger(self, tag: str) -> Path:
        import os

        fdir = self.state_root / "feedback"
        fdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        p = fdir / f"trigger-{tag}.json"
        p.write_text("{}", encoding="utf-8")
        old_ts = time.time() - 10 * 86400
        os.utime(p, (old_ts, old_ts))
        return p

    def test_reconcile_prunes_stale_triggers_unless_disabled(self):
        stale = self._add_stale_trigger("aaaaaaaaaaaaaaaa")
        r_skip = self.ok("feedback", "reconcile", "--no-trigger-gc")
        self.assertTrue(stale.exists())
        self.assertEqual(r_skip["trigger_files_pruned"]["removed_files"], 0)

        r_gc = self.ok("feedback", "reconcile")
        self.assertFalse(stale.exists())
        self.assertEqual(r_gc["trigger_files_pruned"]["removed_files"], 1)
        self.assertIn("backlog_digest", r_gc)

    def test_digest_classifies_reconfirms_cleared_suspects_and_enqueues_p3_idempotently(self):
        # 1. Auto-reviewable draft check (narrow scope, has oracle_evidence).
        dec1 = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Validate inputs", "status": "decided", "scope": "project",
            "scopes": ["app:src/a.py"], "project": "demo",
        }))["record"]
        ck_draft_auto = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Draft auto check",
            "--statement", "passes when validated", "--derived-from", dec1["alias"],
            "--oracle-evidence", "examples",
        )
        # 2. Draft check needing person approval (wider scope).
        ck_draft_pa = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Draft wide check",
            "--statement", "passes when clean", "--derived-from", dec1["alias"],
            "--scope", "app:**/*.py", "--oracle-evidence", "examples",
        )
        # 3. Cleared suspect check (genuine mechanical suspect whose upstream conflict was later removed).
        dec_cleared = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Cleared rule", "status": "decided", "scope": "project",
            "scopes": ["app:src/cleared.py"], "project": "demo",
        }))["record"]
        dec_conflict = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Temp conflict", "status": "decided", "scope": "project",
            "scopes": ["app:src/cleared.py"], "project": "demo",
        }))["record"]
        ck_cleared = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Cleared suspect check",
            "--statement", "passes when ok", "--derived-from", dec_cleared["alias"],
            "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck_cleared["alias"], "--status", "active", "--approved-by", "rev-1")
        self.data_cli("link", dec_conflict["id"], "conflicts_with", dec_cleared["id"])
        self.ok("checks", "sync")
        self.assertEqual(self.data_cli("get", ck_cleared["id"])["data"]["status"], "suspect")
        self.data_cli("unlink", dec_conflict["id"], "conflicts_with", dec_cleared["id"])

        # 4. Suspect check whose upstream revision changed (stays needs_review).
        dec2 = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Timeout policy", "status": "decided", "scope": "project",
            "scopes": ["app:src/b.py"], "project": "demo",
        }))["record"]
        ck_changed = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Changed upstream check",
            "--statement", "passes when timeout set", "--derived-from", dec2["alias"],
            "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck_changed["alias"], "--status", "active", "--approved-by", "rev-1")
        self.data_cli("update", dec2["id"], "--set", 'decision="timeout=10s"')

        # 5. High-confidence harness signal (>=5 events across >=3 sessions).
        now = dt.datetime.now(dt.timezone.utc)
        bot_dir = self.state_root / "bot"
        bot_dir.mkdir(exist_ok=True)
        lines = [
            json.dumps({
                "at": (now - dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "run_id": f"run-{h}", "thumb": "down",
                "repo": "loome", "detail": "loome delivery.py timeout",
            })
            for h in range(1, 6)
        ]
        (bot_dir / "feedback.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        # Dry-run digest: classifies correctly, mutates nothing (including disk & store).
        stale = self._add_stale_trigger("bbbbbbbbbbbbbbbb")
        dry = self.ok("feedback", "digest", "--batch-size", "5")
        self.assertFalse(dry["apply"])
        self.assertEqual(dry["trigger_files_pruned"]["removed_files"], 0)
        self.assertTrue(stale.exists())
        self.assertFalse((self.state_root / "feedback" / "groups.json").exists())
        self.assertFalse((self.state_root / "feedback" / "last-reconcile.json").exists())
        self.assertEqual(self.data_cli("get", ck_changed["id"])["data"]["status"], "active")
        self.assertEqual(dry["plan_summary"]["draft_auto_reviewable"], 1)
        self.assertEqual(dry["plan_summary"]["draft_needs_person_approval"], 1)
        self.assertEqual(dry["plan_summary"]["suspect_cleared"], 1)
        self.assertEqual(dry["plan_summary"]["suspect_needs_review"], 1)
        self.assertEqual(dry["plan_summary"]["harness_high_confidence"], 1)
        self.assertEqual(dry["auto_reconfirmed"], [])
        self.assertEqual(dry["enqueued"], [])

        # Apply digest: reconfirms cleared suspect, enqueues P3 batches, creates no HITL notice.
        applied = self.ok("feedback", "digest", "--batch-size", "5", "--apply")
        self.assertTrue(applied["apply"])
        self.assertFalse(stale.exists())
        self.assertTrue((self.state_root / "feedback" / "groups.json").exists())
        self.assertTrue((self.state_root / "feedback" / "last-reconcile.json").exists())
        self.assertEqual(applied["auto_reconfirmed"], [ck_cleared["alias"]])
        self.assertEqual(self.data_cli("get", ck_cleared["id"])["data"]["status"], "active")
        self.assertEqual(self.data_cli("get", ck_draft_auto["id"])["data"]["status"], "draft")
        self.assertEqual(self.data_cli("get", ck_draft_pa["id"])["data"]["status"], "draft")
        self.assertEqual(self.data_cli("get", ck_changed["id"])["data"]["status"], "suspect")

        tracks = {e["track"] for e in applied["enqueued"]}
        self.assertEqual(tracks, {"draft_checks", "suspect_checks", "harness_signals"})
        for entry in applied["enqueued"]:
            wi = self.ok("work-item", "show", entry["alias"])
            self.assertEqual(wi["priority"], "P3")
            self.assertEqual(wi["bucket"], "work")
            self.assertEqual(wi["status"], "ready")
            self.assertEqual(wi["source"], "other")
            self.assertTrue(wi["ref"].startswith(f"digest:{entry['track']}:"))

        # Verify zero HITL notices were created.
        sys.path.insert(0, str(REPO))
        from core.handoff import hitl as hitl_mod

        notices = [i for i in hitl_mod.list_items(self.state_root, status=None)
                   if (i.get("origin") or {}).get("kind") == "notice"]
        self.assertEqual(notices, [])

        # Repeat digest --apply is idempotent: skips tracks with open P3 batches.
        again = self.ok("feedback", "digest", "--batch-size", "5", "--apply")
        self.assertEqual(again["enqueued"], [])
        self.assertEqual(sorted(again["skipped_existing_open"]),
                         ["draft_checks", "harness_signals", "suspect_checks"])

    def test_manual_and_person_approval_suspects_stay_needs_review(self):
        dec = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Audit rule", "status": "decided", "scope": "project",
            "scopes": ["app:src/audit.py"], "project": "demo",
        }))["record"]
        # 1. Manually flagged suspect check with explicit reason (upstream unchanged).
        ck_manual = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Manual suspect check",
            "--statement", "passes when audited", "--derived-from", dec["alias"],
            "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck_manual["alias"], "--status", "active", "--approved-by", "rev-1")
        self.ok("checks", "transition", ck_manual["alias"], "--status", "suspect", "--reason", "manual concern")

        # 2. Manually flagged suspect check WITHOUT --reason (suspect_reasons == [], upstream unchanged).
        ck_manual_blank = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Manual blank-reason suspect",
            "--statement", "passes when reviewed", "--derived-from", dec["alias"],
            "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck_manual_blank["alias"], "--status", "active", "--approved-by", "rev-1")
        self.ok("checks", "transition", ck_manual_blank["alias"], "--status", "suspect")
        self.assertEqual(self.data_cli("get", ck_manual_blank["id"])["data"]["suspect_reasons"], [])

        # 3. Cleared mechanical suspect check that requires person approval (wider scope).
        dec_pa = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "PA rule", "status": "decided", "scope": "project",
            "scopes": ["app:src/pa.py"], "project": "demo",
        }))["record"]
        dec_pa_conflict = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "PA conflict", "status": "decided", "scope": "project",
            "scopes": ["app:src/pa.py"], "project": "demo",
        }))["record"]
        ck_pa = self.ok(
            "checks", "add", "--kind", "rubric", "--title", "PA cleared suspect check",
            "--statement", "passes when safe", "--derived-from", dec_pa["alias"],
            "--scope", "app:**/*.py", "--oracle-evidence", "examples",
        )
        self.ok("checks", "transition", ck_pa["alias"], "--status", "active",
                "--approved-by", "owner", "--approval-words", "approved")
        self.data_cli("link", dec_pa_conflict["id"], "conflicts_with", dec_pa["id"])
        self.ok("checks", "sync")
        self.assertEqual(self.data_cli("get", ck_pa["id"])["data"]["status"], "suspect")
        self.data_cli("unlink", dec_pa_conflict["id"], "conflicts_with", dec_pa["id"])

        res = self.ok("feedback", "digest", "--batch-size", "5", "--apply")
        self.assertEqual(res["plan_summary"]["suspect_cleared"], 0)
        self.assertEqual(res["plan_summary"]["suspect_needs_review"], 3)
        self.assertEqual(res["auto_reconfirmed"], [])
        self.assertEqual(self.data_cli("get", ck_manual["id"])["data"]["status"], "suspect")
        self.assertEqual(self.data_cli("get", ck_manual_blank["id"])["data"]["status"], "suspect")
        self.assertEqual(self.data_cli("get", ck_pa["id"])["data"]["status"], "suspect")
        self.assertEqual(len(res["enqueued"]), 1)
        self.assertEqual(res["enqueued"][0]["track"], "suspect_checks")
        self.assertEqual(sorted(res["enqueued"][0]["items"]),
                         sorted([ck_manual["alias"], ck_manual_blank["alias"], ck_pa["alias"]]))

    def test_digest_respects_in_progress_verifying_and_wave_suffixes_closed_batches(self):
        dec = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Batch rule", "status": "decided", "scope": "project",
            "scopes": ["app:src/batch.py"], "project": "demo",
        }))["record"]
        self.ok(
            "checks", "add", "--kind", "rubric", "--title", "Draft one",
            "--statement", "passes", "--derived-from", dec["alias"],
            "--oracle-evidence", "examples",
        )
        first = self.ok("feedback", "digest", "--batch-size", "1", "--apply")
        self.assertEqual(len(first["enqueued"]), 1)
        wi_alias = first["enqueued"][0]["alias"]
        base_ref = first["enqueued"][0]["ref"]

        # Transition to in_progress: must still block overlapping batch.
        self.data_cli("update", wi_alias, "--set", 'status="in_progress"')
        in_prog = self.ok("feedback", "digest", "--batch-size", "1", "--apply")
        self.assertEqual(in_prog["enqueued"], [])
        self.assertEqual(in_prog["skipped_existing_open"], ["draft_checks"])

        # Transition to verifying: must still block overlapping batch.
        self.data_cli("update", wi_alias, "--set", 'status="verifying"')
        verifying = self.ok("feedback", "digest", "--batch-size", "1", "--apply")
        self.assertEqual(verifying["enqueued"], [])
        self.assertEqual(verifying["skipped_existing_open"], ["draft_checks"])

        # Close as done: rerun enqueues a new wave `:w2` ref instead of blocking forever.
        self.data_cli("update", wi_alias, "--set", 'status="done"')
        second = self.ok("feedback", "digest", "--batch-size", "1", "--apply")
        self.assertEqual(second["skipped_existing_open"], [])
        self.assertEqual(len(second["enqueued"]), 1)
        self.assertEqual(second["enqueued"][0]["ref"], f"{base_ref}:w2")

    def test_digest_redacts_secrets_spanning_index_80(self):
        dec = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Secret rule", "status": "decided", "scope": "project",
            "scopes": ["app:src/sec.py"], "project": "demo",
        }))["record"]
        # Secret token spans index 80 so slicing raw[:80] before redacting would leak prefix.
        secret_tok = "ghp_" + "A1B2C3D4" * 5
        title = ("prefix " * 10) + "tok=" + secret_tok
        self.ok(
            "checks", "add", "--kind", "rubric", "--title", title,
            "--statement", "passes", "--derived-from", dec["alias"],
            "--oracle-evidence", "examples",
        )
        res = self.ok("feedback", "digest", "--batch-size", "5", "--apply")
        wi = self.ok("work-item", "show", res["enqueued"][0]["alias"])
        self.assertNotIn("ghp_", wi["summary"])
        self.assertNotIn(secret_tok[:12], wi["summary"])

    def test_digest_plan_branches_batching_and_cli_validation(self):
        sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
        import feedback as feedback_mod

        fake_reconcile = {
            "checks": {"orphans": [{"id": "ck-orp", "alias": "CK-ORP"}]},
            "next_actions": [
                {
                    "action": "review_draft_checks",
                    "items": [
                        {"id": "d1", "alias": "CK-D1", "has_oracle_evidence": True},
                        {"id": "d2", "alias": "CK-D2", "has_oracle_evidence": True},
                        {"id": "d3", "alias": "CK-D3", "has_oracle_evidence": True},
                        {"id": "d4", "alias": "CK-D4", "has_oracle_evidence": False},
                        {"id": "d5", "alias": "CK-D5", "needs_person_approval": True,
                         "has_oracle_evidence": True},
                    ],
                },
                {
                    "action": "resolve_suspect_checks",
                    "items": [
                        {"id": "ck-orp", "alias": "CK-ORP", "cleared": True},
                        {"id": "s1", "alias": "CK-S1", "cleared": True, "needs_person_approval": True},
                        {"id": "s2", "alias": "CK-S2", "cleared": True, "needs_person_approval": False},
                    ],
                },
                {
                    "action": "draft_harness_issues",
                    "items": [
                        {"fingerprint": "fp-hi", "action": "new_issue", "window_count": 5, "window_sessions": 3},
                        {"fingerprint": "fp-low-cnt", "action": "new_issue", "window_count": 4, "window_sessions": 3},
                        {"fingerprint": "fp-low-ses", "action": "new_issue", "window_count": 5, "window_sessions": 2},
                        {"fingerprint": "fp-comment", "action": "comment", "window_count": 10, "window_sessions": 5},
                    ],
                },
            ],
        }
        plan = feedback_mod.plan_backlog_digest(fake_reconcile, batch_size=2)
        self.assertEqual(len(plan["draft_checks"]["auto_reviewable"]), 3)
        self.assertEqual(plan["draft_checks"]["batches"], 2)
        self.assertEqual(len(plan["draft_checks"]["missing_oracle"]), 1)
        self.assertEqual(len(plan["draft_checks"]["needs_person_approval"]), 1)
        self.assertEqual(len(plan["suspect_checks"]["orphaned"]), 1)
        self.assertEqual(len(plan["suspect_checks"]["cleared"]), 1)
        self.assertEqual(len(plan["suspect_checks"]["needs_review"]), 1)
        self.assertEqual(len(plan["harness_signals"]["high_confidence"]), 1)
        self.assertEqual(len(plan["harness_signals"]["below_threshold"]), 3)

        # CLI multi-batch slicing and --max-batches capping.
        dec = self.data_cli("add", "decision", "--data", json.dumps({
            "title": "Slice rule", "status": "decided", "scope": "project",
            "scopes": ["app:src/slice.py"], "project": "demo",
        }))["record"]
        for i in range(5):
            self.ok(
                "checks", "add", "--kind", "rubric", "--title", f"Slice {i}",
                "--statement", "passes", "--derived-from", dec["alias"],
                "--oracle-evidence", "examples",
            )
        capped = self.ok("feedback", "digest", "--batch-size", "2", "--max-batches", "2", "--apply")
        draft_batches = [e for e in capped["enqueued"] if e["track"] == "draft_checks"]
        self.assertEqual(len(draft_batches), 2)
        self.assertEqual([e["count"] for e in draft_batches], [2, 2])

        # CLI usage rejection (exit code 2 / code=="usage") for invalid --batch-size / --max-batches.
        for bad_args in (
            ("feedback", "digest", "--batch-size", "0"),
            ("feedback", "digest", "--batch-size", "-1"),
            ("feedback", "digest", "--max-batches", "0"),
            ("feedback", "digest", "--max-batches", "-2"),
        ):
            self.fails(*bad_args, code=2, error="usage")


if __name__ == "__main__":
    unittest.main()
