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
from core.workflow.run_store import RunStore  # noqa: E402
import test_autopilot_tick as tick_tests  # noqa: E402
import test_preflight as preflight_tests  # noqa: E402

NOW = dt.datetime(2026, 12, 25, 10, 0, tzinfo=dt.timezone.utc)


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


class QuotaRunsModelRecoveryTests(preflight_tests.PreflightBase):
    """WI-8a6d879c: quota_runs tries same-pool alternate model and unbinds on resume model_not_found."""

    def test_launch_first_tries_same_pool_alternate_model_even_when_pinned(self):
        self.cfg["pools"]["pa"]["task_models"] = {"implement": "bad-model"}
        self.cfg["pools"]["pa"]["model"] = "good-fallback"
        refreshed = []

        class _RefreshRunner:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def refresh_models(self):
                refreshed.append(True)

        orig_discover = quota_runs.discover_runners

        def _wrapped_discover(root):
            rs = orig_discover(root)
            return {k: _RefreshRunner(v) for k, v in rs.items()}

        with (
            mock.patch.object(quota_runs, "discover_runners", side_effect=_wrapped_discover),
            mock.patch.object(
                quota_runs,
                "_execute",
                side_effect=[preflight_tests.rejected(), RunnerResult("ok", session_id="s-alt")],
            ) as run,
        ):
            out = self.start(pool="pa")

        self.assertEqual(run.call_count, 2)
        self.assertEqual([c.args[1].model for c in run.call_args_list], ["bad-model", "good-fallback"])
        self.assertTrue(refreshed)
        row = self.row(out)
        self.assertEqual((row["status"], row["pool"], row["model"]), ("ready", "pa", "good-fallback"))

    def test_resume_claimed_keeps_session_on_model_not_found_and_releases_without_session(self):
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
        # Pinned run must not be auto-migrated across pools.
        self.mk(
            "r-pinned", "manual", host="hosta", pool="pa", model="m-a", session_id="s-pin",
            error_code="model_not_found",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "pinned_pool": True},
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
        self.mk(
            "r-only", "manual", host="hosta", pool="pa", model="m-a", session_id="s-1",
            error_code="model_not_found",
            start_args={"cwd": str(self.tmp), "task_type": "implement"},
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

    def test_manual_retry_clears_stale_pool_on_pool_disabled(self):
        pfile = self.tmp / "retry.md"
        pfile.write_text("Retry task", encoding="utf-8")
        self.mk(
            "r-retry-pd", "manual", host="hosta", pool="pa", model="m-a", session_id="sess-old",
            error_code="pool_disabled",
            start_args={"cwd": str(self.tmp), "task_type": "implement", "prompt_file": str(pfile)},
        )
        res = autopilot.retry(self.sr, "r-retry-pd")
        self.assertFalse(res["resume"])
        row = self.row("r-retry-pd")
        self.assertEqual(row["status"], "queued")
        self.assertIsNone(row["host"])
        self.assertIsNone(row["pool"])
        self.assertIsNone(row["model"])
        self.assertIsNone(row["session_id"])
        self.assertIn("pa", row["start_args"].get("quota_tried") or [])


if __name__ == "__main__":
    unittest.main()
