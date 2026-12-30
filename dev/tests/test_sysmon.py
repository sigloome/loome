"""Tests for WI-e63a4c6c: macOS sysmon plugin, telemetry/CLI/Workbench integration, and signal feedback."""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import autopilot  # noqa: E402
import signals  # noqa: E402
import telemetry  # noqa: E402
import workbench_server  # noqa: E402
from core.workflow import plugins as plugins_mod  # noqa: E402


def _load_sysmon():
    path = REPO / "adapters" / "macos" / "sysmon" / "collector.py"
    spec = importlib.util.spec_from_file_location("_test_macos_sysmon", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SAMPLE_TOP = """Processes: 800 total, 3 running, 797 sleeping, 4000 threads
2026/12/23 22:38:17
Load Avg: 6.48, 5.21, 6.50
CPU usage: 19.73% user, 20.63% sys, 59.62% idle
PhysMem: 45G used (4132M wired, 3439M compressor), 17G unused.
"""

SAMPLE_IOREG = """
  "Statistics" = {"Bytes (Read)"=0,"Bytes (Write)"=0}
  "Statistics" = {"Bytes (Read)"=1000000,"Bytes (Write)"=2000000}
  "Statistics" = {"Bytes (Read)"=500000,"Bytes (Write)"=1000000}
"""

SAMPLE_PS = """
    1     0     1   0.5   20000 /sbin/launchd
  100     1   100  12.5  102400 /usr/local/bin/python3
  101   100   100   5.0   51200 /usr/local/bin/claude
  102   101   100   2.0   10240 /bin/bash
  200     1   200   3.0   80000 /usr/local/bin/claude
  300     1   300  25.0  400000 /System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/Metadata.framework/Versions/A/Support/mds_stores
  400     1   400   1.0   30000 /usr/bin/helper
  401     1   401   0.5   10000 /usr/bin/other
"""


class FakeReader:
    def __init__(self, *, pressure="normal", compressed=2 * 1024**3, ram=64 * 1024**3,
                 swap_used=0, boot_session="boot-1"):
        self.pressure = pressure
        self.compressed = compressed
        self.ram = ram
        self.swap_used = swap_used
        self.boot_session = boot_session

    def read(self, state_root=None):
        return {
            "disk_free": 100 * 1024**3,
            "disk_total": 500 * 1024**3,
            "compressed": self.compressed,
            "ram": self.ram,
            "swap_used": self.swap_used,
            "pressure": self.pressure,
            "load_1m": 2.5,
            "cpu_count": 10,
            "uptime_s": 3600.0,
        }

    def boot_time(self):
        return self.boot_session


class TestSysmonPlugin(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sr = self.root / "state"
        self.sr.mkdir(parents=True)
        self.home = self.root / "home"
        self.home.mkdir(parents=True)
        self.sysmon = _load_sysmon()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_plugin_manifest_and_schema_valid(self) -> None:
        plugin_dir = REPO / "adapters" / "macos" / "sysmon"
        plugin = plugins_mod.read_manifest(plugin_dir, "adapters")
        self.assertIsNotNone(plugin)
        assert plugin is not None
        self.assertEqual(plugin.id, "macos-sysmon")
        self.assertEqual(plugin.reasons, [])
        defaults = plugins_mod.defaults(plugin.schema)
        self.assertEqual(plugins_mod.validate(plugin.schema, defaults), [])
        self.assertIn("mds_stores", defaults["external_interferer_names"])

    def test_parsers(self) -> None:
        top = self.sysmon.parse_top_summary(SAMPLE_TOP)
        self.assertAlmostEqual(top["load_1m"], 6.48)
        self.assertAlmostEqual(top["load_5m"], 5.21)
        self.assertAlmostEqual(top["load_15m"], 6.50)
        self.assertAlmostEqual(top["cpu_user_pct"], 19.73)
        self.assertAlmostEqual(top["cpu_sys_pct"], 20.63)
        self.assertAlmostEqual(top["cpu_idle_pct"], 59.62)
        self.assertEqual(top["ram_used_bytes"], 45 * 1024**3)
        self.assertEqual(top["compressed_bytes"], 3439 * 1024**2)

        rb, wb = self.sysmon.parse_ioreg_disk_io(SAMPLE_IOREG)
        self.assertEqual(rb, 1_500_000)
        self.assertEqual(wb, 3_000_000)
        self.assertEqual(self.sysmon.parse_ioreg_disk_io("no stats"), (None, None))

        rows = self.sysmon.parse_ps_processes(SAMPLE_PS)
        self.assertEqual(len(rows), 8)
        mds = next(r for r in rows if r["pid"] == 300)
        self.assertEqual(mds["name"], "mds_stores")
        self.assertEqual(mds["rss_bytes"], 400_000 * 1024)

    def test_process_attribution_and_orphan_detection(self) -> None:
        rows = self.sysmon.parse_ps_processes(SAMPLE_PS)
        active_runs = [
            {"run_id": "run-1", "work_item_ref": "WI-1", "kind": "background", "host": "claude", "pid": 100}
        ]
        attr = self.sysmon.attribute_processes(
            rows,
            active_runs,
            agent_host_names=["claude", "codex"],
            external_interferer_names=["mds_stores"],
            top_external_n=2,
        )
        # Active run claims pid 100, child 101 (claude), grandchild 102 (bash) — not pid 200.
        self.assertEqual(attr["loome_runs"]["process_count"], 3)
        self.assertEqual(attr["loome_runs"]["total_rss_bytes"], (102400 + 51200 + 10240) * 1024)
        self.assertEqual(attr["loome_runs"]["runs"][0]["work_item_ref"], "WI-1")
        # Pid 200 is unclaimed claude with ppid=1 -> agent_hosts + orphan!
        self.assertEqual(attr["agent_hosts"]["process_count"], 1)
        self.assertEqual(attr["agent_hosts"]["items"][0]["name"], "claude")
        self.assertEqual([o["pid"] for o in attr["orphans"]], [200])
        # External interferers includes mds_stores explicitly.
        ext_names = [e["name"] for e in attr["external_interferers"]["items"]]
        self.assertIn("mds_stores", ext_names)

    def test_rolling_history_and_disk_io_delta_rate(self) -> None:
        counter = {"r": 1000, "w": 2000}

        def runner(*argv):
            if "top" in argv[0]:
                return SAMPLE_TOP
            if "ioreg" in argv[0]:
                return f'"Bytes (Read)"={counter["r"]},"Bytes (Write)"={counter["w"]}'
            if "ps" in argv[0]:
                return SAMPLE_PS
            return None

        reader = FakeReader(boot_session="boot-A")
        cfg = {"max_samples": 10, "retention_hours": 1}

        s1 = self.sysmon.collect_sample(self.sr, cfg=cfg, now_s=1000.0, reader=reader, runner=runner)
        self.assertIsNone(s1["host"]["disk_read_bps"])
        self.assertIsNone(s1["host"]["disk_write_bps"])

        counter["r"] = 11000
        counter["w"] = 22000
        s2 = self.sysmon.collect_sample(self.sr, cfg=cfg, now_s=1010.0, reader=reader, runner=runner)
        self.assertAlmostEqual(s2["host"]["disk_read_bps"], 1000.0)
        self.assertAlmostEqual(s2["host"]["disk_write_bps"], 2000.0)

        # Boot change resets delta rate to None instead of bogus negative/huge value.
        reader.boot_session = "boot-B"
        counter["r"] = 500
        counter["w"] = 600
        s3 = self.sysmon.collect_sample(self.sr, cfg=cfg, now_s=1020.0, reader=reader, runner=runner)
        self.assertIsNone(s3["host"]["disk_read_bps"])
        self.assertIsNone(s3["host"]["disk_write_bps"])

        # Rolling cap enforced.
        for i in range(15):
            self.sysmon.collect_sample(self.sr, cfg=cfg, now_s=1030.0 + i * 10, reader=reader, runner=runner)
        hist = self.sysmon.load_history(self.sr)
        self.assertEqual(len(hist), 10)
        path = self.sysmon.samples_path(self.sr)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_symlink_refused(self) -> None:
        tel_dir = self.sr / "telemetry"
        tel_dir.mkdir(parents=True)
        outside = self.root / "outside.jsonl"
        outside.write_text('{"ts": 100, "host": {}}\n', encoding="utf-8")
        (tel_dir / "sysmon-samples.jsonl").symlink_to(outside)
        self.assertEqual(self.sysmon.load_history(self.sr), [])

    def test_sustained_anomalies_and_cooldown_signals(self) -> None:
        cfg = {
            "thresholds": {
                "memory_used_pct": 80,
                "compressed_pct_of_ram": 40,
                "disk_write_mb_s": 50,
                "min_consecutive_samples": 3,
                "signal_cooldown_s": 1800,
            }
        }
        make = lambda ts, used_pct, wbps, admit, orphans: {
            "ts": ts,
            "host": {
                "ram_total_bytes": 100,
                "ram_used_bytes": used_pct,
                "compressed_bytes": 10,
                "pressure": "normal",
                "disk_write_bps": wbps,
            },
            "admission": {"admit": admit, "reasons": ["disk low"] if not admit else []},
            "attribution": {
                "external_interferers": {"items": [{"name": "mds_stores", "rss_bytes": 500}]},
                "orphans": orphans,
            },
        }
        # Single spike does not fire.
        hist_spike = [make(1, 50, 0, True, []), make(2, 95, 100 * 1024**2, False, [{"name": "claude"}])]
        self.assertEqual(self.sysmon.evaluate_anomalies(hist_spike, cfg), [])

        # 3 consecutive breaches fire all 4 sustained anomalies.
        hist = [
            make(1, 90, 60 * 1024**2, False, [{"name": "claude"}]),
            make(2, 92, 70 * 1024**2, False, [{"name": "claude"}]),
            make(3, 95, 80 * 1024**2, False, [{"name": "claude"}]),
        ]
        anomalies = self.sysmon.evaluate_anomalies(hist, cfg)
        codes = {a["code"] for a in anomalies}
        self.assertEqual(codes, {"high_memory", "disk_write_amplification", "admission_blocked", "orphan_process"})

        recorded = []
        intake = []
        emitted1 = self.sysmon.emit_anomaly_signals(
            self.sr, anomalies, cfg=cfg, now_s=2000.0,
            record_fn=recorded.append, intake_fn=intake.append,
        )
        self.assertEqual(len(emitted1), 4)
        self.assertEqual(len(recorded), 4)
        self.assertTrue(all(s["bucket"] == "telemetry" and s["priority"] == "P3" for s in recorded))
        self.assertTrue(all(s["kind"] == "sysmon_anomaly" for s in intake))

        # Within cooldown: suppressed.
        emitted2 = self.sysmon.emit_anomaly_signals(
            self.sr, anomalies, cfg=cfg, now_s=2500.0, record_fn=recorded.append,
        )
        self.assertEqual(emitted2, [])

        # After cooldown: re-emits.
        emitted3 = self.sysmon.emit_anomaly_signals(
            self.sr, anomalies, cfg=cfg, now_s=4000.0, record_fn=recorded.append,
        )
        self.assertEqual(len(emitted3), 4)

    def test_telemetry_snapshot_includes_sysmon_and_respects_flag(self) -> None:
        env = {"HOME": str(self.home)}
        # Even when transcript consent is disabled, host sysmon is still surfaced cleanly.
        snap_on = telemetry.snapshot(
            self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", include_sysmon=True,
        )
        self.assertIn("sysmon", snap_on)
        self.assertIsNotNone(snap_on["sysmon"])
        self.assertEqual(snap_on["sysmon"]["plugin"], "macos-sysmon")

        snap_off = telemetry.snapshot(
            self.sr, refresh=False, env=env, adapters_root=REPO / "adapters", include_sysmon=False,
        )
        self.assertIsNone(snap_off["sysmon"])

    def test_workbench_renders_side_by_side_sysmon(self) -> None:
        html = workbench_server.INDEX_HTML
        self.assertIn("tel-grid", html)
        self.assertIn("renderSysmonCard", html)
        self.assertIn("System Resources", html)
        self.assertIn("Token Rate &amp; Cache", html)

    def test_autopilot_sysmon_phase_records_signal_without_blocking(self) -> None:
        class StubStore:
            def list_runs(self, status=None, kind=None, limit=None):
                return []

        now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
        out: dict = {}

        class StubSysmon:
            def collect_sample(self, sr, active_runs, admission, now_s, reader, emit_signals, record_fn):
                record_fn({
                    "kind": "sysmon_anomaly",
                    "code": "high_memory",
                    "fingerprint": "sysmon-abc123",
                    "summary": "Sustained high memory",
                    "top_actor": "external:mds_stores",
                    "ts": "2026-12-23T12:00:00Z",
                })
                return {"collected_at": "2026-12-23T12:00:00Z", "anomalies": [{}], "signals_emitted": 1}

        autopilot._sysmon_phase(
            self.sr, StubStore(), {"admit": True, "reasons": []}, now, out, sysmon_plugin=StubSysmon(),
        )
        self.assertEqual(out["sysmon"]["signals_emitted"], 1)
        events = signals.load_events(self.sr)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "sysmon_anomaly")
        self.assertEqual(events[0]["features"]["code"], "high_memory")

    def test_autopilot_sysmon_phase_skips_injected_reader_and_throttles_interval(self) -> None:
        class StubStore:
            def list_runs(self, status=None, kind=None, limit=None):
                return []

        now = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)
        out_injected: dict = {}
        prev_env = os.environ.pop("LOOME_SYSMON_PLUGIN", None)
        try:
            # Injected fake reader (as used by unit tests) skips implicit host sysmon probes.
            autopilot._sysmon_phase(
                self.sr, StubStore(), {"admit": True, "reasons": []}, now, out_injected, reader=object(),
            )
            self.assertNotIn("sysmon", out_injected)
        finally:
            if prev_env is not None:
                os.environ["LOOME_SYSMON_PLUGIN"] = prev_env

        calls: list[float] = []

        class CountingSysmon:
            def collect_sample(self, sr, active_runs, admission, now_s, reader, emit_signals, record_fn):
                calls.append(now_s)
                return {"collected_at": "2026-12-23T12:00:00Z", "anomalies": [], "signals_emitted": 0}

        stub = CountingSysmon()
        autopilot._sysmon_phase(self.sr, StubStore(), {}, now, {}, sysmon_plugin=stub)
        self.assertEqual(len(calls), 1)
        # Rapid tick within 30s default interval is throttled.
        autopilot._sysmon_phase(self.sr, StubStore(), {}, now + dt.timedelta(seconds=10), {}, sysmon_plugin=stub)
        self.assertEqual(len(calls), 1)
        # Once 30s elapses, it samples again.
        autopilot._sysmon_phase(self.sr, StubStore(), {}, now + dt.timedelta(seconds=31), {}, sysmon_plugin=stub)
        self.assertEqual(len(calls), 2)

    def test_telemetry_load_sysmon_context_path_and_symlink_guard(self) -> None:
        # Must read autopilot/last_tick.json, not legacy workflow/last-tick.json.
        wf_dir = self.sr / "workflow"
        wf_dir.mkdir(parents=True, exist_ok=True)
        (wf_dir / "last-tick.json").write_text(
            json.dumps({"admission": {"admit": False, "reasons": ["wrong-path"]}}),
            encoding="utf-8",
        )
        ap_dir = self.sr / "autopilot"
        ap_dir.mkdir(parents=True, exist_ok=True)
        (ap_dir / "last_tick.json").write_text(
            json.dumps({"admission": {"enabled": True, "admit": True, "reasons": ["ok"]}}),
            encoding="utf-8",
        )
        _, adm = telemetry._load_sysmon_context(self.sr)
        self.assertEqual(adm, {"enabled": True, "admit": True, "reasons": ["ok"]})

        # Symlinked parent dir must be refused.
        outside = self.root / "outside_ap"
        outside.mkdir()
        (outside / "last_tick.json").write_text(
            json.dumps({"admission": {"admit": False, "reasons": ["evil"]}}),
            encoding="utf-8",
        )
        sr2 = self.root / "state2"
        sr2.mkdir()
        (sr2 / "autopilot").symlink_to(outside)
        _, adm2 = telemetry._load_sysmon_context(sr2)
        self.assertEqual(adm2, {})

    def test_telemetry_discover_sysmon_env_override_and_disable(self) -> None:
        collector_path = REPO / "adapters" / "macos" / "sysmon" / "collector.py"
        for disabled in ("0", "false", "off", "none"):
            self.assertIsNone(telemetry.discover_sysmon(env={"LOOME_SYSMON_PLUGIN": disabled}))
        self.assertIsNone(telemetry.discover_sysmon(env={"LOOME_SYSMON_PLUGIN": str(self.root / "missing.py")}))
        mod = telemetry.discover_sysmon(env={"LOOME_SYSMON_PLUGIN": str(collector_path)})
        self.assertIsNotNone(mod)
        assert mod is not None
        self.assertTrue(callable(getattr(mod, "snapshot", None)))

    def test_parent_dir_symlink_refused_across_collector(self) -> None:
        outside = self.root / "outside_tel"
        outside.mkdir()
        (outside / "sysmon-samples.jsonl").write_text('{"ts": 100, "host": {}}\n', encoding="utf-8")
        (self.sr / "telemetry").symlink_to(outside)

        self.assertEqual(self.sysmon.load_history(self.sr), [])

        def runner(*argv):
            return SAMPLE_TOP if "top" in argv[0] else (SAMPLE_PS if "ps" in argv[0] else None)

        self.sysmon.collect_sample(self.sr, now_s=200.0, reader=FakeReader(), runner=runner)
        # Outside file untouched, no lockfile or signal state written outside state_root.
        self.assertEqual((outside / "sysmon-samples.jsonl").read_text(encoding="utf-8"), '{"ts": 100, "host": {}}\n')
        self.assertFalse((outside / ".sysmon.lock").exists())

        recorded = []
        emitted = self.sysmon.emit_anomaly_signals(
            self.sr,
            [{"code": "high_memory", "fingerprint": "fp-1", "summary": "x"}],
            now_s=200.0,
            record_fn=recorded.append,
        )
        self.assertEqual(emitted, [])
        self.assertEqual(recorded, [])
        self.assertFalse((outside / "sysmon-signal-state.json").exists())

    def test_backward_clock_skew_in_emit_and_snapshot(self) -> None:
        cfg = {"thresholds": {"signal_cooldown_s": 1800, "min_interval_s": 30}}
        anomaly = [{"code": "high_memory", "fingerprint": "fp-skew", "summary": "mem"}]
        recorded = []
        e1 = self.sysmon.emit_anomaly_signals(self.sr, anomaly, cfg=cfg, now_s=5000.0, record_fn=recorded.append)
        self.assertEqual(len(e1), 1)
        # Forward within cooldown: suppressed.
        e2 = self.sysmon.emit_anomaly_signals(self.sr, anomaly, cfg=cfg, now_s=5100.0, record_fn=recorded.append)
        self.assertEqual(e2, [])
        # Backward clock jump (now_s < prev): must NOT stay suppressed indefinitely.
        e3 = self.sysmon.emit_anomaly_signals(self.sr, anomaly, cfg=cfg, now_s=4000.0, record_fn=recorded.append)
        self.assertEqual(len(e3), 1)

        calls = {"top": 0}

        def runner(*argv):
            if "top" in argv[0]:
                calls["top"] += 1
                return SAMPLE_TOP
            return SAMPLE_PS if "ps" in argv[0] else None

        # Initial sample at ts=5000, then backward jump to ts=4990 must trigger refresh.
        self.sysmon.snapshot(self.sr, cfg=cfg, now_s=5000.0, refresh=True, reader=FakeReader(), runner=runner)
        self.assertEqual(calls["top"], 1)
        self.sysmon.snapshot(self.sr, cfg=cfg, now_s=5010.0, refresh=True, reader=FakeReader(), runner=runner)
        self.assertEqual(calls["top"], 1)
        self.sysmon.snapshot(self.sr, cfg=cfg, now_s=4990.0, refresh=True, reader=FakeReader(), runner=runner)
        self.assertEqual(calls["top"], 2)

    def test_zero_arg_admission_reader_supported(self) -> None:
        class ZeroArgReader:
            def read(self):
                return {"ram": 32 * 1024**3, "pressure": "warning", "load_1m": 3.5, "cpu_count": 8}

        def runner(*argv):
            return SAMPLE_TOP if "top" in argv[0] else (SAMPLE_PS if "ps" in argv[0] else None)

        snap = self.sysmon.collect_sample(self.sr, now_s=1000.0, reader=ZeroArgReader(), runner=runner)
        self.assertEqual(snap["host"]["ram_total_bytes"], 32 * 1024**3)
        self.assertEqual(snap["host"]["pressure"], "warning")
        self.assertAlmostEqual(snap["host"]["load_1m"], 3.5)

    def test_gui_app_ppid_1_not_flagged_as_orphan(self) -> None:
        ps_text = """
  500     1   500   4.0  200000 /Applications/Antigravity.app/Contents/MacOS/Antigravity
  501     1   501   2.0   80000 /usr/local/bin/claude
"""
        rows = self.sysmon.parse_ps_processes(ps_text)
        attr = self.sysmon.attribute_processes(
            rows, [], agent_host_names=["antigravity", "claude"], external_interferer_names=[],
        )
        self.assertEqual(attr["agent_hosts"]["process_count"], 2)
        self.assertEqual([o["pid"] for o in attr["orphans"]], [501])

    def test_non_finite_cpu_and_bool_counters_rejected(self) -> None:
        ps_text = """
  600     1   600   nan  10000 /usr/bin/bad
  601     1   601   inf  10000 /usr/bin/bad2
  602     1   602   1.5  10000 /usr/bin/good
"""
        rows = self.sysmon.parse_ps_processes(ps_text)
        self.assertEqual([r["pid"] for r in rows], [602])
        prev = {"ts": 100.0, "host": {"disk_read_bytes": 100, "disk_write_bytes": 200}}
        rb, wb = self.sysmon.compute_io_rates(prev, ts=110.0, disk_read_bytes=True, disk_write_bytes=False)
        self.assertEqual((rb, wb), (None, None))

    def test_fseventsd_in_default_external_interferers(self) -> None:
        """[WI-02f44072][D-b316daef] fseventsd is tracked explicitly as an external interferer by default."""
        self.assertIn("fseventsd", self.sysmon.DEFAULT_CONFIG["external_interferer_names"])
        cfg = self.sysmon.load_config()
        self.assertIn("fseventsd", cfg["external_interferer_names"])
        ps_text = """
  700     1   700  115.0  4718592 /System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/FSEvents.framework/Versions/A/Support/fseventsd
"""
        rows = self.sysmon.parse_ps_processes(ps_text)
        attr = self.sysmon.attribute_processes(
            rows, [], external_interferer_names=cfg["external_interferer_names"],
        )
        names = [item["name"] for item in attr["external_interferers"]["items"]]
        self.assertIn("fseventsd", names)


if __name__ == "__main__":
    unittest.main()
