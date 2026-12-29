"""Tests for stale already-merged work-item and superseded-decision lifecycle guardrails (WI-e564488a).

Covers all 4 approved mechanisms:
- Method 1: Host-side `prep` fact pre-injection (`git log` + referenced `D-xxx` status),
  read-only invariant, auto-closing high-confidence `already_implemented` via `nothing_to_do`,
  and blocking auto-close / flagging `stale_decision` when `decision_superseded` is present.
- Method 3: Lightweight decision-supersede propagation (`stale_decision`, strip `auto_start`,
  bump `prep_epoch` to invalidate `prep` and `prep-attempts.json`), idempotency, state filtering,
  no auto-close, no HITL spam cards, and `Data.link` / `delivery.py data link` hooks.
- Method 4: Decoupling `nothing_to_do` closure from cross-module deprecated-code cleanup via
  `run_outcome.follow_up_cleanups`, deduplicated derived `intake` work-item creation, closing
  the original item cleanly, removing empty worktree, notice with WI refs, and preserving H6
  when the item itself is NOT yet implemented.
- Method 5: Periodic external-merge `reconcile-merged` (`--dry-run` and `--apply`), strong-ref
  matching (no generic word false positives, no partial `#28` vs `#284`, exclusive `D-xxx` only),
  idempotency per `target_head`, cooldown gating in `autopilot.tick`, and prep re-triggering.
- End-to-end replay of the `IN-20058b91` + `D-882`/`D-586` scenario.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import run_outcome  # noqa: E402
import stale_guardrails  # noqa: E402
import work_items  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from dev.tests.test_autopilot_tick import DELIVERY, Base as TickBase  # noqa: E402
from dev.tests.test_delivery import DeliveryTestCase  # noqa: E402


def _git(*args, cwd=None) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    )
    return proc.stdout.strip()


def _add_decision(db: data_mod.Data, title: str, *, decision: str = "Use X",
                  status: str = "decided", decided_by: str = "human:owner",
                  legacy: list[str] | None = None, **extra) -> dict:
    payload = {
        "title": title,
        "decision": decision,
        "status": status,
        "decided_by": decided_by,
        "type": "technical",
        "scope": "project",
        **({"legacy": legacy} if legacy else {}),
        **extra,
    }
    return db.add("decision", payload)["record"]


class GuardrailBase(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.db_path = self.tmp / "loome.db"
        self.db = data_mod.Data(str(self.db_path), no_sync=True)
        self.db.ensure()
        self.live_db = data_mod.Data(str(self.db_path))
        self.rules = {
            "schema_version": 1,
            "owner": "owner",
            "default_priority": "P2",
            "rules": [],
        }
        self.q = work_items.WorkItems(self.db, "proj", self.rules, state_root=self.sr)
        self._env_patch = mock.patch.dict(
            os.environ, {"LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)},
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def make_repo(self, name: str = "app") -> Path:
        repo = self.tmp / name
        repo.mkdir()
        _git("init", "-q", "-b", "main", cwd=repo)
        (repo / "README.md").write_text("init\n", encoding="utf-8")
        _git("add", ".", cwd=repo)
        _git("commit", "-q", "-m", "initial commit", cwd=repo)
        return repo

    def commit_file(self, repo: Path, rel: str, content: str, msg: str) -> str:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        _git("add", rel, cwd=repo)
        _git("commit", "-q", "-m", msg, cwd=repo)
        return _git("rev-parse", "HEAD", cwd=repo)

    def add_wi(self, ref: str, title: str, *, summary: str = "", repos: list[str] | None = None,
               status: str = "intake", wi_type: str = "feature", priority: str | None = None,
               links: list[str] | None = None, source: str = "manual",
               received_at: str = "2026-12-20T00:00:00Z", auto_start: bool = False) -> dict:
        res = self.q.add(SimpleNamespace(
            source=source, ref=ref, title=title, summary=summary,
            requester="owner", assignee=None, type=wi_type, parent=None,
            visibility="private", status=status, repo=repos or [],
            priority=priority, link=links or [], attachment=[],
            received_at=received_at, due=None, trigger=None,
            derived_from=[], depends_on=[], blocks_release=[], warns_release=[],
            blocks_completion=[], unblock_delay=None, pre_release=[], pre_release_mode=None,
            subject_version=None, bucket="work", channel_origin=None, callback=[],
            input_id=None, by="owner",
        ))
        if auto_start:
            def _enable(it):
                it["auto_start"] = True
                return {"ok": True}
            self.q.mutate(res["id"], _enable)
        return res


class Method1PrepPreInjectionTests(GuardrailBase):
    """[M1] Host-side prep fact pre-injection, read-only invariant, and prep verdict handling."""

    def test_extract_tokens_and_match_commits_respects_boundaries(self):
        repo = self.make_repo("svc")
        self.commit_file(repo, "a.py", "a=1\n", "fix unrelated issue #2840 and D-8820")
        sha_hit = self.commit_file(repo, "b.py", "b=1\n", "feat: implement #284 per D-882 (IN-20058b91)")
        self.commit_file(repo, "c.py", "c=1\n", "chore: refactor logging pipeline")

        item = {
            "number": "IN-20058b91",
            "alias": "WI-11223344",
            "ref": "gitlab:proj:issue:284",
            "title": "Add billing guard per 1.2.3/D-882",
            "summary": "Follow up on #284 and D-882",
            "links": ["https://gitlab.example/org/svc/-/issues/284"],
        }
        tokens = stale_guardrails.extract_item_ref_tokens(item)
        self.assertIn("IN-20058b91", tokens)
        self.assertIn("#284", tokens)
        self.assertIn("D-882", tokens)

        entries = [{"name": "svc", "repo": str(repo), "clone": str(repo), "base": "main"}]
        matches = stale_guardrails.match_target_branch_commits(entries, tokens, limit=15)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["sha"], sha_hit[:12])

        # Boundary check: `#28` must NOT match `#284` or `#2840`; hyphenated IDs and version prefixes must not collide.
        self.commit_file(repo, "h.py", "h=1\n", "fix IN-20261128-001 and WI-12-sub and 1.2.3/D-88-1 and 2.0.0/IN-10")
        narrow = stale_guardrails.match_target_branch_commits(
            entries, ["#28", "D-88", "IN-20261128", "WI-12", "1.2.3/D-88", "IN-10"], limit=15,
        )
        self.assertEqual(narrow, [])

    def test_lookup_decision_statuses_flags_superseded_and_revised(self):
        old_d = _add_decision(self.db, "Old billing rule", decision="Keep v1", legacy=["1.2.3/D-882"])
        new_d = _add_decision(self.db, "New billing rule", decision="Use v2", legacy=["1.2.3/D-586"])
        self.db.link(new_d["id"], "supersedes", old_d["id"])

        rev_old = _add_decision(self.db, "Base retry policy", decision="3 retries")
        rev_new = _add_decision(self.db, "Tightened retry policy", decision="1 retry")
        self.db.link(rev_new["id"], "revises", rev_old["id"])

        active_d = _add_decision(self.db, "Active rule", decision="Keep active")

        statuses = stale_guardrails.lookup_decision_statuses(
            self.db, ["1.2.3/D-882", rev_old["alias"], active_d["alias"], "D-99999999"],
        )
        by_ref = {s["ref"]: s for s in statuses}
        self.assertTrue(by_ref["1.2.3/D-882"]["stale"])
        self.assertEqual(by_ref["1.2.3/D-882"]["superseded_by"][0]["ref"], "1.2.3/D-586")
        self.assertTrue(by_ref[rev_old["alias"]]["stale"])
        self.assertEqual(by_ref[rev_old["alias"]]["revised_by"][0]["ref"], rev_new["alias"])
        self.assertFalse(by_ref[active_d["alias"]]["stale"])
        self.assertNotIn("D-99999999", by_ref)

        block = stale_guardrails.format_prep_host_context(
            [{"repo": "svc", "branch": "refs/heads/main", "sha": "abc123456789", "subject": "feat: x", "token": "D-882"}],
            statuses,
        )
        self.assertIn("Matched target-branch commits:", block)
        self.assertIn("Referenced decisions status:", block)
        self.assertIn("SUPERSEDED", block)
        self.assertIn("REVISED", block)
        self.assertIn("1.2.3/D-586", block)

    def test_prepare_prep_row_injects_host_context_and_preserves_readonly_invariant(self):
        repo = self.make_repo("svc")
        origin = self.tmp / "svc-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, capture_output=True)
        _git("remote", "add", "origin", str(origin), cwd=repo)
        _git("push", "-q", "-u", "origin", "main", cwd=repo)
        sha = self.commit_file(repo, "feat.py", "ok = True\n", "feat: deliver #284 (IN-20058b91)")
        _git("push", "-q", "origin", "main", cwd=repo)
        old_d = _add_decision(self.db, "Old rule", decision="old", legacy=["1.2.3/D-882"])
        new_d = _add_decision(self.db, "New rule", decision="new", legacy=["1.2.3/D-586"])
        self.db.link(new_d["id"], "supersedes", old_d["id"])

        store = RunStore(default_db_path(self.sr))
        store.create_run("r-prep-1", kind="background", status="queued", work_item_ref="wi-1",
                         task_type="research", start_args={"autopilot": {"prep": {
                             "id": "wi-1", "alias": "WI-1", "number": "IN-20058b91",
                             "label": "IN-20058b91", "type": "feature", "status": "intake",
                             "prep_kind": "feature", "title": "Fix per D-882",
                             "summary": "Covers #284 and 1.2.3/D-882", "repos": ["svc"],
                             "links": ["https://gitlab.example/org/svc/-/issues/284"],
                             "basis": "b1", "context": {},
                         }}})
        row = store.get_run("r-prep-1")
        sa = autopilot._sa(row)
        out = {"warnings": [], "skipped": []}
        ctx = autopilot._Ctx(
            self.sr, store, autopilot_config.DEFAULTS, None, {}, None, None,
            lambda name: repo if name == "svc" else None,
            None, {}, dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc), out,
            decision_db=self.db,
        )
        autopilot._prepare_prep_row(ctx, row, sa)

        # Security invariant: prep stays strictly read-only with zero tools / no write access.
        self.assertIs(sa["write_access"], False)
        self.assertEqual(sa["tools"], [])
        self.assertIs(sa["sandbox"], False)
        prompt = Path(sa["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("do NOT run any shell commands", prompt)
        self.assertIn("Matched target-branch commits:", prompt)
        self.assertIn(sha[:12], prompt)
        self.assertIn("Referenced decisions status:", prompt)
        self.assertIn("1.2.3/D-586", prompt)
        self.assertIn("already_implemented", prompt)
        self.assertIn("decision_superseded", prompt)

    def test_prep_finished_auto_closes_high_confidence_already_implemented(self):
        wi = self.add_wi("r-1", "Already shipped", repos=["svc"], status="ready", priority="P2", auto_start=True)
        store = RunStore(default_db_path(self.sr))
        payload = {
            "type": "feature",
            "summary": "Already landed on main in commit abc123456789.",
            "confidence": "high",
            "already_implemented": True,
            "already_implemented_evidence": "abc123456789 (src/feature.py)",
            "decision_superseded": [],
            "questions": [],
            "detail_markdown": "Verified on main.",
        }
        store.create_run("r-p1", kind="background", status="ready", work_item_ref=wi["id"],
                         task_type="research", start_args={
                             "last_result": {"text": f"```json\n{json.dumps(payload)}\n```", "error": None},
                             "autopilot": {"prep": {"id": wi["id"], "alias": wi["alias"], "label": wi["alias"],
                                                    "status": "ready", "prep_kind": "feature", "title": "Already shipped",
                                                    "basis": work_items.fingerprint(self.q.load(wi["id"])[0])}},
                         })
        row = store.get_run("r-p1")
        out = {"warnings": [], "prepped": [], "auto_deduped": [], "auto_closed": [], "stale_decisions": [], "items_opened": []}
        items_q = autopilot._Items(self.sr, {}, dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc), lambda _id: wi["alias"])
        ok = autopilot._prep_finished(
            self.sr, row, "ready",
            lambda iid, data: self.q.prep_record(SimpleNamespace(id=iid, data=data, by="autopilot:prep")),
            out,
            items=items_q,
            intake_close_nothing_to_do=lambda iid, **kw: self.q.close_nothing_to_do(iid, **kw),
        )
        self.assertTrue(ok)
        loaded, _ = self.q.load(wi["id"])
        self.assertEqual(loaded["status"], "done")
        self.assertEqual(loaded["reason_code"], work_items.ALREADY_IMPLEMENTED)
        self.assertFalse(loaded.get("auto_start"))
        self.assertEqual(len(out["auto_closed"]), 1)
        self.assertTrue(any(n["origin"].get("source") == "autopilot:nothing_to_do" for n in hitl.list_items(self.sr)))

    def test_prep_finished_does_not_auto_close_when_decision_superseded(self):
        wi = self.add_wi("r-2", "Conflicted item", repos=["svc"], status="ready", priority="P2", auto_start=True)
        store = RunStore(default_db_path(self.sr))
        payload = {
            "type": "feature",
            "summary": "Core logic exists, but D-882 was superseded by D-586.",
            "confidence": "high",
            "already_implemented": True,
            "already_implemented_evidence": "abc123456789",
            "decision_superseded": [{"old_decision": "D-882", "new_decision": "D-586", "reason": "v2 replaced v1"}],
            "questions": ["Should we keep v2 behavior and close this item?"],
        }
        store.create_run("r-p2", kind="background", status="ready", work_item_ref=wi["id"],
                         task_type="research", start_args={
                             "last_result": {"text": f"```json\n{json.dumps(payload)}\n```", "error": None},
                             "autopilot": {"prep": {"id": wi["id"], "alias": wi["alias"], "label": wi["alias"],
                                                    "status": "ready", "prep_kind": "feature", "title": "Conflicted item",
                                                    "basis": work_items.fingerprint(self.q.load(wi["id"])[0])}},
                         })
        row = store.get_run("r-p2")
        out = {"warnings": [], "prepped": [], "auto_deduped": [], "auto_closed": [], "stale_decisions": [], "items_opened": []}
        closed_called = []
        ok = autopilot._prep_finished(
            self.sr, row, "ready",
            lambda iid, data: self.q.prep_record(SimpleNamespace(id=iid, data=data, by="autopilot:prep")),
            out,
            intake_close_nothing_to_do=lambda iid, **kw: closed_called.append(iid),
            intake_mark_stale_decision=lambda iid, entries, **kw: self.q.mark_stale_decision(iid, entries=entries, **kw),
        )
        self.assertTrue(ok)
        self.assertEqual(closed_called, [])
        loaded, _ = self.q.load(wi["id"])
        self.assertEqual(loaded["status"], "ready")
        self.assertFalse(loaded.get("auto_start"))
        self.assertTrue(loaded.get("stale_decision"))
        # Must remain fresh (not prep-invalidated by the very prep run that detected it).
        self.assertEqual(work_items.prep_state(loaded), "fresh")

    def test_prepare_prep_row_loads_graph_linked_decisions_and_existing_stale_decision(self):
        repo = self.make_repo("svc")
        origin = self.tmp / "svc-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, capture_output=True)
        _git("remote", "add", "origin", str(origin), cwd=repo)
        _git("push", "-q", "-u", "origin", "main", cwd=repo)
        old_d = _add_decision(self.db, "Old graph rule", decision="old", legacy=["1.2.3/D-882"])
        new_d = _add_decision(self.db, "New graph rule", decision="new", legacy=["1.2.3/D-586"])
        wi = self.add_wi("w-graph", "Graph linked only", repos=["svc"], status="intake")
        self.db.link(wi["id"], "derived_from", old_d["id"])
        # Linking supersedes triggers Method 3 -> stale_decision recorded on wi too!
        self.db.link(new_d["id"], "supersedes", old_d["id"])

        store = RunStore(default_db_path(self.sr))
        store.create_run("r-prep-g", kind="background", status="queued", work_item_ref=wi["id"],
                         task_type="research", start_args={"autopilot": {"prep": {
                             "id": wi["id"], "alias": wi["alias"], "label": wi["alias"],
                             "type": "feature", "status": "intake", "prep_kind": "feature",
                             "title": "Graph linked only", "summary": "", "repos": ["svc"],
                             "links": [], "basis": "b-g", "context": {},
                         }}})
        row = store.get_run("r-prep-g")
        sa = autopilot._sa(row)
        ctx = autopilot._Ctx(
            self.sr, store, autopilot_config.DEFAULTS, None, {}, None, None,
            lambda name: repo if name == "svc" else None,
            None, {}, dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc),
            {"warnings": [], "skipped": []}, decision_db=self.db,
        )
        autopilot._prepare_prep_row(ctx, row, sa)
        prompt = Path(sa["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Referenced decisions status:", prompt)
        self.assertIn("1.2.3/D-586", prompt)
        self.assertIn("Existing stale_decision markers:", prompt)

    def test_prep_finished_blocks_auto_close_for_existing_stale_or_incomplete_verdict(self):
        cases = [
            ("medium_conf", {"confidence": "medium", "already_implemented": True,
                             "already_implemented_evidence": "abc123", "questions": []}, []),
            ("open_questions", {"confidence": "high", "already_implemented": True,
                                "already_implemented_evidence": "abc123", "questions": ["Confirm?"]}, []),
            ("missing_evidence", {"confidence": "high", "already_implemented": True,
                                  "already_implemented_evidence": "", "questions": []}, []),
            ("existing_stale_marker", {"confidence": "high", "already_implemented": True,
                                       "already_implemented_evidence": "abc123", "questions": []},
             [{"old_decision": "D-882", "new_decision": "D-586", "relation": "supersedes"}]),
        ]
        store = RunStore(default_db_path(self.sr))
        for idx, (tag, extra, stale_markers) in enumerate(cases, 1):
            wi = self.add_wi(f"neg-{tag}", f"Neg {tag}", repos=["svc"], status="ready", priority="P2")
            payload = {"type": "feature", "summary": f"Case {tag}", "decision_superseded": [], **extra}
            rid = f"r-neg-{idx}"
            prep_meta = {
                "id": wi["id"], "alias": wi["alias"], "label": wi["alias"],
                "status": "ready", "prep_kind": "feature", "title": f"Neg {tag}",
                "basis": work_items.fingerprint(self.q.load(wi["id"])[0]),
                **({"stale_decision": stale_markers} if stale_markers else {}),
            }
            store.create_run(rid, kind="background", status="ready", work_item_ref=wi["id"],
                             task_type="research", start_args={
                                 "last_result": {"text": f"```json\n{json.dumps(payload)}\n```", "error": None},
                                 "autopilot": {"prep": prep_meta},
                             })
            closed_called = []
            out = {"warnings": [], "prepped": [], "auto_deduped": [], "auto_closed": [], "stale_decisions": []}
            autopilot._prep_finished(
                self.sr, store.get_run(rid), "ready",
                lambda iid, data: self.q.prep_record(SimpleNamespace(id=iid, data=data, by="autopilot:prep")),
                out,
                intake_close_nothing_to_do=lambda iid, **kw: closed_called.append(iid),
            )
            self.assertEqual(closed_called, [], tag)
            self.assertEqual(self.q.load(wi["id"])[0]["status"], "ready", tag)

    def test_prep_finished_blocks_mid_flight_supersede_and_status_change_atomically(self):
        wi = self.add_wi("mid-flight", "Shipped maybe", repos=["svc"], status="ready", priority="P2", auto_start=True)
        launch_basis = work_items.fingerprint(self.q.load(wi["id"])[0])
        store = RunStore(default_db_path(self.sr))
        payload = {
            "type": "feature",
            "summary": "Looks already implemented.",
            "confidence": "high",
            "already_implemented": True,
            "already_implemented_evidence": "abc1234",
            "decision_superseded": [],
            "questions": [],
        }
        store.create_run("r-mid", kind="background", status="ready", work_item_ref=wi["id"],
                         task_type="research", start_args={
                             "last_result": {"text": f"```json\n{json.dumps(payload)}\n```", "error": None},
                             "autopilot": {"prep": {
                                 "id": wi["id"], "alias": wi["alias"], "label": wi["alias"],
                                 "status": "ready", "prep_kind": "feature", "title": "Shipped maybe",
                                 "basis": launch_basis,
                             }},
                         })
        # Simulate Method 3 firing mid-flight (writes stale_decision and bumps prep_epoch).
        self.q.mark_stale_decision(wi["id"], entries=[
            {"old_decision": "D-882", "new_decision": "D-586", "relation": "supersedes"},
        ])
        out = {"warnings": [], "prepped": [], "auto_deduped": [], "auto_closed": [], "stale_decisions": []}
        autopilot._prep_finished(
            self.sr, store.get_run("r-mid"), "ready",
            lambda iid, data: self.q.prep_record(SimpleNamespace(id=iid, data=data, by="autopilot:prep")),
            out,
            intake_close_nothing_to_do=lambda iid, **kw: self.q.close_nothing_to_do(iid, **kw),
        )
        self.assertEqual(out["auto_closed"], [])
        self.assertEqual(self.q.load(wi["id"])[0]["status"], "ready")

        # Also enforce allowed_statuses=('intake', 'ready') atomically inside mutate().
        wi_info = self.add_wi("mid-info", "Moved to needs_info", repos=["svc"], status="needs_info")
        res = self.q.close_nothing_to_do(
            wi_info["id"], by="autopilot:prep", summary="Done?", evidence="abc",
            allowed_statuses=("intake", "ready"), reject_stale_decision=True,
        )
        self.assertFalse(res["closed"])
        self.assertEqual(self.q.load(wi_info["id"])[0]["status"], "needs_info")

    def test_prep_finished_auto_closes_zero_repo_item_when_prep_backfills_repos(self):
        wi = self.add_wi("zero-repo", "Already shipped no repo", repos=[], status="ready", priority="P2", auto_start=True)
        launch_basis = work_items.fingerprint(self.q.load(wi["id"])[0])
        store = RunStore(default_db_path(self.sr))
        payload = {
            "type": "feature",
            "summary": "Discovered repo svc; already implemented in abc1234.",
            "confidence": "high",
            "repos": ["svc"],
            "already_implemented": True,
            "already_implemented_evidence": "abc1234 (svc/feature.py)",
            "decision_superseded": [],
            "questions": [],
        }
        store.create_run("r-zero", kind="background", status="ready", work_item_ref=wi["id"],
                         task_type="research", start_args={
                             "last_result": {"text": f"```json\n{json.dumps(payload)}\n```", "error": None},
                             "autopilot": {"prep": {
                                 "id": wi["id"], "alias": wi["alias"], "label": wi["alias"],
                                 "status": "ready", "prep_kind": "feature", "title": "Already shipped no repo",
                                 "repos": [], "basis": launch_basis,
                             }},
                         })
        out = {"warnings": [], "prepped": [], "auto_deduped": [], "auto_closed": [], "stale_decisions": []}
        autopilot._prep_finished(
            self.sr, store.get_run("r-zero"), "ready",
            lambda iid, data: self.q.prep_record(SimpleNamespace(id=iid, data=data, by="autopilot:prep")),
            out,
            intake_close_nothing_to_do=lambda iid, **kw: self.q.close_nothing_to_do(iid, **kw),
        )
        self.assertEqual(len(out["auto_closed"]), 1)
        loaded = self.q.load(wi["id"])[0]
        self.assertEqual(loaded["status"], "done")
        self.assertEqual(loaded["repos"], ["svc"])
        self.assertEqual(loaded["reason_code"], work_items.ALREADY_IMPLEMENTED)


class Method3DecisionSupersedePropagationTests(GuardrailBase):
    """[M3] Lightweight decision-supersede propagation marks open items stale without auto-closing."""

    def test_supersede_marks_open_items_strips_auto_start_invalidates_prep_idempotently(self):
        old_d = _add_decision(self.db, "Old rule", decision="Old", legacy=["1.2.3/D-882"])
        new_d = _add_decision(self.db, "New rule", decision="New", legacy=["1.2.3/D-586"])

        wi_ready = self.add_wi("w-ready", "Implement per D-882", status="ready", priority="P2", auto_start=True)
        wi_intake = self.add_wi("w-intake", "Linked item", status="intake")
        self.db.link(wi_intake["id"], "derived_from", old_d["id"])
        wi_inprog = self.add_wi("w-prog", "Active per D-882", status="in_progress", auto_start=True)
        wi_done = self.add_wi("w-done", "Done per D-882", status="done")
        wi_declined = self.add_wi("w-decl", "Declined per D-882", status="declined")
        wi_unrelated = self.add_wi("w-unrel", "Unrelated D-8820 item", status="ready", auto_start=True)

        # Record fresh prep on wi_ready before supersede.
        self.q.prep_record(SimpleNamespace(
            id=wi_ready["id"],
            data={"type": "feature", "summary": "Ready to run.", "confidence": "high"},
            by="autopilot:prep",
        ))
        before_ready, _ = self.q.load(wi_ready["id"])
        self.assertEqual(work_items.prep_state(before_ready), "fresh")
        old_basis = work_items.fingerprint(before_ready)

        # Linking via Data.link triggers Method 3 propagation automatically!
        self.live_db.link(new_d["id"], "supersedes", old_d["id"])

        after_ready, _ = self.q.load(wi_ready["id"])
        self.assertEqual(after_ready["status"], "ready")  # NOT auto-closed or declined
        self.assertFalse(after_ready["auto_start"])
        self.assertEqual(work_items.prep_state(after_ready), "stale")
        self.assertNotEqual(work_items.fingerprint(after_ready), old_basis)
        self.assertEqual(len(after_ready["stale_decision"]), 1)
        self.assertEqual(after_ready["stale_decision"][0]["relation"], "supersedes")
        self.assertEqual(after_ready["stale_decision"][0]["new_decision"], "1.2.3/D-586")
        self.assertEqual(after_ready["history"][-1]["by"], "loome:decision-sync")

        after_intake, _ = self.q.load(wi_intake["id"])
        self.assertEqual(after_intake["status"], "intake")
        self.assertTrue(after_intake.get("stale_decision"))

        # Untouched states & boundary-safe non-match.
        for unt_id in (wi_inprog["id"], wi_done["id"], wi_declined["id"], wi_unrelated["id"]):
            unt, _ = self.q.load(unt_id)
            self.assertFalse(unt.get("stale_decision"))
        self.assertTrue(self.q.load(wi_unrelated["id"])[0]["auto_start"])
        self.assertTrue(self.q.load(wi_inprog["id"])[0]["auto_start"])

        # Re-running propagation is idempotent (no duplicate stale_decision or history noise).
        hist_len = len(after_ready["history"])
        epoch_val = after_ready["prep_epoch"]
        res2 = stale_guardrails.propagate_decision_supersede(
            self.db, new_decision_ref=new_d["id"], old_decision_refs=[old_d["id"]], relation="supersedes",
        )
        self.assertEqual(res2["updated"], [])
        reloaded, _ = self.q.load(wi_ready["id"])
        self.assertEqual(len(reloaded["history"]), hist_len)
        self.assertEqual(reloaded["prep_epoch"], epoch_val)

        # No per-item HITL spam cards created.
        self.assertEqual(hitl.list_items(self.sr), [])

    def test_delivery_data_link_cli_triggers_propagation_without_corrupting_stdout(self):
        old_d = _add_decision(self.db, "Old CLI rule", decision="v1", legacy=["2.0.0/D-101"])
        new_d = _add_decision(self.db, "New CLI rule", decision="v2", legacy=["2.0.0/D-202"])
        wi = self.add_wi("w-cli", "Track 2.0.0/D-101", status="ready", priority="P2", auto_start=True)

        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)}
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--db", str(self.db_path),
             "data", "link", new_d["alias"], "supersedes", old_d["alias"]],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        # Stdout must remain a single clean JSON envelope.
        envelope = json.loads(proc.stdout)
        self.assertTrue(envelope["ok"])
        after, _ = self.q.load(wi["id"])
        self.assertFalse(after["auto_start"])
        self.assertTrue(after.get("stale_decision"))

    def test_delivery_data_link_dry_run_does_not_propagate_and_simultaneous_sup_rev(self):
        old_sup = _add_decision(self.db, "Old sup", decision="v1", legacy=["3.0.0/D-111"])
        old_rev = _add_decision(self.db, "Old rev", decision="v1", legacy=["3.0.0/D-222"])
        new_d = _add_decision(self.db, "New combined", decision="v2", legacy=["3.0.0/D-333"])
        wi_sup = self.add_wi("w-sup", "Uses 3.0.0/D-111", status="ready", priority="P2", auto_start=True)
        wi_rev = self.add_wi("w-rev", "Uses 3.0.0/D-222", status="ready", priority="P2", auto_start=True)

        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)}
        dry = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--db", str(self.db_path),
             "data", "link", new_d["alias"], "supersedes", old_sup["alias"], "--dry-run"],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertEqual(dry.returncode, 0, dry.stderr + dry.stdout)
        self.assertTrue(self.q.load(wi_sup["id"])[0]["auto_start"])
        self.assertFalse(self.q.load(wi_sup["id"])[0].get("stale_decision"))

        # Simultaneous supersedes + revises both propagate independently.
        res = stale_guardrails.propagate_from_data_write(
            self.db, op="update", kind="decision", record=new_d,
            payload={"supersedes": [old_sup["id"]], "revises": [old_rev["id"]]},
        )
        self.assertEqual(len(res["updated"]), 2)
        self.assertFalse(self.q.load(wi_sup["id"])[0]["auto_start"])
        self.assertFalse(self.q.load(wi_rev["id"])[0]["auto_start"])
        self.assertEqual(self.q.load(wi_sup["id"])[0]["stale_decision"][0]["relation"], "supersedes")
        self.assertEqual(self.q.load(wi_rev["id"])[0]["stale_decision"][0]["relation"], "revises")

        # `core/decisions/record.py` --link supersedes also triggers propagation.
        sys.path.insert(0, str(REPO / "core" / "decisions"))
        import ledger as ledger_mod  # noqa: PLC0415
        import record as dec_record  # noqa: PLC0415
        old_rec_d = _add_decision(self.db, "Old rec rule", decision="v1", legacy=["4.0.0/D-444"])
        wi_rec = self.add_wi("w-dec-rec", "Uses 4.0.0/D-444", status="ready", priority="P2", auto_start=True)
        ledger_path = ledger_mod.ledger_path(self.sr)
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        ledger_path.write_text(json.dumps({
            "id": "L-1", "host": "antigravity", "session_id": "s1",
            "turn_id": "t1", "ts": "2026-12-29T00:00:00Z", "text": "Replace 4.0.0/D-444",
        }) + "\n", encoding="utf-8")
        dec_record.record_to_store(
            self.sr, self.db_path, ledger_ids=["L-1"], title="Replace 4.0.0/D-444",
            decision="Use new rule", decision_type="technical", decision_scope="project",
            project="proj", decided_by="human:owner",
            links=[("supersedes", old_rec_d["id"])],
        )
        self.assertFalse(self.q.load(wi_rec["id"])[0]["auto_start"])
        self.assertTrue(self.q.load(wi_rec["id"])[0].get("stale_decision"))

        # `delivery.py data add decision` and `delivery.py data update` with supersedes/revises propagate too.
        old_add_d = _add_decision(self.db, "Old add rule", decision="v1", legacy=["5.0.0/D-555"])
        old_upd_d = _add_decision(self.db, "Old upd rule", decision="v1", legacy=["5.0.0/D-666"])
        wi_add = self.add_wi("w-cli-add", "Uses 5.0.0/D-555", status="ready", priority="P2", auto_start=True)
        wi_upd = self.add_wi("w-cli-upd", "Uses 5.0.0/D-666", status="ready", priority="P2", auto_start=True)
        add_proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--db", str(self.db_path),
             "data", "add", "decision", "--data", json.dumps({
                 "title": "New add rule", "decision": "v2", "status": "decided",
                 "decided_by": "human:owner", "type": "technical", "scope": "project",
                 "supersedes": [old_add_d["id"]],
             })],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertEqual(add_proc.returncode, 0, add_proc.stderr + add_proc.stdout)
        add_env = json.loads(add_proc.stdout)
        self.assertTrue(add_env["ok"])
        self.assertFalse(self.q.load(wi_add["id"])[0]["auto_start"])
        self.assertTrue(self.q.load(wi_add["id"])[0].get("stale_decision"))

        upd_proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--db", str(self.db_path),
             "data", "update", add_env["data"]["record"]["alias"],
             "--set", f'revises=["{old_upd_d["id"]}"]'],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertEqual(upd_proc.returncode, 0, upd_proc.stderr + upd_proc.stdout)
        self.assertTrue(json.loads(upd_proc.stdout)["ok"])
        self.assertFalse(self.q.load(wi_upd["id"])[0]["auto_start"])
        self.assertEqual(self.q.load(wi_upd["id"])[0]["stale_decision"][0]["relation"], "revises")

        # TOCTOU: `_update_work_item_stale_decision` skips an item that transitioned to `in_progress`.
        wi_race = self.add_wi("w-race", "Moved active", status="in_progress", auto_start=True)
        race_res = stale_guardrails._update_work_item_stale_decision(
            self.db, wi_race["id"],
            [{"old_decision": "5.0.0/D-555", "new_decision": "new", "relation": "supersedes"}],
            by="loome:decision-sync", invalidate_prep=True, now_iso="2026-12-29T09:00:00Z",
        )
        self.assertIsNone(race_res)
        self.assertTrue(self.q.load(wi_race["id"])[0]["auto_start"])

    def test_propagate_isolates_per_item_and_per_task_errors(self):
        old_sup = _add_decision(self.db, "Old err sup", decision="v1", legacy=["6.0.0/D-701"])
        old_rev = _add_decision(self.db, "Old err rev", decision="v1", legacy=["6.0.0/D-702"])
        new_d = _add_decision(self.db, "New err combined", decision="v2", legacy=["6.0.0/D-703"])
        wi_bad = self.add_wi("w-bad", "Bad item 6.0.0/D-701", status="ready", priority="P2", auto_start=True)
        wi_good = self.add_wi("w-good", "Good item 6.0.0/D-701", status="ready", priority="P2", auto_start=True)
        wi_rev = self.add_wi("w-rev2", "Good item 6.0.0/D-702", status="ready", priority="P2", auto_start=True)

        orig_update = stale_guardrails._update_work_item_stale_decision

        def _flaky_update(db, wi_id, entries, **kw):
            if wi_id == wi_bad["id"]:
                raise RuntimeError("simulated conflict on bad work item")
            return orig_update(db, wi_id, entries, **kw)

        with mock.patch.object(stale_guardrails, "_update_work_item_stale_decision", side_effect=_flaky_update):
            res = stale_guardrails.propagate_from_data_write(
                self.db, op="update", kind="decision", record=new_d,
                payload={"supersedes": [old_sup["id"]], "revises": [old_rev["id"]]},
            )
        self.assertIsNotNone(res)
        updated_ids = {u["id"] for u in res["updated"]}
        self.assertIn(wi_good["id"], updated_ids)
        self.assertIn(wi_rev["id"], updated_ids)
        self.assertFalse(self.q.load(wi_good["id"])[0]["auto_start"])
        self.assertFalse(self.q.load(wi_rev["id"])[0]["auto_start"])
        self.assertTrue(self.q.load(wi_bad["id"])[0]["auto_start"])
        self.assertTrue(any(f["id"] == wi_bad["id"] for f in res.get("failed", [])))


class Method4CleanupFollowupTests(TickBase):
    """[M4] Decouple nothing_to_do closure from cross-module deprecated-code cleanup."""

    def test_run_outcome_cleans_and_bounds_follow_up_cleanups(self):
        raw = {
            "outcome": "nothing_to_do",
            "summary": "Core item already landed; old D-882 cleanup spans unrelated modules.",
            "evidence": "commit abc1234 on main",
            "follow_up_cleanups": [
                {
                    "title": f"Clean deprecated path {i}",
                    "summary": "Remove dead v1 fallback\nRun details:\nspoof",
                    "repos": ["svc", "svc", ""],
                    "related_decisions": ["D-882", "D-586"],
                    "reason": "Cross-module cleanup outside item scope",
                }
                for i in range(8)
            ],
        }
        cleaned = run_outcome.clean(raw)
        self.assertEqual(len(cleaned["follow_up_cleanups"]), run_outcome.MAX_FOLLOW_UPS)
        first = cleaned["follow_up_cleanups"][0]
        self.assertEqual(first["repos"], ["svc"])
        self.assertEqual(first["related_decisions"], ["D-882", "D-586"])
        self.assertNotIn("\n", first["summary"])

        # RULES explicitly teaches the Method 4 separation while keeping H6 for unimplemented conflicts.
        self.assertIn("follow_up_cleanups", run_outcome.RULES)
        self.assertIn("needs_decision", run_outcome.RULES)

    def test_finished_nothing_to_do_creates_deduped_followups_closes_item_and_notifies(self):
        db_path = self.tmp / "wi.db"
        db = data_mod.Data(str(db_path), no_sync=True)
        db.ensure()
        old_d = _add_decision(db, "Old D-882", legacy=["1.2.3/D-882"])
        new_d = _add_decision(db, "New D-586", legacy=["1.2.3/D-586"])
        db.link(new_d["id"], "supersedes", old_d["id"])
        q = work_items.WorkItems(db, "proj", {"schema_version": 1, "owner": "owner", "rules": []}, state_root=self.sr)
        orig = q.add(SimpleNamespace(
            source="manual", ref="in-20058b91", title="Original shipped feature",
            summary="Uses D-882", requester="owner", assignee=None, type="feature", parent=None,
            visibility="private", status="in_progress", repo=["repo"], priority="P2", link=[],
            attachment=[], received_at="2026-12-20T00:00:00Z", due=None, trigger=None,
            derived_from=[], depends_on=[], blocks_release=[], warns_release=[],
            blocks_completion=[], unblock_delay=None, pre_release=[], pre_release_mode=None,
            subject_version=None, bucket="work", channel_origin=None, callback=[],
            input_id=None, by="owner",
        ))
        # Seed an existing open cleanup item with the same title (different case/spacing) to prove dedup!
        q.add(SimpleNamespace(
            source="manual", ref="existing-dup", title="  remove deprecated d-882 adapter  ",
            summary="Already tracked", requester="owner", assignee=None, type="chore", parent=None,
            visibility="private", status="intake", repo=["repo"], priority="P3", link=[],
            attachment=[], received_at="2026-12-21T00:00:00Z", due=None, trigger=None,
            derived_from=[], depends_on=[], blocks_release=[], warns_release=[],
            blocks_completion=[], unblock_delay=None, pre_release=[], pre_release_mode=None,
            subject_version=None, bucket="work", channel_origin=None, callback=[],
            input_id=None, by="owner",
        ))

        path = self.item_row("r-m4", "ready", commits=0, session_id="s1", item=orig["id"])
        autopilot._ignore_result(path)
        (path / run_outcome.RESULT_FILE).write_text(json.dumps({
            "outcome": "nothing_to_do",
            "summary": "Original requirement is already merged on main.",
            "evidence": "main contains abc1234",
            "follow_up_cleanups": [
                {
                    "title": "Remove deprecated D-882 adapter",
                    "summary": "Already tracked duplicate",
                    "repos": ["repo"],
                    "related_decisions": ["1.2.3/D-882"],
                    "reason": "Cross-module cleanup",
                },
                {
                    "title": "Delete legacy D-882 cron job across billing & notify",
                    "summary": "Clean up deprecated cron registered in two other modules.",
                    "repos": ["repo"],
                    "related_decisions": ["1.2.3/D-882", "1.2.3/D-586"],
                    "reason": "Superseded by D-586; spans outside item scope",
                },
            ],
        }), encoding="utf-8")

        events: list[tuple[str, dict]] = []
        out = autopilot.tick(
            self.sr, now=dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc),
            reader=self.reader, launcher=self.launcher,
            on_completed=lambda iid, ev, ctx: events.append((ev, ctx)),
            intake_close_nothing_to_do=lambda iid, **kw: q.close_nothing_to_do(iid, **kw),
            intake_create_cleanups=lambda iid, cleanups, **kw: q.create_cleanup_followups(iid, cleanups, **kw),
        )
        self.assertEqual(out["cleaned"], ["r-m4"])
        self.assertFalse(path.exists())
        self.assertEqual(q.load(orig["id"])[0]["status"], "done")
        self.assertEqual(q.load(orig["id"])[0]["reason_code"], work_items.ALREADY_IMPLEMENTED)

        # Exactly 1 new follow-up created (the duplicate title was suppressed).
        created = [i for i in q.all() if i.get("ref", "").startswith("cleanup:")]
        self.assertEqual(len(created), 1)
        child = created[0]
        self.assertEqual(child["status"], "intake")
        self.assertFalse(child["auto_start"])
        self.assertEqual(child["type"], "chore")
        self.assertEqual(child["origin_source"], "autopilot:cleanup_followup")
        child_rec = db.get(child["_id"])
        derived_dsts = {e["dst"] for e in child_rec["links"]["out"] if e["rel"] == "derived_from"}
        self.assertIn(orig["id"], derived_dsts)
        self.assertIn(old_d["id"], derived_dsts)
        self.assertIn(new_d["id"], derived_dsts)

        # Callback fired BEFORE closing orig (so D-acbc2106 sees work_item.accepted, not released).
        self.assertEqual(events[0][0], "work_item.accepted")
        self.assertTrue(events[0][1]["nothing_to_do"])
        self.assertIn(child["_alias"], events[0][1]["follow_up_cleanups"])

        # Notice names the created follow-up WI ref.
        notices = [i for i in hitl.list_items(self.sr) if i["origin"].get("source") == "autopilot:nothing_to_do"]
        self.assertEqual(len(notices), 1)
        self.assertIn(child["_alias"], notices[0]["body"])

    def test_create_cleanup_followups_skips_auto_start_rules_and_closed_duplicate_ref(self):
        db_path = self.tmp / "rules.db"
        db = data_mod.Data(str(db_path), no_sync=True)
        db.ensure()
        rules = {
            "schema_version": 1,
            "owner": "owner",
            "default_priority": "P2",
            "rules": [{
                "id": "owner-auto",
                "when": {"requester": ["$owner"], "type": ["chore"]},
                "then": {"priority": "P1", "auto_start": True},
            }],
        }
        q = work_items.WorkItems(db, "proj", rules, state_root=self.sr)
        orig = q.add(SimpleNamespace(
            source="manual", ref="orig-1", title="Original task", summary="",
            requester="owner", assignee=None, type="feature", parent=None,
            visibility="private", status="in_progress", repo=["repo"], priority="P2", link=[],
            attachment=[], received_at="2026-12-20T00:00:00Z", due=None, trigger=None,
            derived_from=[], depends_on=[], blocks_release=[], warns_release=[],
            blocks_completion=[], unblock_delay=None, pre_release=[], pre_release_mode=None,
            subject_version=None, bucket="work", channel_origin=None, callback=[],
            input_id=None, by="owner",
        ))
        first = q.create_cleanup_followups(orig["id"], [{"title": "Remove dead v1 module", "repos": ["repo"]}])
        self.assertEqual(len(first), 1)
        loaded = q.load(first[0]["id"])[0]
        self.assertEqual(loaded["status"], "intake")
        self.assertFalse(loaded["auto_start"])
        self.assertIsNone(loaded.get("rule_match"))

        # Closing the cleanup and re-running with the same title hits duplicate_ref and must not re-append.
        q.close_nothing_to_do(first[0]["id"], by="owner", summary="Already cleaned", evidence="abc")
        second = q.create_cleanup_followups(orig["id"], [{"title": "Remove dead v1 module", "repos": ["repo"]}])
        self.assertEqual(second, [])

        # `apply_all()` must NOT auto-promote cleanup_followup, stale_decision, or suspected_done intake items.
        fu2 = q.create_cleanup_followups(orig["id"], [{"title": "Clean second module", "repos": ["repo"]}])
        wi_stale = q.add(SimpleNamespace(
            source="manual", ref="stale-intake", title="Stale intake item", summary="",
            requester="owner", assignee=None, type="chore", parent=None,
            visibility="private", status="intake", repo=["repo"], priority="P2", link=[],
            attachment=[], received_at="2026-12-20T00:00:00Z", due=None, trigger=None,
            derived_from=[], depends_on=[], blocks_release=[], warns_release=[],
            blocks_completion=[], unblock_delay=None, pre_release=[], pre_release_mode=None,
            subject_version=None, bucket="work", channel_origin=None, callback=[],
            input_id=None, by="owner",
        ), skip_rules=True)
        q.mark_stale_decision(wi_stale["id"], entries=[
            {"old_decision": "D-1", "new_decision": "D-2", "relation": "supersedes"},
        ])
        wi_sd = q.add(SimpleNamespace(
            source="manual", ref="sd-intake", title="Suspected done intake", summary="",
            requester="owner", assignee=None, type="chore", parent=None,
            visibility="private", status="intake", repo=["repo"], priority="P2", link=[],
            attachment=[], received_at="2026-12-20T00:00:00Z", due=None, trigger=None,
            derived_from=[], depends_on=[], blocks_release=[], warns_release=[],
            blocks_completion=[], unblock_delay=None, pre_release=[], pre_release_mode=None,
            subject_version=None, bucket="work", channel_origin=None, callback=[],
            input_id=None, by="owner",
        ), skip_rules=True)
        q.mutate(wi_sd["id"], lambda cur: (cur.update(suspected_done={"repo": "repo"}), {"ok": True})[1])
        q.apply_all()
        for guard_id in (fu2[0]["id"], wi_stale["id"], wi_sd["id"]):
            loaded_g = q.load(guard_id)[0]
            self.assertEqual(loaded_g["status"], "intake", guard_id)
            self.assertFalse(loaded_g.get("auto_start"), guard_id)

    def test_unimplemented_item_with_decision_conflict_still_opens_h6(self):
        path = self.item_row("r-h6", "ready", commits=0, session_id="s2")
        autopilot._ignore_result(path)
        (path / run_outcome.RESULT_FILE).write_text(json.dumps({
            "outcome": "needs_decision",
            "summary": "Requirement is NOT implemented yet and conflicts with D-586.",
            "needs": [{
                "kind": "decision",
                "question": "Implement per D-586 or cancel?",
                "why": "Original D-882 was superseded.",
                "options": ["Follow D-586", "Cancel"],
                "recommended": "Follow D-586",
            }],
        }), encoding="utf-8")
        out = autopilot.tick(
            self.sr, now=dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc),
            reader=self.reader, launcher=self.launcher,
        )
        self.assertEqual(out["cleaned"], [])
        self.assertTrue(any(m["run_id"] == "r-h6" and m["code"] == "needs_decision" for m in out["manual"]))
        h6_items = [i for i in self.open_items("H6") if i["origin"]["run_id"] == "r-h6"]
        self.assertEqual(len(h6_items), 1)


class Method5ReconcileMergedTests(GuardrailBase):
    """[M5] Periodic external-merge reconcile flags suspected_done safely and respects cooldown."""

    def test_reconcile_merged_strong_match_dry_run_idempotency_and_false_positive_guards(self):
        repo = self.make_repo("svc")
        sha = self.commit_file(repo, "f.py", "ok=1\n", "feat: complete #284 (IN-20058b91) per D-777")
        self.commit_file(repo, "g.py", "ok=2\n", "chore: update docs for button and modal #2840")

        old_ts = "2026-12-20T00:00:00Z"
        now_dt = dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc)
        wi_match = self.add_wi(
            "IN-20058b91", "Ship billing guard", summary="Shared D-900 and unique D-777",
            repos=["svc"], status="ready", priority="P2", received_at=old_ts, auto_start=True,
        )
        wi_shared_dec = self.add_wi(
            "IN-aaaa1111", "Another item using D-900", summary="Uses D-900 only",
            repos=["svc"], status="intake", received_at=old_ts,
        )
        wi_generic = self.add_wi(
            "IN-bbbb2222", "Update docs for button and modal", summary="Generic prose + #28",
            repos=["svc"], status="ready", priority="P2", received_at=old_ts, auto_start=True,
        )
        wi_young = self.add_wi(
            "IN-cccc3333", "Fresh item #284", summary="Created 2h ago",
            repos=["svc"], status="intake", received_at="2026-12-29T06:00:00Z",
        )
        wi_busy = self.add_wi(
            "IN-dddd4444", "Busy item #284", summary="Active run exists",
            repos=["svc"], status="ready", received_at=old_ts, auto_start=True,
        )
        # Mark wi_match prepped so we verify prep invalidation!
        self.q.prep_record(SimpleNamespace(
            id=wi_match["id"],
            data={"type": "feature", "summary": "Needs work", "confidence": "medium"},
            by="autopilot:prep",
        ))
        wi_match_pre = self.q.load(wi_match["id"])[0]
        self.assertEqual(work_items.prep_state(wi_match_pre), "fresh")

        rr = lambda name: repo if name == "svc" else None

        # Dry run reports match without mutating anything.
        dry = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=rr, busy_ids={wi_busy["id"]}, apply=False, min_age_hours=24, now_dt=now_dt,
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual([f["id"] for f in dry["flagged"]], [wi_match["id"]])
        self.assertTrue(self.q.load(wi_match["id"])[0]["auto_start"])
        self.assertFalse(self.q.load(wi_match["id"])[0].get("suspected_done"))

        # Apply mode marks suspected_done, strips auto_start, bumps prep_epoch (invalidating prep).
        res = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=rr, busy_ids={wi_busy["id"]}, apply=True, min_age_hours=24, now_dt=now_dt,
        )
        self.assertFalse(res["dry_run"])
        self.assertEqual([f["id"] for f in res["flagged"]], [wi_match["id"]])
        loaded = self.q.load(wi_match["id"])[0]
        self.assertFalse(loaded["auto_start"])
        self.assertEqual(work_items.prep_state(loaded), "stale")
        self.assertEqual(loaded["suspected_done"]["repo"], "svc")
        self.assertEqual(loaded["suspected_done"]["matched_commits"][0]["sha"], sha[:12])
        self.assertEqual(loaded["suspected_done"]["target_head"], _git("rev-parse", "refs/heads/main", cwd=repo))

        # False positives untouched.
        for other_id in (wi_shared_dec["id"], wi_generic["id"], wi_young["id"], wi_busy["id"]):
            self.assertFalse(self.q.load(other_id)[0].get("suspected_done"))
        self.assertTrue(self.q.load(wi_generic["id"])[0]["auto_start"])

        # Re-run on same target_head is idempotent.
        res2 = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=rr, busy_ids={wi_busy["id"]}, apply=True, min_age_hours=24, now_dt=now_dt,
        )
        self.assertEqual(res2["flagged"], [])

        # Advancing target_head with an unrelated commit must NOT re-flag or bump prep_epoch!
        epoch_before_unrelated = self.q.load(wi_match["id"])[0]["prep_epoch"]
        hist_before_unrelated = len(self.q.load(wi_match["id"])[0]["history"])
        self.commit_file(repo, "unrelated.py", "u=1\n", "chore: unrelated maintenance commit")
        res3 = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=rr, busy_ids={wi_busy["id"]}, apply=True, min_age_hours=24, now_dt=now_dt,
        )
        self.assertEqual(res3["flagged"], [])
        reloaded_after = self.q.load(wi_match["id"])[0]
        self.assertEqual(reloaded_after["prep_epoch"], epoch_before_unrelated)
        self.assertEqual(len(reloaded_after["history"]), hist_before_unrelated)

    def test_reconcile_merged_cli_dry_run_and_apply_and_config_validation(self):
        repo = self.make_repo("svc")
        self.commit_file(repo, "ok.py", "x=1\n", "fix: land IN-20058b91")
        wi = self.add_wi(
            "IN-20058b91", "Ship fix", repos=["svc"], status="ready", priority="P2",
            received_at="2026-12-20T00:00:00Z", auto_start=True,
        )
        proj_dir = self.tmp / "proj"
        cfg_dir = proj_dir / ".loome" / "config"
        cfg_dir.mkdir(parents=True)
        cfg_file = cfg_dir / "project.json"
        cfg_file.write_text(json.dumps({
            "project": "proj",
            "paths": {"rules": str(self.tmp / "rules.json")},
            "delivery": {},
        }), encoding="utf-8")
        (self.tmp / "rules.json").write_text(json.dumps(self.rules), encoding="utf-8")
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)}
        dry = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--config", str(cfg_file), "--db", str(self.db_path),
             "work-item", "--no-sync", "reconcile-merged", "--dry-run", "--min-age-hours", "0"],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertEqual(dry.returncode, 0, dry.stderr + dry.stdout)
        dry_env = json.loads(dry.stdout)
        self.assertTrue(dry_env["ok"])
        self.assertTrue(dry_env["data"]["dry_run"])
        self.assertEqual([f["id"] for f in dry_env["data"]["flagged"]], [wi["id"]])
        self.assertTrue(self.q.load(wi["id"])[0]["auto_start"])

        # Bad config values fail loudly.
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"reconcile_merged": {"interval_s": -1}}), encoding="utf-8",
        )
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.sr)

        # CLI rejects NaN min-age-hours.
        nan_res = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "--config", str(cfg_file), "--db", str(self.db_path),
             "work-item", "--no-sync", "reconcile-merged", "--dry-run", "--min-age-hours", "nan"],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertNotEqual(nan_res.returncode, 0)

    def test_reconcile_merged_multi_repo_idempotent_and_versioned_numbers_and_decisions(self):
        repo_a = self.make_repo("svc-a")
        repo_b = self.make_repo("svc-b")
        sha_a = self.commit_file(repo_a, "a.py", "a=1\n", "feat: implement 1.2.3/IN-20058b91")
        sha_b = self.commit_file(repo_b, "b.py", "b=1\n", "feat: clean 1.2.3/D-882 handler")

        wi = self.add_wi(
            "manual-legacy", "Legacy numbered item",
            summary="Unique 1.2.3/D-882 reference",
            repos=["svc-a", "svc-b"], status="ready", priority="P2",
            received_at="2026-12-20T00:00:00Z", auto_start=True,
        )
        rec = self.db.get(wi["id"])
        self.db.update(wi["id"], {"legacy": ["1.2.3/IN-20058b91"]}, expect_rev=rec["rev"])

        repos = {"svc-a": repo_a, "svc-b": repo_b}
        now_dt = dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc)
        first = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=repos.get, apply=True, min_age_hours=24, now_dt=now_dt,
        )
        self.assertEqual([f["id"] for f in first["flagged"]], [wi["id"]])
        self.assertEqual(first["flagged"][0]["repos"], ["svc-a", "svc-b"])
        loaded = self.q.load(wi["id"])[0]
        self.assertEqual(set(loaded["suspected_done"]["repos"].keys()), {"svc-a", "svc-b"})
        self.assertEqual(loaded["suspected_done"]["repos"]["svc-a"]["matched_commits"][0]["sha"], sha_a[:12])
        self.assertEqual(loaded["suspected_done"]["repos"]["svc-b"]["matched_commits"][0]["sha"], sha_b[:12])
        epoch_after = loaded["prep_epoch"]

        # Second tick with unchanged heads on BOTH repos must be a no-op (no ping-pong!).
        second = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=repos.get, apply=True, min_age_hours=24, now_dt=now_dt,
        )
        self.assertEqual(second["flagged"], [])
        self.assertEqual(self.q.load(wi["id"])[0]["prep_epoch"], epoch_after)

        # Exclusivity includes active (`in_progress`) and `done` items: D-999 shared with a done item is NOT exclusive.
        self.commit_file(repo_a, "d999.py", "z=1\n", "feat: done work for D-999")
        self.add_wi("done-d999", "Already done D-999", summary="D-999", repos=["svc-a"], status="done",
                    received_at="2026-12-20T00:00:00Z")
        wi_open_d999 = self.add_wi("open-d999", "Open sibling", summary="Also cites D-999",
                                   repos=["svc-a"], status="ready", priority="P2",
                                   received_at="2026-12-20T00:00:00Z", auto_start=True)
        excl_res = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=repos.get, apply=True, min_age_hours=24, now_dt=now_dt,
        )
        self.assertNotIn(wi_open_d999["id"], [f["id"] for f in excl_res["flagged"]])
        self.assertTrue(self.q.load(wi_open_d999["id"])[0]["auto_start"])

        # TOCTOU: `_mark` skips when item transitioned to `in_progress` between scan and mutate().
        wi_toctou = self.add_wi("IN-toctou1", "Race item", repos=["svc-a"], status="ready",
                                priority="P2", received_at="2026-12-20T00:00:00Z", auto_start=True)
        self.commit_file(repo_a, "t.py", "t=1\n", "feat: IN-toctou1 landed")
        orig_mutate = self.q.mutate

        def _racy_mutate(ref, fn):
            if ref == wi_toctou["id"]:
                orig_mutate(ref, lambda c: (c.update(status="in_progress"), {"ok": True})[1])
            return orig_mutate(ref, fn)

        with mock.patch.object(self.q, "mutate", side_effect=_racy_mutate):
            racy = stale_guardrails.reconcile_merged_items(
                self.q, resolve_repo=repos.get, apply=True, min_age_hours=24, now_dt=now_dt,
            )
        self.assertNotIn(wi_toctou["id"], [f["id"] for f in racy["flagged"]])
        self.assertFalse(self.q.load(wi_toctou["id"])[0].get("suspected_done"))

    def test_autopilot_tick_respects_reconcile_merged_cooldown(self):
        calls: list[bool] = []
        cfg = {"enabled": True, "reconcile_merged": {"enabled": True, "interval_s": 21600, "min_age_hours": 24}}
        (self.sr / "config").mkdir(exist_ok=True)
        (self.sr / "config" / "autopilot.json").write_text(json.dumps(cfg), encoding="utf-8")

        class FakeReader:
            def read(self):
                return {"disk_free": 500 * 1024**3, "disk_total": 1000 * 1024**3,
                        "compressed": 0, "ram": 32 * 1024**3, "swap_used": 0, "pressure": "normal"}
            def boot_time(self):
                return "b1"

        def hook(**_kw):
            calls.append(True)
            return {"dry_run": False, "scanned": 0, "matched": 0, "flagged": [], "skipped": 0}

        t0 = dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc)
        out1 = autopilot.tick(self.sr, now=t0, reader=FakeReader(), intake_reconcile_merged=hook)
        self.assertIsNotNone(out1["reconcile_merged"])
        self.assertEqual(len(calls), 1)

        # Within 6h cooldown: skipped!
        out2 = autopilot.tick(self.sr, now=t0 + dt.timedelta(minutes=30), reader=FakeReader(), intake_reconcile_merged=hook)
        self.assertIsNone(out2["reconcile_merged"])
        self.assertEqual(len(calls), 1)

        # After 6h cooldown: runs again!
        out3 = autopilot.tick(self.sr, now=t0 + dt.timedelta(seconds=21601), reader=FakeReader(), intake_reconcile_merged=hook)
        self.assertIsNotNone(out3["reconcile_merged"])
        self.assertEqual(len(calls), 2)

    def test_end_to_end_in20058b91_d882_d586_replay(self):
        """End-to-end replay: IN-20058b91 already merged on main while D-882 was superseded by D-586."""
        repo = self.make_repo("app")
        merged_sha = self.commit_file(repo, "billing.py", "def guard(): pass\n",
                                      "feat(billing): ship IN-20058b91 guard per 1.2.3/D-882")
        d882 = _add_decision(self.db, "Old billing guard rule", decision="Keep v1 adapter", legacy=["1.2.3/D-882"])
        d586 = _add_decision(self.db, "New billing guard rule", decision="Use v2 pipeline", legacy=["1.2.3/D-586"])
        wi = self.add_wi(
            "IN-20058b91", "Implement billing guard per 1.2.3/D-882",
            summary="Must follow 1.2.3/D-882", repos=["app"], status="ready",
            priority="P2", received_at="2026-12-20T00:00:00Z", auto_start=True,
        )
        # Step 1 (M3): D-586 supersedes D-882 -> IN-20058b91 marked stale_decision, auto_start stripped, prep invalidated.
        self.live_db.link(d586["id"], "supersedes", d882["id"])
        after_m3 = self.q.load(wi["id"])[0]
        self.assertFalse(after_m3["auto_start"])
        self.assertTrue(after_m3.get("stale_decision"))

        # Step 2 (M5): External merge reconcile spots IN-20058b91 commit on main.
        rec_res = stale_guardrails.reconcile_merged_items(
            self.q, resolve_repo=lambda n: repo if n == "app" else None,
            apply=True, min_age_hours=24, now_dt=dt.datetime(2026, 12, 29, 8, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual([f["id"] for f in rec_res["flagged"]], [wi["id"]])

        # Step 3 (M1): Host-side prep injects BOTH matched commit SHA and SUPERSEDED D-882 -> D-586 status.
        tokens = stale_guardrails.extract_item_ref_tokens(self.q.load(wi["id"])[0])
        commits = stale_guardrails.match_target_branch_commits(
            [{"name": "app", "repo": str(repo), "clone": str(repo), "base": "main"}], tokens,
        )
        decs = stale_guardrails.lookup_decision_statuses(self.db, stale_guardrails.extract_decision_refs(after_m3))
        block = stale_guardrails.format_prep_host_context(commits, decs)
        self.assertIn(merged_sha[:12], block)
        self.assertIn("SUPERSEDED", block)
        self.assertIn("1.2.3/D-586", block)

        # Step 4 (M4): Closing as nothing_to_do decouples cross-module D-882 cleanup into a derived intake item.
        self.q.close_nothing_to_do(
            wi["id"], by="autopilot", summary="Already merged on main", evidence=merged_sha[:12],
        )
        followups = self.q.create_cleanup_followups(
            wi["id"],
            [{
                "title": "Clean up deprecated v1 billing adapter from 1.2.3/D-882",
                "summary": "Spans billing and notifications modules",
                "repos": ["app"],
                "related_decisions": ["1.2.3/D-882", "1.2.3/D-586"],
                "reason": "Cross-module cleanup after D-586 superseded D-882",
            }],
        )
        self.assertEqual(self.q.load(wi["id"])[0]["status"], "done")
        self.assertEqual(len(followups), 1)
        self.assertEqual(self.q.load(followups[0]["id"])[0]["status"], "intake")
        self.assertFalse(self.q.load(followups[0]["id"])[0]["auto_start"])


if __name__ == "__main__":
    unittest.main()
