"""Tests for autopilot scheduling history persistence, rotation, and CLI summary (WI-25e4f235)."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
from core.workflow import scheduling_history, slot_sizing  # noqa: E402

GIB = 1024 ** 3
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"


class _StubReader:
    def __init__(self, pressure: str = "normal", load_1m: float = 2.0, cpu_count: int = 8,
                 swap_used: int = 0, compressed: int = 0, ram: int = 64 * GIB):
        self.pressure = pressure
        self.load_1m = load_1m
        self.cpu_count = cpu_count
        self.swap_used = swap_used
        self.compressed = compressed
        self.ram = ram

    def read(self):
        return {
            "disk_free": 200 * GIB,
            "disk_total": 500 * GIB,
            "compressed": self.compressed,
            "ram": self.ram,
            "swap_used": self.swap_used,
            "pressure": self.pressure,
            "load_1m": self.load_1m,
            "cpu_count": self.cpu_count,
            "uptime_s": 3600.0,
        }

    def boot_time(self):
        return "boot-1"


class SchedulingHistoryUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.sr = self.tmp / "state"
        self.sr.mkdir()

    def test_build_record_and_neutrality(self):
        now = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        rec = scheduling_history.build_record(
            now=now,
            readings={
                "load_1m": 4.0,
                "cpu_count": 8,
                "cpu_pct": 88.5,
                "all_cpu_active_pct": 86.25,
                "p_core_pct": 95.0,
                "top_tier_active_pct": 95.0,
                "e_core_pct": 82.0,
                "throttle_ratio": 0.625,
                "thermal_pressure": 2,
                "thermal_pressure_label": "heavy",
                "soc_temp_c": 83.2,
                "package_watts": 47.5,
                "ram": 64 * GIB,
                "swap_used": 1 * GIB,
                "compressed": 2 * GIB,
                "pressure": "normal",
                "disk_free": 100 * GIB,
                "disk_total": 500 * GIB,
                "uptime_s": 1234.56,
            },
            admission_enabled=True,
            admit=True,
            reasons=[],
            early_pressure=["compressed memory 2.0 GiB is at 75% of its limit"],
            level="throttled",
            throttle_reasons=["thermal pressure is heavy (level 2 >= throttle level 2)"],
            throttle_severity="heavy",
            slot_sizing_info={
                "background": {
                    "mode": "auto",
                    "effective": 3,
                    "bound": "feedback",
                    "layers": {"max": 6, "device": 8, "feedback": 3, "quota": 4},
                    "healthy": 0,
                    "level_before": 2,
                    "level_after": 3,
                    "event": "grow",
                    "running": 2,
                    "waiting": 2,
                }
            },
            started=1,
            skipped=0,
            quota_cap=4,
        )
        self.assertEqual(rec["schema"], 1)
        self.assertEqual(rec["timestamp"], "2026-12-24T00:00:00Z")
        self.assertEqual(rec["ts_ms"], int(now.timestamp() * 1000))
        self.assertEqual(rec["source"], "autopilot_tick")
        self.assertEqual(rec["host"]["load_per_core"], 0.5)
        self.assertEqual(rec["host"]["cpu_pct"], 88.5)
        self.assertEqual(rec["host"]["all_cpu_active_pct"], 86.25)
        self.assertEqual(rec["host"]["p_core_pct"], 95.0)
        self.assertEqual(rec["host"]["top_tier_active_pct"], 95.0)
        self.assertEqual(rec["host"]["e_core_pct"], 82.0)
        self.assertEqual(rec["host"]["throttle_ratio"], 0.625)
        self.assertEqual(rec["host"]["thermal_pressure"], 2)
        self.assertEqual(rec["host"]["thermal_pressure_label"], "heavy")
        self.assertEqual(rec["host"]["soc_temp_c"], 83.2)
        self.assertEqual(rec["host"]["package_watts"], 47.5)
        self.assertEqual(rec["admission"]["level"], "throttled")
        self.assertEqual(rec["admission"]["throttle_severity"], "heavy")
        self.assertEqual(rec["admission"]["throttle_reasons"], ["thermal pressure is heavy (level 2 >= throttle level 2)"])
        self.assertEqual(rec["host"]["uptime_s"], 1234.6)
        self.assertEqual(rec["slot_sizing"]["background"]["event"], "grow")
        self.assertEqual(rec["slot_sizing"]["background"]["level_before"], 2)
        self.assertEqual(rec["slot_sizing"]["background"]["level_after"], 3)
        self.assertEqual(rec["demand"], {
            "running": 2,
            "waiting": 2,
            "started": 1,
            "skipped": 0,
            "by_kind": {"background": {"running": 2, "waiting": 2}},
        })
        self.assertEqual(rec["quota_cap"], 4)

        text = (REPO / "core" / "workflow" / "scheduling_history.py").read_text(encoding="utf-8").lower()
        for word in ("macos", "darwin", "dingtalk", "claude", "delivery-workflow"):
            self.assertNotIn(word, text)

    def test_append_mode_0600_and_rotation(self):
        base = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        # Old record outside retention_days=2
        old = scheduling_history.build_record(now=base - dt.timedelta(days=5), admit=True)
        scheduling_history.append_record(self.sr, old, retention_days=2, max_records=3)

        path = scheduling_history.history_path(self.sr)
        mode = stat.S_IMODE(path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        # Append 4 recent records; max_records=3 should keep only the newest 3 and drop the 5-day-old record
        for i in range(4):
            rec = scheduling_history.build_record(now=base + dt.timedelta(minutes=i), admit=(i % 2 == 0))
            scheduling_history.append_record(self.sr, rec, retention_days=2, max_records=3)

        rows = scheduling_history.load_records(self.sr)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["timestamp"], "2026-12-24T00:01:00Z")
        self.assertEqual(rows[-1]["timestamp"], "2026-12-24T00:03:00Z")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_retention_days_evicts_independently_of_max_records(self):
        base = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        # Keep max_records well above total count so only retention_days=2 can evict old records.
        for ts in (
            base - dt.timedelta(days=3),
            base - dt.timedelta(days=2, seconds=1),
            base - dt.timedelta(days=2) + dt.timedelta(seconds=1),
        ):
            rec = scheduling_history.build_record(now=ts, admit=True)
            scheduling_history.append_record(self.sr, rec, retention_days=2, max_records=100)

        newest = scheduling_history.build_record(now=base, admit=True)
        scheduling_history.append_record(self.sr, newest, retention_days=2, max_records=100)

        rows = scheduling_history.load_records(self.sr)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["timestamp"] for r in rows], [
            "2026-12-22T00:00:01Z",
            "2026-12-24T00:00:00Z",
        ])

    def test_append_rotation_read_oserror_propagates_without_wiping(self):
        base = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        for i in range(2):
            rec = scheduling_history.build_record(now=base + dt.timedelta(minutes=i), admit=True)
            scheduling_history.append_record(self.sr, rec, retention_days=7, max_records=10)

        path = scheduling_history.history_path(self.sr)
        before = path.read_bytes()
        real_read_bytes = Path.read_bytes

        def failing_read_bytes(p: Path) -> bytes:
            if p == path:
                raise OSError("simulated read error")
            return real_read_bytes(p)

        rec3 = scheduling_history.build_record(now=base + dt.timedelta(minutes=2), admit=False)
        with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=failing_read_bytes):
            with self.assertRaises(OSError):
                scheduling_history.append_record(self.sr, rec3, retention_days=7, max_records=2)

        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(scheduling_history.load_records(self.sr)), 2)

    def test_window_filters_future_and_uses_minmax_time_range(self):
        base = dt.datetime(2026, 12, 24, 1, 0, 0, tzinfo=dt.timezone.utc)
        # Intentionally append out-of-order entries plus one future entry beyond `base`.
        for delta_min in (-10, -40, -25, 5):
            rec = scheduling_history.build_record(now=base + dt.timedelta(minutes=delta_min), admit=True)
            scheduling_history.append_record(self.sr, rec, retention_days=7, max_records=100)

        rows = scheduling_history.load_records(self.sr, window_min=60, now=base)
        self.assertEqual(len(rows), 3)
        self.assertNotIn("2026-12-24T01:05:00Z", [r["timestamp"] for r in rows])

        summary = scheduling_history.summarize(self.sr, window_min=60, now=base)
        self.assertEqual(summary["total_ticks"], 3)
        self.assertEqual(summary["time_range"], {
            "first": "2026-12-24T00:20:00Z",
            "last": "2026-12-24T00:50:00Z",
        })

    def test_append_recovers_from_truncated_tail(self):
        path = scheduling_history.history_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        base = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        good = scheduling_history.build_record(now=base, admit=True)
        path.write_text(json.dumps(good) + "\n{broken", encoding="utf-8")

        rec2 = scheduling_history.build_record(now=base + dt.timedelta(minutes=1), admit=False, reasons=["test"])
        scheduling_history.append_record(self.sr, rec2, retention_days=7, max_records=100)
        rows = scheduling_history.load_records(self.sr)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["admission"]["admit"], False)

    def test_refuses_symlinks(self):
        target = self.tmp / "real.jsonl"
        target.write_text("", encoding="utf-8")
        path = scheduling_history.history_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        rec = scheduling_history.build_record(admit=True)
        with self.assertRaises(OSError):
            scheduling_history.append_record(self.sr, rec)
        self.assertEqual(scheduling_history.load_records(self.sr), [])

        path.unlink()
        lock = path.with_name(f".{path.name}.lock")
        lock.symlink_to(target)
        with self.assertRaises(OSError):
            scheduling_history.append_record(self.sr, rec)

    def test_summarize_and_export(self):
        base = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        specs = [
            (base - dt.timedelta(minutes=120), True, [], [], "hold", 2, 2, "feedback", 1, 0, 4),  # outside 60m window
            (base - dt.timedelta(minutes=40), True, [], [], "hold", 2, 2, "feedback", 1, 0, 4),
            (base - dt.timedelta(minutes=30), True, [], [], "grow", 2, 3, "feedback", 1, 0, 5),
            (base - dt.timedelta(minutes=20), False, ["1m load average 9.00 is at or above 6.80"], ["swap grew 2.0 GiB"], "halve", 3, 1, "min", 0, 1, None),
            (base - dt.timedelta(minutes=10), False, ["1m load average 9.00 is at or above 6.80"], [], "hold", 1, 1, "feedback", 0, 1, None),
        ]
        for ts, admit, reasons, ep, ev, lb, la, bound, started, skipped, qcap in specs:
            rec = scheduling_history.build_record(
                now=ts,
                readings={"load_1m": 4.0 if admit else 9.0, "cpu_count": 8, "swap_used": 1 * GIB, "compressed": 2 * GIB, "pressure": "normal" if admit else "warning"},
                admit=admit,
                reasons=reasons,
                early_pressure=ep,
                slot_sizing_info={
                    "background": {
                        "mode": "auto",
                        "effective": la,
                        "bound": bound,
                        "layers": {"max": 6, "device": 8, "feedback": la, "quota": qcap},
                        "healthy": 0,
                        "level_before": lb,
                        "level_after": la,
                        "event": ev,
                        "running": 1,
                        "waiting": 2 if admit else 0,
                    }
                },
                started=started,
                skipped=skipped,
                quota_cap=qcap,
            )
            scheduling_history.append_record(self.sr, rec)

        summary = scheduling_history.summarize(self.sr, window_min=60, now=base, export_records=True, limit=2)
        self.assertEqual(summary["total_ticks"], 4)
        self.assertEqual(summary["admission"]["admitted"], 2)
        self.assertEqual(summary["admission"]["paused"], 2)
        self.assertEqual(summary["admission"]["throttled"], 0)
        self.assertEqual(summary["admission"]["pause_rate"], 0.5)
        self.assertEqual(summary["admission"]["early_pressure_ticks"], 1)
        self.assertEqual(summary["admission"]["reasons"]["1m load average 9.00 is at or above 6.80"], 2)
        bg = summary["slot_sizing"]["background"]
        self.assertEqual(bg["events"], {"grow": 1, "halve": 1, "hold": 2})
        self.assertEqual(bg["effective_dist"], {"1": 2, "2": 1, "3": 1})
        self.assertEqual(bg["bound_counts"], {"feedback": 3, "min": 1})
        self.assertEqual(summary["demand"]["started_total"], 2)
        self.assertEqual(summary["demand"]["skipped_total"], 2)
        self.assertEqual(summary["quota_cap"], {"seen": 2, "min": 4, "max": 5})
        self.assertEqual(len(summary["records"]), 2)
        self.assertEqual(summary["records"][-1]["timestamp"], "2026-12-23T23:50:00Z")

    def test_summarize_counts_throttled_and_admission_payload_forwards_level(self):
        """[WI-71bd4285][D-e9f65958] summarize counts throttled ticks; _admission_payload forwards level/throttle_reasons."""
        from core.workflow import admission

        base = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)
        for idx, (admit, lvl, tr) in enumerate((
            (True, "ok", []),
            (True, "throttled", ["thermal pressure is heavy (level 2 >= throttle level 2)"]),
            (True, "throttled", ["CPU 90.0% is at or above step-down threshold 60.0%"]),
            (False, "paused", []),
        )):
            rec = scheduling_history.build_record(
                now=base + dt.timedelta(minutes=idx),
                admit=admit,
                level=lvl,
                throttle_reasons=tr,
                reasons=["disk low"] if not admit else [],
            )
            scheduling_history.append_record(self.sr, rec)

        summary = scheduling_history.summarize(self.sr, window_min=60, now=base + dt.timedelta(minutes=10))
        self.assertEqual(summary["admission"]["admitted"], 3)
        self.assertEqual(summary["admission"]["throttled"], 2)
        self.assertEqual(summary["admission"]["paused"], 1)

        dec = admission.Decision(
            admit=True,
            reasons=[],
            readings={},
            max_background_slots=1,
            level="throttled",
            throttle_severity="heavy",
            throttle_reasons=["thermal pressure is heavy (level 2 >= throttle level 2)"],
        )
        payload = autopilot._admission_payload(True, dec)
        self.assertEqual(payload["level"], "throttled")
        self.assertEqual(payload["throttle_severity"], "heavy")
        self.assertEqual(payload["throttle_reasons"], ["thermal pressure is heavy (level 2 >= throttle level 2)"])
        self.assertEqual(payload["max_background_slots"], 1)
        self.assertEqual(payload["admit"], True)

    def test_slot_sizing_limit_detail_tracks_aimd_events(self):
        cfg = {
            "admission": {"enabled": True, "swap_window_min": 15},
            "slots": {
                "background": {
                    "mode": "auto", "min": 1, "max": 4, "grow_after_ticks": 1,
                    "reserve_gib": 0, "default_run_gib": 4,
                }
            },
        }
        readings = {"ram": 64 * GIB, "compressed": 0, "swap_used": 0, "pressure": "normal"}
        t0 = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        d1 = slot_sizing.limit_detail(
            "background", state_root=self.sr, config=cfg, readings=readings,
            record=True, now=t0, admitted=True, running=1, waiting=1,
        )
        self.assertEqual((d1["level_before"], d1["level_after"], d1["event"]), (1, 2, "grow"))

        d2 = slot_sizing.limit_detail(
            "background", state_root=self.sr, config=cfg, readings=readings,
            record=True, now=t0 + dt.timedelta(minutes=20), admitted=False, running=1, waiting=1,
        )
        self.assertEqual((d2["level_before"], d2["level_after"], d2["event"]), (2, 2, "hold"))

        d2_confirm = slot_sizing.limit_detail(
            "background", state_root=self.sr, config=cfg, readings=readings,
            record=True, now=t0 + dt.timedelta(minutes=21), admitted=False, running=1, waiting=1,
        )
        self.assertEqual((d2_confirm["level_before"], d2_confirm["level_after"], d2_confirm["event"]), (2, 1, "halve"))

        d3 = slot_sizing.limit_detail(
            "background", state_root=self.sr, config=cfg, readings=readings,
            record=True, now=t0 + dt.timedelta(minutes=40), admitted=True, running=0, waiting=0,
        )
        self.assertEqual((d3["level_before"], d3["level_after"], d3["event"]), (1, 1, "hold"))

        self.assertEqual(slot_sizing.limit("background", state_root=self.sr, config=cfg, readings=readings), 1)


class SchedulingHistoryTickAndCliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)})
        env.start()
        self.addCleanup(env.stop)

    def _write_cfg(self, **cfg):
        d = self.sr / "config"
        d.mkdir(exist_ok=True)
        (d / "autopilot.json").write_text(json.dumps(cfg), encoding="utf-8")

    def test_tick_records_fixed_slots_without_slot_sizing_files(self):
        self._write_cfg(enabled=True, slots={"background": 1, "chat": 2, "scheduled": 1})
        now = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        out = autopilot.tick(
            self.sr, now=now, reader=_StubReader(),
            hitl_ctx={"outlets": []}, intake_ready=lambda: [],
        )
        self.assertEqual(out["errors"], [])
        self.assertFalse(slot_sizing.state_path(self.sr).exists())
        self.assertFalse(slot_sizing.usage_path(self.sr).exists())
        hpath = scheduling_history.history_path(self.sr)
        self.assertTrue(hpath.is_file())
        self.assertEqual(stat.S_IMODE(hpath.stat().st_mode), 0o600)
        rows = scheduling_history.load_records(self.sr)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["slot_sizing"]["background"]["mode"], "fixed")
        self.assertEqual(rows[0]["host"]["load_per_core"], 0.25)
        self.assertEqual(rows[0]["demand"]["waiting"], 0)
        self.assertEqual(rows[0]["demand"]["by_kind"]["chat"]["waiting"], 0)
        self.assertEqual(rows[0]["demand"]["by_kind"]["background"]["waiting"], 0)

    def test_tick_fixed_slot_background_demand_counts_startable_items(self):
        self._write_cfg(enabled=True, slots={"background": 1, "chat": 2, "scheduled": 1})
        now = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        ready = [{"id": "WI-ready-1"}, {"id": "WI-ready-2"}]
        calls = []

        def intake_ready():
            calls.append(1)
            return ready

        with mock.patch.object(autopilot, "_launch_implement_candidate", return_value="no_slot"):
            out = autopilot.tick(
                self.sr, now=now, reader=_StubReader(),
                hitl_ctx={"outlets": []}, intake_ready=intake_ready,
            )
        self.assertEqual(out["errors"], [])
        self.assertEqual(len(calls), 1)
        self.assertFalse(slot_sizing.state_path(self.sr).exists())
        rows = scheduling_history.load_records(self.sr)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["demand"]["waiting"], 2)
        self.assertEqual(rows[0]["demand"]["by_kind"]["background"]["waiting"], 2)
        self.assertEqual(rows[0]["demand"]["by_kind"]["chat"]["waiting"], 0)

    def test_tick_records_auto_slot_events(self):
        self._write_cfg(
            enabled=True,
            admission={
                "enabled": True,
                "load_max_per_core": 0.85,
                "swap_window_min": 15,
                "swap_used_max_gib": 4.0,
                "swap_growth_gib": None,
            },
            slots={"background": {"mode": "auto", "min": 1, "max": 4, "grow_after_ticks": 1, "reserve_gib": 0}},
        )
        t0 = dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc)
        ready = [{"id": "WI-1"}, {"id": "WI-2"}]
        with mock.patch.object(autopilot, "_new_background", lambda c: None):
            # Tick 1: healthy with startable demand -> AIMD grows background level 1 -> 2.
            autopilot.tick(
                self.sr, now=t0, reader=_StubReader(load_1m=2.0),
                hitl_ctx={"outlets": []}, intake_ready=lambda: ready,
            )
            # Tick 2: admitted, but swap at 75%+ of swap_used_max_gib triggers early_pressure -> halves 2 -> 1.
            autopilot.tick(
                self.sr, now=t0 + dt.timedelta(minutes=20),
                reader=_StubReader(load_1m=2.0, swap_used=int(3.2 * (1024 ** 3))),
                hitl_ctx={"outlets": []}, intake_ready=lambda: ready,
            )
            # Tick 3: idle and load-denied -> admit=False, demand.waiting == 0.
            autopilot.tick(
                self.sr, now=t0 + dt.timedelta(minutes=40),
                reader=_StubReader(load_1m=10.0),
                hitl_ctx={"outlets": []}, intake_ready=lambda: [],
            )

        rows = scheduling_history.load_records(self.sr)
        self.assertEqual(len(rows), 3)

        self.assertTrue(rows[0]["admission"]["admit"])
        self.assertEqual(rows[0]["slot_sizing"]["background"]["mode"], "auto")
        self.assertEqual(rows[0]["slot_sizing"]["background"]["event"], "grow")
        self.assertEqual(rows[0]["slot_sizing"]["background"]["level_before"], 1)
        self.assertEqual(rows[0]["slot_sizing"]["background"]["level_after"], 2)
        self.assertEqual(rows[0]["demand"]["waiting"], 2)

        self.assertTrue(rows[1]["admission"]["admit"])
        self.assertTrue(rows[1]["admission"]["early_pressure"])
        self.assertEqual(rows[1]["slot_sizing"]["background"]["event"], "halve")
        self.assertEqual(rows[1]["slot_sizing"]["background"]["level_before"], 2)
        self.assertEqual(rows[1]["slot_sizing"]["background"]["level_after"], 1)

        self.assertFalse(rows[2]["admission"]["admit"])
        self.assertTrue(any("load average" in r for r in rows[2]["admission"]["reasons"]))
        self.assertEqual(rows[2]["demand"]["waiting"], 0)
        self.assertEqual(rows[2]["demand"]["by_kind"]["chat"]["waiting"], 0)
        self.assertEqual(rows[2]["demand"]["by_kind"]["background"]["waiting"], 0)

    def test_cli_history_readonly_and_validation(self):
        env = {**os.environ, "HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr)}
        hist_file = scheduling_history.history_path(self.sr)

        # Empty state root: read-only CLI returns total_ticks=0 and creates no files.
        empty_proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "autopilot", "history", "--window-min", "60"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(empty_proc.returncode, 0, empty_proc.stderr)
        empty_payload = json.loads(empty_proc.stdout)
        self.assertTrue(empty_payload["ok"])
        self.assertEqual(empty_payload["data"]["total_ticks"], 0)
        self.assertFalse(hist_file.exists())

        now = dt.datetime.now(dt.timezone.utc)
        scheduling_history.append_record(self.sr, scheduling_history.build_record(now=now - dt.timedelta(minutes=5), admit=True))
        scheduling_history.append_record(self.sr, scheduling_history.build_record(now=now + dt.timedelta(minutes=5), admit=True))
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "autopilot", "history", "--window-min", "60", "--export", "--limit", "5"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["total_ticks"], 1)
        self.assertEqual(len(payload["data"]["records"]), 1)

        bad_window = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "autopilot", "history", "--window-min", "0"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(bad_window.returncode, 2)

        bad_limit = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), "autopilot", "history", "--limit", "0"],
            capture_output=True, text=True, env=env, check=False,
        )
        self.assertEqual(bad_limit.returncode, 2)


if __name__ == "__main__":
    unittest.main()
