"""Regression tests for model_not_found and pool_disabled auto-recovery (WI-8a6d879c)."""

from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
for p in (str(REPO / "core" / "delivery-workflow"), str(REPO / "dev" / "tests"), str(REPO)):
    if p not in sys.path:
        sys.path.insert(0, p)

import autopilot  # noqa: E402
import env_health  # noqa: E402
import quota_runs  # noqa: E402
import scheduling  # noqa: E402
from core.runner.port import RunnerResult  # noqa: E402
from core.workflow import failure_triage  # noqa: E402
import test_autopilot_tick as tick_tests  # noqa: E402
import test_preflight as preflight_tests  # noqa: E402

NOW = dt.datetime(2026, 12, 25, 10, 0, tzinfo=dt.timezone.utc)



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class ModelCandidatesTests(unittest.TestCase):
    """WI-8a6d879c: scheduling.model_candidates_for_pool unbinds auto layer and falls back to pool model."""

    def test_candidates_order_and_exclusion(self):
        cfg = {
            "pools": {
                "pa": {
                    "host": "hosta",
                    "model": "base-model",
                    "task_models": {"implement": "override-model"},
                }
            }
        }
        cands = scheduling.model_candidates_for_pool(cfg, "pa", "implement")
        self.assertEqual(cands, ["override-model", "base-model"])
        self.assertEqual(
            scheduling.model_candidates_for_pool(cfg, "pa", "implement", exclude_models={"override-model"}),
            ["base-model"],
        )
        self.assertEqual(
            scheduling.model_candidates_for_pool(cfg, "pa", "implement", exclude_models={"override-model", "base-model"}),
            [],
        )

    def test_candidates_unbinds_auto_tier_layer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            adapters = root / "adapters"
            sr = root / "state"
            (adapters / "fakehost").mkdir(parents=True)
            (adapters / "fakehost" / "model-tiers.json").write_text(
                json.dumps({
                    "schema": 1,
                    "host": "fakehost",
                    "tiers": {"m": {"model": "default-m", "default_effort": "medium"}},
                }),
                encoding="utf-8",
            )
            (sr / "model-tiers").mkdir(parents=True)
            (sr / "model-tiers" / "auto.json").write_text(
                json.dumps({
                    "schema": 1,
                    "hosts": {"fakehost": {"tiers": {"m": {"model": "stale-auto-m"}}}},
                }),
                encoding="utf-8",
            )
            cfg = {
                "pools": {
                    "pa": {
                        "host": "fakehost",
                        "model": "pool-base-m",
                        "task_tiers": {"implement": "m:medium"},
                    }
                }
            }
            cands = scheduling.model_candidates_for_pool(cfg, "pa", "implement", state_root=sr, adapters=adapters)
            self.assertEqual(cands, ["stale-auto-m", "default-m", "pool-base-m"])


    def test_select_pool_honors_exclude_when_balancing_disabled(self):
        cfg = {
            "balancing": {"enabled": False},
            "pools": {
                "pa": {"host": "hosta", "primary": True, "enabled": True},
                "pb": {"host": "hostb", "enabled": True},
            },
            "task_types": {"implement": ["pa", "pb"]},
        }
        sel = scheduling.select_pool("implement", [], cfg, exclude={"pa"})
        self.assertEqual(sel["pool"], "pb")
        # Falls back cleanly when every pool is excluded.
        sel_all = scheduling.select_pool("implement", [], cfg, exclude={"pa", "pb"})
        self.assertEqual(sel_all["pool"], "pa")


class QuotaRunsModelRecoveryTests(preflight_tests.PreflightBase):
    """WI-8a6d879c: quota_runs tries same-pool alternate model and avoids quota_tried pools on adopt."""

    def test_launch_first_tries_same_pool_alternate_model_even_when_pinned(self):
        self.cfg["pools"]["pa"]["task_models"] = {"implement": "bad-model"}
        self.cfg["pools"]["pa"]["model"] = "good-fallback"
        with mock.patch.object(
            quota_runs,
            "_execute",
            side_effect=[preflight_tests.rejected(), RunnerResult("ok", session_id="s-alt")],
        ) as run:
            out = self.start(pool="pa")

        self.assertEqual(run.call_count, 2)
        self.assertEqual([c.args[1].model for c in run.call_args_list], ["bad-model", "good-fallback"])
        row = self.row(out)
        self.assertEqual((row["status"], row["pool"], row["model"]), ("ready", "pa", "good-fallback"))

    def test_launch_first_exhausts_same_pool_models_then_fails_over_to_other_pool(self):
        self.cfg["pools"]["pa"]["task_models"] = {"implement": "bad-model"}
        self.cfg["pools"]["pa"]["model"] = "also-bad"
        with mock.patch.object(
            quota_runs,
            "_execute",
            side_effect=[
                preflight_tests.rejected(),
                preflight_tests.rejected(),
                RunnerResult("ok", session_id="s-pb"),
            ],
        ) as run:
            out = self.start()

        self.assertEqual(run.call_count, 3)
        self.assertEqual([c.args[1].model for c in run.call_args_list], ["bad-model", "also-bad", "m-b"])
        row = self.row(out)
        self.assertEqual((row["status"], row["pool"], row["host"]), ("ready", "pb", "hostb"))

    def test_select_pool_excluding_tried_waits_when_alternate_quota_capped(self):
        cfg = {
            "balancing": {"enabled": True},
            "pools": {
                "pa": {"host": "hosta", "enabled": True, "model": "m-a"},
                "pb": {"host": "hostb", "enabled": True, "model": "m-b"},
            },
            "task_types": {"implement": ["pa", "pb"]},
        }
        reset_at = (NOW + dt.timedelta(hours=1)).isoformat()
        snap = {
            "buckets": [
                {"pool": "pa", "host": "hosta", "window": "5h", "remaining_fraction": 0.8,
                 "reset_at": reset_at, "observed_at": NOW.isoformat()},
                {"pool": "pb", "host": "hostb", "window": "5h", "remaining_fraction": 0.0,
                 "reset_at": reset_at, "observed_at": NOW.isoformat()},
            ],
            "errors": [],
        }
        # pb is quota-capped, so pa must NOT be re-selected when tried_exclude={"pa"}.
        sel = quota_runs._select_pool_excluding_tried("implement", snap, cfg, None, NOW, {"pa"})
        self.assertIsNone(sel["pool"])
        self.assertEqual(sel.get("earliest_reset"), "2026-12-25T11:00:00Z")

        # When both pools are in tried_exclude (all already attempted), fall back to pa.
        sel_all = quota_runs._select_pool_excluding_tried("implement", snap, cfg, None, NOW, {"pa", "pb"})
        self.assertEqual(sel_all["pool"], "pa")

    def test_resume_claimed_excludes_quota_tried_when_never_started(self):
        store = self.store()
        rid = "r-unbound-resume"
        work = self.work.resolve()
        branch = autopilot._git_branch(str(work))
        store.open_background(
            rid, task_type="implement", status="waiting", wait_reason="quota",
            host=None, pool=None, model=None, worktree=str(work), branch=branch,
            resume_after=(NOW - dt.timedelta(minutes=1)).isoformat(),
            start_args={
                "cwd": str(work),
                "directory_id": autopilot._directory_id(work),
                "plain_directory": not branch,
                "task_type": "implement",
                "prompt_file": str(self.prompt),
                "quota_tried": ["pa"],
                "write_access": True,
                "sandbox": False,
                "autopilot": {"nonce": "n-res"},
            },
        )
        with mock.patch.object(
            quota_runs, "_execute", return_value=RunnerResult("ok", session_id="s-res-pb"),
        ) as run:
            quota_runs.resume_due(
                self.state, self.cfg, now=NOW, root=self.adapters,
            )
        self.assertEqual(run.call_count, 1)
        row = store.get_run(rid)
        self.assertEqual((row["pool"], row["host"]), ("pb", "hostb"))

    def test_sociable_chain_pool_disabled_recovery_to_quota_runs_on_real_worktree(self):
        """End-to-end chain: manual pool_disabled -> _pool_model_retries -> _launch_row -> quota_runs.start_run."""
        import subprocess
        self.cfg["pools"]["pa"]["enabled"] = False
        self.cfg["pools"]["pb"]["enabled"] = True
        store = self.store()
        rid = "r-chain-e2e"
        work = self.work.resolve()
        subprocess.run(["git", "-C", str(work), "init", "-b", "feat/chain-test"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "t@example.com"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True, capture_output=True)
        (work / "README.md").write_text("seed\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "seed"], check=True, capture_output=True)
        branch = autopilot._git_branch(str(work))
        self.assertEqual(branch, "feat/chain-test")
        store.open_background(
            rid, task_type="implement", status="manual",
            host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled", worktree=str(work), branch=branch,
            start_args={
                "cwd": str(work),
                "directory_id": autopilot._directory_id(work),
                "plain_directory": False,
                "task_type": "implement",
                "prompt_file": str(self.prompt),
            },
        )
        store.set_fields(rid, session_id="sess-dead")
        rec_out = {"requeued": []}
        autopilot._pool_model_retries(
            self.state, store, {"resume": {"max_attempts": 3}}, self.cfg, NOW, rec_out,
        )
        self.assertEqual([x["run_id"] for x in rec_out["requeued"]], [rid])
        queued = store.get_run(rid)
        self.assertEqual(queued["status"], "queued")
        self.assertIsNone(queued["pool"])
        self.assertIn("pa", queued["start_args"].get("quota_tried") or [])

        captured: list[dict] = []

        def _fake_launcher(cmd, log_path=None):
            captured.append({"cmd": list(cmd)})
            return {"pid": 424242}

        ctx = autopilot._Ctx(
            self.state, store, {}, autopilot._Items(self.state, store, {}), None,
            _fake_launcher, None, None, None, self.cfg, NOW,
            {"started": [], "skipped": [], "errors": [], "warnings": []},
        )
        with mock.patch.object(autopilot, "_precheck_quota_eligible", return_value=True):
            res = autopilot._launch_row(ctx, queued)
        self.assertEqual(res, "started")
        running = store.get_run(rid)
        nonce = running["start_args"]["autopilot"]["nonce"]
        with mock.patch.object(
            quota_runs, "_execute", return_value=RunnerResult("ok", session_id="s-chain-e2e"),
        ) as run:
            out = quota_runs.start_run(
                self.state, self.cfg,
                task_type="implement", cwd=str(work),
                prompt_file=running["start_args"]["prompt_file"],
                run_id=rid, nonce=nonce, now=NOW, root=self.adapters,
            )
        self.assertEqual(out["pool"], "pb")
        self.assertEqual(run.call_count, 1)
        final = store.get_run(rid)
        self.assertEqual((final["status"], final["pool"], final["host"]), ("ready", "pb", "hostb"))

    def test_start_run_adopts_quota_tried_and_avoids_old_pool_even_when_enabled(self):
        # Simulate a row unbound by _pool_model_retries / _diagnose_finished / retry with quota_tried=["pa"].
        self.cfg["pools"]["pa"]["enabled"] = True
        self.cfg["pools"]["pb"]["enabled"] = True
        store = self.store()
        rid = "r-requeue-chain"
        work = self.work.resolve()
        branch = autopilot._git_branch(str(work))
        store.open_background(
            rid, task_type="implement", status="running",
            host=None, pool=None, model=None, worktree=str(work), branch=branch,
            start_args={
                "cwd": str(work),
                "directory_id": autopilot._directory_id(work),
                "plain_directory": not branch,
                "task_type": "implement",
                "prompt_file": str(self.prompt),
                "quota_tried": ["pa"],
                "autopilot": {"nonce": "n-chain"},
            },
        )
        with mock.patch.object(
            quota_runs, "_execute", return_value=RunnerResult("ok", session_id="s-chain"),
        ) as run:
            out = quota_runs.start_run(
                self.state, self.cfg,
                task_type="implement", cwd=str(self.work), prompt_file=str(self.prompt),
                run_id=rid, nonce="n-chain", now=NOW, root=self.adapters,
            )
        self.assertEqual(out["pool"], "pb")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args_list[0].args[1].model, "m-b")
        row = store.get_run(rid)
        self.assertEqual((row["status"], row["pool"], row["host"]), ("ready", "pb", "hostb"))

    def test_resume_claimed_keeps_session_on_model_not_found(self):
        rid = self.stop_for_quota()["run"]["run_id"]
        with mock.patch.object(quota_runs, "_execute", return_value=preflight_tests.rejected(session_id="sess-1")):
            self.resume(NOW + dt.timedelta(hours=3))
        row = self.store().get_run(rid)
        self.assertEqual((row["status"], row["wait_reason"]), ("waiting", "environment"))
        self.assertEqual(row["host"], "hosta")
        self.assertEqual(row["pool"], "pa")
        self.assertEqual(row["session_id"], "sess-1")


class AutopilotPoolModelRecoveryTests(tick_tests.Base):
    """WI-8a6d879c: autopilot recovers manual model_not_found/pool_disabled and clears stale pools on replan."""

    def _sched_two_pools(self, *, pa_enabled: bool = True, pb_enabled: bool = True) -> dict:
        return {
            "balancing": {"enabled": True},
            "pools": {
                "pa": {"host": "hosta", "enabled": pa_enabled, "model": "m-a"},
                "pb": {"host": "hostb", "enabled": pb_enabled, "model": "m-b"},
            },
            "task_types": {"implement": ["pa", "pb"]},
            "preflight": {"enabled": True, "backoff_min": [5, 60], "owner_after_min": 60},
        }

    def test_pool_model_retries_unbinds_and_requeues_when_other_pool_enabled(self):
        sched = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
        pfile = self.tmp / "prompt.md"
        pfile.write_text("Task prompt", encoding="utf-8")
        self.mk(
            "r-disabled", "manual", host="hosta", pool="pa", model="m-a", session_id="s-old",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile)},
        )
        self.mk(
            "r-mnf", "manual", host="hosta", pool="pa", model="m-a", session_id="s-old2",
            error_code="model_not_found",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile)},
        )
        # Pinned run (with a valid prompt_file so only pinned_pool blocks it) must not be auto-migrated across pools.
        self.mk(
            "r-pinned", "manual", host="hosta", pool="pa", model="m-a", session_id="s-pin",
            error_code="model_not_found",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile), "pinned_pool": True},
        )
        out = {"requeued": []}
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._pool_model_retries(self.sr, self.store(), {"resume": {"max_attempts": 3}}, sched, NOW, out)

        for rid in ("r-disabled", "r-mnf"):
            row = self.row(rid)
            self.assertEqual(row["status"], "queued", rid)
            self.assertIsNone(row["host"], rid)
            self.assertIsNone(row["pool"], rid)
            self.assertIsNone(row["model"], rid)
            self.assertIsNone(row["session_id"], rid)
            self.assertIn("pa", row["start_args"].get("quota_tried") or [])
        self.assertEqual(self.row("r-pinned")["status"], "manual")
        self.assertEqual({x["run_id"] for x in out["requeued"]}, {"r-disabled", "r-mnf"})

    def test_pool_model_retries_skips_when_only_pool_is_disabled_or_blocked(self):
        sched = self._sched_two_pools(pa_enabled=True, pb_enabled=False)
        pfile = self.tmp / "only.md"
        pfile.write_text("Task prompt", encoding="utf-8")
        self.mk(
            "r-only", "manual", host="hosta", pool="pa", model="m-a", session_id="s-1",
            error_code="model_not_found",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile)},
        )
        out = {"requeued": []}
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._pool_model_retries(self.sr, self.store(), {"resume": {"max_attempts": 3}}, sched, NOW, out)
            self.assertEqual(self.row("r-only")["status"], "manual")
            self.assertEqual(out["requeued"], [])

            # Even if pb is enabled, if env_health blocks pb pool-wide, do not requeue.
            sched_both = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
            env_health.report(self.sr, "pool:pb", "config", "auth_error", "run", NOW, sched_both, model=None)
            autopilot._pool_model_retries(self.sr, self.store(), {"resume": {"max_attempts": 3}}, sched_both, NOW, out)
            self.assertEqual(self.row("r-only")["status"], "manual")
            self.assertEqual(out["requeued"], [])

    def test_pool_model_retries_skips_h6_dispositions_and_hitl_suppressed(self):
        sched = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
        pfile = self.tmp / "disp.md"
        pfile.write_text("Task prompt", encoding="utf-8")
        self.mk(
            "r-suppressed", "manual", host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile),
                        "autopilot": {"hitl_suppressed": "already_merged"}},
        )
        self.mk(
            "r-kept", "manual", host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile),
                        "autopilot": {"save": {"state": "kept", "reason": "keep_chosen"}}},
        )
        item = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Manual run",
            body="choose", choices=["keep folder", "save and remove"],
            recommended="save and remove", gate="H6",
            origin=autopilot._item_origin("r-h6-answered"),
        )
        autopilot.hitl.answer(self.sr, item["id"], "save and remove", by="owner")
        self.mk(
            "r-h6-answered", "manual", host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile),
                        "autopilot": {"processed": "manual", "items": [item["id"]]}},
        )
        # Historical H6 closed by run_resumed from a prior episode must NOT block recovery on the next pool.
        old_item = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="Old manual run",
            body="choose", choices=["keep folder", "save and remove"],
            recommended="save and remove", gate="H6",
            origin=autopilot._item_origin("r-h6-prior-episode"),
        )
        autopilot.hitl.close_item(self.sr, old_item["id"], reason="run_resumed", by="autopilot")
        self.mk(
            "r-h6-prior-episode", "manual", host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile),
                        "autopilot": {"items": [old_item["id"]]}},
        )
        out = {"requeued": []}
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._pool_model_retries(self.sr, self.store(), {"resume": {"max_attempts": 3}}, sched, NOW, out)
        for rid in ("r-suppressed", "r-kept", "r-h6-answered"):
            self.assertEqual(self.row(rid)["status"], "manual", rid)
        self.assertEqual(self.row("r-h6-prior-episode")["status"], "queued")
        self.assertEqual([x["run_id"] for x in out["requeued"]], ["r-h6-prior-episode"])

    def test_diagnose_finished_clears_disabled_pool_and_forces_restart(self):
        sched = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
        pfile = self.tmp / "orig.md"
        pfile.write_text("Original task instructions", encoding="utf-8")
        src_rid = "r-src-disabled"
        self.mk(
            src_rid, "manual", host="hosta", pool="pa", model="m-a", session_id="sess-dead",
            error_code="pool_disabled",
            start_args={
                "cwd": str(self.tmp),
                "task_type": "implement",
                "prompt_file": str(pfile),
                "autopilot": {"custody": "owned"},
            },
        )
        rec = failure_triage.upsert_failure(
            self.sr,
            source="run_manual",
            primary_id=src_rid,
            run_id=src_rid,
            work_item="WI-test-1",
            error_code="pool_disabled",
            error_detail="pool disabled",
            now=NOW,
        )
        diag_rid = "r-diag-1"
        payload = json.dumps({
            "action": "replan",
            "confidence": "high",
            "root_cause": "Pool pa is disabled; switch pool",
            "plan_adjustment": {"new_approach": "Restart on an enabled pool"},
        })
        self.mk(
            diag_rid, "ready", host="hostb", pool="pb",
            start_args={
                "cwd": str(self.tmp),
                "task_type": "implement",
                "last_result": {"text": payload},
                "autopilot": {"diagnose": {"failure_key": rec["failure_key"], "source_run_id": src_rid}},
            },
        )
        out = {"diagnose_finished": [], "failure_hitl_opened": [], "errors": [], "warnings": []}
        items = autopilot._Items(self.sr, self.store(), {})
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._diagnose_finished(self.sr, self.store(), items, {}, out, NOW, sched_cfg=sched)

        src = self.row(src_rid)
        self.assertEqual(src["status"], "queued")
        self.assertIsNone(src["host"])
        self.assertIsNone(src["pool"])
        self.assertIsNone(src["model"])
        self.assertIsNone(src["session_id"])
        self.assertIsNone(src["error_code"])
        self.assertEqual(src["start_args"]["autopilot"]["resume"]["reason"], "restart")
        self.assertIn("pa", src["start_args"].get("quota_tried") or [])

    def test_diagnose_finished_reset_pool_preserves_continuation_prompts(self):
        sched = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
        pfile = self.tmp / "orig-cont.md"
        pfile.write_text("Original task instructions", encoding="utf-8")
        cfile = self.tmp / "cont-1.md"
        cfile.write_text("Owner clarification: keep API backwards compatible", encoding="utf-8")
        src_rid = "r-src-cont"
        self.mk(
            src_rid, "manual", host="hosta", pool="pa", model="m-a", session_id="sess-dead",
            error_code="pool_disabled",
            start_args={
                "cwd": str(self.tmp),
                "task_type": "implement",
                "prompt_file": str(pfile),
                "continuation_prompts": [str(cfile)],
                "autopilot": {"custody": "owned"},
            },
        )
        rec = failure_triage.upsert_failure(
            self.sr, source="run_manual", primary_id=src_rid, run_id=src_rid,
            work_item="WI-test-cont", error_code="pool_disabled", error_detail="pool disabled", now=NOW,
        )
        diag_rid = "r-diag-cont"
        payload = json.dumps({
            "action": "replan", "confidence": "high",
            "root_cause": "Pool pa disabled", "plan_adjustment": {"new_approach": "Switch pool"},
        })
        self.mk(
            diag_rid, "ready", host="hostb", pool="pb",
            start_args={
                "cwd": str(self.tmp), "task_type": "implement",
                "last_result": {"text": payload},
                "autopilot": {"diagnose": {"failure_key": rec["failure_key"], "source_run_id": src_rid}},
            },
        )
        out = {"diagnose_finished": [], "failure_hitl_opened": [], "errors": [], "warnings": []}
        items = autopilot._Items(self.sr, self.store(), {})
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._diagnose_finished(self.sr, self.store(), items, {}, out, NOW, sched_cfg=sched)

        src = self.row(src_rid)
        rebuilt = Path(src["start_args"]["autopilot"]["resume"]["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Original task instructions", rebuilt)
        self.assertIn("Owner clarification: keep API backwards compatible", rebuilt)

    def test_pool_model_retries_skips_live_missing_prompt_cap_and_held_messages(self):
        sched = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
        pfile = self.tmp / "ok.md"
        pfile.write_text("Task", encoding="utf-8")
        self.mk(
            "r-live", "manual", host="hosta", pool="pa", model="m-a", session_id="s-live",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile)},
        )
        self.mk(
            "r-noprompt", "manual", host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(self.tmp / "missing.md")},
        )
        self.mk(
            "r-cap", "manual", host="hosta", pool="pa", model="m-a",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile),
                        "autopilot": {"pool_recovery_attempts": 3}},
        )
        self.mk(
            "r-held", "manual", host="hosta", pool="pa", model="m-a", session_id="s-held",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile),
                        "autopilot": {"hold_messages": True}},
        )
        out = {"requeued": []}

        def _fake_liveness(r):
            return "live" if r["run_id"] == "r-live" else "exited"

        with (
            mock.patch.object(autopilot, "_head_code", return_value=None),
            mock.patch.object(autopilot, "_effective_liveness", side_effect=_fake_liveness),
        ):
            autopilot._pool_model_retries(self.sr, self.store(), {"resume": {"max_attempts": 3}}, sched, NOW, out)
        for rid in ("r-live", "r-noprompt", "r-cap", "r-held"):
            self.assertEqual(self.row(rid)["status"], "manual", rid)
        self.assertEqual(out["requeued"], [])

    def test_diagnose_finished_respects_pinned_pool(self):
        sched = self._sched_two_pools(pa_enabled=False, pb_enabled=True)
        pfile = self.tmp / "orig-pin.md"
        pfile.write_text("Original pinned task", encoding="utf-8")
        src_rid = "r-src-pinned"
        self.mk(
            src_rid, "manual", host="hosta", pool="pa", model="m-a", session_id="sess-pin",
            error_code="pool_disabled",
            start_args={
                "cwd": str(self.tmp),
                "task_type": "implement",
                "prompt_file": str(pfile),
                "pinned_pool": True,
                "autopilot": {"custody": "owned"},
            },
        )
        rec = failure_triage.upsert_failure(
            self.sr, source="run_manual", primary_id=src_rid, run_id=src_rid,
            work_item="WI-test-pin", error_code="pool_disabled", error_detail="pool disabled", now=NOW,
        )
        diag_rid = "r-diag-pin"
        payload = json.dumps({
            "action": "replan", "confidence": "high",
            "root_cause": "Pool disabled", "plan_adjustment": {"new_approach": "Retry"},
        })
        self.mk(
            diag_rid, "ready", host="hostb", pool="pb",
            start_args={
                "cwd": str(self.tmp), "task_type": "implement",
                "last_result": {"text": payload},
                "autopilot": {"diagnose": {"failure_key": rec["failure_key"], "source_run_id": src_rid}},
            },
        )
        out = {"diagnose_finished": [], "failure_hitl_opened": [], "errors": [], "warnings": []}
        items = autopilot._Items(self.sr, self.store(), {})
        with mock.patch.object(autopilot, "_head_code", return_value=None):
            autopilot._diagnose_finished(self.sr, self.store(), items, {}, out, NOW, sched_cfg=sched)
        src = self.row(src_rid)
        self.assertEqual((src["host"], src["pool"], src["session_id"]), ("hosta", "pa", "sess-pin"))
        self.assertEqual(src["start_args"]["autopilot"]["resume"]["reason"], "diagnose_replan")

    def test_manual_retry_clears_stale_pool_on_pool_disabled(self):
        pfile = self.tmp / "retry.md"
        pfile.write_text("Retry task", encoding="utf-8")
        self.mk(
            "r-retry-pd", "manual", host="hosta", pool="pa", model="m-a", session_id="sess-old",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile)},
        )
        msg_file, _mid, _dup = autopilot.wake.write_inbox_message(self.sr, "r-retry-pd", "Extra follow-up note")

        res = autopilot.retry(self.sr, "r-retry-pd")
        self.assertFalse(res["resume"])
        row = self.row("r-retry-pd")
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["host"])
        self.assertIsNone(row["pool"])
        self.assertIsNone(row["model"])
        self.assertIsNone(row["session_id"])
        self.assertIn("pa", row["start_args"].get("quota_tried") or [])
        resume = row["start_args"]["autopilot"]["resume"]
        self.assertEqual(resume["reason"], "restart")
        self.assertTrue(resume["auto_continue"])
        self.assertEqual(resume["messages"], [str(msg_file)])
        rebuilt = Path(resume["prompt_file"]).read_text(encoding="utf-8")
        self.assertIn("Retry task", rebuilt)
        self.assertIn("Extra follow-up note", rebuilt)
        self.assertIn(autopilot.RESUME_PREAMBLE[:25], rebuilt)

        # Verify _settle_messages unlinks delivered files after launch sets delivering and agent ran.
        sa = autopilot._sa(row)
        ap = autopilot._ap(sa)
        ap["delivering"] = resume["messages"]
        self.store().set_fields("r-retry-pd", start_args=sa, status="ready")
        with mock.patch.object(autopilot, "_agent_ran", return_value=True):
            autopilot._settle_messages(
                self.sr, self.store(), {"warnings": [], "errors": [], "held_messages": []},
            )
        self.assertFalse(msg_file.exists())

    def test_manual_retry_respects_pinned_pool(self):
        pfile = self.tmp / "retry-pin.md"
        pfile.write_text("Pinned retry task", encoding="utf-8")
        self.mk(
            "r-retry-pin", "manual", host="hosta", pool="pa", model="m-a", session_id="sess-pin",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile), "pinned_pool": True},
        )
        res = autopilot.retry(self.sr, "r-retry-pin")
        self.assertTrue(res["resume"])
        row = self.row("r-retry-pin")
        self.assertEqual((row["host"], row["pool"], row["session_id"]), ("hosta", "pa", "sess-pin"))


if __name__ == "__main__":
    unittest.main()
