"""Tests for the scheduling config and quota-pool selector (IN-3fbe9580, S5)."""

from __future__ import annotations

import copy
import datetime
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import scheduling  # noqa: E402
from core.runner.quota import QuotaBucket  # noqa: E402

NOW = datetime.datetime(2026, 12, 2, 12, 0, tzinfo=datetime.timezone.utc)


def iso(d):
    return d.isoformat().replace("+00:00", "Z")


def bucket(pool, window, rem, reset_days=3.0, age_min=1):
    return QuotaBucket(pool, window, rem, iso(NOW + datetime.timedelta(days=reset_days)),
                       "test", iso(NOW - datetime.timedelta(minutes=age_min)))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)  # fake HOME; never the real one
        self.root = self.home / ".loome"

    def write_env(self, sched, where="local/environment.json", env="work"):
        p = self.root / where
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"env": env, "delivery": {"scheduling": sched}}))

    def cfg(self):
        return scheduling.load_config(self.root)


class ConfigTest(Base):
    def test_defaults_valid(self):
        cfg = self.cfg()
        self.assertEqual(scheduling.validate_config(cfg), [])
        self.assertEqual(cfg["pools"]["claude"]["reserve_weekly"], 0.05)
        self.assertEqual(cfg["auto_continue"]["jitter_min"], [1, 5])

    def test_person_override_replaces_lists_and_merges_dicts(self):
        self.write_env({"pools": {"claude": {"reserve_weekly": 0.2}},
                        "task_types": {"implement": ["codex"]}})
        cfg = self.cfg()
        self.assertEqual(cfg["pools"]["claude"]["reserve_weekly"], 0.2)
        self.assertEqual(cfg["pools"]["claude"]["host"], "claude-code")
        self.assertEqual(cfg["task_types"]["implement"], ["codex"])
        self.assertEqual(cfg["task_types"]["review"], ["codex", "agy-gemini", "claude"])

    def test_person_file_fallback_and_env_profile_wins(self):
        self.write_env({"stale_after_min": 10, "cross_host_review": False}, "user/environments/work.json")
        self.write_env({"stale_after_min": 5}, "local/environment.json")
        # environment.json has env=work, so person file is found
        cfg = self.cfg()
        self.assertEqual(cfg["stale_after_min"], 5)
        self.assertFalse(cfg["cross_host_review"])

    def test_person_file_only_uses_local_env(self):
        self.write_env({"stale_after_min": 10}, "user/environments/local.json")
        self.assertEqual(self.cfg()["stale_after_min"], 10)

    def test_effective_defaults_come_from_adapters_and_core_names_no_tool(self):
        cfg = self.cfg()
        self.assertEqual(cfg["task_types"], {
            "implement": ["claude", "codex", "agy-gemini"], "repro": ["claude", "codex", "agy-gemini"], "review": ["codex", "agy-gemini", "claude"],
            "research": ["agy-gemini", "codex", "claude"], "chore": ["codex", "agy-gemini", "claude"]})
        self.assertEqual(cfg["pools"]["claude"], {"host": "claude-code", "primary": True, "reserve_weekly": 0.05})
        self.assertEqual(cfg["pools"]["agy-gemini"], {
            "host": "antigravity",
            "group": "Gemini Models",
            "model": "gemini-4-hydrogen-medium",
            "task_models": {
                "implement": "gemini-4-hydrogen-medium",
                "repro": "gemini-4-hydrogen-medium",
                "chore": "gemini-4-hydrogen-medium",
                "research": "gemini-4-hydrogen-low",
                "review": "gemini-4-neon-high",
            },
        })
        self.assertFalse(cfg["cross_host_review"])
        text = scheduling.DEFAULT_PATH.read_text(encoding="utf-8").lower()
        for word in ("claude", "codex", "antigravity", "gemini", "agy"):
            self.assertNotIn(word, text)

    def test_repro_runs_use_the_claude_pool_when_codex_is_disabled(self):
        # IN-530896d6: autopilot repro runs follow the dev runs' pools; codex is off on the owner's machine.
        self.write_env({"pools": {"codex": {"enabled": False}}}, "user/environments/local.json")
        self.assertEqual(scheduling.select_pool("repro", [], self.cfg())["pool"], "claude")

    def test_jitter_and_attempts_validation(self):
        for bad in ([5, 1], [-1, 2], [1], "1-5", [True, 2], ["a", "b"]):
            cfg = self.cfg()
            cfg["auto_continue"]["jitter_min"] = bad
            self.assertTrue(any("jitter_min" in e for e in scheduling.validate_config(cfg)), bad)
        cfg = self.cfg()
        cfg["auto_continue"]["max_attempts"] = 0
        self.assertTrue(any("max_attempts" in e for e in scheduling.validate_config(cfg)))
        self.assertEqual(scheduling.validate_config(self.cfg()), [])

    def test_validation_errors(self):
        cfg = self.cfg()
        cfg["bogus"] = 1
        cfg["pools"]["claude"]["reserve_weekly"] = 1.0
        del cfg["pools"]["codex"]["host"]
        cfg["task_types"]["chore"] = ["nope"]
        errs = "\n".join(scheduling.validate_config(cfg))
        for needle in ("unknown key 'bogus'", "reserve_weekly must be in [0, 1)",
                       "pool 'codex' must have a host", "unknown pool 'nope'"):
            self.assertIn(needle, errs)

    def test_invalid_json_surfaces(self):
        p = self.root / "local" / "environment.json"
        p.parent.mkdir(parents=True)
        p.write_text("{")
        self.assertTrue(any("invalid JSON" in e for e in scheduling.validate_config(self.cfg())))

    def test_task_type_for(self):
        cfg = self.cfg()
        self.assertEqual(scheduling.task_type_for("bug", cfg=cfg), "implement")
        self.assertEqual(scheduling.task_type_for("bug", "review", cfg), "review")
        self.assertIsNone(scheduling.task_type_for("unknown", cfg=cfg))
        self.assertIsNone(scheduling.task_type_for(cfg=cfg))

    def test_task_models_lookup_merge_and_validation(self):
        cfg = self.cfg()
        self.assertEqual(scheduling.model_for_pool(cfg, "agy-gemini", "implement"), "gemini-4-hydrogen-medium")
        self.assertEqual(scheduling.model_for_pool(cfg, "agy-gemini", "research"), "gemini-4-hydrogen-low")
        self.assertEqual(scheduling.model_for_pool(cfg, "agy-gemini", "review"), "gemini-4-neon-high")
        self.assertEqual(scheduling.model_for_pool(cfg, "agy-gemini", None), "gemini-4-hydrogen-medium")
        self.assertEqual(scheduling.model_for_pool(cfg, "claude", "implement"), "")
        self.assertEqual(scheduling.model_for_pool(cfg, "unknown-pool", "implement"), "")
        self.assertEqual(scheduling.model_for_pool(cfg, None, "implement"), "")

        # Empty task_models override falls back to pool.model.
        cfg_empty = copy.deepcopy(cfg)
        cfg_empty["pools"]["agy-gemini"]["task_models"]["review"] = ""
        self.assertEqual(scheduling.model_for_pool(cfg_empty, "agy-gemini", "review"), "gemini-4-hydrogen-medium")

        # Person override merges task_models dict without dropping untouched entries.
        self.write_env({"pools": {"agy-gemini": {"task_models": {"implement": "gemini-4-neon-medium"}}}})
        merged = self.cfg()
        self.assertEqual(scheduling.validate_config(merged), [])
        self.assertEqual(scheduling.model_for_pool(merged, "agy-gemini", "implement"), "gemini-4-neon-medium")
        self.assertEqual(scheduling.model_for_pool(merged, "agy-gemini", "review"), "gemini-4-neon-high")

        # Validation rejects non-object, empty keys, unknown task types and non-string models.
        bad = self.cfg()
        bad["pools"]["claude"]["task_models"] = "opus"
        bad["pools"]["codex"]["task_models"] = {"": "m0", "bogus_tt": "m", "review": 42}
        errs = "\n".join(scheduling.validate_config(bad))
        self.assertIn("pool 'claude': task_models must be an object", errs)
        self.assertIn("pool 'codex': task_models keys must be non-empty strings", errs)
        self.assertIn("pool 'codex': task_models.bogus_tt references unknown task type 'bogus_tt'", errs)
        self.assertIn("pool 'codex': task_models.review must be a string", errs)


class BalancingSwitchTest(Base):
    SKEWED = [bucket("claude", "weekly", 0.1, 6.0), bucket("codex", "weekly", 0.9, 1.0)]

    def pick(self, cfg, tt="implement"):
        return scheduling.select_pool(tt, self.SKEWED, cfg, now=NOW)

    def test_default_is_disabled_and_valid(self):
        cfg = self.cfg()
        self.assertEqual(cfg["balancing"], {"enabled": False})
        self.assertEqual(scheduling.validate_config(cfg), [])

    def test_disabled_returns_the_primary_pool_whatever_the_scores(self):
        out = self.pick(self.cfg())
        self.assertEqual((out["pool"], out["reason"]), ("claude", "balancing disabled"))
        self.assertEqual(self.pick(self.cfg(), "chore")["pool"], "claude")  # also eligible for chores

    def test_disabled_reports_caps_without_switching(self):
        capped = [bucket("claude", "5h", 0.0, 0.1)]
        out = scheduling.select_pool("implement", capped, self.cfg(), now=NOW)
        self.assertEqual(out["pool"], "claude")
        self.assertEqual([c["pool"] for c in out["capped"]], ["claude"])

    def test_person_override_enables_balancing(self):
        self.write_env({"balancing": {"enabled": True}})
        out = self.pick(self.cfg())
        self.assertEqual(out["pool"], "codex")
        self.assertNotEqual(out["reason"], "balancing disabled")

    def test_auto_continue_is_independent_of_balancing(self):
        cfg = self.cfg()
        self.assertTrue(cfg["auto_continue"]["enabled"])
        self.write_env({"balancing": {"enabled": True}, "auto_continue": {"enabled": False}})
        cfg = self.cfg()
        self.assertTrue(cfg["balancing"]["enabled"])
        self.assertFalse(cfg["auto_continue"]["enabled"])

    def test_validation(self):
        cfg = self.cfg()
        cfg["balancing"] = {"enabled": "yes", "x": 1}
        errs = "\n".join(scheduling.validate_config(cfg))
        self.assertIn("balancing.enabled must be true or false", errs)
        self.assertIn("balancing: unknown key 'x'", errs)


class SelectTest(Base):
    def cfg(self):
        cfg = super().cfg()
        cfg["balancing"] = {"enabled": True}  # these tests cover the balancing selector
        return cfg

    def select(self, tt, buckets, **kw):
        return scheduling.select_pool(tt, buckets, self.cfg(), now=NOW, **kw)

    def test_reserve_blocks_primary(self):
        r = self.select("implement", [bucket("claude", "weekly", 0.04), bucket("codex", "weekly", 0.5)])
        self.assertEqual(r["pool"], "codex")
        self.assertEqual(r["host"], "codex")
        self.assertEqual(r["rejected"][0]["pool"], "claude")

    def test_5h_exhausted_dropped(self):
        r = self.select("implement", [bucket("claude", "5h", 0.0, 0.1), bucket("claude", "weekly", 0.9),
                                      bucket("codex", "weekly", 0.1)])
        self.assertEqual(r["pool"], "codex")
        self.assertIn("5h", r["rejected"][0]["reason"])

    def test_cross_host_review_off_by_default(self):
        # [IN-3fbe9580] new users: no cross-host routing unless they opt in
        r = self.select("review", [], impl_host="codex")
        self.assertEqual(r["rejected"], [])

    def test_cross_host_review(self):
        self.write_env({"cross_host_review": True})
        r = self.select("review", [], impl_host="codex")
        self.assertEqual(r["pool"], "agy-gemini")
        self.assertIn("codex", r["rejected"][0]["reason"])

    def test_cross_host_fallback_when_only_impl_host(self):
        self.write_env({"task_types": {"review": ["codex"]}, "cross_host_review": True})
        r = self.select("review", [], impl_host="codex")
        self.assertEqual(r["pool"], "codex")
        self.assertIn("fell back", r["reason"])

    def test_cross_host_disabled(self):
        self.write_env({"cross_host_review": False})
        self.assertEqual(self.select("review", [], impl_host="codex")["pool"], "codex")

    def test_pace_ranking_sooner_reset_wins(self):
        r = self.select("review", [bucket("codex", "weekly", 0.5, 6.0), bucket("agy-gemini", "weekly", 0.5, 1.0),
                                   bucket("claude", "weekly", 0.5, 6.0)])
        self.assertEqual(r["pool"], "agy-gemini")
        self.assertGreater(r["scores"]["agy-gemini"], r["scores"]["codex"])

    def test_stale_with_future_reset_still_scores(self):
        # remaining only falls until the reset, so a stale near-empty pool must not look neutral
        r = self.select("research", [bucket("agy-gemini", "weekly", 0.64, 5.9),
                                     bucket("codex", "weekly", 0.05, 2.05, age_min=3000)])
        self.assertLess(r["scores"]["codex"], r["scores"]["agy-gemini"])
        self.assertLess(r["scores"]["codex"], 0.0)

    def test_known_quota_beats_neutral_missing_reading(self):
        r = self.select("implement", [bucket("codex", "weekly", 0.2, 6.5)])
        self.assertEqual(r["scores"]["claude"], 0.0)
        self.assertEqual(r["pool"], "codex")

    def test_all_task_types_support_personal_codex_only(self):
        """IT-5c37d79f.AC1 Disabled pools cannot win, including without any readings."""
        self.write_env({"pools": {"claude": {"enabled": False}, "agy-gemini": {"enabled": False}}})
        for tt in self.cfg()["task_types"]:
            self.assertEqual(self.select(tt, [])["pool"], "codex")

    def test_probe_errors_are_not_candidates_and_exclusion_is_bounded(self):
        r = self.select("implement", [bucket("claude", "weekly", 1)], errors={"claude": "failed"},
                        exclude={"codex"})
        self.assertEqual(r["pool"], "agy-gemini")
        self.assertIn("probe", r["rejected"][0]["reason"])
        self.assertIsNone(self.select("implement", [], errors={"claude": "failed"},
                                      exclude={"codex", "agy-gemini"})["pool"])
        self.assertEqual(self.select("implement", [bucket("codex", "5h", 0.2)])["pool"], "codex")

    def test_ties_keep_candidate_order(self):
        self.assertEqual(self.select("review", [])["pool"], "codex")

    def test_failed_probes_do_not_claim_a_known_reset(self):
        errors = {pool: "unavailable" for pool in self.cfg()["pools"]}
        r = self.select("implement", [], errors=errors)
        self.assertIsNone(r["pool"])
        self.assertIsNone(r["earliest_reset"])
        self.assertNotIn("earliest reset", r["reason"])

    def test_none_eligible_earliest_reset(self):
        r = self.select("chore", [bucket("codex", "weekly", 0.0, 2.0), bucket("agy-gemini", "5h", 0.0, 0.2),
                                  bucket("claude", "5h", 0.0, 1.0)])
        self.assertIsNone(r["pool"])
        self.assertEqual(r["earliest_reset"], iso(NOW + datetime.timedelta(days=0.2)))

    def test_passed_reset_counts_as_refreshed(self):
        # weekly 0 and 5h 0, but both resets are in the past: remaining is 1.0 again
        r = self.select("implement", [bucket("claude", "5h", 0.0, -0.1), bucket("claude", "weekly", 0.0, -0.1)])
        self.assertEqual(r["rejected"], [])
        self.assertAlmostEqual(r["scores"]["claude"], -0.05)  # a fresh window: (1 - reserve) - 7d/7d
        summary = scheduling.pool_summary("claude", [bucket("claude", "weekly", 0.0, -0.1)], self.cfg(), NOW)
        self.assertTrue(summary["buckets"][0]["refreshed"])
        self.assertEqual(summary["buckets"][0]["remaining_fraction"], 1.0)
        self.assertAlmostEqual(summary["pace_surplus"], -0.05)

    def test_hard_caps_apply_to_stale_buckets_with_future_reset(self):
        self.write_env({"pools": {"agy-gemini": {"enabled": False}}})
        r = self.select("implement", [bucket("claude", "weekly", 0.01, 3.0, age_min=500),
                                      bucket("codex", "5h", 0.0, 0.1, age_min=500)])
        self.assertIsNone(r["pool"])
        self.assertEqual({x["pool"] for x in r["rejected"]}, {"claude", "codex"})

    def test_blocked_pool_resets_at_latest_blocker_and_overall_is_min(self):
        self.write_env({"pools": {"agy-gemini": {"enabled": False}}})
        r = self.select("implement", [bucket("claude", "5h", 0.0, 0.5), bucket("claude", "weekly", 0.0, 3.0),
                                      bucket("codex", "5h", 0.0, 1.0)])
        self.assertIsNone(r["pool"])
        # claude needs both windows (3d); codex only its 5h (1d): the earliest pool is codex at 1d
        self.assertEqual(r["earliest_reset"], iso(NOW + datetime.timedelta(days=1.0)))
        both = [x for x in r["rejected"] if x["pool"] == "claude"][0]["reason"]
        self.assertIn("5h", both)
        self.assertIn("weekly", both)

    def test_naive_now_is_taken_as_utc(self):
        naive = NOW.replace(tzinfo=None)
        buckets = [bucket("claude", "weekly", 0.5), bucket("codex", "weekly", 0.5)]
        a = scheduling.select_pool("implement", buckets, self.cfg(), now=naive)
        b = scheduling.select_pool("implement", buckets, self.cfg(), now=NOW)
        self.assertEqual(a, b)
        self.assertEqual(scheduling.pool_summary("claude", buckets, self.cfg(), naive),
                         scheduling.pool_summary("claude", buckets, self.cfg(), NOW))

    def test_accepts_dict_buckets_and_unknown_type(self):
        b = copy.copy(bucket("claude", "weekly", 0.04).__dict__) if hasattr(QuotaBucket, "__dict__") else {}
        self.assertIsNone(self.select("nonexistent", [])["pool"])
        self.assertEqual(self.select("implement", [b])["pool"], "codex")


if __name__ == "__main__":
    unittest.main()
