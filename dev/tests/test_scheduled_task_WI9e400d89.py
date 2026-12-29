"""Tests for WI-9e400d89: scheduled_task collect port, maintenance scheduler and 4 aspect plugins."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "core" / "delivery-workflow"))

from core.runner.port import RunnerRequest  # noqa: E402
from core.workflow import admission, autopilot_config, plugins, scheduled_task  # noqa: E402
from core.workflow.registry import COLLECT_PORTS, EXCLUSIVE_PORTS, PLUGIN_API, PORTS  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
import autopilot as autopilot_mod  # noqa: E402

ASPECT_PLUGINS = (
    "doc-gardening",
    "decision-manager",
    "observation-router",
    "skill-manager",
)


class _StubPlugin:
    def __init__(
        self,
        plugin_id: str,
        *,
        findings: list[scheduled_task.ScanFinding] | None = None,
        proposals: list[scheduled_task.Proposal] | None = None,
        interval_s: int = 3600,
        stagger_offset_s: int = 0,
        needs_task: bool = False,
        apply_ok: bool = True,
    ) -> None:
        self.plugin_id = plugin_id
        self._findings = list(findings or ())
        self._proposals = list(proposals or ())
        self._interval_s = interval_s
        self._stagger_offset_s = stagger_offset_s
        self._needs_task = needs_task
        self._apply_ok = apply_ok
        self.applied: list[str] = []
        self.seen_runner_results: list[object] = []

    def schedule_spec(self, ctx):
        return scheduled_task.ScheduleSpec(
            task_id=f"{self.plugin_id}.job",
            interval_s=self._interval_s,
            stagger_offset_s=self._stagger_offset_s,
            requires_runner=self._needs_task,
        )

    def scan(self, ctx):
        return list(self._findings)

    def build_deferred_task(self, ctx, findings):
        if not self._needs_task or not findings:
            return None
        return scheduled_task.DeferredTask(
            task_id=f"{self.plugin_id}.analyze",
            plugin_id=self.plugin_id,
            prompt=f"Analyze {len(findings)} finding(s)",
            cwd=Path("."),
            findings=tuple(f.fingerprint for f in findings),
        )

    def collect_proposals(self, ctx, findings, runner_result=None):
        self.seen_runner_results.append(runner_result)
        return list(self._proposals)

    def apply(self, ctx, proposal):
        self.applied.append(proposal.id)
        return scheduled_task.ApplyResult(
            ok=self._apply_ok,
            applied=[proposal.id] if self._apply_ok else [],
            errors=[] if self._apply_ok else ["boom"],
        )


class ContractAndRegistrationTests(unittest.TestCase):
    def test_scheduled_task_is_collect_port_at_plugin_api_1(self):
        self.assertEqual(PLUGIN_API, 1)
        self.assertIn("scheduled_task", COLLECT_PORTS)
        self.assertIn("scheduled_task", PORTS)
        self.assertNotIn("scheduled_task", EXCLUSIVE_PORTS)

    def test_validate_provider_catches_missing_methods(self):
        self.assertEqual(scheduled_task.validate_provider(_StubPlugin("ok")), [])
        missing = scheduled_task.validate_provider(object())
        self.assertEqual(set(missing), set(scheduled_task.REQUIRED_METHODS))

    def test_deferred_task_enforces_read_only_runner_request(self):
        task = scheduled_task.DeferredTask(
            task_id="t1",
            plugin_id="doc-gardening",
            prompt="check links",
            cwd="/tmp",
            tools=("Read", "Grep"),
            timeout=120,
        )
        req = task.to_runner_request(model="sonnet")
        self.assertIsInstance(req, RunnerRequest)
        self.assertFalse(req.write_access)
        self.assertTrue(req.restricted)
        self.assertTrue(req.disable_slash_commands)
        self.assertEqual(req.tools, ())
        self.assertEqual(req.allowed_tools, ())
        self.assertEqual(req.timeout, 120)

    def test_all_four_aspect_plugins_load_and_conform(self):
        layer = plugins.Layer(
            plugins.PROJECT,
            "project.json",
            {"enabled": list(ASPECT_PLUGINS)},
        )
        res = plugins.load([("adapters", ROOT / "adapters")], [layer])
        self.assertEqual(res.problems, [])
        providers = res.providers["scheduled_task"]
        self.assertEqual([pid for pid, _ in providers], list(ASPECT_PLUGINS))
        for pid, obj in providers:
            self.assertTrue(res.plugins[pid].loaded, res.plugins[pid].reasons)
            self.assertEqual(scheduled_task.validate_provider(obj), [])


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="loome-maint-test-")
        self.sr = Path(self.tmp.name) / "state"
        self.sr.mkdir(parents=True, exist_ok=True)
        self.now = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_capped_cross_plugin_digest_and_dedup(self):
        p1 = _StubPlugin(
            "doc-gardening",
            proposals=[
                scheduled_task.Proposal("fp-shared", "doc-gardening", "Shared low", risk_tier="tier2_review", impact=1.0),
                scheduled_task.Proposal("fp-1", "doc-gardening", "Doc 1", risk_tier="tier2_review", impact=2.0),
                scheduled_task.Proposal("fp-2", "doc-gardening", "Doc 2", risk_tier="tier2_review", impact=3.0),
            ],
        )
        p2 = _StubPlugin(
            "decision-manager",
            proposals=[
                scheduled_task.Proposal("fp-shared", "decision-manager", "Shared high", risk_tier="tier3_safety", impact=5.0),
                scheduled_task.Proposal("fp-3", "decision-manager", "Dec 3", risk_tier="tier2_review", impact=2.5),
                scheduled_task.Proposal("fp-4", "decision-manager", "Dec 4", risk_tier="tier1_auto", impact=1.0),
            ],
        )
        out = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("doc-gardening", p1), ("decision-manager", p2)],
            now=self.now,
            digest_cap=3,
            max_per_tick=10,
        )
        digest = out["digest"]
        self.assertEqual(digest["cap"], 3)
        self.assertEqual(len(digest["items"]), 3)
        self.assertEqual(digest["total_pending"], 5)  # 6 emitted, fp-shared deduped
        self.assertEqual(digest["overflow_count"], 2)
        self.assertEqual(digest["items"][0]["fingerprint"], "fp-shared")
        self.assertEqual(digest["items"][0]["risk_tier"], "tier3_safety")
        self.assertEqual(scheduled_task.load_digest(self.sr), digest)

    def test_reject_suppresses_for_30_days_and_prunes_after_expiry(self):
        fp = "doc-gardening:broken-1"
        p = _StubPlugin(
            "doc-gardening",
            findings=[scheduled_task.ScanFinding(fp, "doc-gardening", "Broken link")],
            proposals=[scheduled_task.Proposal(fp, "doc-gardening", "Fix link")],
        )
        first = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=self.now, max_per_tick=5
        )
        prop_id = first["digest"]["items"][0]["id"]
        rej = scheduled_task.reject_proposal(
            self.sr, prop_id, by="owner", reason="intentional", now=self.now
        )
        self.assertEqual(rej["proposal"]["status"], "rejected")
        self.assertEqual(len(rej["digest"]["items"]), 0)

        # Within 30 days: suppressed and filtered out even with force=True.
        day_10 = self.now + dt.timedelta(days=10)
        second = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=day_10, force=True
        )
        self.assertGreaterEqual(second["suppressed_filtered"], 1)
        self.assertEqual(second["digest"]["total_pending"], 0)

        # After 30 days: pruned and eligible again (re-enters pending & digest).
        day_31 = self.now + dt.timedelta(days=31)
        self.assertEqual(scheduled_task.prune_suppressed(self.sr, now=day_31), 1)
        third = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=day_31, force=True
        )
        self.assertEqual(third["suppressed_filtered"], 0)
        self.assertEqual(third["ran"][0]["proposals_added"], 1)
        self.assertEqual(third["digest"]["total_pending"], 1)
        self.assertEqual(len(third["digest"]["items"]), 1)

    def test_state_transition_guards_readonly_tools_and_symlink_parent(self):
        # DeferredTask builds a host-neutral read-only RunnerRequest (no hardcoded host tools or allowed_tools).
        dt_task = scheduled_task.DeferredTask(
            task_id="t", plugin_id="p", prompt="check",
            tools=("Read", "Bash", "Write", "Edit", "Grep"),
        )
        req = dt_task.to_runner_request()
        self.assertEqual(req.tools, ())
        self.assertEqual(req.allowed_tools, ())
        self.assertFalse(req.write_access)
        self.assertTrue(req.restricted)
        req_ro = dt_task.to_runner_request(read_only_tools=("read_file",))
        self.assertEqual(req_ro.tools, ("read_file",))
        self.assertEqual(req_ro.allowed_tools, ())

        # Rejecting with bool suppress_days raises usage error.
        prop = scheduled_task.Proposal("fp-guard", "doc-gardening", "Guard test")
        p = _StubPlugin("doc-gardening", proposals=[prop])
        first = scheduled_task.run_maintenance_cycle(self.sr, [("doc-gardening", p)], now=self.now, force=True)
        pid = first["digest"]["items"][0]["id"]
        with self.assertRaises(scheduled_task.ScheduledTaskError) as cm:
            scheduled_task.reject_proposal(self.sr, pid, by="owner", suppress_days=True)
        self.assertEqual(cm.exception.code, "usage")

        # Cannot approve a rejected proposal (and cannot reject an applied proposal below).
        scheduled_task.reject_proposal(self.sr, pid, by="owner", suppress_days=30, now=self.now)
        with self.assertRaises(scheduled_task.ScheduledTaskError) as cm2:
            scheduled_task.approve_proposal(self.sr, pid, by="owner", now=self.now)
        self.assertEqual(cm2.exception.code, "invalid_state")

        # Failed proposal is preserved across rescans (audit history not wiped back to pending).
        p_fail = _StubPlugin("doc-gardening", proposals=[scheduled_task.Proposal("fp-fail-rescan", "doc-gardening", "Fail rescan")], apply_ok=False)
        r_fail = scheduled_task.run_maintenance_cycle(self.sr, [("doc-gardening", p_fail)], now=self.now, force=True)
        fail_pid = [it["id"] for it in r_fail["digest"]["items"] if it["fingerprint"] == "fp-fail-rescan"][0]
        scheduled_task.approve_proposal(self.sr, fail_pid, by="owner", providers=[("doc-gardening", p_fail)], now=self.now)
        r_fail2 = scheduled_task.run_maintenance_cycle(self.sr, [("doc-gardening", p_fail)], now=self.now, force=True)
        self.assertFalse(any(it["id"] == fail_pid for it in r_fail2["digest"]["items"]))

        # max_per_tick=0 runs zero plugins.
        zero = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=self.now, max_per_tick=0
        )
        self.assertEqual(zero["ran"], [])

        # Malformed ScanFinding / Proposal from one plugin does not abort healthy sibling plugins.
        class _BrokenTypesPlugin(_StubPlugin):
            def scan(self, ctx):
                return ["not-a-finding"]
            def collect_proposals(self, ctx, findings, runner_result=None):
                return [12345]

        healthy_prop = scheduled_task.Proposal("fp-healthy", "skill-manager", "Healthy proposal")
        isolated = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("broken-types", _BrokenTypesPlugin("broken-types")), ("skill-manager", _StubPlugin("skill-manager", proposals=[healthy_prop]))],
            now=self.now,
            force=True,
        )
        self.assertTrue(any(e["plugin_id"] == "broken-types" for e in isolated["errors"]))
        self.assertTrue(any(r["plugin_id"] == "skill-manager" for r in isolated["ran"]))

        # Symlinked maintenance parent dir is refused by load_digest().
        with tempfile.TemporaryDirectory(prefix="loome-maint-sym-") as td2:
            sr2 = Path(td2) / "sr"
            real_dir = Path(td2) / "real"
            real_dir.mkdir(parents=True)
            (real_dir / scheduled_task.DIGEST_FILE).write_text("{}", encoding="utf-8")
            sr2.mkdir(parents=True)
            (sr2 / "maintenance").symlink_to(real_dir)
            with self.assertRaises(scheduled_task.ScheduledTaskError):
                scheduled_task.load_digest(sr2)

    def test_admission_quota_and_busy_defer_runner_tasks(self):
        finding = scheduled_task.ScanFinding("fp-run", "doc-gardening", "Needs analysis", needs_agent=True)
        p = _StubPlugin("doc-gardening", findings=[finding], needs_task=True)
        calls: list[RunnerRequest] = []

        def fake_runner(req: RunnerRequest):
            calls.append(req)
            return {"ok": True}

        # Admission closed -> deferred.
        r1 = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=self.now, admitted=False,
            admission_reasons=["high_load"], runner=fake_runner, force=True,
        )
        self.assertEqual(r1["deferred"][0]["reason"], "admission_closed")
        self.assertEqual(calls, [])

        # Quota exhausted -> deferred.
        r2 = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=self.now, admitted=True,
            quota_cap=0, runner=fake_runner, force=True,
        )
        self.assertEqual(r2["deferred"][0]["reason"], "quota_exhausted")
        self.assertEqual(calls, [])

        # High-priority background running -> deferred.
        r3 = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=self.now, admitted=True,
            quota_cap=1, background_running=1, runner=fake_runner, force=True,
        )
        self.assertEqual(r3["deferred"][0]["reason"], "busy_high_priority")
        self.assertEqual(calls, [])

        # Clear -> executes read-only RunnerRequest.
        r4 = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p)], now=self.now, admitted=True,
            quota_cap=1, background_running=0, runner=fake_runner, force=True,
        )
        self.assertEqual(len(calls), 1)
        self.assertFalse(calls[0].write_access)
        self.assertTrue(calls[0].restricted)
        self.assertEqual(r4["ran"][0]["status"], "ran_with_runner")

    def test_stagger_and_max_per_tick(self):
        p1 = _StubPlugin("doc-gardening", interval_s=3600, stagger_offset_s=0)
        p2 = _StubPlugin("skill-manager", interval_s=3600, stagger_offset_s=600)
        r1 = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p1), ("skill-manager", p2)],
            now=self.now, max_per_tick=1,
        )
        self.assertEqual([x["plugin_id"] for x in r1["ran"]], ["doc-gardening"])
        self.assertEqual(r1["skipped"], [{"plugin_id": "skill-manager", "reason": "max_per_tick"}])

        # Second tick immediately after runs the second plugin while first is not_due.
        r2 = scheduled_task.run_maintenance_cycle(
            self.sr, [("doc-gardening", p1), ("skill-manager", p2)],
            now=self.now + dt.timedelta(seconds=30), max_per_tick=1,
        )
        self.assertEqual([x["plugin_id"] for x in r2["ran"]], ["skill-manager"])
        self.assertEqual(r2["skipped"], [{"plugin_id": "doc-gardening", "reason": "not_due"}])

    def test_approve_invokes_plugin_apply(self):
        p = _StubPlugin(
            "skill-manager",
            proposals=[scheduled_task.Proposal("fp-apply", "skill-manager", "Apply me")],
        )
        res = scheduled_task.run_maintenance_cycle(self.sr, [("skill-manager", p)], now=self.now)
        prop_id = res["digest"]["items"][0]["id"]
        approved = scheduled_task.approve_proposal(
            self.sr, prop_id, by="owner", providers=[("skill-manager", p)], now=self.now
        )
        self.assertEqual(approved["proposal"]["status"], "applied")
        self.assertEqual(p.applied, [prop_id])


class AspectPluginsScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="loome-aspect-test-")
        self.root = Path(self.tmp.name)
        layer = plugins.Layer(plugins.PROJECT, "project.json", {"enabled": list(ASPECT_PLUGINS)})
        self.res = plugins.load([("adapters", ROOT / "adapters")], [layer])
        self.map = dict(self.res.providers["scheduled_task"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_doc_gardening_detects_broken_link(self):
        docs = self.root / "docs"
        docs.mkdir()
        (docs / "guide.md").write_text("See [missing](no-such-file.md).\n", encoding="utf-8")
        ctx = SimpleNamespace(extra={"doc_roots": [docs], "project_root": self.root})
        findings = self.map["doc-gardening"].scan(ctx)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "broken_link")

    def test_decision_manager_detects_missing_labels_and_duplicates(self):
        decisions = [
            {"alias": "D-1", "data": {"status": "decided", "question": "Use SQLite?", "user_words": "yes"}},
            {"alias": "D-2", "data": {"status": "decided", "type": "technical", "scope": "loome", "question": "Use SQLite?"}},
        ]
        ctx = SimpleNamespace(extra={"decisions": decisions})
        findings = self.map["decision-manager"].scan(ctx)
        kinds = {f.kind for f in findings}
        self.assertIn("missing_labels", kinds)
        self.assertIn("missing_user_words", kinds)
        self.assertIn("duplicate_question", kinds)

    def test_observation_router_detects_duplicates_and_pending_batch(self):
        sr = self.root / "state"
        obs_dir = sr / "observations"
        obs_dir.mkdir(parents=True)
        rows = [
            {"status": "pending", "fingerprint": "dup-fp-1"},
            {"status": "pending", "fingerprint": "dup-fp-1"},
        ]
        (obs_dir / "queue.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        ctx = SimpleNamespace(state_root=sr, extra={"state_root": sr})
        findings = self.map["observation-router"].scan(ctx)
        kinds = {f.kind for f in findings}
        self.assertIn("duplicate_observation", kinds)
        self.assertIn("pending_routing", kinds)

    def test_skill_manager_detects_oversized_skill(self):
        sdir = self.root / "skills" / "big-skill"
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text("\n".join(["line"] * 210) + "\n", encoding="utf-8")
        ctx = SimpleNamespace(extra={"skills_dirs": [self.root / "skills"], "project_root": self.root})
        findings = self.map["skill-manager"].scan(ctx)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "skill_size_budget")


class AutopilotMaintenancePhaseTests(unittest.TestCase):
    def test_maintenance_phase_disabled_callable_root_and_config_validation(self):
        with tempfile.TemporaryDirectory(prefix="loome-ap-maint-") as td:
            root = Path(td)
            home = root / "home"
            codex_home = root / "codex"
            sr = root / "state"
            proj = root / "proj"
            for d in (home, codex_home, sr / "workflow", proj):
                d.mkdir(parents=True, exist_ok=True)
            empty_adapters = root / "adapters"
            empty_adapters.mkdir()
            import os
            env_patch = {
                "HOME": str(home),
                "CODEX_HOME": str(codex_home),
                "LOOME_ADAPTERS_ROOT": str(empty_adapters),
                "LOOME_PROJECT_CONFIG": str(root / "missing-project.json"),
            }
            old = {k: os.environ.get(k) for k in env_patch}
            os.environ.update(env_patch)
            try:
                store = RunStore(default_db_path(sr))
                now = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc)
                out: dict = {}
                disabled_cfg = {**autopilot_config.DEFAULTS, "maintenance": {"enabled": False}}
                autopilot_mod._maintenance_phase(
                    sr, store, disabled_cfg, admission.Decision(True), None, now, out, lambda: proj
                )
                self.assertEqual(out["maintenance"], {"enabled": False, "skipped": True, "reason": "disabled"})

                out2: dict = {}
                autopilot_mod._maintenance_phase(
                    sr, store, autopilot_config.DEFAULTS, admission.Decision(True), None, now, out2, lambda: proj
                )
                self.assertTrue(out2["maintenance"]["enabled"])
                self.assertEqual(out2["maintenance"]["providers"], 0)

                # End-to-end chain test: real decision-manager plugin reading multi-revision records.loome.jsonl.
                loome_dir = proj / ".loome"
                loome_dir.mkdir(parents=True, exist_ok=True)
                jsonl_lines = [
                    # Old revision (missing labels/user_words) must be ignored in favor of head!
                    json.dumps({"type": "version", "hash": "h-old", "id": "dec-1", "kind": "decision", "data": {"status": "decided", "question": "Which db?"}}),
                    # Current head revision (complete labels & user_words) -> zero findings for dec-1.
                    json.dumps({"type": "version", "hash": "h-cur", "id": "dec-1", "kind": "decision", "data": {"status": "decided", "type": "technical", "scope": "project", "question": "Which db?", "user_words": "use sqlite"}}),
                    json.dumps({"type": "head", "id": "dec-1", "kind": "decision", "alias": "D-1", "head": "h-cur"}),
                    # Second decision missing user_words -> triggers finding & digest entry.
                    json.dumps({"type": "version", "hash": "h-2", "id": "dec-2", "kind": "decision", "data": {"status": "decided", "type": "product", "scope": "project", "question": "UI layout?"}}),
                    json.dumps({"type": "head", "id": "dec-2", "kind": "decision", "alias": "D-2", "head": "h-2"}),
                    # Superseded decision (missing labels/user_words) -> must be skipped via link_event.
                    json.dumps({"type": "version", "hash": "h-sup", "id": "dec-sup", "kind": "decision", "data": {"status": "decided", "question": "UI layout?"}}),
                    json.dumps({"type": "head", "id": "dec-sup", "kind": "decision", "alias": "D-SUP", "head": "h-sup"}),
                    json.dumps({"type": "link_event", "op": "add", "rel": "supersedes", "src": "dec-2", "dst": "dec-sup", "event_id": "lnk-add-1"}),
                    # Unlinked supersedes event (add then remove by event_id) -> must still be scanned.
                    json.dumps({"type": "version", "hash": "h-unlnk", "id": "dec-unlnk", "kind": "decision", "data": {"status": "decided", "type": "product", "scope": "project", "question": "Unlinked?"}}),
                    json.dumps({"type": "head", "id": "dec-unlnk", "kind": "decision", "alias": "D-UNLNK", "head": "h-unlnk"}),
                    json.dumps({"type": "link_event", "op": "add", "rel": "supersedes", "src": "dec-2", "dst": "dec-unlnk", "event_id": "lnk-add-2"}),
                    json.dumps({"type": "link_event", "op": "remove", "rel": "supersedes", "removes": ["lnk-add-2"], "event_id": "lnk-rem-2"}),
                ]
                (loome_dir / "records.loome.jsonl").write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
                proj_cfg_file = root / "project.json"
                proj_cfg_file.write_text(json.dumps({"plugins": {"enabled": ["decision-manager"]}}), encoding="utf-8")
                os.environ["LOOME_PROJECT_CONFIG"] = str(proj_cfg_file)
                os.environ["LOOME_ADAPTERS_ROOT"] = str(Path(__file__).resolve().parents[2] / "adapters")
                out3: dict = {}
                cfg3 = {**autopilot_config.DEFAULTS, "maintenance": {"enabled": True, "max_per_tick": 4}}
                autopilot_mod._maintenance_phase(
                    sr, store, cfg3, admission.Decision(True), None, now, out3, lambda: proj
                )
                self.assertTrue(out3["maintenance"]["enabled"])
                self.assertTrue(any(r["plugin_id"] == "decision-manager" for r in out3["maintenance"]["ran"]), out3["maintenance"])
                digest = scheduled_task.load_digest(sr)
                titles = [it["title"] for it in digest.get("items", [])]
                self.assertTrue(any("D-2" in t for t in titles), titles)
                self.assertTrue(any("D-UNLNK" in t for t in titles), titles)
                self.assertFalse(any("D-1" in t for t in titles), titles)
                self.assertFalse(any("D-SUP" in t for t in titles), titles)
                os.environ["LOOME_ADAPTERS_ROOT"] = str(empty_adapters)

                # Invalid maintenance config sub-fields are rejected by autopilot_config.load().
                cfg_path = autopilot_config.config_path(sr)
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                for bad in (
                    {"enabled": "false"},
                    {"yield_when_busy": "no"},
                    {"digest_cap": 0},
                    {"max_per_tick": -1},
                ):
                    cfg_path.write_text(json.dumps({"maintenance": bad}), encoding="utf-8")
                    with self.assertRaises(autopilot_config.AutopilotConfigError, msg=bad):
                        autopilot_config.load(sr)
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
