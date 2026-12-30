"""Tests for WI-02f44072 / D-b316daef / D-3c54d6d4:
- 3-layer runtime config overlay (`DEFAULTS -> tuner-overrides.json -> user autopilot.json`),
  Tier-1 envelopes, Tier-3 safety redline stripping, user-pin precedence, and symlink refusal.
- `scheduling-tuner` plugin discovery, dependency resolution (`scheduling` required, `sysmon` optional),
  graceful degradation without `sysmon` (`degraded_reasons` + `degraded_no_sysmon`).
- End-to-end closed loop: scale-up, user-pin skipping, cooldown suppression, canary `kept` vs
  automatic `rollback` + doubled cooldown, scale-down under sustained thermal/CPU pressure
  (including acute thermal overriding cooldown), and Tier-2 digest proposal for `fseventsd` >= 4 GiB.
- `scheduled_task` maintenance runner integration (`tier1_auto` auto-applied, `tier2_review` routed
  to digest, plus `autopilot._maintenance_phase` end-to-end).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import autopilot as autopilot_mod  # noqa: E402
from core.workflow import (  # noqa: E402
    admission,
    autopilot_config,
    plugins,
    scheduled_task,
    scheduling_history,
)
from core.workflow.ports import SchedulingProvider, SysmonProvider  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3


def _make_sched_record(
    ts: dt.datetime,
    *,
    waiting: int = 0,
    running: int = 1,
    skipped: int = 0,
    effective: int = 1,
    admit: bool = True,
    level: str = "ok",
    thermal_pressure: int = 0,
    all_cpu_active_pct: float = 40.0,
    ram_gib: int = 64,
    compressed_gib: float = 8.0,
    swap_gib: float = 0.5,
    pressure: str = "normal",
    quota_cap: int | None = None,
) -> dict:
    return scheduling_history.build_record(
        now=ts,
        readings={
            "all_cpu_active_pct": all_cpu_active_pct,
            "cpu_pct": all_cpu_active_pct,
            "thermal_pressure": thermal_pressure,
            "ram": int(ram_gib * GIB),
            "compressed": int(compressed_gib * GIB),
            "swap_used": int(swap_gib * GIB),
            "pressure": pressure,
            "disk_free": 200 * GIB,
            "disk_total": 500 * GIB,
            "uptime_s": 7200.0,
        },
        admission_enabled=True,
        admit=admit,
        level=level,
        slot_sizing_info={
            "background": {
                "mode": "auto",
                "effective": effective,
                "bound": "feedback",
                "running": running,
                "waiting": waiting,
            }
        },
        skipped=skipped,
        quota_cap=quota_cap,
    )


def _write_sysmon_samples(sr: Path, samples: list[dict]) -> None:
    tel = sr / "telemetry"
    tel.mkdir(parents=True, exist_ok=True)
    path = tel / "sysmon-samples.jsonl"
    path.write_text("\n".join(json.dumps(s) for s in samples) + "\n", encoding="utf-8")


def _make_sysmon_sample(ts: dt.datetime, interferers: list[dict]) -> dict:
    return {
        "ts": ts.timestamp(),
        "collected_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": {"ram_total_bytes": 64 * GIB, "pressure": "normal"},
        "attribution": {
            "external_interferers": {
                "items": interferers,
                "total_rss_bytes": sum(int(i.get("rss_bytes", 0)) for i in interferers),
                "total_cpu_pct": sum(float(i.get("cpu_pct", 0.0)) for i in interferers),
                "process_count": len(interferers),
            }
        },
    }


class TunerConfigOverlayTests(unittest.TestCase):
    """WI-02f44072 / D-b316daef: 3-layer runtime config overlay & Tier-3 redline stripping."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-tuner-cfg-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        (self.sr / "config").mkdir(parents=True)
        (self.sr / "workflow").mkdir(parents=True)

    def test_three_layer_merge_and_user_pin_precedence(self) -> None:
        # Tuner sets several valid Tier-1 keys.
        autopilot_config.tuner_overrides_path(self.sr).write_text(
            json.dumps({
                "schema": 1,
                "overrides": {
                    "weight_budget": 5,
                    "self_apply": {"max_parallel": 4},
                    "slots": {"background": {"min": 2, "max": 5}},
                    "admission": {
                        "cpu_step_down_pct": 80.0,
                        "cpu_pause_pct": 90.0,
                        "cpu_resume_pct": 70.0,
                    },
                },
            }),
            encoding="utf-8",
        )
        # Without user autopilot.json, tuner overrides apply over DEFAULTS.
        cfg_no_user = autopilot_config.load(self.sr)
        self.assertEqual(cfg_no_user["weight_budget"], 5)
        self.assertEqual(cfg_no_user["self_apply"]["max_parallel"], 4)
        self.assertEqual(cfg_no_user["slots"]["background"], {"mode": "auto", "min": 2, "max": 5})
        self.assertEqual(cfg_no_user["admission"]["cpu_step_down_pct"], 80.0)
        self.assertEqual(cfg_no_user["admission"]["cpu_pause_pct"], 90.0)
        self.assertEqual(cfg_no_user["admission"]["cpu_resume_pct"], 70.0)

        # User autopilot.json pins weight_budget and admission.cpu_step_down_pct -> user wins!
        autopilot_config.config_path(self.sr).write_text(
            json.dumps({
                "weight_budget": 3,
                "slots": {"background": {"mode": "auto", "max": 4}},
                "admission": {"cpu_step_down_pct": 72.0},
            }),
            encoding="utf-8",
        )
        cfg = autopilot_config.load(self.sr)
        self.assertEqual(cfg["weight_budget"], 3)
        self.assertEqual(cfg["self_apply"]["max_parallel"], 4)  # unpinned -> from tuner
        self.assertEqual(cfg["slots"]["background"], {"mode": "auto", "min": 2, "max": 4})  # min from tuner, max pinned
        self.assertEqual(cfg["admission"]["cpu_step_down_pct"], 72.0)  # pinned
        self.assertEqual(cfg["admission"]["cpu_pause_pct"], 90.0)  # unpinned -> from tuner

        pinned = autopilot_config.user_pinned_keys(self.sr)
        self.assertIn("weight_budget", pinned)
        self.assertIn("slots.background.max", pinned)
        self.assertNotIn("slots.background.min", pinned)
        self.assertIn("admission.cpu_step_down_pct", pinned)
        self.assertNotIn("self_apply.max_parallel", pinned)

        # Fixed integer slots.background in autopilot.json overrides tuner and pins both min & max.
        autopilot_config.config_path(self.sr).write_text(
            json.dumps({"slots": {"background": 2}}),
            encoding="utf-8",
        )
        cfg_fixed = autopilot_config.load(self.sr)
        self.assertEqual(cfg_fixed["slots"]["background"], 2)
        pinned_fixed = autopilot_config.user_pinned_keys(self.sr)
        self.assertIn("slots.background.min", pinned_fixed)
        self.assertIn("slots.background.max", pinned_fixed)

    def test_tier3_safety_redlines_stripped_and_envelopes_clamped(self) -> None:
        raw = {
            "schema": 1,
            "overrides": {
                # Tier-3 redlines (MUST be stripped)
                "enabled": True,
                "sandbox": True,
                "ceiling": "T3",
                "gates": {"review": "off"},
                "admission": {
                    "disk_free_min_gib": 1,
                    "disk_free_min_pct": 1,
                    "pause_on_pressure": "off",
                    "swap_growth_gib": 100,
                    "swap_used_max_gib": 100,
                    "thermal_pause_level": 9,
                    "thermal_resume_level": 9,
                    "boot_cooldown_sec": 0,
                    # Out-of-envelope Tier-1 values (MUST be clamped)
                    "cpu_step_down_pct": 99.0,
                    "cpu_pause_pct": 80.0,
                    "cpu_resume_pct": 95.0,
                },
                "weight_budget": 99,
                "self_apply": {"max_parallel": 0, "use_pueue": True},
                "slots": {"background": {"min": 3, "max": 2}},
            },
        }
        sanitized = autopilot_config.sanitize_tuner_overrides(raw)
        # Only Tier-1 allowlisted keys survive.
        self.assertNotIn("enabled", sanitized)
        self.assertNotIn("sandbox", sanitized)
        self.assertNotIn("ceiling", sanitized)
        self.assertNotIn("gates", sanitized)
        self.assertEqual(sanitized["weight_budget"], 6)  # clamped [2, 6]
        self.assertEqual(sanitized["self_apply"], {"max_parallel": 1})  # clamped [1, 4], use_pueue stripped
        self.assertEqual(sanitized["slots"]["background"], {"min": 2, "max": 2})  # min <= max enforced
        # cpu_pause_pct=80.0 -> cpu_step_down_pct clamped to 80.0 (<= pause), cpu_resume_pct clamped to 80.0
        self.assertEqual(
            sanitized["admission"],
            {"cpu_step_down_pct": 80.0, "cpu_pause_pct": 80.0, "cpu_resume_pct": 80.0},
        )

        # Bad types (bool, str, float for int, NaN) are rejected cleanly.
        bad = autopilot_config.sanitize_tuner_overrides({
            "weight_budget": True,
            "self_apply": {"max_parallel": 2.5},
            "admission": {"cpu_pause_pct": float("nan"), "cpu_resume_pct": "60"},
        })
        self.assertEqual(bad, {})

        # Verify load() preserves DEFAULTS for all Tier-3 safety rails even if written into file.
        autopilot_config.tuner_overrides_path(self.sr).write_text(json.dumps(raw), encoding="utf-8")
        cfg = autopilot_config.load(self.sr)
        self.assertEqual(cfg["enabled"], autopilot_config.DEFAULTS["enabled"])
        self.assertEqual(cfg["ceiling"], autopilot_config.DEFAULTS["ceiling"])
        self.assertEqual(cfg["admission"]["disk_free_min_gib"], autopilot_config.DEFAULTS["admission"]["disk_free_min_gib"])
        self.assertEqual(cfg["admission"]["pause_on_pressure"], autopilot_config.DEFAULTS["admission"]["pause_on_pressure"])
        self.assertEqual(cfg["admission"]["thermal_pause_level"], autopilot_config.DEFAULTS["admission"]["thermal_pause_level"])
        self.assertEqual(cfg["admission"]["boot_cooldown_sec"], autopilot_config.DEFAULTS["admission"]["boot_cooldown_sec"])

    def test_corrupt_and_symlink_tuner_overrides_ignored_cleanly(self) -> None:
        ov_path = autopilot_config.tuner_overrides_path(self.sr)
        # Corrupt JSON does not crash load().
        ov_path.write_text("{not-valid-json", encoding="utf-8")
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], autopilot_config.DEFAULTS["weight_budget"])

        # Symlinked tuner-overrides.json is refused and ignored cleanly.
        ov_path.unlink()
        target = self.tmp / "external.json"
        target.write_text(json.dumps({"schema": 1, "overrides": {"weight_budget": 6}}), encoding="utf-8")
        ov_path.symlink_to(target)
        self.assertEqual(autopilot_config.load_tuner_overrides(self.sr), {})
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], autopilot_config.DEFAULTS["weight_budget"])


class PluginDependencyResolutionTests(unittest.TestCase):
    """WI-02f44072 / D-b316daef: scheduling-tuner discovery & dependency resolution."""

    def test_loads_with_scheduling_and_macos_sysmon(self) -> None:
        layer = plugins.Layer(
            plugins.PROJECT,
            "project.json",
            {"enabled": ["scheduling-tuner", "scheduling", "macos-sysmon"]},
        )
        res = plugins.load([("adapters", REPO / "adapters")], [layer])
        self.assertEqual(res.problems, [])
        self.assertEqual(res.warnings, [])
        tuner = res.plugins["scheduling-tuner"]
        self.assertTrue(tuner.loaded, tuner.reasons)
        self.assertEqual(tuner.degraded_reasons, [])
        self.assertEqual(tuner.resolved_deps, {"port:scheduling": ["scheduling"], "port:sysmon": ["macos-sysmon"]})
        # Dependencies load strictly before scheduling-tuner.
        self.assertLess(res.load_order.index("scheduling"), res.load_order.index("scheduling-tuner"))
        self.assertLess(res.load_order.index("macos-sysmon"), res.load_order.index("scheduling-tuner"))
        self.assertIsInstance(res.provider("scheduling"), SchedulingProvider)
        self.assertIsInstance(res.provider("sysmon"), SysmonProvider)
        sched_tasks = dict(res.providers["scheduled_task"])
        self.assertIn("scheduling-tuner", sched_tasks)
        self.assertEqual(scheduled_task.validate_provider(sched_tasks["scheduling-tuner"]), [])

    def test_loads_degraded_without_sysmon_and_fails_without_scheduling(self) -> None:
        # Without sysmon: loads cleanly with degraded_reasons.
        layer_no_sysmon = plugins.Layer(
            plugins.PROJECT,
            "project.json",
            {"enabled": ["scheduling-tuner", "scheduling"]},
        )
        res = plugins.load([("adapters", REPO / "adapters")], [layer_no_sysmon])
        self.assertEqual(res.problems, [])
        tuner = res.plugins["scheduling-tuner"]
        self.assertTrue(tuner.loaded, tuner.reasons)
        self.assertTrue(any("sysmon" in r for r in tuner.degraded_reasons), tuner.degraded_reasons)
        self.assertIsNone(res.provider("sysmon"))
        self.assertIsNotNone(res.provider("scheduling"))

        # Without required scheduling port: fails statically with actionable message.
        layer_no_sched = plugins.Layer(
            plugins.PROJECT,
            "project.json",
            {"enabled": ["scheduling-tuner"]},
        )
        res_fail = plugins.load([("adapters", REPO / "adapters")], [layer_no_sched])
        self.assertFalse(res_fail.plugins["scheduling-tuner"].loaded)
        self.assertTrue(any("scheduling" in r for r in res_fail.plugins["scheduling-tuner"].reasons))


class SchedulingTunerClosedLoopTests(unittest.TestCase):
    """WI-02f44072 / D-b316daef / D-3c54d6d4: full closed-loop tuner behavior."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-tuner-loop-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sr = self.tmp / "state"
        (self.sr / "config").mkdir(parents=True)
        (self.sr / "workflow").mkdir(parents=True)
        self.t0 = dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=dt.timezone.utc)

        layer = plugins.Layer(
            plugins.PROJECT,
            "project.json",
            {"enabled": ["scheduling-tuner", "scheduling", "macos-sysmon"]},
        )
        self.res_full = plugins.load([("adapters", REPO / "adapters")], [layer])
        self.tuner = dict(self.res_full.providers["scheduled_task"])["scheduling-tuner"]

        layer_deg = plugins.Layer(
            plugins.PROJECT,
            "project.json",
            {"enabled": ["scheduling-tuner", "scheduling"]},
        )
        self.res_deg = plugins.load([("adapters", REPO / "adapters")], [layer_deg])
        self.tuner_deg = dict(self.res_deg.providers["scheduled_task"])["scheduling-tuner"]

    def _ctx(self, now: dt.datetime, *, with_sysmon: bool = True, pcfg: dict | None = None) -> SimpleNamespace:
        res = self.res_full if with_sysmon else self.res_deg
        return SimpleNamespace(
            state_root=self.sr,
            now=now,
            resolution=res,
            providers=res.providers,
            extra={
                "state_root": self.sr,
                "now": now,
                "resolution": res,
                "providers": res.providers,
                "plugin_configs": {"scheduling-tuner": pcfg or {}},
            },
        )

    def _seed_ticks(self, start: dt.datetime, count: int, step_min: int = 10, **kwargs) -> None:
        for i in range(count):
            rec = _make_sched_record(start + dt.timedelta(minutes=i * step_min), **kwargs)
            scheduling_history.append_record(self.sr, rec)

    def test_scale_up_canary_kept_and_cooldown_suppression(self) -> None:
        # 6 healthy ticks with queue demand + busy saturation -> scale_up weight_budget 3 -> 4.
        self._seed_ticks(
            self.t0 - dt.timedelta(minutes=60),
            6,
            waiting=2,
            running=1,
            effective=1,
            all_cpu_active_pct=45.0,
            thermal_pressure=0,
            compressed_gib=10.0,
        )
        spec = self.tuner.schedule_spec(self._ctx(self.t0))
        self.assertEqual(spec.task_id, "scheduling-tuner")
        self.assertEqual(spec.interval_s, 1800)
        self.assertFalse(spec.requires_runner)

        ctx0 = self._ctx(self.t0)
        cycle1 = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner)],
            ctx=ctx0,
            now=self.t0,
            force=True,
            auto_apply_tier1=True,
        )
        self.assertEqual(len(cycle1["auto_applied"]), 1)
        self.assertTrue(cycle1["auto_applied"][0]["ok"])
        self.assertEqual(cycle1["digest"]["total_pending"], 0)

        # Verify atomic 0600 tuner-overrides.json + runtime load() effect.
        ov_path = autopilot_config.tuner_overrides_path(self.sr)
        self.assertEqual(stat.S_IMODE(ov_path.stat().st_mode), 0o600)
        state = json.loads(ov_path.read_text(encoding="utf-8"))
        self.assertEqual(state["overrides"], {"weight_budget": 4})
        self.assertEqual(state["previous_overrides"], {})
        self.assertTrue(state["canary_pending"])
        self.assertEqual(state["last_action"], "scale_up")
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], 4)

        # Before canary window elapses (only 2 ticks, 20 min) -> no action yet.
        self._seed_ticks(self.t0 + dt.timedelta(minutes=10), 2, waiting=2, running=2, effective=2)
        t_early = self.t0 + dt.timedelta(minutes=25)
        self.assertEqual(self.tuner.scan(self._ctx(t_early)), [])

        # After 65 min with healthy post-canary ticks -> canary `kept`, still inside 120m cooldown!
        self._seed_ticks(self.t0 + dt.timedelta(minutes=30), 4, waiting=2, running=2, effective=2)
        t_canary = self.t0 + dt.timedelta(minutes=65)
        cycle2 = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner)],
            ctx=self._ctx(t_canary),
            now=t_canary,
            force=True,
            auto_apply_tier1=True,
        )
        self.assertEqual(len(cycle2["auto_applied"]), 1)
        state2 = json.loads(ov_path.read_text(encoding="utf-8"))
        self.assertFalse(state2["canary_pending"])
        self.assertEqual(state2["last_action"], "kept")
        self.assertEqual(state2["overrides"], {"weight_budget": 4})

        # Inside cooldown (t0 + 90m < t0 + 120m): no new scale_up even with continued demand.
        self.assertEqual(self.tuner.scan(self._ctx(self.t0 + dt.timedelta(minutes=90))), [])

        # History audit log recorded scale_up and kept.
        hist_path = self.sr / "workflow" / "tuner-history.jsonl"
        self.assertEqual(stat.S_IMODE(hist_path.stat().st_mode), 0o600)
        hist = [json.loads(line) for line in hist_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual([h["action"] for h in hist], ["scale_up", "kept"])
        self.assertFalse(hist[0]["degraded_no_sysmon"])

    def test_canary_automatic_rollback_doubles_cooldown(self) -> None:
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner)],
            ctx=self._ctx(self.t0),
            now=self.t0,
            force=True,
            auto_apply_tier1=True,
        )
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], 4)

        # Post-canary degradation: thermal_pressure == 2 across 2 of 6 ticks (33% > 10%) + swap growth.
        for i in range(6):
            rec = _make_sched_record(
                self.t0 + dt.timedelta(minutes=(i + 1) * 10),
                waiting=1,
                running=2,
                effective=2,
                thermal_pressure=2 if i >= 4 else 0,
                swap_gib=0.5 + (0.25 * i),  # +1.25 GiB growth >= 1.0 GiB
            )
            scheduling_history.append_record(self.sr, rec)

        t_check = self.t0 + dt.timedelta(minutes=65)
        cycle_rb = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner)],
            ctx=self._ctx(t_check),
            now=t_check,
            force=True,
            auto_apply_tier1=True,
        )
        self.assertEqual(len(cycle_rb["auto_applied"]), 1)
        self.assertTrue(cycle_rb["auto_applied"][0]["ok"])

        state = json.loads(autopilot_config.tuner_overrides_path(self.sr).read_text(encoding="utf-8"))
        self.assertEqual(state["overrides"], {})
        self.assertFalse(state["canary_pending"])
        self.assertEqual(state["last_action"], "rollback")
        # Cooldown doubled to 4h (240 min) from t_check.
        expected_cd = (t_check + dt.timedelta(minutes=240)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(state["cooldown_until"], expected_cd)
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], autopilot_config.DEFAULTS["weight_budget"])

        # Cooldown suppresses scale_up at +3h, allows after +4h.
        t_3h = t_check + dt.timedelta(hours=3)
        self._seed_ticks(t_3h - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        self.assertEqual(self.tuner.scan(self._ctx(t_3h)), [])

        hist = [
            json.loads(line)
            for line in (self.sr / "workflow" / "tuner-history.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual([h["action"] for h in hist], ["scale_up", "rollback"])

    def test_user_pin_skipped_and_degraded_without_sysmon(self) -> None:
        # User pins weight_budget -> tuner must skip it and step self_apply.max_parallel (3 -> 4).
        autopilot_config.config_path(self.sr).write_text(
            json.dumps({"weight_budget": 3}),
            encoding="utf-8",
        )
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=3, running=1, effective=1)
        cycle = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner_deg)],
            ctx=self._ctx(self.t0, with_sysmon=False),
            now=self.t0,
            force=True,
            auto_apply_tier1=True,
        )
        self.assertEqual(len(cycle["auto_applied"]), 1)
        cfg = autopilot_config.load(self.sr)
        self.assertEqual(cfg["weight_budget"], 3)  # pinned untouched
        self.assertEqual(cfg["self_apply"]["max_parallel"], 4)  # tuned!

        hist = [
            json.loads(line)
            for line in (self.sr / "workflow" / "tuner-history.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(hist), 1)
        self.assertTrue(hist[0]["degraded_no_sysmon"])
        self.assertEqual(hist[0]["actuator"], "self_apply.max_parallel")

    def test_scale_down_under_sustained_pressure_and_acute_thermal_overrides_cooldown(self) -> None:
        # Pre-seed an active cooldown + existing override weight_budget=5.
        autopilot_config.tuner_overrides_path(self.sr).write_text(
            json.dumps({
                "schema": 1,
                "overrides": {"weight_budget": 5},
                "previous_overrides": {"weight_budget": 4},
                "applied_at": (self.t0 - dt.timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cooldown_until": (self.t0 + dt.timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "canary_pending": False,
                "baseline_metrics": {},
                "last_action": "kept",
                "seq": 2,
            }),
            encoding="utf-8",
        )
        # Sustained CPU p90 >= 90% WITHOUT acute thermal -> suppressed by cooldown.
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, all_cpu_active_pct=93.0, thermal_pressure=0)
        self.assertEqual(self.tuner.scan(self._ctx(self.t0)), [])

        # Acute thermal_pressure >= 2 (share >= 15%) -> overrides cooldown and scales down 5 -> 4!
        t1 = self.t0 + dt.timedelta(minutes=5)
        for i in range(2):
            scheduling_history.append_record(
                self.sr,
                _make_sched_record(
                    self.t0 + dt.timedelta(minutes=1 + i),
                    all_cpu_active_pct=92.0,
                    thermal_pressure=2,
                ),
            )
        cycle = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner)],
            ctx=self._ctx(t1),
            now=t1,
            force=True,
            auto_apply_tier1=True,
        )
        self.assertEqual(len(cycle["auto_applied"]), 1)
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], 4)
        state = json.loads(autopilot_config.tuner_overrides_path(self.sr).read_text(encoding="utf-8"))
        self.assertEqual(state["last_action"], "scale_down")
        self.assertFalse(state["canary_pending"])

    def test_tier2_fseventsd_interferer_blocks_scale_up_and_routes_to_digest(self) -> None:
        # Healthy scheduling metrics with demand, EXCEPT fseventsd >= 4 GiB across 3 sysmon samples.
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        samples = [
            _make_sysmon_sample(
                self.t0 - dt.timedelta(minutes=30 - i * 10),
                [{"name": "fseventsd", "rss_bytes": int(4.5 * GIB), "cpu_pct": 120.0, "process_count": 1}],
            )
            for i in range(3)
        ]
        _write_sysmon_samples(self.sr, samples)

        cycle = scheduled_task.run_maintenance_cycle(
            self.sr,
            [("scheduling-tuner", self.tuner)],
            ctx=self._ctx(self.t0),
            now=self.t0,
            force=True,
            auto_apply_tier1=True,
        )
        # Scale-up is blocked by interferer, so no tier1_auto action ran.
        self.assertEqual(cycle["auto_applied"], [])
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], autopilot_config.DEFAULTS["weight_budget"])

        # Tier-2 review proposal is routed to maintenance digest and NEVER auto-applied.
        digest = scheduled_task.load_digest(self.sr)
        self.assertEqual(digest["total_pending"], 1)
        item = digest["items"][0]
        self.assertEqual(item["risk_tier"], "tier2_review")
        self.assertIn("fseventsd", item["title"])
        self.assertEqual(item["fingerprint"], "scheduling-tuner:interferer:fseventsd")

        # Calling apply() directly on a tier2_review proposal refuses.
        prop = scheduled_task.Proposal(
            fingerprint=item["fingerprint"],
            plugin_id="scheduling-tuner",
            title=item["title"],
            risk_tier="tier2_review",
        )
        res_apply = self.tuner.apply(self._ctx(self.t0), prop)
        self.assertFalse(res_apply.ok)

    def test_autopilot_maintenance_phase_runs_tuner_end_to_end(self) -> None:
        home = self.tmp / "home"
        codex = self.tmp / "codex"
        proj = self.tmp / "proj"
        for d in (home, codex, proj):
            d.mkdir(parents=True, exist_ok=True)
        proj_cfg = self.tmp / "project.json"
        proj_cfg.write_text(
            json.dumps({"plugins": {"enabled": ["scheduling-tuner", "scheduling", "macos-sysmon"]}}),
            encoding="utf-8",
        )
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        env_patch = {
            "HOME": str(home),
            "CODEX_HOME": str(codex),
            "LOOME_ADAPTERS_ROOT": str(REPO / "adapters"),
            "LOOME_PROJECT_CONFIG": str(proj_cfg),
        }
        old = {k: os.environ.get(k) for k in env_patch}
        os.environ.update(env_patch)
        try:
            store = RunStore(default_db_path(self.sr))
            out: dict = {}
            cfg = {**autopilot_config.DEFAULTS, "maintenance": {"enabled": True, "max_per_tick": 4}}
            autopilot_mod._maintenance_phase(
                self.sr, store, cfg, admission.Decision(True), None, self.t0, out, lambda: proj
            )
            maint = out["maintenance"]
            self.assertTrue(maint["enabled"])
            self.assertTrue(any(r["plugin_id"] == "scheduling-tuner" for r in maint["ran"]), maint)
            self.assertEqual(len(maint["auto_applied"]), 1)
            self.assertTrue(maint["auto_applied"][0]["ok"])
            self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], 4)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
