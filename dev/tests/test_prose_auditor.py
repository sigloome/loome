"""Tests for WI-cf7d5a28: Phase 2 small-model prose-leak auditor (observe -> enforce).

Covers:
  - config defaults (enabled=False, observe mode per sub-cause, min_precision=0.95)
  - structural eligibility (zero NL wordlists per D-b2af464b)
  - rubric prompt (PA-1..PA-4, strict JSON schema)
  - JSON parsing, verbatim-quote containment invariant, secret redaction, verdict reconciliation
  - routing optional prose follow-ups into bucket='suggestion' (private, P3, intake, auto_start=False)
  - observe vs enforce behavior (checkpoint written only in enforce mode)
  - precision tracking, tp/fp labels, >=95% enforce gate, stops report integration
  - stop_judge async enqueue (disabled, ineligible, eligible, fail-open on spawn error)
  - ephemeral payload deletion and no raw reply text persisted in auditor.jsonl
  - CLI integration (`delivery.py stops audit` and `stops report`)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(REPO / "core" / "delivery-workflow") not in sys.path:
    sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
if str(REPO / "core" / "hooks") not in sys.path:
    sys.path.insert(0, str(REPO / "core" / "hooks"))

import stop_judge  # noqa: E402
import stops as stops_cmd  # noqa: E402
import work_items  # noqa: E402
from core.workflow import prose_auditor, stops  # noqa: E402
from data import Data  # noqa: E402
from dev.tests.test_delivery import DeliveryTestCase, write_json  # noqa: E402

DELIVERY_CLI = str(REPO / "core" / "delivery-workflow" / "delivery.py")


class ProseAuditorUnitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.sr = self.root / "state"
        self.sr.mkdir(parents=True)
        self._orig_env = dict(os.environ)
        os.environ["HOME"] = str(self.root / "home")
        os.environ["LOOME_STATE_ROOT"] = str(self.sr)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        os.environ.clear()
        os.environ.update(self._orig_env)

    def test_defaults_and_eligibility(self):
        cfg = prose_auditor.load_auditor_config(self.sr)
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["min_precision"], 0.95)
        self.assertEqual(
            cfg["modes"],
            {sub: "observe" for sub in prose_auditor.AUDIT_SUBCAUSES},
        )
        self.assertFalse(prose_auditor.should_audit("uncertain:unbound", "Some reply", cfg))

        cfg["enabled"] = True
        cfg["min_done_chars"] = 50
        self.assertTrue(prose_auditor.should_audit("uncertain:unbound", "hi", cfg))
        self.assertTrue(prose_auditor.should_audit("uncertain:question", "Which option?", cfg))
        self.assertTrue(prose_auditor.should_audit("uncertain:other_turn", "Stopped here.", cfg))
        self.assertFalse(prose_auditor.should_audit("uncertain:unbound", "   ", cfg))
        self.assertFalse(prose_auditor.should_audit("avoidable:idle", "Some reply", cfg))
        self.assertFalse(prose_auditor.should_audit("done", "Short done reply.", cfg))
        self.assertTrue(prose_auditor.should_audit("done", "x" * 50, cfg))

    def test_rubric_prompt_and_parse_verbatim_grounding(self):
        reply = (
            "Finished the parser fix and verified unit tests. "
            "I still need to update the CLI documentation. "
            "Optionally, we could extract a shared formatter later."
        )
        prompt = prose_auditor.build_audit_prompt({
            "subcause": "uncertain:unbound",
            "issue": "WI-12345678",
            "rule": "no_binding",
            "reply_text": reply,
        })
        for tag in ("PA-1", "PA-2", "PA-3", "PA-4", "<<<REPLY_START>>>", "<<<REPLY_END>>>"):
            self.assertIn(tag, prompt)

        raw = "```json\n" + json.dumps({
            "verdict": "mixed",
            "confidence": "high",
            "reason": "Leaves doc update unrecorded and suggests an optional refactor.",
            "remaining_work": [
                {
                    "summary": "Update CLI documentation",
                    "evidence_quote": "I still need to update the CLI documentation.",
                },
                {
                    "summary": "Hallucinated remaining item",
                    "evidence_quote": "THIS QUOTE DOES NOT EXIST IN REPLY",
                },
            ],
            "suggestions": [
                {
                    "title": "Extract shared formatter",
                    "summary": "Optional cleanup for future iteration.",
                    "evidence_quote": "we could extract a shared formatter later.",
                },
                {
                    "title": "Hallucinated suggestion",
                    "summary": "Should be dropped.",
                    "evidence_quote": "NOT PRESENT ANYWHERE",
                },
            ],
        }) + "\n```"
        parsed = prose_auditor.parse_audit_result(raw, reply)
        self.assertEqual(parsed["verdict"], "mixed")
        self.assertEqual(parsed["confidence"], "high")
        self.assertEqual(parsed["dropped_ungrounded"], 2)
        self.assertEqual(len(parsed["remaining_work"]), 1)
        self.assertEqual(parsed["remaining_work"][0]["summary"], "Update CLI documentation")
        self.assertEqual(len(parsed["suggestions"]), 1)
        self.assertEqual(parsed["suggestions"][0]["title"], "Extract shared formatter")

    def test_parse_errors_and_verdict_reconciliation(self):
        bad = prose_auditor.parse_audit_result("not json at all", "hello")
        self.assertEqual(bad["verdict"], "error")
        self.assertEqual(bad["error"], "malformed_json")

        bad_v = prose_auditor.parse_audit_result(json.dumps({"verdict": "bogus"}), "hello")
        self.assertEqual(bad_v["verdict"], "error")
        self.assertEqual(bad_v["error"], "invalid_verdict")

        # Verdict claims remaining_work, but only grounded item is dropped -> reconciled to clean.
        reconciled = prose_auditor.parse_audit_result(
            json.dumps({
                "verdict": "remaining_work",
                "confidence": "medium",
                "remaining_work": [{"summary": "Fake", "evidence_quote": "missing"}],
                "suggestions": [],
            }),
            "All done.",
        )
        self.assertEqual(reconciled["verdict"], "clean")
        self.assertEqual(reconciled["dropped_ungrounded"], 1)

    def test_observe_vs_enforce_and_precision_gate(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        reply = "I stopped before running integration tests. Optionally add a cache later."
        model_out = json.dumps({
            "verdict": "mixed",
            "confidence": "high",
            "reason": "Missing test run and optional cache idea.",
            "remaining_work": [
                {"summary": "Run integration tests", "evidence_quote": "stopped before running integration tests."}
            ],
            "suggestions": [
                {"title": "Add response cache", "summary": "Optional speedup.", "evidence_quote": "Optionally add a cache later."}
            ],
        })

        routed_calls = []

        def fake_router(_sr, sugs, **kw):
            routed_calls.append((sugs, kw))
            return ["IN-sug-001"]

        rec_obs = prose_auditor.run_audit_payload(
            self.sr,
            {
                "host": "claude-code",
                "session": "sess-1",
                "issue": "WI-aaaaaaaa",
                "subcause": "uncertain:unbound",
                "rule": "no_binding",
                "reply_text": reply,
            },
            runner=lambda _p, _c: model_out,
            suggestion_router=fake_router,
        )
        self.assertEqual(rec_obs["mode"], "observe")
        self.assertTrue(rec_obs["would_enforce"])
        self.assertFalse(rec_obs["enforced"])
        self.assertEqual(rec_obs["suggestions_routed"], ["IN-sug-001"])
        self.assertIsNone(stops.read_checkpoint(self.sr, "WI-aaaaaaaa", fail_open=True))
        # Raw reply text must never be stored in auditor.jsonl.
        raw_log = prose_auditor.auditor_records_path(self.sr).read_text(encoding="utf-8")
        self.assertNotIn("stopped before running integration tests", raw_log)

        # Flipping to enforce with 0 labels is refused.
        with self.assertRaises(stops.StopsError) as ctx:
            prose_auditor.set_auditor_mode(self.sr, "uncertain:unbound", "enforce")
        self.assertEqual(ctx.exception.code, "conflict")

        # 19 tp + 1 fp = 95% -> allowed; add 1 more fp -> refused.
        records = []
        for i in range(20):
            r = prose_auditor.run_audit_payload(
                self.sr,
                {
                    "audit_id": f"pa-seed-{i:02d}",
                    "host": "claude-code",
                    "session": "sess-seed",
                    "issue": "WI-aaaaaaaa",
                    "subcause": "uncertain:unbound",
                    "reply_text": "seed reply " + str(i),
                },
                runner=lambda _p, _c: json.dumps({"verdict": "clean", "confidence": "high"}),
            )
            records.append(r)

        prose_auditor.record_audit_label(self.sr, "pa-seed-00", "fp", note="false alarm")
        for i in range(1, 20):
            prose_auditor.record_audit_label(self.sr, f"pa-seed-{i:02d}", "tp")

        stats = prose_auditor.compute_precision_stats(self.sr)
        sub = stats["by_subcause"]["uncertain:unbound"]
        self.assertEqual(sub["labelled_tp"], 19)
        self.assertEqual(sub["labelled_fp"], 1)
        self.assertEqual(sub["precision"], 0.95)
        self.assertTrue(sub["ready_for_enforce"])

        flipped = prose_auditor.set_auditor_mode(self.sr, "uncertain:unbound", "enforce")
        self.assertEqual(flipped["mode"], "enforce")

        # Now enforce writes an active incomplete checkpoint for unrecorded remaining work.
        rec_enf = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-enf-01",
                "host": "claude-code",
                "session": "sess-2",
                "issue": "WI-bbbbbbbb",
                "subcause": "uncertain:unbound",
                "reply_text": reply,
            },
            runner=lambda _p, _c: model_out,
            suggestion_router=fake_router,
        )
        self.assertEqual(rec_enf["mode"], "enforce")
        self.assertTrue(rec_enf["enforced"])
        self.assertEqual(rec_enf["checkpoint_ref"], "WI-bbbbbbbb")
        cp = stops.read_checkpoint(self.sr, "WI-bbbbbbbb")
        self.assertEqual(cp["state"], "active")
        self.assertTrue(cp["incomplete"])
        self.assertEqual(cp["remaining"][0]["action"], "Run integration tests")

        # Report integrates prose auditor precision stats.
        rep = stops_cmd.report(self.sr)
        self.assertIn("prose_auditor", rep)
        self.assertEqual(rep["prose_auditor"]["by_subcause"]["uncertain:unbound"]["precision"], 0.95)
        self.assertIn("prose auditor:", rep["text"])

    def test_run_audit_file_deletes_ephemeral_payload(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        spawned = []

        def fake_spawn(sr_path: Path, payload_path: Path):
            spawned.append((sr_path, payload_path))

        aid = prose_auditor.enqueue_audit(
            self.sr,
            {
                "host": "claude-code",
                "session": "sess-q",
                "issue": None,
                "subcause": "uncertain:question",
                "rule": "free_text",
                "reply_text": "Should I proceed with option A or B?",
            },
            spawn=fake_spawn,
        )
        self.assertIsNotNone(aid)
        self.assertEqual(len(spawned), 1)
        payload_path = spawned[0][1]
        self.assertTrue(payload_path.is_file())

        res = prose_auditor.run_audit_file(
            self.sr,
            payload_path,
            runner=lambda _p, _c: json.dumps({"verdict": "clean", "confidence": "high"}),
        )
        self.assertEqual(res["audit_id"], aid)
        self.assertEqual(res["verdict"], "clean")
        self.assertFalse(payload_path.exists())

    def test_stop_judge_enqueues_async_audit_only_when_enabled_and_eligible(self):
        # Disabled by default -> no enqueue.
        with mock.patch("core.workflow.prose_auditor.enqueue_audit") as mocked:
            out = stop_judge.handle(
                "stop",
                {
                    "session_id": "sess-hook",
                    "cwd": str(self.root),
                    "last_assistant_message": "Here is my response.",
                },
                state_root=self.sr,
            )
            self.assertIsNone(out)
            mocked.assert_not_called()

        # Enabled -> uncertain:unbound enqueues asynchronously.
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        with mock.patch("core.workflow.prose_auditor.enqueue_audit") as mocked:
            out = stop_judge.handle(
                "stop",
                {
                    "session_id": "sess-hook",
                    "cwd": str(self.root),
                    "last_assistant_message": "Here is my unbound closing reply.",
                },
                state_root=self.sr,
            )
            self.assertIsNone(out)
            mocked.assert_called_once()
            self.assertEqual(mocked.call_args.args[1]["subcause"], "uncertain:unbound")

        # Spawn error fails open and never breaks Stop hook.
        with mock.patch("core.workflow.prose_auditor._default_spawn", side_effect=OSError("boom")):
            out = stop_judge.handle(
                "stop",
                {
                    "session_id": "sess-hook",
                    "cwd": str(self.root),
                    "last_assistant_message": "Still fails open.",
                },
                state_root=self.sr,
            )
            self.assertIsNone(out)


class ProseAuditorSuggestionRoutingTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.sr = self.tmp / "state"
        self.sr.mkdir(parents=True, exist_ok=True)
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [
                {"id": "auto-all", "when": {"source": ["manual"]},
                 "then": {"priority": "P0", "auto_start": True}},
            ],
        })

    def test_routes_optional_suggestions_to_suggestion_bucket_and_dedups(self):
        rules = work_items.load_rules(self.repo / "project" / "delivery" / "intake-rules.json")
        client = work_items.WorkItems(Data(self.env["LOOME_DATA_DB"]), "demo", rules)
        suggestions = [
            {
                "title": "Refactor retry backoff helper",
                "summary": "Optional cleanup mentioned in closing reply.",
                "evidence_quote": "Optionally refactor retry backoff helper.",
            }
        ]
        first = prose_auditor.route_suggestions(
            self.sr,
            suggestions,
            issue_ref="WI-99999999",
            audit_id="pa-route-1",
            work_items_client=client,
        )
        self.assertEqual(len(first), 1)
        item, _ = client.load(first[0])
        self.assertEqual(item["bucket"], "suggestion")
        self.assertEqual(item["type"], "improvement")
        self.assertEqual(item["priority"], "P3")
        self.assertEqual(item["visibility"], "private")
        self.assertEqual(item["status"], "intake")
        self.assertIs(item["auto_start"], False)

        # Repeated audit with the same title & issue deduplicates cleanly.
        second = prose_auditor.route_suggestions(
            self.sr,
            suggestions,
            issue_ref="WI-99999999",
            audit_id="pa-route-2",
            work_items_client=client,
        )
        self.assertEqual(second, [])

    def test_cli_stops_audit_status_and_mode_gate(self):
        env = dict(self.env, LOOME_STATE_ROOT=str(self.sr))
        res = subprocess.run(
            [sys.executable, "-B", DELIVERY_CLI, "stops", "audit", "--status"],
            cwd=self.repo, env=env, capture_output=True, text=True, check=True,
        )
        data = json.loads(res.stdout)["data"]
        self.assertFalse(data["enabled"])
        self.assertEqual(data["min_precision"], 0.95)
        self.assertIn("uncertain:unbound", data["by_subcause"])

        blocked = subprocess.run(
            [sys.executable, "-B", DELIVERY_CLI, "stops", "audit", "--mode", "uncertain:question", "enforce"],
            cwd=self.repo, env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("precision", blocked.stdout + blocked.stderr)


if __name__ == "__main__":
    unittest.main()
