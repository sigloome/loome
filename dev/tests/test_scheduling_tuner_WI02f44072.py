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

    def test_fallback_weight_budget_uses_effective_bg_limit_not_max(self) -> None:
        # Auto background slots with min=1, max=6, effective=1, self_apply.max_parallel=3, weight_budget unset.
        autopilot_config.config_path(self.sr).write_text(
            json.dumps({
                "slots": {"background": {"mode": "auto", "min": 1, "max": 6}},
                "self_apply": {"max_parallel": 3},
            }),
            encoding="utf-8",
        )
        # Scale-down under sustained thermal pressure must lower live budget 3 -> 2 (not raise to 5).
        self._seed_ticks(
            self.t0 - dt.timedelta(minutes=60),
            6,
            waiting=1,
            running=1,
            effective=1,
            thermal_pressure=2,
            all_cpu_active_pct=92.0,
        )
        findings_down = self.tuner.scan(self._ctx(self.t0))
        self.assertEqual(len(findings_down), 1)
        self.assertEqual(findings_down[0].kind, "scale_down")
        self.assertEqual(findings_down[0].evidence["actuator"], "weight_budget")
        self.assertEqual(findings_down[0].evidence["before"], 3)
        self.assertEqual(findings_down[0].evidence["after"], 2)

        # Fresh state root for scale-up: must step weight_budget 3 -> 4 (not treat max=6 as ceiling).
        sr2 = self.tmp / "state_up"
        (sr2 / "config").mkdir(parents=True)
        (sr2 / "workflow").mkdir(parents=True)
        autopilot_config.config_path(sr2).write_text(
            json.dumps({
                "slots": {"background": {"mode": "auto", "min": 1, "max": 6}},
                "self_apply": {"max_parallel": 3},
            }),
            encoding="utf-8",
        )
        for i in range(6):
            scheduling_history.append_record(
                sr2,
                _make_sched_record(
                    self.t0 - dt.timedelta(minutes=60 - i * 10),
                    waiting=2,
                    running=1,
                    effective=1,
                    thermal_pressure=0,
                    all_cpu_active_pct=45.0,
                ),
            )
        ctx_up = SimpleNamespace(
            state_root=sr2,
            now=self.t0,
            resolution=self.res_full,
            providers=self.res_full.providers,
            extra={
                "state_root": sr2,
                "now": self.t0,
                "resolution": self.res_full,
                "providers": self.res_full.providers,
                "plugin_configs": {"scheduling-tuner": {}},
            },
        )
        findings_up = self.tuner.scan(ctx_up)
        self.assertEqual(len(findings_up), 1)
        self.assertEqual(findings_up[0].kind, "scale_up")
        self.assertEqual(findings_up[0].evidence["actuator"], "weight_budget")
        self.assertEqual(findings_up[0].evidence["before"], 3)
        self.assertEqual(findings_up[0].evidence["after"], 4)

    def test_canary_waits_for_canary_min_and_allows_early_acute_rollback(self) -> None:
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

        # 6 healthy ticks within +6 min must NOT close the canary before canary_min (60m).
        for i in range(6):
            scheduling_history.append_record(
                self.sr,
                _make_sched_record(
                    self.t0 + dt.timedelta(minutes=1 + i),
                    waiting=1,
                    running=2,
                    effective=2,
                    thermal_pressure=0,
                    all_cpu_active_pct=45.0,
                ),
            )
        t_6m = self.t0 + dt.timedelta(minutes=6, seconds=30)
        self.assertEqual(self.tuner.scan(self._ctx(t_6m)), [])

        # Once elapsed_min >= canary_min with >= min_samples healthy ticks, canary closes as kept.
        t_65m = self.t0 + dt.timedelta(minutes=65)
        kept_findings = self.tuner.scan(self._ctx(t_65m))
        self.assertEqual(len(kept_findings), 1)
        self.assertEqual(kept_findings[0].kind, "canary_kept")

        # Acute degradation before canary_min triggers immediate early canary_rollback.
        sr_acute = self.tmp / "state_acute"
        (sr_acute / "config").mkdir(parents=True)
        (sr_acute / "workflow").mkdir(parents=True)
        for i in range(6):
            scheduling_history.append_record(
                sr_acute,
                _make_sched_record(self.t0 - dt.timedelta(minutes=60 - i * 10), waiting=2, running=1, effective=1),
            )

        def _ctx_acute(ts: dt.datetime) -> SimpleNamespace:
            return SimpleNamespace(
                state_root=sr_acute,
                now=ts,
                resolution=self.res_full,
                providers=self.res_full.providers,
                extra={
                    "state_root": sr_acute,
                    "now": ts,
                    "resolution": self.res_full,
                    "providers": self.res_full.providers,
                    "plugin_configs": {"scheduling-tuner": {}},
                },
            )

        scheduled_task.run_maintenance_cycle(
            sr_acute,
            [("scheduling-tuner", self.tuner)],
            ctx=_ctx_acute(self.t0),
            now=self.t0,
            force=True,
            auto_apply_tier1=True,
        )
        # Single paused tick at +10 min (well before canary_min=60m) triggers early rollback.
        scheduling_history.append_record(
            sr_acute,
            _make_sched_record(self.t0 + dt.timedelta(minutes=10), admit=False, level="paused"),
        )
        t_12m = self.t0 + dt.timedelta(minutes=12)
        rb_findings = self.tuner.scan(_ctx_acute(t_12m))
        self.assertEqual(len(rb_findings), 1)
        self.assertEqual(rb_findings[0].kind, "canary_rollback")

    def test_transient_apply_failure_and_state_reset_retry_without_wedging(self) -> None:
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)

        class _FlakyWrapper:
            def __init__(self, inner):
                self.inner = inner
                self.fail_mode: str | None = None

            def schedule_spec(self, ctx):
                return self.inner.schedule_spec(ctx)

            def scan(self, ctx):
                return self.inner.scan(ctx)

            def build_deferred_task(self, ctx, findings):
                return self.inner.build_deferred_task(ctx, findings)

            def collect_proposals(self, ctx, findings, runner_result=None):
                return self.inner.collect_proposals(ctx, findings, runner_result=runner_result)

            def apply(self, ctx, proposal):
                if self.fail_mode == "return_false":
                    self.fail_mode = None
                    return scheduled_task.ApplyResult(ok=False, errors=["transient_io"])
                if self.fail_mode == "raise":
                    self.fail_mode = None
                    raise OSError("transient disk lock")
                return self.inner.apply(ctx, proposal)

        flaky = _FlakyWrapper(self.tuner)

        # 1) Scale-up fails transiently twice from fresh state, then succeeds reusing the exact same proposal ID.
        flaky.fail_mode = "return_false"
        c1 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", flaky)], ctx=self._ctx(self.t0),
            now=self.t0, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(c1["auto_applied"]), 1)
        self.assertFalse(c1["auto_applied"][0]["ok"])
        prop_id_1 = c1["auto_applied"][0]["proposal_id"]

        flaky.fail_mode = "raise"
        t_retry = self.t0 + dt.timedelta(minutes=2)
        c1b = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", flaky)], ctx=self._ctx(t_retry),
            now=t_retry, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(c1b["auto_applied"]), 1)
        self.assertFalse(c1b["auto_applied"][0]["ok"])
        self.assertEqual(c1b["auto_applied"][0]["proposal_id"], prop_id_1)

        t1 = self.t0 + dt.timedelta(minutes=5)
        c2 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", flaky)], ctx=self._ctx(t1),
            now=t1, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(c2["auto_applied"]), 1)
        self.assertTrue(c2["auto_applied"][0]["ok"])
        self.assertEqual(c2["auto_applied"][0]["proposal_id"], prop_id_1)
        proposals_after_retry = json.loads(
            (self.sr / "maintenance" / "proposals.json").read_text(encoding="utf-8")
        )
        self.assertEqual(list(proposals_after_retry.keys()), [prop_id_1])
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], 4)

        # 2) Canary rollback fails transiently (raises), then succeeds on next cycle reusing same ID.
        scheduling_history.append_record(
            self.sr,
            _make_sched_record(t1 + dt.timedelta(minutes=10), admit=False, level="paused"),
        )
        flaky.fail_mode = "raise"
        t2 = t1 + dt.timedelta(minutes=12)
        c3 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", flaky)], ctx=self._ctx(t2),
            now=t2, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(c3["auto_applied"]), 1)
        self.assertFalse(c3["auto_applied"][0]["ok"])
        rb_id = c3["auto_applied"][0]["proposal_id"]

        t3 = t2 + dt.timedelta(minutes=2)
        c4 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", flaky)], ctx=self._ctx(t3),
            now=t3, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(c4["auto_applied"]), 1)
        self.assertTrue(c4["auto_applied"][0]["ok"])
        self.assertEqual(c4["auto_applied"][0]["proposal_id"], rb_id)
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], autopilot_config.DEFAULTS["weight_budget"])

        # 3) Resetting tuner-overrides.json derives a deterministic nonce from tuner-history.jsonl
        # distinct from prior applied fingerprints, allowing fresh tuning without colliding.
        autopilot_config.tuner_overrides_path(self.sr).unlink()
        t4 = t3 + dt.timedelta(hours=5)
        self._seed_ticks(t4 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        f_reset_1 = self.tuner.scan(self._ctx(t4))
        f_reset_2 = self.tuner.scan(self._ctx(t4 + dt.timedelta(minutes=10)))
        self.assertEqual(len(f_reset_1), 1)
        self.assertEqual(f_reset_1[0].fingerprint, f_reset_2[0].fingerprint)
        self.assertIn(":h2-", f_reset_1[0].fingerprint)
        c5 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", flaky)], ctx=self._ctx(t4),
            now=t4, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(c5["auto_applied"]), 1)
        self.assertTrue(c5["auto_applied"][0]["ok"])
        self.assertNotEqual(c5["auto_applied"][0]["proposal_id"], prop_id_1)
        self.assertEqual(autopilot_config.load(self.sr)["weight_budget"], 4)

    def test_sysmon_error_bottleneck_tier2_symlink_refusal_and_clock_skew(self) -> None:
        # 1) sysmon.load_history() raising degrades gracefully with degraded_no_sysmon=True.
        class _BrokenSysmon:
            def load_history(self, *_args, **_kwargs):
                raise RuntimeError("sysmon read failed")

        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        ctx_broken_sysmon = SimpleNamespace(
            state_root=self.sr,
            now=self.t0,
            extra={
                "state_root": self.sr,
                "now": self.t0,
                "scheduling_provider": self.res_full.provider("scheduling"),
                "sysmon_provider": _BrokenSysmon(),
                "plugin_configs": {"scheduling-tuner": {}},
            },
        )
        f_deg = self.tuner.scan(ctx_broken_sysmon)
        self.assertEqual(len(f_deg), 1)
        self.assertTrue(f_deg[0].evidence["degraded_no_sysmon"])

        # 2) Persistent bottleneck Tier-2 proposal when all Tier-1 actuators are pinned and queue backs up.
        sr_bn = self.tmp / "state_bottleneck"
        (sr_bn / "config").mkdir(parents=True)
        (sr_bn / "workflow").mkdir(parents=True)
        autopilot_config.config_path(sr_bn).write_text(
            json.dumps({
                "weight_budget": 3,
                "self_apply": {"max_parallel": 3},
                "slots": {"background": 2},
                "admission": {"cpu_step_down_pct": 75.0},
            }),
            encoding="utf-8",
        )
        for i in range(6):
            scheduling_history.append_record(
                sr_bn,
                _make_sched_record(
                    self.t0 - dt.timedelta(minutes=60 - i * 10),
                    waiting=3,
                    running=2,
                    effective=2,
                    skipped=2,
                ),
            )
        ctx_bn = SimpleNamespace(
            state_root=sr_bn,
            now=self.t0,
            resolution=self.res_deg,
            providers=self.res_deg.providers,
            extra={
                "state_root": sr_bn,
                "now": self.t0,
                "resolution": self.res_deg,
                "providers": self.res_deg.providers,
                "plugin_configs": {"scheduling-tuner": {}},
            },
        )
        cycle_bn = scheduled_task.run_maintenance_cycle(
            sr_bn, [("scheduling-tuner", self.tuner_deg)], ctx=ctx_bn,
            now=self.t0, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(cycle_bn["auto_applied"], [])
        digest_bn = scheduled_task.load_digest(sr_bn)
        self.assertEqual(digest_bn["total_pending"], 1)
        self.assertEqual(digest_bn["items"][0]["risk_tier"], "tier2_review")
        self.assertEqual(digest_bn["items"][0]["fingerprint"], "scheduling-tuner:bottleneck:tier1_saturated")

        # 3) Corrupt baseline_metrics.mem_warning_share and backward clock skew do not crash or wedge.
        autopilot_config.tuner_overrides_path(self.sr).write_text(
            json.dumps({
                "schema": 1,
                "overrides": {"weight_budget": 4},
                "previous_overrides": {},
                "applied_at": (self.t0 + dt.timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cooldown_until": (self.t0 + dt.timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "canary_pending": True,
                "baseline_metrics": {"mem_warning_share": "corrupt"},
                "last_action": "scale_up",
                "seq": 1,
            }),
            encoding="utf-8",
        )
        skew_findings = self.tuner.scan(self._ctx(self.t0))
        self.assertEqual(len(skew_findings), 1)
        self.assertEqual(skew_findings[0].kind, "canary_kept")

        # 4) Symlinked tuner-overrides.json is refused by apply() and load_tuner_state().
        sr_sym = self.tmp / "state_sym"
        (sr_sym / "workflow").mkdir(parents=True)
        ext = self.tmp / "outside.json"
        ext.write_text("{}", encoding="utf-8")
        autopilot_config.tuner_overrides_path(sr_sym).symlink_to(ext)
        prop = scheduled_task.Proposal(
            fingerprint="scheduling-tuner:scale_up:weight_budget:3->4:1",
            plugin_id="scheduling-tuner",
            title="Scale up weight_budget",
            risk_tier="tier1_auto",
            payload={"action": "scale_up", "actuator": "weight_budget", "new_overrides": {"weight_budget": 4}},
        )
        ctx_sym = SimpleNamespace(state_root=sr_sym, now=self.t0, extra={"state_root": sr_sym, "now": self.t0})
        res_sym = self.tuner.apply(ctx_sym, prop)
        self.assertFalse(res_sym.ok)
        self.assertTrue(res_sym.errors)

    def test_deterministic_tier1_auto_proposal_is_idempotent_once_applied(self) -> None:
        class _StaticTier1Plugin:
            def __init__(self) -> None:
                self.apply_calls = 0
                self.fail_next = False

            def schedule_spec(self, ctx):
                return scheduled_task.ScheduleSpec(task_id="static-t1", interval_s=600)

            def scan(self, ctx):
                return [scheduled_task.ScanFinding("static-t1:fp-1", "static-t1", "Static action", auto_fixable=True)]

            def build_deferred_task(self, ctx, findings):
                return None

            def collect_proposals(self, ctx, findings, runner_result=None):
                return [scheduled_task.Proposal("static-t1:fp-1", "static-t1", "Static action", risk_tier="tier1_auto")]

            def apply(self, ctx, proposal):
                self.apply_calls += 1
                if self.fail_next:
                    self.fail_next = False
                    return scheduled_task.ApplyResult(ok=False, errors=["temporary"])
                return scheduled_task.ApplyResult(ok=True, applied=[proposal.resolved_id()])

        plug = _StaticTier1Plugin()
        plug.fail_next = True

        # First cycle fails transiently -> status="failed".
        c1 = scheduled_task.run_maintenance_cycle(
            self.sr, [("static-t1", plug)], now=self.t0, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(plug.apply_calls, 1)
        self.assertFalse(c1["auto_applied"][0]["ok"])
        pid = c1["auto_applied"][0]["proposal_id"]

        # Second cycle retries failed proposal reusing the same ID -> status="applied".
        t1 = self.t0 + dt.timedelta(minutes=30)
        c2 = scheduled_task.run_maintenance_cycle(
            self.sr, [("static-t1", plug)], now=t1, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(plug.apply_calls, 2)
        self.assertTrue(c2["auto_applied"][0]["ok"])
        self.assertEqual(c2["auto_applied"][0]["proposal_id"], pid)

        # Third cycle at a later timestamp does NOT re-apply an already-applied proposal.
        t2 = self.t0 + dt.timedelta(hours=2)
        c3 = scheduled_task.run_maintenance_cycle(
            self.sr, [("static-t1", plug)], now=t2, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(plug.apply_calls, 2)
        self.assertEqual(c3["auto_applied"], [])

    def test_subsecond_apply_timestamp_excludes_same_tick_from_canary_post_records(self) -> None:
        # Non-zero microsecond timestamp matching real wall-clock ticks.
        t_sub = dt.datetime(2026, 12, 30, 12, 0, 0, 750_000, tzinfo=dt.timezone.utc)
        self._seed_ticks(t_sub - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)

        # Apply scale_up at t_sub (persists exact applied_ts_ms).
        cycle = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", self.tuner)], ctx=self._ctx(t_sub),
            now=t_sub, force=True, auto_apply_tier1=True,
        )
        self.assertEqual(len(cycle["auto_applied"]), 1)
        state = json.loads(autopilot_config.tuner_overrides_path(self.sr).read_text(encoding="utf-8"))
        self.assertEqual(state["applied_ts_ms"], int(round(t_sub.timestamp() * 1000.0)))

        # Record a paused tick at the exact same sub-second timestamp t_sub (pre-override same-tick record).
        scheduling_history.append_record(
            self.sr,
            _make_sched_record(t_sub, admit=False, level="paused"),
        )
        # Must NOT be included in canary post_records (no spurious rollback).
        t_after_1m = t_sub + dt.timedelta(minutes=1)
        self.assertEqual(self.tuner.scan(self._ctx(t_after_1m)), [])

        # Legacy state without applied_ts_ms (only second-precision applied_at) also excludes same-second tick.
        state_legacy = {k: v for k, v in state.items() if k != "applied_ts_ms"}
        autopilot_config.tuner_overrides_path(self.sr).write_text(json.dumps(state_legacy), encoding="utf-8")
        self.assertEqual(self.tuner.scan(self._ctx(t_after_1m)), [])

        # Restore applied_ts_ms and record a genuine post-override paused tick -> triggers early rollback.
        autopilot_config.tuner_overrides_path(self.sr).write_text(json.dumps(state), encoding="utf-8")
        scheduling_history.append_record(
            self.sr,
            _make_sched_record(t_sub + dt.timedelta(seconds=2), admit=False, level="paused"),
        )
        rb_findings = self.tuner.scan(self._ctx(t_after_1m))
        self.assertEqual(len(rb_findings), 1)
        self.assertEqual(rb_findings[0].kind, "canary_rollback")

    def test_config_validation_auto_apply_tier1_disabled_null_bg_and_corrupt_canary_state(self) -> None:
        # 1) autopilot_config.load() rejects non-bool maintenance.auto_apply_tier1.
        cfg_path = autopilot_config.config_path(self.sr)
        for bad in ("true", 1, None, []):
            cfg_path.write_text(json.dumps({"maintenance": {"auto_apply_tier1": bad}}), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError, msg=repr(bad)):
                autopilot_config.load(self.sr)
        cfg_path.unlink()

        # 2) auto_apply_tier1=False queues tier1_auto proposals as pending in digest without calling apply().
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        cycle_off = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", self.tuner)], ctx=self._ctx(self.t0),
            now=self.t0, force=True, auto_apply_tier1=False,
        )
        self.assertEqual(cycle_off["auto_applied"], [])
        self.assertFalse(autopilot_config.tuner_overrides_path(self.sr).exists())
        digest = scheduled_task.load_digest(self.sr)
        self.assertEqual(digest["total_pending"], 1)
        self.assertEqual(digest["items"][0]["risk_tier"], "tier1_auto")

        # 3) slots.background: null does not crash scan().
        cfg_path.write_text(json.dumps({"slots": {"background": None}}), encoding="utf-8")
        findings_null_bg = self.tuner.scan(self._ctx(self.t0))
        self.assertEqual(len(findings_null_bg), 1)
        self.assertEqual(findings_null_bg[0].kind, "scale_up")
        cfg_path.unlink()

        # 4) Corrupt canary_pending=True with missing/unparseable applied_at clears canary_pending to False.
        for bad_applied in (None, "not-a-timestamp"):
            autopilot_config.tuner_overrides_path(self.sr).write_text(
                json.dumps({
                    "schema": 1,
                    "overrides": {"weight_budget": 4},
                    "previous_overrides": {},
                    "applied_at": bad_applied,
                    "canary_pending": True,
                    "seq": 1,
                }),
                encoding="utf-8",
            )
            # scan() is not wedged in canary mode and can evaluate normal window actions.
            findings_unwedged = self.tuner.scan(self._ctx(self.t0))
            self.assertEqual(len(findings_unwedged), 1)
            self.assertEqual(findings_unwedged[0].kind, "scale_up")

    def test_fresh_state_multi_cycle_dedup_and_reject_suppression_when_auto_apply_disabled(self) -> None:
        self._seed_ticks(self.t0 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)

        # Cycle 1 at t0 under auto_apply_tier1=False queues one pending proposal.
        c1 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", self.tuner)], ctx=self._ctx(self.t0),
            now=self.t0, force=True, auto_apply_tier1=False,
        )
        self.assertEqual(c1["auto_applied"], [])
        d1 = scheduled_task.load_digest(self.sr)
        self.assertEqual(d1["total_pending"], 1)
        prop_id = d1["items"][0]["id"]
        prop_fp = d1["items"][0]["fingerprint"]

        # Cycle 2 at a later timestamp produces the exact same MT-* ID with 1 entry in proposals.json & digest.json.
        t1 = self.t0 + dt.timedelta(minutes=35)
        self._seed_ticks(t1 - dt.timedelta(minutes=20), 2, waiting=2, running=1, effective=1)
        scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", self.tuner)], ctx=self._ctx(t1),
            now=t1, force=True, auto_apply_tier1=False,
        )
        d2 = scheduled_task.load_digest(self.sr)
        self.assertEqual(d2["total_pending"], 1)
        self.assertEqual(d2["items"][0]["id"], prop_id)
        self.assertEqual(d2["items"][0]["fingerprint"], prop_fp)
        proposals_map = json.loads((self.sr / "maintenance" / "proposals.json").read_text(encoding="utf-8"))
        self.assertEqual(list(proposals_map.keys()), [prop_id])

        # Rejecting the proposal suppresses the fingerprint for 30 days on subsequent scans at later timestamps.
        scheduled_task.reject_proposal(self.sr, prop_id, by="owner", reason="keep current budget", now=t1)
        t2 = t1 + dt.timedelta(days=5)
        self._seed_ticks(t2 - dt.timedelta(minutes=60), 6, waiting=2, running=1, effective=1)
        c3 = scheduled_task.run_maintenance_cycle(
            self.sr, [("scheduling-tuner", self.tuner)], ctx=self._ctx(t2),
            now=t2, force=True, auto_apply_tier1=False,
        )
        self.assertGreaterEqual(c3["suppressed_filtered"], 1)
        self.assertEqual(scheduled_task.load_digest(self.sr)["total_pending"], 0)


if __name__ == "__main__":
    unittest.main()
