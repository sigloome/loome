"""Tests for the vendor-neutral model tier registry (WI-10fa98aa)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.runner import model_tiers  # noqa: E402

sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
import scheduling as sched_mod  # noqa: E402


class TestModelTiers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.adapters = self.tmp / "adapters"
        self.state = self.tmp / "state"
        self.user = self.tmp / "user"
        self.adapters.mkdir()
        self.state.mkdir()
        self.user.mkdir()
        self._write_manifest(
            "demo-host",
            {
                "schema": 1,
                "host": "demo-host",
                "vendor_policy": "Demo policy",
                "default_tier": "m:medium",
                "tiers": {
                    "s": {
                        "model": "demo-small",
                        "default_effort": "low",
                        "role_alias": "lite",
                        "efforts": {
                            "low": "demo-small-low",
                            "medium": "demo-small-med",
                            "high": "demo-small-high",
                            "xhigh": "demo-small-high",
                        },
                    },
                    "m": {
                        "model": "demo-mid",
                        "default_effort": "medium",
                        "role_alias": "mid",
                        "efforts": {
                            "low": "demo-mid-low",
                            "medium": "demo-mid-med",
                            "high": "demo-mid-high",
                        },
                    },
                    "l": {
                        "model": "demo-large",
                        "default_effort": "high",
                        "role_alias": "pro",
                    },
                },
                "task_tiers": {
                    "research": "s:low",
                    "implement": "m:medium",
                    "review": "l:high",
                },
            },
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_manifest(self, host: str, data: dict) -> Path:
        path = self.adapters / host / "model-tiers.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_parse_and_format_tier_specs(self) -> None:
        """[WI-10fa98aa] Parses s/m/l/xl and low/medium/high/xhigh specs cleanly."""
        self.assertEqual(model_tiers.parse_tier_spec("s:low"), ("s", "low"))
        self.assertEqual(model_tiers.parse_tier_spec("M:MEDIUM"), ("m", "medium"))
        self.assertEqual(model_tiers.parse_tier_spec("l"), ("l", None))
        self.assertEqual(model_tiers.parse_tier_spec("xl:xhigh"), ("xl", "xhigh"))
        self.assertEqual(model_tiers.format_tier_spec("m", "high"), "m:high")
        self.assertEqual(model_tiers.format_tier_spec("s"), "s")
        for bad in ("", "opus:high", "m:ultra", "a:b:c", "m:"):
            with self.assertRaises(model_tiers.ModelTierError):
                model_tiers.parse_tier_spec(bad)

    def test_layered_resolution_default_auto_pinned(self) -> None:
        """[WI-10fa98aa] Precedence is adapter default < auto-refresh < user pinned."""
        r0 = model_tiers.resolve(
            "demo-host", "m:medium",
            state_root=self.state, user_root=self.user, adapters_root=self.adapters,
        )
        self.assertEqual(r0["model"], "demo-mid-med")
        self.assertEqual(r0["source"], "default")
        self.assertFalse(r0["pinned"])

        # Auto-refresh updates m and s.
        res = model_tiers.apply_refresh(
            self.state,
            "demo-host",
            {
                "s": {"model": "demo-small-v2", "efforts": {"low": "demo-small-v2-low"}},
                "m": {"model": "demo-mid-v2", "efforts": {"medium": "demo-mid-v2-med"}},
            },
            available_models={"demo-small-v2", "demo-small-v2-low", "demo-mid-v2", "demo-mid-v2-med"},
            preflight_fn=lambda h, t, m: {"ok": True},
            reason="weekly refresh",
            sources=["cli:demo models", "docs"],
            user_root=self.user,
            adapters_root=self.adapters,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(sorted(res["applied"].keys()), ["m", "s"])
        self.assertIn("rollback --host demo-host --id", res["rollback_cmd"])

        r1 = model_tiers.resolve(
            "demo-host", "m:medium",
            state_root=self.state, user_root=self.user, adapters_root=self.adapters,
        )
        self.assertEqual(r1["model"], "demo-mid-v2-med")
        self.assertEqual(r1["source"], "auto")

        # User pin overrides auto-refresh and is skipped on subsequent refresh.
        model_tiers.pin_tier("demo-host", "m", "demo-mid-pinned", reason="stick to v1", user_root=self.user)
        r2 = model_tiers.resolve(
            "demo-host", "m:high",
            state_root=self.state, user_root=self.user, adapters_root=self.adapters,
        )
        self.assertEqual(r2["source"], "pinned")
        self.assertTrue(r2["pinned"])
        self.assertEqual(r2["base_model"], "demo-mid-pinned")

        res2 = model_tiers.apply_refresh(
            self.state,
            "demo-host",
            {
                "m": {"model": "demo-mid-v3"},
                "l": {"model": "demo-large-v2"},
            },
            available_models={"demo-mid-v3", "demo-large-v2"},
            user_root=self.user,
            adapters_root=self.adapters,
        )
        self.assertEqual(res2["skipped_pinned"], ["m"])
        self.assertEqual(list(res2["applied"].keys()), ["l"])

        # Unpinning restores auto-refresh visibility.
        unp = model_tiers.unpin_tier("demo-host", "m", user_root=self.user)
        self.assertTrue(unp["removed"])
        r3 = model_tiers.resolve(
            "demo-host", "m:medium",
            state_root=self.state, user_root=self.user, adapters_root=self.adapters,
        )
        self.assertEqual(r3["source"], "auto")
        self.assertEqual(r3["model"], "demo-mid-v2-med")

    def test_refresh_fail_closed_on_unavailable_or_preflight_failure(self) -> None:
        """[WI-10fa98aa] Unavailable model or failed smoke preflight writes nothing."""
        with self.assertRaises(model_tiers.ModelTierError) as ctx1:
            model_tiers.apply_refresh(
                self.state,
                "demo-host",
                {"s": {"model": "missing-model"}},
                available_models={"demo-small"},
                user_root=self.user,
                adapters_root=self.adapters,
            )
        self.assertEqual(ctx1.exception.code, "model_unavailable")
        self.assertFalse((self.state / "model-tiers" / "auto.json").exists())

        with self.assertRaises(model_tiers.ModelTierError) as ctx2:
            model_tiers.apply_refresh(
                self.state,
                "demo-host",
                {"s": {"model": "bad-model"}},
                available_models={"bad-model"},
                preflight_fn=lambda h, t, m: {"ok": False, "cause": "smoke_timeout"},
                user_root=self.user,
                adapters_root=self.adapters,
            )
        self.assertEqual(ctx2.exception.code, "preflight_failed")
        self.assertFalse((self.state / "model-tiers" / "auto.json").exists())

    def test_rollback_restores_previous_auto_layer(self) -> None:
        """[WI-10fa98aa] One-click rollback restores the prior auto-refresh mapping."""
        r1 = model_tiers.apply_refresh(
            self.state,
            "demo-host",
            {"l": {"model": "demo-large-v2"}},
            user_root=self.user,
            adapters_root=self.adapters,
        )
        r2 = model_tiers.apply_refresh(
            self.state,
            "demo-host",
            {"l": {"model": "demo-large-v3"}},
            user_root=self.user,
            adapters_root=self.adapters,
        )
        self.assertEqual(
            model_tiers.resolve(
                "demo-host", "l:high",
                state_root=self.state, user_root=self.user, adapters_root=self.adapters,
            )["model"],
            "demo-large-v3",
        )
        rb = model_tiers.rollback(self.state, "demo-host", entry_id=r2["history_id"])
        self.assertTrue(rb["ok"])
        self.assertEqual(
            model_tiers.resolve(
                "demo-host", "l:high",
                state_root=self.state, user_root=self.user, adapters_root=self.adapters,
            )["model"],
            "demo-large-v2",
        )
        rb2 = model_tiers.rollback(self.state, "demo-host", entry_id=r1["history_id"])
        self.assertTrue(rb2["ok"])
        self.assertEqual(
            model_tiers.resolve(
                "demo-host", "l:high",
                state_root=self.state, user_root=self.user, adapters_root=self.adapters,
            )["model"],
            "demo-large",
        )

    def test_format_hint_and_repo_manifests(self) -> None:
        """[WI-10fa98aa] Built-in adapter manifests parse cleanly and format hints."""
        hint = model_tiers.format_hint(
            "demo-host", state_root=self.state, user_root=self.user, adapters_root=self.adapters,
        )
        self.assertIsNotNone(hint)
        self.assertIn("s->demo-small", hint)
        self.assertIn("m->demo-mid", hint)
        self.assertIn("l->demo-large", hint)

        hosts = model_tiers.discover_hosts(REPO / "adapters")
        for expected in ("antigravity", "claude-code", "codex"):
            self.assertIn(expected, hosts)
            reg = model_tiers.get_effective_registry(
                expected, state_root=self.state, user_root=self.user, adapters_root=REPO / "adapters",
            )
            self.assertIsNotNone(reg)
            self.assertIn("s", reg["tiers"])
            self.assertIn("m", reg["tiers"])
            self.assertIn("l", reg["tiers"])
            resolved = model_tiers.resolve(
                expected, "m:medium",
                state_root=self.state, user_root=self.user, adapters_root=REPO / "adapters",
            )
            self.assertTrue(resolved["model"])

    def test_scheduling_task_tiers_and_precedence(self) -> None:
        """[WI-10fa98aa] scheduling.model_for_pool resolves task_tiers when task_models is absent."""
        cfg = {
            "pools": {
                "p1": {
                    "host": "demo-host",
                    "model": "fallback-model",
                    "task_tiers": {"implement": "m:medium", "review": "l:high"},
                    "task_models": {"review": "explicit-review-model"},
                }
            },
            "task_types": {"implement": ["p1"], "review": ["p1"]},
        }
        self.assertEqual(
            sched_mod.model_for_pool(
                cfg, "p1", "implement",
                state_root=self.state, user_root=self.user, adapters=self.adapters,
            ),
            "demo-mid-med",
        )
        self.assertEqual(
            sched_mod.model_for_pool(
                cfg, "p1", "review",
                state_root=self.state, user_root=self.user, adapters=self.adapters,
            ),
            "explicit-review-model",
        )
        bad_cfg = {
            "pools": {
                "p1": {"host": "demo-host", "task_tiers": {"implement": "opus:high"}},
            },
            "task_types": {"implement": ["p1"]},
        }
        errs = sched_mod.validate_config(bad_cfg)
        self.assertTrue(any("task_tiers.implement invalid" in e for e in errs), errs)

    def test_delivery_cli_round_trip(self) -> None:
        """[WI-10fa98aa] delivery.py model-tiers show/resolve/pin/refresh/rollback/history works."""
        env = {
            **os.environ,
            "HOME": str(self.tmp / "home"),
            "LOOME_STATE_ROOT": str(self.state),
            "LOOME_MODEL_TIERS_USER": str(self.user / "model-tiers.json"),
        }
        (self.tmp / "home").mkdir(exist_ok=True)
        cli = [sys.executable, "-B", str(REPO / "core" / "delivery-workflow" / "delivery.py")]

        def call(*args: str) -> dict:
            proc = subprocess.run(cli + list(args), capture_output=True, text=True, env=env)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)

        shown = call("model-tiers", "show", "--host", "antigravity")
        self.assertTrue(shown["ok"])
        self.assertIn("l", shown["data"]["tiers"])

        res = call("model-tiers", "resolve", "--host", "antigravity", "--spec", "l:high")
        self.assertEqual(res["data"]["model"], "gemini-4-neon-high")

        call("model-tiers", "pin", "--host", "antigravity", "--tier", "l", "--model", "gemini-4-neon-pinned")
        pinned = call("model-tiers", "resolve", "--host", "antigravity", "--spec", "l:high")
        self.assertTrue(pinned["data"]["pinned"])

        ref = call(
            "model-tiers", "refresh", "--host", "antigravity",
            "--payload", json.dumps({"m": {"model": "gemini-helium", "efforts": {"medium": "gemini-helium-medium"}}}),
            "--available", "gemini-helium", "--available", "gemini-helium-medium",
            "--reason", "cli test",
        )
        self.assertIn("m", ref["data"]["applied"])
        self.assertEqual(
            call("model-tiers", "resolve", "--host", "antigravity", "--spec", "m:medium")["data"]["model"],
            "gemini-helium-medium",
        )
        hist = call("model-tiers", "history", "--host", "antigravity")
        self.assertGreaterEqual(len(hist["data"]["entries"]), 1)

        rb = call("model-tiers", "rollback", "--host", "antigravity", "--id", ref["data"]["history_id"])
        self.assertTrue(rb["data"]["ok"])
        self.assertEqual(
            call("model-tiers", "resolve", "--host", "antigravity", "--spec", "m:medium")["data"]["model"],
            "gemini-4-hydrogen-medium",
        )


if __name__ == "__main__":
    unittest.main()
