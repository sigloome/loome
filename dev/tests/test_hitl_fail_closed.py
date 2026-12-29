"""Regression tests for WI-45ba150e: HITL fail-closed entrypoints, AST gate, and ops_recovery lifecycle."""

from __future__ import annotations

import ast
import datetime as dt
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
for p in (str(REPO_ROOT), str(REPO_ROOT / "core" / "delivery-workflow")):
    if p not in sys.path:
        sys.path.insert(0, p)

import autopilot  # noqa: E402
from core.handoff import hitl, structured_hitl  # noqa: E402
from core.workflow import failure_triage  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402
import signals as signals_mod  # noqa: E402

NOW = dt.datetime(2026, 12, 29, 9, 0, tzinfo=dt.timezone.utc)


class TestHitlFailClosedAstGate(unittest.TestCase):
    def test_no_production_code_calls_raw_open_item(self) -> None:
        """AST static gate: no production .py file outside core/handoff/hitl.py may call or import open_item/_open_item."""
        hitl_path = (REPO_ROOT / "core" / "handoff" / "hitl.py").resolve()
        prod_roots = ("core", "adapters", "install", "profiles", "practices")
        offenders: list[str] = []
        for root_name in prod_roots:
            root = REPO_ROOT / root_name
            if not root.exists():
                continue
            for py_file in sorted(root.rglob("*.py")):
                if py_file.resolve() == hitl_path:
                    continue
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
                rel = py_file.relative_to(REPO_ROOT)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call):
                        func = node.func
                        name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else None)
                        if name in ("open_item", "_open_item"):
                            offenders.append(f"{rel}:{node.lineno} calls {name}()")
                    elif isinstance(node, ast.Attribute) and node.attr in ("open_item", "_open_item"):
                        offenders.append(f"{rel}:{node.lineno} references .{node.attr}")
                    elif isinstance(node, ast.ImportFrom):
                        for alias in node.names:
                            if alias.name in ("open_item", "_open_item"):
                                offenders.append(f"{rel}:{node.lineno} imports {alias.name}")
        self.assertEqual(offenders, [], f"Raw open_item/_open_item references forbidden in production: {offenders}")


class TestHitlStrongTypedEntrypoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sr = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_four_strong_typed_entrypoints_and_fail_closed_fallbacks(self) -> None:
        # 1. ask_human
        h_ask = hitl.ask_human(
            self.sr,
            work_item_id="WI-1",
            title="Need clarification",
            questions=[{"question": "Which option?"}],
            choices=["A", "B"],
            now=NOW,
        )
        self.assertEqual(h_ask["admission_class"], "human_reply")
        self.assertEqual(h_ask["binding"]["work_item_id"], "WI-1")

        # 2. request_hard_gate
        h_gate = hitl.request_hard_gate(
            self.sr,
            work_item_id="WI-2",
            gate="push",
            title="Push branch?",
            choices=["do not", "push"],
            error_code="post_merge_failed",
            now=NOW,
        )
        self.assertEqual(h_gate["admission_class"], "hard_gate")
        self.assertTrue(h_gate["hard_gate"])

        # 3. request_acceptance: signature must NOT accept error_code; rejects non-clean review
        sig = inspect.signature(hitl.request_acceptance)
        self.assertNotIn("error_code", sig.parameters)
        h_acc = hitl.request_acceptance(
            self.sr,
            work_item_id="WI-3",
            run_id="run-3",
            branch_head="abc1234",
            title="Branch ready",
            choices=["accept", "rework"],
            review={"status": "pass", "code": "clean"},
            now=NOW,
        )
        self.assertEqual(h_acc["admission_class"], "explicit_review")

        with self.assertRaises(hitl.HitlError) as ctx_rev:
            hitl.request_acceptance(
                self.sr,
                work_item_id="WI-3b",
                run_id="run-3b",
                title="Bad review",
                choices=["accept", "rework"],
                review={"status": "ops_error", "code": "malformed"},
                now=NOW,
            )
        self.assertEqual(ctx_rev.exception.code, "admission_denied")

        with self.assertRaises(hitl.HitlError) as ctx_rev2:
            hitl.request_acceptance(
                self.sr,
                work_item_id="WI-3c",
                run_id="run-3c",
                title="Non-clean review_status + unknown review",
                choices=["accept", "rework"],
                review={"status": "unknown"},
                review_status="review_malformed",
                now=NOW,
            )
        self.assertEqual(ctx_rev2.exception.code, "admission_denied")

        with self.assertRaises(hitl.HitlError) as ctx_rev3:
            hitl.request_acceptance(
                self.sr,
                work_item_id="WI-3d",
                run_id="run-3d",
                title="Origin failure_code",
                choices=["accept", "rework"],
                origin={"kind": "run", "run_id": "run-3d", "failure_code": "main_dirty"},
                now=NOW,
            )
        self.assertEqual(ctx_rev3.exception.code, "admission_denied")

        # 4. post_notice (including WORK_ITEM_OVERVIEW without work_item_id)
        h_notice = hitl.post_notice(
            self.sr,
            title="FYI",
            body="Something happened",
            now=NOW,
        )
        self.assertEqual(h_notice["admission_class"], "notice")
        self.assertEqual(h_notice["origin"]["kind"], "notice")
        self.assertEqual(h_notice["choices"], [])

        h_overview = hitl.post_notice(
            self.sr,
            title="Intake overview",
            body="Summary",
            origin={"kind": "notice", "record_kind": "work_item"},
            payload={"kind": "overview", "count": 1},
            now=NOW,
        )
        self.assertEqual(h_overview["admission_class"], "notice")
        self.assertEqual(h_overview["payload"], {"kind": "overview", "count": 1})

        # All 4 strong-typed entrypoints accept and preserve payload={...} (WI-70ad9db8 compat)
        h_ask_p = hitl.ask_human(
            self.sr, work_item_id="WI-p1", title="Q?", questions=[{"question": "Q?"}],
            choices=["a", "b"], payload={"kind": "h6_run_question"}, now=NOW,
        )
        self.assertEqual(h_ask_p["payload"], {"kind": "h6_run_question"})
        h_gate_p = hitl.request_hard_gate(
            self.sr, work_item_id="WI-p2", gate="GATE", title="Gate",
            choices=["do not"], payload={"kind": "hard_gate"}, now=NOW,
        )
        self.assertEqual(h_gate_p["payload"], {"kind": "hard_gate"})
        h_acc_p = hitl.request_acceptance(
            self.sr, work_item_id="WI-p3", run_id="run-p3", title="Branch ready",
            choices=["accept", "rework"], payload={"kind": "h4_branch_ready"}, now=NOW,
        )
        self.assertEqual(h_acc_p["payload"], {"kind": "h4_branch_ready"})

        # Fail-closed checks on _open_item:
        # A. Omitted admission_class with no resolvable class -> denied + ops_recovery + signal
        with self.assertRaises(hitl.HitlError) as ctx_omitted:
            hitl._open_item(
                self.sr,
                hitl_type="permission_admin",
                title="Ambiguous card",
                choices=["ok"],
                now=NOW,
            )
        self.assertEqual(ctx_omitted.exception.code, "admission_denied")

        # B. explicit_review with error_code (closed backdoor) -> denied
        with self.assertRaises(hitl.HitlError) as ctx_err:
            hitl._open_item(
                self.sr,
                hitl_type="acceptance_release",
                title="Backdoor error_code",
                choices=["accept", "rework"],
                admission_class="explicit_review",
                human_review_required=True,
                error_code="review_malformed",
                work_item_id="WI-4",
                run_id="run-4",
                now=NOW,
            )
        self.assertEqual(ctx_err.exception.code, "admission_denied")

        # C. run/work_item origin without work_item_id -> denied
        with self.assertRaises(hitl.HitlError) as ctx_wi:
            hitl._open_item(
                self.sr,
                hitl_type="clarification",
                title="Missing WI",
                questions=[{"question": "Why?"}],
                origin={"kind": "run", "run_id": "run-5"},
                now=NOW,
            )
        self.assertEqual(ctx_wi.exception.code, "admission_denied")

        # Verify zero-silent-drop fallback wrote ops_recovery + telemetry signal
        ops_recs = hitl.list_ops_recovery(self.sr, status="open")
        denied_recs = [r for r in ops_recs if r.get("code") == "hitl_admission_denied"]
        self.assertGreaterEqual(len(denied_recs), 3)
        events = signals_mod.load_events(self.sr)
        self.assertTrue(any((e.get("features") or {}).get("error_class") == "hitl_admission_denied" for e in events))

    def test_WI_45ba150e_ops_error_codes_single_source_and_js_parity(self) -> None:
        """WI-45ba150e: structured_hitl.OPS_ERROR_CODES matches questions.js and nav.js."""
        for code in (
            "intake_start_failed", "clone_failed", "branch_exists", "runner",
            "main_not_synced", "main_dirty", "prepare_failed", "hitl_admission_denied",
            "env_unhealthy", "stranded_recovery_exhausted",
        ):
            self.assertIn(code, structured_hitl.OPS_ERROR_CODES)
        import re
        for js_rel in ("adapters/orca/workbench-plugin/src/wb/questions.js",
                       "adapters/orca/workbench-plugin/src/wb/nav.js"):
            js_text = (REPO_ROOT / js_rel).read_text(encoding="utf-8")
            m = re.search(r"const OPS_ERROR_CODES = new Set\(\[(.*?)\]\);", js_text, re.DOTALL)
            self.assertIsNotNone(m, f"OPS_ERROR_CODES not found in {js_rel}")
            js_codes = set(re.findall(r"'([^']+)'", m.group(1)))
            self.assertEqual(js_codes, set(structured_hitl.OPS_ERROR_CODES), f"JS/Python drift in {js_rel}")


class TestStage1LifecycleAndMigrations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sr = Path(self._tmp.name)
        self.store = RunStore(self.sr / "runs.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_prepare_failed_writes_ops_recovery_and_blocks_until_resolved(self) -> None:
        self.store.create_run(
            run_id="run-prep-1", kind="background", work_item_ref="WI-prep-1",
            host="claude", model="sonnet",
        )
        row = self.store.get_run("run-prep-1")
        items = autopilot._Items(self.sr, {}, NOW)
        ctx = autopilot._Ctx(
            sr=self.sr, store=self.store, cfg=None, items=items, ctx={},
            launcher=None, intake_start=None, resolve_repo=None, intake_ready=None,
            sched_cfg=None, now=NOW, out={},
        )
        for _ in range(autopilot.MAX_PREPARE_FAILURES):
            autopilot._prepare_failed(ctx, row, "WI-prep-1", "clone_failed")

        self.assertEqual(hitl.list_items(self.sr, status="open", include_notices=False), [])
        ops = hitl.list_ops_recovery(self.sr, status="open")
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["code"], "clone_failed")
        self.assertEqual(ops[0]["binding"]["work_item_id"], "WI-prep-1")
        self.assertIn("WI-prep-1", autopilot._blocked_items(self.sr))

        hitl.resolve_ops_recovery(self.sr, ops[0]["id"], reason="fixed", by="test", now=NOW)
        self.assertNotIn("WI-prep-1", autopilot._blocked_items(self.sr))

    def test_close_obsolete_migrates_legacy_cards_and_auto_resolves_ops_recovery(self) -> None:
        # Legacy keep-waiting card in items.jsonl
        legacy_h = hitl._open_item(
            self.sr,
            hitl_type="permission_admin",
            title="Item WI-leg-1 cannot be prepared (clone_failed)",
            body="Preparing failed 3 times",
            choices=["keep waiting"],
            recommended="keep waiting",
            origin={"kind": "run", "run_id": "run-leg-1", "work_item": "WI-leg-1", "purpose": autopilot.NOTICE},
            gate="H6",
            admission_class="explicit_review",
            human_review_required=True,
            work_item_id="WI-leg-1",
            now=NOW,
        )
        # Same-run settled ready ops_recovery must NOT be auto-resolved on the next tick.
        self.store.create_run(
            run_id="run-ready-ops", kind="background", work_item_ref="WI-ready-ops",
            host="claude", model="sonnet", status="ready",
            start_args={"autopilot": {"processed": "ready", "phase": "settled"}},
        )
        ops_same_ready = hitl.record_ops_recovery(
            self.sr,
            code="rebase_conflict",
            title="WI-ready-ops: rebase_conflict",
            source="autopilot:self_apply",
            work_item_id="WI-ready-ops",
            run_id="run-ready-ops",
            now=NOW,
        )
        # Open ops_recovery bound to WI-active-1 which now has a running run
        ops_rec = hitl.record_ops_recovery(
            self.sr,
            code="runner",
            title="WI-active-1: runner",
            source="autopilot:h6",
            work_item_id="WI-active-1",
            run_id="run-old",
            now=NOW,
        )
        self.store.create_run(
            run_id="run-new", kind="background", work_item_ref="WI-active-1",
            host="claude", model="sonnet", status="running",
        )
        # Legacy H4 card with origin.post_merge_sha must NEVER be migrated/closed out of human inbox.
        post_merge_h4 = hitl._open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="Branch ready for WI-pm-1",
            body="Merged as deadbeef but check failed",
            choices=["accept", "rework"],
            origin={"kind": "run", "run_id": "run-pm-1", "work_item": "WI-pm-1",
                    "failure_code": "check_timeout", "post_merge_sha": "deadbeef1234"},
            gate="H4",
            admission_class="explicit_review",
            human_review_required=True,
            work_item_id="WI-pm-1",
            now=NOW,
        )
        # Sibling diagnose run and historical done run must NOT prematurely resolve ops_recovery.
        ops_hist = hitl.record_ops_recovery(
            self.sr,
            code="runner",
            title="WI-hist-1: runner",
            source="autopilot:h6",
            work_item_id="WI-hist-1",
            run_id="run-hist-fail",
            now=NOW,
        )
        self.store.create_run(
            run_id="run-hist-diag", kind="background", work_item_ref="WI-hist-1",
            host="claude", model="sonnet", status="running",
            start_args={"autopilot": {"diagnose": {"failure_key": "ft-hist"}}},
        )
        self.store.create_run(
            run_id="run-hist-done", kind="background", work_item_ref="WI-hist-1",
            host="claude", model="sonnet", status="done",
            start_args={"autopilot": {"applied": "deadbeef"}},
        )
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE runs SET updated_at = ? WHERE run_id = ?",
                ((NOW - dt.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"), "run-hist-done"),
            )
        # Legacy prepare_failed migration must also update prepare-failures.json for _blocked_items().
        autopilot._save_failures(self.sr, {"WI-leg-1": {"count": 3, "last": "clone_failed", "hitl": legacy_h["id"]}})
        out: dict = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(self.sr, self.store, out)

        self.assertEqual(hitl.get(self.sr, post_merge_h4["id"])["status"], "open")
        closed_legacy = hitl.get(self.sr, legacy_h["id"])
        self.assertEqual(closed_legacy["status"], "closed")
        self.assertEqual(closed_legacy["close_reason"], "migrated_ops_recovery")
        self.assertIn("WI-leg-1", autopilot._blocked_items(self.sr))

        open_ops = hitl.list_ops_recovery(self.sr, status="open")
        self.assertFalse(any(r["id"] == ops_rec["id"] for r in open_ops))
        self.assertTrue(any(r["id"] == ops_same_ready["id"] for r in open_ops))
        self.assertTrue(any(r["id"] == ops_hist["id"] for r in open_ops))
        self.assertTrue(any(r.get("dedupe_key") == f"legacy:{legacy_h['id']}" for r in open_ops))

    def test_failure_triage_open_escalation_routes_non_question_to_ops_recovery(self) -> None:
        rec = failure_triage.upsert_failure(
            self.sr,
            source="prep_failed",
            primary_id="WI-ft-1",
            code="clone_failed",
            work_item="WI-ft-1",
            error_code="clone_failed",
            now=NOW,
        )
        res = failure_triage.open_escalation_hitl(
            self.sr,
            rec,
            reason="transient_exhausted",
            now=NOW,
        )
        self.assertTrue(res["id"].startswith("OR-"))
        self.assertEqual(hitl.list_items(self.sr, status="open", include_notices=False), [])
        self.assertEqual(len(hitl.list_ops_recovery(self.sr, status="open")), 1)

    def test_deny_admission_redacts_telemetry_session_field(self) -> None:
        with self.assertRaises(hitl.HitlError):
            hitl._open_item(
                self.sr,
                hitl_type="permission_admin",
                title="Sensitive test",
                choices=["ok"],
                run_id="run token=ghp_SecretToken12345 user@example.com /Users/alice/secret",
                now=NOW,
            )
        events_dir = self.sr / "feedback" / "events"
        files = list(events_dir.glob("*.jsonl"))
        self.assertTrue(files)
        raw = files[0].read_text(encoding="utf-8")
        self.assertNotIn("ghp_SecretToken12345", raw)
        self.assertNotIn("user@example.com", raw)
        self.assertNotIn("/Users/alice", raw)

    def test_open_or_suppress_escalation_explicit_diag_repro_nr_does_not_auto_decline(self) -> None:
        repro_res = {"outcome": "not_reproduced", "evidence": "clean", "run_id": "r-exp-nr"}
        self.store.create_run(
            "r-exp-nr", kind="background", status="done", work_item_ref="WI-exp-nr",
            start_args={"autopilot": {"repro": {"id": "WI-exp-nr"}, "repro_option_a_pending": True,
                                      "repro_outcome": repro_res}},
        )
        rec = failure_triage.upsert_failure(
            self.sr,
            source="repro_not_reproduced",
            primary_id="WI-exp-nr",
            episode="r-exp-nr",
            code="not_reproduced",
            work_item="WI-exp-nr",
            run_id="r-exp-nr",
            error_code="not_reproduced",
            meta={"repro_result": repro_res},
            now=NOW,
        )
        settled: list[tuple[str, dict]] = []
        out: dict = {"failure_hitl_opened": [], "ops_recovery_opened": []}
        res = autopilot._open_or_suppress_escalation(
            self.sr, rec, reason="diag hitl without question", out=out, now=NOW, store=self.store,
            diagnosis={"action": "hitl", "reason": "needs owner"},
            intake_repro=lambda wi, r: settled.append((wi, r)) or {"status": "declined", "recorded": True},
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["channel"], "ops_recovery")
        self.assertEqual(settled, [])
        self.assertEqual(self.store.get_run("r-exp-nr")["start_args"]["autopilot"].get("repro_option_a_settled"), "suppressed")

    def test_stranded_self_apply_already_merged_resolves_ops_recovery_and_skips_new(self) -> None:
        import subprocess

        repo = Path(self._tmp.name) / "repo-stranded-merged"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
        (repo / "f.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "main"], check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "autopilot/merged"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)

        self.store.create_run(
            "run-sm-1", kind="background", status="ready", work_item_ref="WI-sm-1",
            branch="autopilot/merged",
            start_args={"autopilot": {"repo": str(repo), "branch": "autopilot/merged", "base": base_sha, "processed": "ready"}},
        )
        old_or = hitl.record_ops_recovery(
            self.sr, code="branch_missing", title="old ops", detail="d",
            source="autopilot:stranded_self_apply", work_item_id="WI-sm-1", run_id="run-sm-1", now=NOW,
        )
        row = self.store.get_run("run-sm-1")
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        target = {"repo": str(repo), "branch": "autopilot/merged", "base": base_sha}
        out = {"applied": [], "warnings": [], "auto_continued": [], "items_opened": []}
        autopilot._settle_stranded_self_apply(
            self.sr, self.store, autopilot._Items(self.sr, {}, NOW), row, sa, ap, {"auto_continue": {"enabled": False}},
            out, NOW, target, {"ok": False, "code": "branch_missing", "detail": "missing"},
        )
        self.assertEqual(hitl.list_ops_recovery(self.sr, status="open"), [])
        resolved = next(r for r in hitl.list_ops_recovery(self.sr, status=None) if r["id"] == old_or["id"])
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["close_reason"], "already_merged")

    def test_close_obsolete_ops_recovery_latch_respects_merged_and_deleted_branches(self) -> None:
        import subprocess

        repo = Path(self._tmp.name) / "repo-ops-latch"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
        (repo / "f.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "f.txt"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        base_sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "main"], check=True, capture_output=True, text=True).stdout.strip()

        self.store.create_run(
            "run-ol-merged", kind="background", status="ready", work_item_ref="WI-ol-1",
            branch="autopilot/ol-merged",
            start_args={"autopilot": {
                "repo": str(repo), "branch": "autopilot/ol-merged", "base": base_sha, "processed": "ready",
                "auto_accept": {"escalated_reason": "non_retryable:main_not_synced", "escalated_generation": "sha256:old"},
            }},
        )
        subprocess.run(["git", "-C", str(repo), "checkout", "-b", "autopilot/ol-merged"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "checkout", "main"], check=True, capture_output=True)
        or_m = hitl.record_ops_recovery(
            self.sr, code="main_not_synced", title="ol", detail="d",
            source="autopilot:h4", work_item_id="WI-ol-1", run_id="run-ol-merged", now=NOW,
        )

        self.store.create_run(
            "run-ol-deleted", kind="background", status="ready", work_item_ref="WI-ol-2",
            branch="autopilot/ol-gone",
            start_args={"autopilot": {
                "repo": str(repo), "branch": "autopilot/ol-gone", "base": base_sha, "processed": "ready",
                "auto_accept": {"escalated_reason": "non_retryable:main_not_synced", "escalated_generation": "sha256:old"},
            }},
        )
        or_d = hitl.record_ops_recovery(
            self.sr, code="main_not_synced", title="ol2", detail="d",
            source="autopilot:h4", work_item_id="WI-ol-2", run_id="run-ol-deleted", now=NOW,
        )

        out = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(self.sr, self.store, out)
        self.assertEqual(out["requeued"], [])
        m_rec = next(r for r in hitl.list_ops_recovery(self.sr, status=None) if r["id"] == or_m["id"])
        self.assertEqual(m_rec["status"], "resolved")
        self.assertEqual(m_rec["close_reason"], "already_merged")
        d_rec = next(r for r in hitl.list_ops_recovery(self.sr, status=None) if r["id"] == or_d["id"])
        self.assertEqual(d_rec["status"], "open")

    def test_close_obsolete_keeps_ops_for_cleaned_prep_repro_and_legacy_branch_exists_and_prep_wi(self) -> None:
        # 1. Cleaned failed prep/repro run with done status must NOT auto-resolve bound ops_recovery.
        self.store.create_run(
            "run-prep-cleaned", kind="background", status="done", work_item_ref="WI-pc-1",
            error_code="runner",
            start_args={"autopilot": {"prep": {"id": "WI-pc-1"}, "cleaned": True}},
        )
        or_prep = hitl.record_ops_recovery(
            self.sr, code="runner", title="prep fail", detail="d",
            source="failure_triage:prep_failed", work_item_id="WI-pc-1", run_id="run-prep-cleaned", now=NOW,
        )

        # 2. Legacy H6 offering RESOLVE_AND_MERGE or carrying outcome.message must NOT be migrated to ops_recovery.
        self.store.create_run(
            "run-be-1", kind="background", status="manual", work_item_ref="WI-be-1",
            error_code="branch_exists",
            start_args={"autopilot": {"processed": "manual"}},
        )
        h_be = hitl._open_item(
            self.sr, hitl_type="permission_admin", title="Branch exists",
            choices=[autopilot.RESOLVE_AND_MERGE, autopilot.KEEP_FOLDER],
            origin={"kind": "run", "mode": "question", "run_id": "run-be-1"},
            gate="H6", admission_class="explicit_review", human_review_required=True, work_item_id="WI-be-1",
            now=NOW,
        )
        self.store.create_run(
            "run-msg-1", kind="background", status="manual", work_item_ref="WI-msg-1",
            error_code="runner",
            start_args={"autopilot": {"processed": "manual", "outcome": {"message": "Need manual input"}}},
        )
        h_msg = hitl._open_item(
            self.sr, hitl_type="permission_admin", title="Need input",
            choices=["keep folder"],
            origin={"kind": "run", "mode": "question", "run_id": "run-msg-1"},
            gate="H6", admission_class="explicit_review", human_review_required=True, work_item_id="WI-msg-1",
            now=NOW,
        )

        # 3. Legacy prepare_failed card without binding.work_item_id or run row recovers work_item_id from item-failures.json.
        h_prep = hitl._open_item(
            self.sr, hitl_type="permission_admin", title="Item IN-99 cannot be prepared (clone_failed)",
            choices=["keep waiting"],
            origin=autopilot._item_origin("gone-prep-99"),
            gate="H6", admission_class="explicit_review", human_review_required=True, work_item_id="IN-99",
            now=NOW,
        )
        # Clear binding.work_item_id on disk to simulate pre-upgrade prepare_failed card.
        for fn in ("items.jsonl", "events.jsonl"):
            p = self.sr / "hitl" / fn
            if p.exists():
                rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
                for obj in rows:
                    if obj.get("id") == h_prep["id"]:
                        obj["binding"] = {}
                    if isinstance(obj.get("set"), dict) and obj["set"].get("id") == h_prep["id"]:
                        obj["set"]["binding"] = {}
                p.write_text("".join(json.dumps(o) + "\n" for o in rows), encoding="utf-8")
        autopilot._save_failures(self.sr, {"WI-pf-real": {"count": 3, "last": "clone_failed", "hitl": h_prep["id"]}})

        out = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(self.sr, self.store, out)

        self.assertEqual(hitl.get(self.sr, h_be["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_msg["id"])["status"], "open")
        self.assertEqual(hitl.get(self.sr, h_prep["id"])["close_reason"], "migrated_ops_recovery")
        open_ops = hitl.list_ops_recovery(self.sr, status="open")
        self.assertTrue(any(r["id"] == or_prep["id"] for r in open_ops))
        mig_prep = next(r for r in open_ops if r.get("dedupe_key") == f"legacy:{h_prep['id']}")
        self.assertEqual((mig_prep.get("binding") or {}).get("work_item_id"), "WI-pf-real")

    def test_prep_succeeded_resolves_failure_triage_ops_and_protected_h4_stays_open(self) -> None:
        import landscape

        # 1. failure_triage:prep_failed ops_recovery marks WI escalated, then resolves when later prep succeeds.
        rec = failure_triage.upsert_failure(
            self.sr, source="prep_failed", primary_id="WI-prep-ok", episode="ep1",
            code="clone_failed", work_item="WI-prep-ok", error_code="clone_failed", now=NOW,
        )
        ops = failure_triage.open_escalation_hitl(self.sr, rec, reason="prep_exhausted", now=NOW)
        self.assertEqual(ops["source"], "failure_triage:prep_failed")
        self.assertIn("WI-prep-ok", landscape.escalated_work_item_ids(self.sr))
        for prep_src in ("prep_failed", "failure_triage:prep_failed", "autopilot:prepare_failed"):
            autopilot._resolve_ops_recovery_for_run(
                self.sr, run_id="run-prep-ok", work_item_id="WI-prep-ok",
                source=prep_src, reason="prep_succeeded", now=NOW,
            )
        self.assertNotIn("WI-prep-ok", landscape.escalated_work_item_ids(self.sr))

        # 2. Legacy post-merge H4 identified via body text (_is_protected_h4) is NOT migrated to ops_recovery.
        self.store.create_run(
            "run-pm-body", kind="background", status="ready", work_item_ref="WI-pm-body",
            start_args={"autopilot": {"processed": "ready"}},
        )
        pm_h4 = hitl._open_item(
            self.sr, hitl_type="acceptance_release", title="Branch ready for WI-pm-body",
            body="It was merged to main as abcdef12.\nRun details:",
            choices=["accept", "rework"],
            origin={"kind": "run", "mode": "question", "run_id": "run-pm-body", "failure_code": "check_timeout"},
            gate="H4", admission_class="explicit_review", human_review_required=True,
            work_item_id="WI-pm-body", now=NOW,
        )
        out = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(self.sr, self.store, out)
        self.assertEqual(hitl.get(self.sr, pm_h4["id"])["status"], "open")

    def test_tick_manual_ops_recovery_run_not_duplicated_by_sweep_unhandled_failures(self) -> None:
        wt = Path(self._tmp.name) / "wt-man-ops"
        wt.mkdir()
        (wt / "dirty.txt").write_text("keep\n", encoding="utf-8")

        self.store.create_run(
            "run-man-ops-1", kind="background", status="manual", work_item_ref="WI-mo-1",
            error_code="quota_attempts", worktree=str(wt),
            start_args={"autopilot": {"item": {"id": "WI-mo-1"}}},
        )
        out: dict = {"applied": [], "accepted": [], "manual": [], "cleaned": [], "denials": [], "warnings": [],
                     "failures_swept": [], "diagnose_started": [], "diagnose_finished": [],
                     "failure_hitl_opened": [], "ops_recovery_opened": []}
        items = autopilot._Items(self.sr, {}, NOW)
        autopilot._finished(self.sr, self.store, items, out, now=NOW)
        autopilot._sweep_unhandled_failures(self.sr, self.store, {"enabled": True}, out, NOW)
        self.assertEqual(out["failures_swept"], [])
        self.assertEqual(failure_triage.list_failures(self.sr, include_resolved=True), [])
        ops = [r for r in hitl.list_ops_recovery(self.sr, status="open")
               if (r.get("binding") or {}).get("run_id") == "run-man-ops-1"]
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["source"], "autopilot:h6")

    def test_legacy_migration_preserves_ft_escalation_and_prep_auto_resolve(self) -> None:
        import landscape

        # 1. Legacy failure_triage card migrated to ops_recovery retains failure_triage:* source for escalated_work_item_ids.
        ft_rec = failure_triage.upsert_failure(
            self.sr, source="run_failed", primary_id="WI-lft-1", episode="ep1",
            code="runner", work_item="WI-lft-1", error_code="runner", now=NOW,
        )
        failure_triage.update_failure(self.sr, ft_rec["failure_key"], state="escalated_hitl", now=NOW)
        h_ft = hitl._open_item(
            self.sr, hitl_type="permission_admin", title="Failure triage WI-lft-1",
            choices=["retry"],
            origin={"kind": "record", "record_kind": "failure_triage", "ref": ft_rec["failure_key"], "work_item": "WI-lft-1"},
            gate="failure_triage", admission_class="explicit_review", human_review_required=True,
            work_item_id="WI-lft-1", now=NOW,
        )
        # 2. Legacy prepare_failed card migrated to ops_recovery gets source="autopilot:prepare_failed" and resolves on prep_succeeded.
        h_pf = hitl._open_item(
            self.sr, hitl_type="permission_admin", title="Item IN-55 cannot be prepared (clone_failed)",
            choices=["keep waiting"],
            origin=autopilot._item_origin("gone-prep-55"),
            gate="H6", admission_class="explicit_review", human_review_required=True,
            work_item_id="WI-lpf-1", now=NOW,
        )
        out = {"closed_questions": [], "requeued": [], "cleaned": []}
        autopilot._close_obsolete(self.sr, self.store, out)

        self.assertEqual(hitl.get(self.sr, h_ft["id"])["close_reason"], "migrated_ops_recovery")
        self.assertEqual(hitl.get(self.sr, h_pf["id"])["close_reason"], "migrated_ops_recovery")
        self.assertIn("WI-lft-1", landscape.escalated_work_item_ids(self.sr))
        for prep_src in ("prep_failed", "failure_triage:prep_failed", "autopilot:prepare_failed"):
            autopilot._resolve_ops_recovery_for_run(
                self.sr, run_id="run-prep-new", work_item_id="WI-lpf-1",
                source=prep_src, reason="prep_succeeded", now=NOW,
            )
        pf_ops = [r for r in hitl.list_ops_recovery(self.sr, status=None) if r.get("dedupe_key") == f"legacy:{h_pf['id']}"]
        self.assertEqual(len(pf_ops), 1)
        self.assertEqual(pf_ops[0]["status"], "resolved")
        self.assertEqual(pf_ops[0]["close_reason"], "prep_succeeded")


if __name__ == "__main__":
    unittest.main()
