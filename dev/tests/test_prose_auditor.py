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
import time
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
        os.environ.pop(prose_auditor.AUDITOR_ACTIVE_ENV, None)
        os.environ["HOME"] = str(self.root / "home")
        os.environ["CODEX_HOME"] = str(self.root / "codex_home")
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

        # 19 tp + 1 fp = 95% on positive findings -> allowed.
        for i in range(20):
            prose_auditor.run_audit_payload(
                self.sr,
                {
                    "audit_id": f"pa-seed-{i:02d}",
                    "host": "claude-code",
                    "session": "sess-seed",
                    "issue": "WI-aaaaaaaa",
                    "subcause": "uncertain:unbound",
                    "reply_text": f"seed reply {i} needs follow up",
                },
                runner=lambda _p, _c: json.dumps({
                    "verdict": "remaining_work",
                    "confidence": "high",
                    "remaining_work": [{"summary": "Follow up", "evidence_quote": "needs follow up"}],
                }),
            )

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

        # Spawn error fails open, cleans up payload file, and never breaks Stop hook.
        pdir = prose_auditor.auditor_pending_dir(self.sr)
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
        self.assertEqual(list(pdir.glob("*.json")) if pdir.exists() else [], [])

    def test_empty_or_omitted_evidence_quote_is_dropped(self):
        reply = "I still need to run tests. Optionally add metrics."
        raw = json.dumps({
            "verdict": "mixed",
            "confidence": "high",
            "remaining_work": [
                {"summary": "Empty quote", "evidence_quote": ""},
                {"summary": "Whitespace quote", "evidence_quote": "   "},
                {"summary": "Omitted quote"},
            ],
            "suggestions": [
                {"title": "Empty sug quote", "summary": "x", "evidence_quote": ""},
            ],
        })
        parsed = prose_auditor.parse_audit_result(raw, reply)
        self.assertEqual(parsed["verdict"], "clean")
        self.assertEqual(parsed["remaining_work"], [])
        self.assertEqual(parsed["suggestions"], [])
        self.assertEqual(parsed["dropped_ungrounded"], 4)

    def test_enforce_preserves_existing_checkpoint_state_and_merges_items(self):
        prose_auditor.save_auditor_config(
            self.sr, {"enabled": True, "modes": {"uncertain:unbound": "enforce"}}
        )
        stops.write_checkpoint(
            self.sr,
            "WI-cccccccc",
            session="sess-existing",
            state="stalled",
            incomplete=True,
            needs_replan=True,
            summary="Existing stall summary.",
            remaining=[{"id": "PA-1", "action": "Existing remaining step"}],
            follow_ups=["Existing follow up"],
        )
        reply = "I still need to update docs."
        rec = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-preserve-1",
                "host": "claude-code",
                "session": "sess-existing",
                "issue": "WI-cccccccc",
                "subcause": "uncertain:unbound",
                "reply_text": reply,
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [
                    {"summary": "Update docs", "evidence_quote": "still need to update docs."}
                ],
                "suggestions": [],
            }),
        )
        self.assertTrue(rec["enforced"])
        cp = stops.read_checkpoint(self.sr, "WI-cccccccc")
        self.assertEqual(cp["state"], "stalled")
        self.assertTrue(cp["needs_replan"])
        self.assertEqual(cp["summary"], "Existing stall summary.")
        self.assertEqual([r["action"] for r in cp["remaining"]], ["Existing remaining step", "Update docs"])
        self.assertEqual(cp["remaining"][1]["id"], "PA-2")
        self.assertEqual([f["text"] for f in cp["follow_ups"]], ["Existing follow up"])

    def test_path_traversal_and_symlink_rejected_without_unlinking(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        outside = self.root / "outside.json"
        outside.write_text('{"secret": true}', encoding="utf-8")
        with self.assertRaises(stops.StopsError):
            prose_auditor.run_audit_file(self.sr, outside)
        self.assertTrue(outside.exists())

        pdir = stops._private_dir(prose_auditor.auditor_pending_dir(self.sr), stop_at=self.sr)
        link = pdir / "pa-link.json"
        link.symlink_to(outside)
        with self.assertRaises(stops.StopsError):
            prose_auditor.run_audit_file(self.sr, link)
        self.assertTrue(outside.exists())
        self.assertTrue(link.is_symlink())

        bad_aid = prose_auditor.enqueue_audit(
            self.sr,
            {
                "audit_id": "../../outside",
                "subcause": "uncertain:unbound",
                "reply_text": "Should not write outside pending dir.",
            },
            spawn=lambda _s, _p: None,
        )
        self.assertIsNone(bad_aid)

    def test_recursion_guard_skips_nested_auditor_turns(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        with mock.patch.dict(os.environ, {prose_auditor.AUDITOR_ACTIVE_ENV: "1"}):
            self.assertIsNone(
                prose_auditor.enqueue_audit(
                    self.sr,
                    {"subcause": "uncertain:unbound", "reply_text": "nested"},
                    spawn=lambda _s, _p: (_ for _ in ()).throw(AssertionError("should not spawn")),
                )
            )
            with mock.patch("core.workflow.prose_auditor.enqueue_audit") as mocked:
                stop_judge.handle(
                    "stop",
                    {
                        "session_id": "sess-nested",
                        "cwd": str(self.root),
                        "last_assistant_message": "nested output",
                    },
                    state_root=self.sr,
                )
                mocked.assert_not_called()

    def test_precision_accounting_rejects_error_ignores_clean_dedups_and_fails_closed(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        prose_auditor.run_audit_payload(
            self.sr,
            {"audit_id": "pa-clean-1", "subcause": "uncertain:unbound", "reply_text": "all good"},
            runner=lambda _p, _c: json.dumps({"verdict": "clean", "confidence": "high"}),
        )
        prose_auditor.run_audit_payload(
            self.sr,
            {"audit_id": "pa-err-1", "subcause": "uncertain:unbound", "reply_text": "boom"},
            runner=lambda _p, _c: (None, "timeout"),
        )
        with self.assertRaises(stops.StopsError):
            prose_auditor.record_audit_label(self.sr, "pa-err-1", "tp")
        prose_auditor.record_audit_label(self.sr, "pa-clean-1", "tp")
        stats = prose_auditor.compute_precision_stats(self.sr)
        sub = stats["by_subcause"]["uncertain:unbound"]
        self.assertEqual(sub["labelled_total"], 0)
        self.assertIsNone(sub["precision"])

        # Duplicate audit_id records are deduplicated in precision stats.
        for _ in range(2):
            prose_auditor.run_audit_payload(
                self.sr,
                {"audit_id": "pa-dup-1", "subcause": "uncertain:unbound", "reply_text": "need more tests"},
                runner=lambda _p, _c: json.dumps({
                    "verdict": "remaining_work",
                    "confidence": "high",
                    "remaining_work": [{"summary": "More tests", "evidence_quote": "need more tests"}],
                }),
            )
        prose_auditor.record_audit_label(self.sr, "pa-dup-1", "tp")
        stats2 = prose_auditor.compute_precision_stats(self.sr)
        self.assertEqual(stats2["by_subcause"]["uncertain:unbound"]["labelled_tp"], 1)

        # Corrupt auditor-labels.json fails closed instead of wiping existing labels.
        stops._write_private(prose_auditor.auditor_labels_path(self.sr), "{corrupt", stop_at=self.sr)
        with self.assertRaises(stops.StopsError):
            prose_auditor.record_audit_label(self.sr, "pa-dup-1", "fp")

    def test_run_model_audit_headless_runner_paths_and_secret_redaction(self):
        cfg = prose_auditor.load_auditor_config(self.sr)
        self.assertEqual(prose_auditor.run_model_audit("p", cfg), (None, "no_runner_configured"))
        self.assertEqual(
            prose_auditor.run_model_audit("p", dict(cfg, host="nonexistent-host")),
            (None, "unknown_host:nonexistent-host"),
        )

        fake_bin = self.root / "fake_claude.py"
        fake_bin.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "assert '-p' in sys.argv\n"
            "assert '--restricted' in sys.argv\n"
            "assert os.environ.get('LOOME_PROSE_AUDITOR_ACTIVE') == '1'\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
            "'result': json.dumps({'verdict': 'clean', 'confidence': 'high'})}))\n",
            encoding="utf-8",
        )
        fake_bin.chmod(0o755)
        ok_cfg = dict(cfg, host="claude-code", model="haiku")
        with mock.patch.dict(os.environ, {"LOOME_CLAUDE_BIN": str(fake_bin)}):
            out, err = prose_auditor.run_model_audit("hi", ok_cfg, cwd=self.root)
        self.assertIsNone(err)
        self.assertEqual(json.loads(out)["verdict"], "clean")

        fail_bin = self.root / "fail_claude.py"
        fail_bin.write_text("#!/usr/bin/env python3\nimport sys; sys.exit(2)\n", encoding="utf-8")
        fail_bin.chmod(0o755)
        with mock.patch.dict(os.environ, {"LOOME_CLAUDE_BIN": str(fail_bin)}):
            out_fail, err_fail = prose_auditor.run_model_audit("hi", ok_cfg, cwd=self.root)
        self.assertIsNone(out_fail)
        self.assertTrue(str(err_fail).startswith("runner_error:"))

        slow_bin = self.root / "slow_claude.py"
        slow_bin.write_text("#!/usr/bin/env python3\nimport time; time.sleep(5)\n", encoding="utf-8")
        slow_bin.chmod(0o755)
        with mock.patch.dict(os.environ, {"LOOME_CLAUDE_BIN": str(slow_bin)}):
            self.assertEqual(
                prose_auditor.run_model_audit("hi", dict(ok_cfg, timeout_sec=1), cwd=self.root),
                (None, "timeout"),
            )

        with mock.patch.dict(os.environ, {"LOOME_CLAUDE_BIN": "/nonexistent-loome-auditor-bin"}):
            _, spawn_err = prose_auditor.run_model_audit("hi", ok_cfg, cwd=self.root)
        self.assertTrue(str(spawn_err).startswith("spawn_error:"))

        # Secret redaction in parse_audit_result.
        secret = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4"
        parsed = prose_auditor.parse_audit_result(
            json.dumps({"verdict": "clean", "confidence": "high", "reason": f"token {secret} leaked"}),
            f"reply {secret}",
        )
        self.assertNotIn(secret, parsed["reason"])

    def test_run_model_audit_uses_closed_pipe_stdin_and_new_session(self):
        probe = self.root / "auditor_stdin_probe.json"
        fake_agy = self.root / "fake_agy.py"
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
            "print(json.dumps({'status': 'SUCCESS', 'response': json.dumps({'verdict': 'clean', 'confidence': 'high'})}))\n",
            encoding="utf-8",
        )
        fake_agy.chmod(0o755)
        cfg = dict(prose_auditor.load_auditor_config(self.sr), host="antigravity", model="gemini-4-hydrogen-low")
        with mock.patch.dict(os.environ, {"LOOME_AGY_BIN": str(fake_agy)}):
            out, err = prose_auditor.run_model_audit("audit this", cfg, cwd=self.root)
        self.assertIsNone(err)
        self.assertEqual(json.loads(out)["verdict"], "clean")
        info = json.loads(probe.read_text(encoding="utf-8"))
        self.assertTrue(info["is_fifo"], info)
        self.assertFalse(info["is_chr"], info)
        self.assertEqual(info["eof_data"], "")
        self.assertTrue(info["new_session"], info)

    def test_symlinked_auditor_pending_dir_rejected_without_unlinking(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        outside_dir = self.root / "outside_dir"
        outside_dir.mkdir(parents=True)
        outside_file = outside_dir / "pa-external-1.json"
        outside_file.write_text('{"reply_text": "secret"}', encoding="utf-8")
        stops_dir = stops._private_dir(stops.stops_dir(self.sr), stop_at=self.sr)
        pending_link = stops_dir / prose_auditor.AUDITOR_PENDING_DIR
        pending_link.symlink_to(outside_dir)
        with self.assertRaises(stops.StopsError):
            prose_auditor.run_audit_file(self.sr, pending_link / "pa-external-1.json")
        self.assertTrue(outside_file.exists())

    def test_enforce_does_not_resurrect_resolved_checkpoint(self):
        prose_auditor.save_auditor_config(
            self.sr, {"enabled": True, "modes": {"uncertain:unbound": "enforce"}}
        )
        stops.write_checkpoint(
            self.sr,
            "WI-dddddddd",
            session="sess-old",
            state="active",
            incomplete=True,
            summary="Old resolved summary.",
            done_so_far=["Old completed step"],
            remaining=[{"id": "PA-1", "action": "Old resolved remaining"}],
            follow_ups=["Old resolved follow-up"],
            failure_trace=["old failure"],
            next_command_or_prompt="old next cmd",
        )
        stops.resolve_checkpoint(self.sr, "WI-dddddddd")
        rec = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-fresh-after-resolve",
                "host": "claude-code",
                "session": "sess-new",
                "issue": "WI-dddddddd",
                "subcause": "uncertain:unbound",
                "reply_text": "I still need to run smoke tests.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [
                    {"summary": "Run smoke tests", "evidence_quote": "still need to run smoke tests."}
                ],
                "suggestions": [],
            }),
        )
        self.assertTrue(rec["enforced"])
        cp = stops.read_checkpoint(self.sr, "WI-dddddddd")
        self.assertEqual(cp["state"], "active")
        self.assertNotIn("Old resolved", cp["summary"])
        self.assertEqual(cp["done_so_far"], [])
        self.assertEqual(cp["failure_trace"], [])
        self.assertEqual(cp["next_command_or_prompt"], "")
        self.assertEqual([r["action"] for r in cp["remaining"]], ["Run smoke tests"])
        self.assertEqual(cp["follow_ups"], [])

    def test_suppressed_stop_callback_does_not_enqueue_audit(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})

        def fake_record(_sr, _rec, _tid, *, persistent_cfg=None, decision_detail=None, issue_ref=None):
            if isinstance(decision_detail, dict):
                decision_detail["suppressed"] = True
            return False

        with mock.patch("core.workflow.stops.record_judgement", side_effect=fake_record):
            with mock.patch("core.workflow.prose_auditor.enqueue_audit") as mocked:
                out = stop_judge.handle(
                    "stop",
                    {
                        "session_id": "sess-suppressed",
                        "cwd": str(self.root),
                        "last_assistant_message": "Late suppressed reply.",
                    },
                    state_root=self.sr,
                )
                self.assertIsNone(out)
                mocked.assert_not_called()

    def test_prose_auditor_has_no_delivery_workflow_import(self):
        src = (REPO / "core" / "workflow" / "prose_auditor.py").read_text(encoding="utf-8")
        self.assertNotIn("import work_items", src)
        self.assertNotIn("import config", src)
        self.assertFalse(hasattr(prose_auditor, "_default_work_items_client"))
        self.assertFalse(hasattr(prose_auditor, "VERDICTS"))

    def test_precision_gate_excludes_optional_suggestion_and_uses_unrounded_comparison(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        # 20 optional_suggestion TPs must NOT unlock enforce mode for remaining_work.
        for i in range(20):
            prose_auditor.run_audit_payload(
                self.sr,
                {
                    "audit_id": f"pa-sug-only-{i:02d}",
                    "subcause": "uncertain:unbound",
                    "reply_text": f"Optionally add metric {i}.",
                },
                runner=lambda _p, _c: json.dumps({
                    "verdict": "optional_suggestion",
                    "confidence": "high",
                    "suggestions": [{"title": "Add metric", "evidence_quote": "Optionally add metric"}],
                }),
            )
            prose_auditor.record_audit_label(self.sr, f"pa-sug-only-{i:02d}", "tp")

        stats = prose_auditor.compute_precision_stats(self.sr)
        sub = stats["by_subcause"]["uncertain:unbound"]
        self.assertEqual(sub["labelled_total"], 0)
        self.assertIsNone(sub["precision"])
        self.assertFalse(sub["ready_for_enforce"])
        self.assertEqual(sub["suggestion_labelled_total"], 20)
        self.assertEqual(sub["suggestion_precision"], 1.0)
        with self.assertRaises(stops.StopsError):
            prose_auditor.set_auditor_mode(self.sr, "uncertain:unbound", "enforce")

        # Unrounded comparison: 2/3 = 0.666666... rounds to 0.6667, but < 0.6667 threshold.
        prose_auditor.save_auditor_config(self.sr, {"min_precision": 0.6667})
        for i, lbl in enumerate(("tp", "tp", "fp")):
            aid = f"pa-round-{i}"
            prose_auditor.run_audit_payload(
                self.sr,
                {"audit_id": aid, "subcause": "uncertain:question", "reply_text": "still need tests"},
                runner=lambda _p, _c: json.dumps({
                    "verdict": "remaining_work",
                    "confidence": "high",
                    "remaining_work": [{"summary": "Run tests", "evidence_quote": "still need tests"}],
                }),
            )
            prose_auditor.record_audit_label(self.sr, aid, lbl)
        stats_round = prose_auditor.compute_precision_stats(self.sr)
        q_sub = stats_round["by_subcause"]["uncertain:question"]
        self.assertEqual(q_sub["precision"], 0.6667)
        self.assertFalse(q_sub["ready_for_enforce"])
        with self.assertRaises(stops.StopsError):
            prose_auditor.set_auditor_mode(self.sr, "uncertain:question", "enforce")

    def test_run_audit_file_allows_parent_symlink_mismatch_and_suggestion_error_recorded(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        real_sr = self.root / "real_parent" / "state"
        real_sr.mkdir(parents=True)
        link_parent = self.root / "alias_parent"
        link_parent.symlink_to(self.root / "real_parent")
        alias_sr = link_parent / "state"

        prose_auditor.save_auditor_config(real_sr, {"enabled": True})
        spawned = []
        aid = prose_auditor.enqueue_audit(
            alias_sr,
            {"subcause": "uncertain:unbound", "reply_text": "Optionally refactor later."},
            spawn=lambda _sr, p: spawned.append(p),
        )
        self.assertIsNotNone(aid)
        # Pass canonicalized real_sr with uncanonicalized alias payload path (like /private/var vs /var).
        rec = prose_auditor.run_audit_file(
            real_sr.resolve(),
            spawned[0],
            runner=lambda _p, _c: json.dumps({
                "verdict": "optional_suggestion",
                "confidence": "high",
                "suggestions": [{"title": "Refactor", "evidence_quote": "Optionally refactor later."}],
            }),
        )
        self.assertEqual(rec["audit_id"], aid)
        self.assertEqual(rec["suggestion_error"], "skipped:no_router")
        self.assertFalse(spawned[0].exists())

    def test_enqueue_debounce_and_concurrency_cap(self):
        prose_auditor.save_auditor_config(
            self.sr, {"enabled": True, "debounce_sec": 60, "max_concurrent": 1}
        )
        spawned = []
        first = prose_auditor.enqueue_audit(
            self.sr,
            {"session": "s-deb", "subcause": "uncertain:unbound", "reply_text": "first"},
            spawn=lambda _sr, p: spawned.append(p),
        )
        self.assertIsNotNone(first)
        # Second call for same session within debounce_sec is skipped.
        second = prose_auditor.enqueue_audit(
            self.sr,
            {"session": "s-deb", "subcause": "uncertain:unbound", "reply_text": "second"},
            spawn=lambda _sr, p: spawned.append(p),
        )
        self.assertIsNone(second)
        # Different session is blocked by max_concurrent=1 while first pending file exists.
        third = prose_auditor.enqueue_audit(
            self.sr,
            {"session": "s-other", "subcause": "uncertain:unbound", "reply_text": "third"},
            spawn=lambda _sr, p: spawned.append(p),
        )
        self.assertIsNone(third)
        self.assertEqual(len(spawned), 1)

    def test_route_suggestions_propagates_client_add_failure_to_suggestion_error(self):
        prose_auditor.save_auditor_config(self.sr, {"enabled": True})
        failing_client = mock.Mock()
        failing_client.add.side_effect = RuntimeError("store unreadable")

        def _failing_router(sr, suggestions, **kwargs):
            return prose_auditor.route_suggestions(
                suggestions,
                issue_ref=kwargs.get("issue_ref"),
                audit_id=kwargs.get("audit_id"),
                work_items_client=failing_client,
            )

        rec = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-sug-err",
                "session": "s-sug-err",
                "issue": "WI-12345678",
                "subcause": "uncertain:unbound",
                "reply_text": "All done. Optionally add a caching layer later.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "optional_suggestion",
                "confidence": "high",
                "suggestions": [{
                    "title": "Add caching layer",
                    "summary": "Optional perf boost.",
                    "evidence_quote": "Optionally add a caching layer later.",
                }],
            }),
            suggestion_router=_failing_router,
        )
        self.assertEqual(rec["suggestions_routed"], [])
        self.assertIsNotNone(rec["suggestion_error"])
        self.assertIn("RuntimeError", rec["suggestion_error"])
        self.assertIn("store unreadable", rec["suggestion_error"])

    def test_enforce_skips_stale_resolved_newer_turn_and_done_issue(self):
        prose_auditor.save_auditor_config(
            self.sr,
            {"enabled": True, "modes": {"uncertain:unbound": "enforce"}},
        )
        finding_runner = lambda _p, _c: json.dumps({
            "verdict": "remaining_work",
            "confidence": "high",
            "remaining_work": [{
                "summary": "Finish pending edit",
                "evidence_quote": "I still need to finish the pending edit.",
            }],
        })

        # 1. Resolved checkpoint updated AFTER the audited turn must not be unlinked/reopened.
        cp_res_ref = "WI-11111111"
        t_old_ns = 1_000_000_000
        stops.write_checkpoint(
            self.sr, cp_res_ref, session="s-res", state="active", incomplete=True, summary="Initial"
        )
        stops.resolve_checkpoint(self.sr, cp_res_ref, note="resolved in newer turn")
        rec_res = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-stale-res",
                "ts": "2020-01-01T00:00:00Z",
                "ts_ns": t_old_ns,
                "session": "s-res",
                "issue": cp_res_ref,
                "subcause": "uncertain:unbound",
                "reply_text": "I still need to finish the pending edit.",
            },
            runner=finding_runner,
        )
        self.assertFalse(rec_res["enforced"])
        self.assertEqual(rec_res["enforce_skipped_reason"], "checkpoint_updated")
        cp_after = stops.read_checkpoint(self.sr, cp_res_ref)
        self.assertEqual(cp_after["state"], "resolved")
        self.assertFalse(cp_after["incomplete"])

        # 2. Session moved to a newer turn_id before async audit completed.
        stops.begin_prompt(self.sr, "s-turn", "turn-2")
        rec_turn = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-stale-turn",
                "ts_ns": 1_000_000_000,
                "turn_id": "turn-1",
                "session": "s-turn",
                "issue": "WI-22222222",
                "subcause": "uncertain:unbound",
                "reply_text": "I still need to finish the pending edit.",
            },
            runner=finding_runner,
        )
        self.assertFalse(rec_turn["enforced"])
        self.assertEqual(rec_turn["enforce_skipped_reason"], "stale_turn")
        self.assertIsNone(stops.read_checkpoint(self.sr, "WI-22222222"))

        # 3. Bound issue is already done.
        issues = stops.load_issues(self.sr)
        iss = stops._issue(issues, "WI-33333333", create=True)
        iss["status"] = "done"
        stops._save_issues(self.sr, issues)
        rec_done = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-stale-done",
                "ts_ns": 1_000_000_000,
                "session": "s-done",
                "issue": "WI-33333333",
                "subcause": "uncertain:unbound",
                "reply_text": "I still need to finish the pending edit.",
            },
            runner=finding_runner,
        )
        self.assertFalse(rec_done["enforced"])
        self.assertEqual(rec_done["enforce_skipped_reason"], "work_done")
        self.assertIsNone(stops.read_checkpoint(self.sr, "WI-33333333"))

    def test_run_model_audit_deleted_cwd_and_inaccessible_process_cwd(self):
        (self.root / "home").mkdir(parents=True, exist_ok=True)
        prose_auditor.save_auditor_config(
            self.sr, {"enabled": True, "host": "claude-code", "model": "haiku"}
        )
        deleted_cwd = self.root / "deleted_wt"
        deleted_cwd.mkdir()
        deleted_cwd.rmdir()

        fake_runner = mock.Mock()
        fake_runner.supports_read_only = True
        fake_runner.read_only_tools = ("Read",)
        fake_runner.scrub_env = ()
        fake_runner.build_argv.return_value = ["echo", "ok"]
        fake_runner.parse_output.return_value = mock.Mock(
            status="done",
            is_error=False,
            text=json.dumps({"verdict": "clean", "confidence": "high"}),
        )

        with (
            mock.patch.object(prose_auditor, "discover_runners", return_value={"claude-code": fake_runner}),
            mock.patch("pathlib.Path.cwd", side_effect=FileNotFoundError("no such cwd")),
            mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="{}", stderr="")),
        ):
            rec = prose_auditor.run_audit_payload(
                self.sr,
                {
                    "audit_id": "pa-del-cwd",
                    "session": "s-cwd",
                    "subcause": "uncertain:unbound",
                    "cwd": str(deleted_cwd),
                    "reply_text": "All done.",
                },
            )
        self.assertEqual(rec["verdict"], "clean")
        self.assertIsNone(rec["error"])

        # When both payload cwd and fallback cwds fail, returns invalid_cwd cleanly without raising.
        with (
            mock.patch.object(prose_auditor, "discover_runners", return_value={"claude-code": fake_runner}),
            mock.patch("pathlib.Path.cwd", side_effect=FileNotFoundError("no such cwd")),
            mock.patch("pathlib.Path.home", side_effect=OSError("no home")),
        ):
            out, err = prose_auditor.run_model_audit(
                "prompt", {"host": "claude-code", "model": "haiku"}, cwd=deleted_cwd
            )
        self.assertIsNone(out)
        self.assertEqual(err, "invalid_cwd")

    def test_polish_corrupt_debounce_non_dict_modes_and_enforce_error(self):
        # Non-dict modes in stop-control.json does not crash save_auditor_config.
        cfg_path = stops.config_path(self.sr)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps({"prose_auditor": {"modes": ["bad"]}}), encoding="utf-8")
        saved = prose_auditor.save_auditor_config(
            self.sr, {"enabled": True, "modes": {"uncertain:unbound": "enforce"}}
        )
        self.assertEqual(saved["modes"]["uncertain:unbound"], "enforce")

        # Corrupt debounce JSON resets fail-open (while symlinks are still rejected).
        dpath = prose_auditor.auditor_debounce_path(self.sr)
        dpath.parent.mkdir(parents=True, exist_ok=True)
        dpath.write_text("{corrupt json", encoding="utf-8")
        spawned = []
        aid = prose_auditor.enqueue_audit(
            self.sr,
            {"session": "s-deb-corrupt", "subcause": "uncertain:unbound", "reply_text": "hello"},
            spawn=lambda _sr, p: spawned.append(p),
        )
        self.assertIsNotNone(aid)
        self.assertEqual(len(spawned), 1)

        # Enforce error is recorded redacted when write_checkpoint raises.
        with mock.patch.object(stops, "write_checkpoint", side_effect=OSError("disk full")):
            rec = prose_auditor.run_audit_payload(
                self.sr,
                {
                    "audit_id": "pa-enf-err",
                    "session": "s-enf-err",
                    "issue": "WI-44444444",
                    "subcause": "uncertain:unbound",
                    "reply_text": "I still need to finish the task.",
                },
                runner=lambda _p, _c: json.dumps({
                    "verdict": "remaining_work",
                    "confidence": "high",
                    "remaining_work": [{
                        "summary": "Finish task",
                        "evidence_quote": "I still need to finish the task.",
                    }],
                }),
            )
        self.assertFalse(rec["enforced"])
        self.assertIsNotNone(rec["enforce_error"])
        self.assertIn("OSError", rec["enforce_error"])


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
            suggestions,
            issue_ref="WI-99999999",
            audit_id="pa-route-2",
            work_items_client=client,
        )
        self.assertEqual(second, [])

    def test_cli_stops_audit_status_and_mode_gate(self):
        env = dict(self.env, LOOME_STATE_ROOT=str(self.sr))
        res = subprocess.run(
            [sys.executable, "-B", DELIVERY_CLI, "stops", "audit", "status"],
            cwd=self.repo, env=env, capture_output=True, text=True, check=True,
        )
        data = json.loads(res.stdout)["data"]
        self.assertFalse(data["enabled"])
        self.assertEqual(data["min_precision"], 0.95)
        self.assertIn("uncertain:unbound", data["by_subcause"])

        blocked = subprocess.run(
            [sys.executable, "-B", DELIVERY_CLI, "stops", "audit", "mode", "uncertain:question", "enforce"],
            cwd=self.repo, env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("precision", blocked.stdout + blocked.stderr)

        # Incompatible flags across subcommands are rejected with exit code 2.
        bad_mix = subprocess.run(
            [sys.executable, "-B", DELIVERY_CLI, "stops", "audit", "status", "--force"],
            cwd=self.repo, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(bad_mix.returncode, 2)

    def test_real_chain_enqueue_cli_run_and_default_work_items_client(self):
        # Configure intake_rules pointing to a missing file to verify _audit_suggestion_router
        # passes rules=None instead of failing on load_rules.
        self.data_cli("init")
        cfg_file = self.tmp / "custom-project.json"
        write_json(cfg_file, {
            "paths": {
                "intake_guide": "project/delivery/intake.md",
                "intake_rules": "project/delivery/nonexistent-intake-rules.json",
                "requirements": "local/requirements",
            },
            "delivery": {"project": "demo",
                         "entrypoints": {"requirements": {"skill": "requirements-management", "provider": "local"},
                                         "development": {"skill": "development-workflow", "method": "plain"}}},
        })
        runner_script = self.tmp / "fake_claude_runner.py"
        runner_script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "assert '-p' in sys.argv\n"
            "assert '--restricted' in sys.argv\n"
            "inner = json.dumps({\n"
            "  'verdict': 'optional_suggestion',\n"
            "  'confidence': 'high',\n"
            "  'reason': 'Optional cleanup',\n"
            "  'remaining_work': [],\n"
            "  'suggestions': [{\n"
            "    'title': 'Add telemetry helper',\n"
            "    'summary': 'Optional future cleanup.',\n"
            "    'evidence_quote': 'Optionally add a telemetry helper later.'\n"
            "  }]\n"
            "})\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': inner}))\n",
            encoding="utf-8",
        )
        runner_script.chmod(0o755)
        prose_auditor.save_auditor_config(
            self.sr,
            {"enabled": True, "host": "claude-code", "model": "haiku"},
        )
        spawned_paths = []
        env = dict(
            self.env,
            LOOME_STATE_ROOT=str(self.sr),
            LOOME_PROJECT_CONFIG=str(cfg_file),
            LOOME_DATA_DB=str(self.env["LOOME_DATA_DB"]),
            LOOME_CLAUDE_BIN=str(runner_script),
        )
        with mock.patch.dict(os.environ, env):
            aid = prose_auditor.enqueue_audit(
                self.sr,
                {
                    "host": "claude-code",
                    "session": "sess-chain",
                    "issue": "WI-77777777",
                    "subcause": "uncertain:unbound",
                    "rule": "no_binding",
                    "cwd": str(self.repo),
                    "reply_text": "All done. Optionally add a telemetry helper later.",
                },
                spawn=lambda _sr, p: spawned_paths.append(p),
            )
        self.assertIsNotNone(aid)
        self.assertEqual(len(spawned_paths), 1)
        # Run WITHOUT --config on CLI: LOOME_PROJECT_CONFIG propagated via enqueue_audit payload must be used.
        run_res = subprocess.run(
            [
                sys.executable, "-B", DELIVERY_CLI,
                "stops", "audit", "run", str(spawned_paths[0]),
            ],
            cwd=self.repo, env=env, capture_output=True, text=True, check=True,
        )
        rec = json.loads(run_res.stdout)["data"]
        self.assertEqual(rec["verdict"], "optional_suggestion")
        self.assertEqual(len(rec["suggestions_routed"]), 1)
        self.assertFalse(spawned_paths[0].exists())

        client = work_items.WorkItems(Data(self.env["LOOME_DATA_DB"]), "demo", None)
        item, _ = client.load(rec["suggestions_routed"][0])
        self.assertEqual(item["bucket"], "suggestion")
        self.assertEqual(item["priority"], "P3")
        self.assertEqual(item["visibility"], "private")
        self.assertEqual(item["status"], "intake")
        self.assertIs(item["auto_start"], False)

        lbl_res = subprocess.run(
            [sys.executable, "-B", DELIVERY_CLI, "stops", "audit", "label", aid, "tp", "--note", "valid"],
            cwd=self.repo, env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(lbl_res.stdout)["data"]["label"], "tp")

    def test_enforce_done_subcause_writes_checkpoint_even_when_issue_done(self):
        prose_auditor.save_auditor_config(
            self.sr,
            {"enabled": True, "modes": {"done": "enforce"}},
        )
        issues = stops.load_issues(self.sr)
        iss = stops._issue(issues, "WI-88888888", create=True)
        iss["status"] = "done"
        stops._save_issues(self.sr, issues)
        finding_runner = lambda _p, _c: json.dumps({
            "verdict": "remaining_work",
            "confidence": "high",
            "remaining_work": [{
                "summary": "Run final verification check",
                "evidence_quote": "I still need to run the final verification check.",
            }],
        })
        reply_text = (
            "All done with the implementation. "
            + ("Verified module behavior. " * 10)
            + "I still need to run the final verification check."
        )
        rec = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-done-enforce",
                "ts_ns": 2_000_000_000,
                "session": "s-done-enforce",
                "issue": "WI-88888888",
                "subcause": "done",
                "reply_text": reply_text,
            },
            runner=finding_runner,
        )
        self.assertTrue(rec["enforced"])
        self.assertIsNone(rec["enforce_skipped_reason"])
        self.assertEqual(rec["checkpoint_ref"], "WI-88888888")
        cp = stops.read_checkpoint(self.sr, "WI-88888888")
        self.assertIsNotNone(cp)
        self.assertEqual(cp["state"], "active")
        self.assertEqual([r["action"] for r in cp["remaining"]], ["Run final verification check"])

    def test_enforce_multi_turn_updates_and_replaces_checkpoint_with_turn_id(self):
        prose_auditor.save_auditor_config(
            self.sr,
            {"enabled": True, "modes": {"uncertain:unbound": "enforce"}},
        )
        cp_ref = "WI-99999991"
        stops.begin_prompt(self.sr, "s-multi", "turn-1")
        t1_ns = time.time_ns() + 1_000_000_000
        t2_ns = time.time_ns() + 10_000_000_000
        rec1 = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-turn-1",
                "ts": "2025-01-01T00:00:00Z",
                "ts_ns": t1_ns,
                "turn_id": "turn-1",
                "session": "s-multi",
                "issue": cp_ref,
                "subcause": "uncertain:unbound",
                "reply_text": "Still need to add unit tests.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [{
                    "summary": "Add unit tests",
                    "evidence_quote": "Still need to add unit tests.",
                }],
            }),
        )
        self.assertTrue(rec1["enforced"])
        cp1 = stops.read_checkpoint(self.sr, cp_ref)
        self.assertEqual(cp1["turn_id"], "turn-1")

        # Turn 2 updates Turn 1's active checkpoint carrying turn-1.
        stops.begin_prompt(self.sr, "s-multi", "turn-2")
        rec2 = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-turn-2",
                "ts": "2099-01-01T00:00:00Z",
                "ts_ns": t2_ns,
                "turn_id": "turn-2",
                "session": "s-multi",
                "issue": cp_ref,
                "subcause": "uncertain:unbound",
                "reply_text": "Also need to update docs.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [{
                    "summary": "Update docs",
                    "evidence_quote": "Also need to update docs.",
                }],
            }),
        )
        self.assertTrue(rec2["enforced"])
        self.assertIsNone(rec2["enforce_skipped_reason"])
        cp2 = stops.read_checkpoint(self.sr, cp_ref)
        self.assertEqual(cp2["turn_id"], "turn-2")
        self.assertEqual([r["action"] for r in cp2["remaining"]], ["Add unit tests", "Update docs"])

        # Resolved Turn 2 checkpoint is replaced by Turn 3.
        stops.resolve_checkpoint(self.sr, cp_ref, note="resolved after turn 2")
        t3_ns = time.time_ns() + 20_000_000_000
        stops.begin_prompt(self.sr, "s-multi", "turn-3")
        rec3 = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-turn-3",
                "ts": "2099-01-01T00:01:00Z",
                "ts_ns": t3_ns,
                "turn_id": "turn-3",
                "session": "s-multi",
                "issue": cp_ref,
                "subcause": "uncertain:unbound",
                "reply_text": "Still need to run lint.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [{
                    "summary": "Run lint",
                    "evidence_quote": "Still need to run lint.",
                }],
            }),
        )
        self.assertTrue(rec3["enforced"])
        cp3 = stops.read_checkpoint(self.sr, cp_ref)
        self.assertEqual(cp3["state"], "active")
        self.assertEqual(cp3["turn_id"], "turn-3")
        self.assertEqual([r["action"] for r in cp3["remaining"]], ["Run lint"])

        # Host without native turn_id: newer turn_started_ns marks older audit stale_turn.
        stops.begin_prompt(self.sr, "s-notid", None)
        rec_notid = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-stale-notid",
                "ts_ns": 1_000_000_000,
                "session": "s-notid",
                "issue": "WI-99999992",
                "subcause": "uncertain:unbound",
                "reply_text": "Still need to run lint.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [{
                    "summary": "Run lint",
                    "evidence_quote": "Still need to run lint.",
                }],
            }),
        )
        self.assertFalse(rec_notid["enforced"])
        self.assertEqual(rec_notid["enforce_skipped_reason"], "stale_turn")

    def test_synthetic_turn_id_not_leaked_into_audit_payload_or_checkpoint(self):
        prose_auditor.save_auditor_config(
            self.sr,
            {"enabled": True, "modes": {"uncertain:unbound": "enforce"}},
        )
        spawned: list[Path] = []
        with mock.patch("core.workflow.prose_auditor._default_spawn", side_effect=lambda _sr, p: spawned.append(p)):
            out = stop_judge.handle(
                "stop",
                {
                    "session_id": "sess-syn",
                    "turn_id": "exec-0",
                    "synthetic_turn_id": True,
                    "cwd": str(self.repo),
                    "last_assistant_message": "I still need to verify this.",
                },
                state_root=self.sr,
            )
            self.assertIsNone(out)
        self.assertEqual(len(spawned), 1)
        payload = json.loads(spawned[0].read_text(encoding="utf-8"))
        self.assertIsNone(payload["turn_id"])

        # Unsafe/invalid turn_id is also rejected in enqueue_audit and run_audit_payload.
        rec = prose_auditor.run_audit_payload(
            self.sr,
            {
                "audit_id": "pa-bad-tid",
                "ts_ns": 2_000_000_000,
                "turn_id": "../bad-turn-id",
                "session": "sess-syn",
                "issue": "WI-99999993",
                "subcause": "uncertain:unbound",
                "reply_text": "I still need to verify this.",
            },
            runner=lambda _p, _c: json.dumps({
                "verdict": "remaining_work",
                "confidence": "high",
                "remaining_work": [{
                    "summary": "Verify this",
                    "evidence_quote": "I still need to verify this.",
                }],
            }),
        )
        self.assertTrue(rec["enforced"])
        cp = stops.read_checkpoint(self.sr, "WI-99999993")
        self.assertIsNone(cp.get("turn_id"))

    def test_non_string_evidence_quote_is_dropped(self):
        reply = "True 42 I still need to finish."
        raw = json.dumps({
            "verdict": "remaining_work",
            "confidence": "high",
            "remaining_work": [
                {"summary": "Bool quote", "evidence_quote": True},
                {"summary": "Num quote", "evidence_quote": 42},
            ],
            "suggestions": [
                {"title": "Bool sug", "evidence_quote": True},
            ],
        })
        parsed = prose_auditor.parse_audit_result(raw, reply)
        self.assertEqual(parsed["remaining_work"], [])
        self.assertEqual(parsed["suggestions"], [])
        self.assertEqual(parsed["dropped_ungrounded"], 3)
        self.assertEqual(parsed["verdict"], "clean")


if __name__ == "__main__":
    unittest.main()
