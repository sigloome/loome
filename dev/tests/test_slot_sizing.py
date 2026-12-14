"""Auto slot sizing (D-dd216e3c): config shape, device/feedback/quota layers, measuring, tick wiring.

Ids [SLOT.ACn] name the checks. Temporary state roots only; no real system reads (the macOS parse
helpers are fed sample text).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

from core.workflow import autopilot_config, slot_sizing  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3
HEALTHY = {"ram": 64 * GIB, "compressed": 0, "swap_used": 0, "pressure": "normal",
           "disk_free": 500 * GIB, "disk_total": 1000 * GIB}


def auto(**over):
    return {"mode": "auto", "min": 1, "max": 8, **over}


def cfg(background=None, chat=None):
    slots = {}
    if background is not None:
        slots["background"] = background
    if chat is not None:
        slots["chat"] = chat
    return {**autopilot_config.DEFAULTS, "slots": {**autopilot_config.DEFAULTS["slots"], **slots}}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sr = Path(tmp.name)

    def lim(self, kind="background", config=None, readings=HEALTHY, **kw):
        return slot_sizing.limit(kind, state_root=self.sr, config=config, readings=readings, **kw)

    def tick_n(self, n, config, readings=HEALTHY, admitted=True, kind="background"):
        for _ in range(n):
            out = self.lim(kind, config, readings, record=True, admitted=admitted)
        return out

    def level(self, kind="background"):
        return json.loads(slot_sizing.state_path(self.sr).read_text())["levels"][kind]["level"]

    def write_usage(self, kind, peaks_gib):
        path = slot_sizing.usage_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps({"kind": kind, "run_id": f"r{i}", "peak_bytes": int(g * GIB),
                                            "ended_at": i}) + "\n" for i, g in enumerate(peaks_gib)))


class FixedTests(Case):
    def test_slot_ac1_integer_config_is_unchanged_and_touches_nothing(self):
        """[SLOT.AC1] an integer limit is returned as is, with no readings read and no state written."""
        c = cfg(background=3, chat=5)
        self.assertEqual(self.lim("background", c, readings=None), 3)
        self.assertEqual(self.lim("chat", c, readings=None, record=True), 5)
        self.assertEqual(slot_sizing.explain("background", state_root=self.sr, config=c)["bound"], "fixed")
        self.assertEqual(list(self.sr.rglob("*")), [])
        self.assertTrue(slot_sizing.is_enabled("background", c))
        self.assertFalse(slot_sizing.is_enabled("background", cfg(background=0)))
        self.assertFalse(slot_sizing.is_enabled("background", cfg(background=auto(max=0, min=0))))
        self.assertTrue(slot_sizing.is_enabled("background", cfg(background=auto())))


class DeviceTests(Case):
    def test_slot_ac2_defaults_without_measurements(self):
        """[SLOT.AC2] 64 GiB, reserve 16, 6 GiB per background run -> device 8, clamped by max."""
        c = cfg(background=auto(max=20))
        info = slot_sizing.explain("background", state_root=self.sr, config=c, readings=HEALTHY)
        self.assertEqual(info["layers"]["device"], 8)
        self.assertTrue(info["device"]["estimated"])
        self.assertEqual(self.lim("background", cfg(background=auto(max=3)), record=False), 1)  # feedback = min
        self.tick_n(30, cfg(background=auto(max=3)))
        self.assertEqual(self.lim("background", cfg(background=auto(max=3))), 3)
        self.assertEqual(slot_sizing.explain("background", state_root=self.sr, config=cfg(background=auto(max=3)),
                                             readings=HEALTHY)["bound"], "max")

    def test_slot_ac3_p90_of_measured_peaks(self):
        """[SLOT.AC3] after three measurements the p90 replaces the estimate; only the last `history` count."""
        self.write_usage("background", [8, 8, 8, 8, 8, 8, 8, 8, 8, 12])  # p90 = 8 GiB (nearest rank)
        c = cfg(background=auto(max=20))
        info = slot_sizing.explain("background", state_root=self.sr, config=c, readings=HEALTHY)
        self.assertEqual((info["device"]["per_run_gib"], info["device"]["estimated"]), (8, False))
        self.assertEqual(info["layers"]["device"], 6)  # (64 - 16) / 8
        self.write_usage("background", [30, 30] + [8] * 3)
        c2 = cfg(background=auto(max=20, history=3))
        self.assertEqual(slot_sizing.explain("background", state_root=self.sr, config=c2,
                                             readings=HEALTHY)["device"]["per_run_gib"], 8)
        self.write_usage("background", [8, 8])  # fewer than min_samples: estimate
        self.assertTrue(slot_sizing.explain("background", state_root=self.sr, config=c,
                                            readings=HEALTHY)["device"]["estimated"])

    def test_slot_ac3b_missing_ram_does_not_bind_and_min_wins_over_device(self):
        """[SLOT.AC3] no RAM reading -> no device layer; a tiny machine still gets `min`."""
        c = cfg(background=auto(min=2, max=4))
        self.assertIsNone(slot_sizing.explain("background", state_root=self.sr, config=c,
                                              readings={})["layers"]["device"])
        small = {**HEALTHY, "ram": 8 * GIB}
        info = slot_sizing.explain("background", state_root=self.sr, config=c, readings=small)
        self.assertEqual((info["effective"], info["bound"], info["lowest"]), (2, "min", "device"))


class FeedbackTests(Case):
    def test_slot_ac4_grows_after_n_healthy_ticks_to_max(self):
        """[SLOT.AC4] starts at min, +1 per `grow_after_ticks` healthy ticks, never above max."""
        c = cfg(background=auto(min=1, max=3))
        self.assertEqual(self.lim(config=c), 1)
        self.tick_n(2, c)
        self.assertEqual(self.lim(config=c), 1)
        self.tick_n(1, c)
        self.assertEqual(self.lim(config=c), 2)
        self.tick_n(30, c)
        self.assertEqual(self.lim(config=c), 3)
        self.assertEqual(self.level(), 3)

    def test_slot_ac5_early_signs_halve_and_reset(self):
        """[SLOT.AC5] warning, compressed >= 75% of the threshold and swap growth >= 50% each halve."""
        c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        for name, bad in (("pressure", {"pressure": "warning"}),
                          ("compressed", {"compressed": int(0.76 * 0.40 * 64 * GIB)}),
                          ("swap", {"swap_used": int(0.5 * GIB)})):
            with self.subTest(name):
                slot_sizing.state_path(self.sr).unlink(missing_ok=True)
                (self.sr / "workflow" / "admission-samples.jsonl").unlink(missing_ok=True)
                self.tick_n(3 * 7, c)  # 1 -> 8
                self.assertEqual(self.level(), 8)
                import time
                (self.sr / "workflow").mkdir(parents=True, exist_ok=True)
                (self.sr / "workflow" / "admission-samples.jsonl").write_text(
                    json.dumps({"t": time.time() - 60, "swap_used": 0}) + "\n")
                self.tick_n(1, c, readings={**HEALTHY, **bad})
                self.assertEqual(self.level(), 4)
                self.tick_n(1, c, readings={**HEALTHY, **bad})
                self.tick_n(1, c, readings={**HEALTHY, **bad})
                self.assertEqual(self.level(), 1)  # 4 -> 2 -> 1, floor min
                self.tick_n(1, c, readings={**HEALTHY, **bad})
                self.assertEqual(self.level(), 1)
                self.tick_n(2, c)  # counter was reset: two healthy ticks do not grow
                self.assertEqual(self.level(), 1)

    def test_slot_ac5b_below_the_early_thresholds_is_healthy(self):
        """[SLOT.AC5] compressed just under 75% does not halve."""
        c = cfg(background=auto(min=1, max=8))
        self.tick_n(3, c)
        self.tick_n(1, c, readings={**HEALTHY, "compressed": int(0.74 * 0.40 * 64 * GIB)})
        self.assertEqual(self.level(), 2)

    def test_slot_ac6_denied_admission_halves(self):
        """[SLOT.AC6] a denied admission halves; the level never drops below min."""
        c = cfg(background=auto(min=2, max=8))
        self.tick_n(3 * 6, c)
        self.assertEqual(self.level(), 8)
        self.tick_n(1, c, admitted=False)
        self.assertEqual(self.level(), 4)
        self.tick_n(5, c, admitted=False, readings={})
        self.assertEqual(self.level(), 2)

    def test_slot_ac7_record_false_writes_nothing(self):
        """[SLOT.AC7] limit/explain without record never write, even for auto."""
        c = cfg(background=auto(), chat=auto(min=2, max=4))
        self.lim("background", c)
        self.lim("chat", c, quota_cap=0)
        slot_sizing.explain("background", state_root=self.sr, config=c, readings=HEALTHY)
        self.assertEqual(list(self.sr.rglob("*")), [])

    def test_slot_ac8_state_file_is_private_and_symlink_refused(self):
        """[SLOT.AC8] 0600, atomic replace; a symlinked state file is neither read nor written."""
        c = cfg(background=auto())
        self.tick_n(1, c)
        self.assertEqual(slot_sizing.state_path(self.sr).stat().st_mode & 0o777, 0o600)
        slot_sizing.state_path(self.sr).unlink()
        target = self.sr / "elsewhere.json"
        target.write_text(json.dumps({"levels": {"background": {"level": 5, "healthy": 0}}}))
        os.symlink(target, slot_sizing.state_path(self.sr))
        self.assertEqual(self.lim(config=c, record=True), 1)
        self.assertEqual(json.loads(target.read_text())["levels"]["background"]["level"], 5)


class QuotaAndChatTests(Case):
    def test_slot_ac9_quota_cap_only_for_background(self):
        """[SLOT.AC9] a quota cap holds background at min and is ignored for chat."""
        c = cfg(background=auto(min=1, max=8), chat=auto(min=2, max=8))
        self.tick_n(30, c)
        self.tick_n(30, c, kind="chat")
        self.assertEqual(self.lim("background", c), 8)
        self.assertEqual(self.lim("background", c, quota_cap=0), 1)
        info = slot_sizing.explain("background", state_root=self.sr, config=c, readings=HEALTHY, quota_cap=0)
        self.assertEqual((info["bound"], info["lowest"]), ("min", "quota"))
        self.assertEqual(self.lim("background", c, quota_cap=3), 3)
        self.assertEqual(slot_sizing.explain("background", state_root=self.sr, config=c, readings=HEALTHY,
                                             quota_cap=3)["bound"], "quota")
        self.assertEqual(self.lim("chat", c, quota_cap=0), 8)

    def test_slot_ac10_chat_never_below_its_min(self):
        """[SLOT.AC10] default min 2 for auto chat; pressure and denial cannot push it lower."""
        c = cfg(chat={"mode": "auto", "max": 6})
        self.assertEqual(self.lim("chat", c), 2)
        self.tick_n(3, c, kind="chat")
        self.assertEqual(self.lim("chat", c), 3)
        self.tick_n(4, c, kind="chat", admitted=False)
        self.assertEqual(self.lim("chat", c, readings={**HEALTHY, "ram": 8 * GIB}), 2)
        self.assertEqual(self.lim("chat", c, readings={}, quota_cap=0), 2)


class ExplainTests(Case):
    def test_slot_ac11_explain_names_the_binding_layer(self):
        """[SLOT.AC11] explain reports mode, effective limit, layers and the label status shows."""
        c = cfg(background=auto(min=1, max=8))
        self.tick_n(30, c)
        info = slot_sizing.explain("background", state_root=self.sr, config=c, readings={**HEALTHY, "ram": 40 * GIB})
        self.assertEqual((info["mode"], info["effective"], info["bound"]), ("auto", 4, "device"))
        self.assertEqual(info["layers"], {"max": 8, "device": 4, "feedback": 8, "quota": None})
        self.assertEqual(slot_sizing.label(info), "auto: bound by device")
        fb = slot_sizing.explain("background", state_root=self.sr, config=cfg(background=auto(min=1, max=20)),
                                 readings={**HEALTHY, "ram": 256 * GIB})
        self.assertEqual((fb["bound"], fb["effective"]), ("feedback", 8))
        fixed = slot_sizing.explain("chat", state_root=self.sr, config=cfg())
        self.assertEqual((fixed["mode"], fixed["effective"], fixed["bound"]), ("fixed", 2, "fixed"))


class ConfigTests(Case):
    def load(self, slots):
        path = autopilot_config.config_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"slots": slots}))
        return autopilot_config.load(self.sr)

    def test_slot_ac12_valid_shapes(self):
        """[SLOT.AC12] integers and auto objects load; defaults stay integers."""
        self.assertEqual(autopilot_config.DEFAULTS["slots"], {"background": 1, "chat": 2})
        got = self.load({"background": auto(max=4, reserve_gib=8), "chat": 3})
        self.assertEqual(got["slots"]["chat"], 3)
        self.assertEqual(slot_sizing.spec("background", got)["reserve_gib"], 8)
        self.assertEqual(slot_sizing.spec("chat", {"slots": {"chat": {"mode": "auto", "max": 4}}})["min"], 2)

    def test_slot_ac13_bad_values_raise_clear_errors(self):
        """[SLOT.AC13] bad slots values give an AutopilotConfigError naming the key."""
        bad = [
            ({"background": "3"}, "slots.background must be an integer"),
            ({"background": True}, "slots.background must be an integer"),
            ({"background": {"mode": "auto"}}, "slots.background.max is required"),
            ({"background": {"mode": "manual", "max": 2}}, "slots.background.mode"),
            ({"background": {"max": 2}}, "slots.background.mode"),
            ({"background": auto(min=5, max=2)}, "0 <= min <= max"),
            ({"background": auto(max="x")}, "slots.background.max has the wrong type"),
            ({"background": auto(bogus=1)}, "unknown key 'bogus'"),
            ({"background": auto(grow_after_ticks=0)}, "grow_after_ticks must be at least 1"),
            ({"chat": auto(reserve_gib=-1)}, "reserve_gib"),
        ]
        for slots, text in bad:
            with self.subTest(slots=slots), self.assertRaises(autopilot_config.AutopilotConfigError) as cm:
                self.load(slots)
            self.assertIn(text, str(cm.exception))


class MeasuringTests(Case):
    class Reader:
        def __init__(self, table):
            self.table = table

        def process_rss(self, pids):
            return {p: self.table[p] for p in pids if p in self.table}

    def usage(self):
        return [json.loads(x) for x in slot_sizing.usage_path(self.sr).read_text().splitlines()]

    def test_slot_ac14_peak_is_kept_and_settled_when_the_run_ends(self):
        """[SLOT.AC14] max per run while running; one usage line when it leaves running."""
        rows = [{"run_id": "a", "kind": "background", "pid": 10}, {"run_id": "b", "kind": "chat", "pid": 11},
                {"run_id": "c", "kind": "background", "pid": None}]
        self.assertEqual(slot_sizing.sample_runs(self.sr, rows, reader=self.Reader({10: 3 * GIB, 11: GIB})),
                         {"sampled": 2, "settled": 0})
        slot_sizing.sample_runs(self.sr, rows, reader=self.Reader({10: 5 * GIB, 11: GIB // 2}))
        slot_sizing.sample_runs(self.sr, rows, reader=self.Reader({10: 4 * GIB}))
        self.assertFalse(slot_sizing.usage_path(self.sr).exists())
        self.assertEqual(slot_sizing.sample_runs(self.sr, rows[1:], reader=self.Reader({}), now=100.0),
                         {"sampled": 0, "settled": 1})
        self.assertEqual(self.usage(), [{"kind": "background", "run_id": "a", "peak_bytes": 5 * GIB,
                                         "ended_at": 100.0}])
        self.assertEqual(slot_sizing.usage_path(self.sr).stat().st_mode & 0o777, 0o600)
        slot_sizing.sample_runs(self.sr, [], reader=self.Reader({}), now=101.0)
        self.assertEqual([u["run_id"] for u in self.usage()], ["a", "b"])
        self.assertEqual(self.usage()[1]["peak_bytes"], GIB)

    def test_slot_ac15_reader_without_process_rss_measures_nothing(self):
        """[SLOT.AC15] no process_rss: no peaks, defaults apply, nothing fails."""
        rows = [{"run_id": "a", "kind": "background", "pid": 10}]
        self.assertEqual(slot_sizing.sample_runs(self.sr, rows, reader=object()), {"sampled": 0, "settled": 0})
        slot_sizing.sample_runs(self.sr, [], reader=object())
        self.assertFalse(slot_sizing.usage_path(self.sr).exists())

    def test_slot_ac16_usage_file_is_bounded(self):
        """[SLOT.AC16] only the newest USAGE_KEEP lines stay."""
        self.write_usage("background", [1] * (slot_sizing.USAGE_KEEP + 20))
        rows = [{"run_id": "z", "kind": "background", "pid": 1}]
        slot_sizing.sample_runs(self.sr, rows, reader=self.Reader({1: GIB}))
        slot_sizing.sample_runs(self.sr, [], reader=self.Reader({}))
        lines = self.usage()
        self.assertEqual(len(lines), slot_sizing.USAGE_KEEP)
        self.assertEqual(lines[-1]["run_id"], "z")

    def test_slot_ac17_macos_parse_helpers(self):
        """[SLOT.AC17] the adapter parses `ps` rows and sums a process tree and group once each."""
        path = REPO / "adapters" / "macos" / "admission" / "reader.py"
        spec = importlib.util.spec_from_file_location("macos_reader_rss", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        text = ("  100     1   100   1000\n  101   100   100   2000\n  102   101   102   4000\n"
                "  200     1   200    500\nbad line\n  x y z w\n")
        table = mod.parse_ps_table(text)
        self.assertEqual(len(table), 4)
        self.assertEqual(table[0], (100, 1, 100, 1000 * 1024))
        self.assertEqual(mod.sum_process_trees(table, [100, 200, 999]), {100: 7000 * 1024, 200: 500 * 1024})
        self.assertEqual(mod.sum_process_trees(table, [102]), {102: 4000 * 1024})
        self.assertEqual(mod.process_rss([]), {})


class NeutralityTests(unittest.TestCase):
    def test_slot_ac18_core_names_no_platform(self):
        """[SLOT.AC18] slot_sizing.py names no platform or tool."""
        text = (REPO / "core" / "workflow" / "slot_sizing.py").read_text(encoding="utf-8").lower()
        for word in ("macos", "darwin", "dingtalk", "claude", "delivery-workflow"):
            self.assertNotIn(word, text)


class TickTests(unittest.TestCase):
    """The autopilot tick feeds the feedback level, measures runs and reports the auto limit."""

    def setUp(self):
        from unittest import mock
        import autopilot
        from dev.tests import test_autopilot_tick as t
        self.autopilot, self.mock, self.t = autopilot, mock, t
        base = t.Base("setUp")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.base = base

    def rss_reader(self, table):
        reader = self.t.Reader()
        reader.process_rss = lambda pids: {p: table[p] for p in pids if p in table}
        self.base.reader = reader
        return reader

    def running(self, run_id="r1"):
        self.base.mk(run_id, "running", pid=os.getpid(), boot_time="boot-1",
                     pid_started_at=self.t.liveness.process_started_at(os.getpid()))

    def level(self):
        return json.loads(slot_sizing.state_path(self.base.sr).read_text())["levels"]["background"]["level"]

    def test_slot_ac19_tick_grows_the_level_and_status_shows_the_bound(self):
        """[SLOT.AC19] healthy ticks raise the level; status prints `auto: bound by ...` and writes nothing."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4, grow_after_ticks=2, reserve_gib=0)})
        b.tick()
        self.assertEqual(json.loads(slot_sizing.state_path(b.sr).read_text())["levels"]["background"],
                         {"level": 1, "healthy": 1})
        b.tick()
        st = self.autopilot.status(b.sr, reader=b.reader)
        self.assertEqual(st["slots"]["background"]["limit"], 2)
        self.assertEqual(st["slots"]["background"]["bound"], "feedback")
        self.assertIn("background 0/2 (auto: bound by feedback)", st["text"])
        self.assertEqual(st["slots"]["chat"], {"used": 0, "limit": 2})
        before = {p: p.read_bytes() for p in b.sr.rglob("*") if p.is_file()}
        self.autopilot.status(b.sr, reader=b.reader)
        self.assertEqual(before, {p: p.read_bytes() for p in b.sr.rglob("*") if p.is_file()})

    def test_slot_ac20_tick_halves_on_pressure_and_never_stops_runs(self):
        """[SLOT.AC20] a pressure warning halves the level; a running run keeps running."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4, grow_after_ticks=1)})
        for _ in range(3):
            b.tick()
        self.assertEqual(self.level(), 4)
        self.running()
        b.reader.pressure = "warning"
        out = b.tick()
        self.assertTrue(out["admission"]["admit"])
        self.assertEqual(self.level(), 2)
        self.assertEqual(b.row("r1")["status"], "running")

    def test_slot_ac21_tick_measures_running_runs_and_settles_peaks(self):
        """[SLOT.AC21] the tick samples running rows through the reader and settles a finished run."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4)})
        self.rss_reader({os.getpid(): 7 * GIB})
        self.running()
        b.tick()
        state = json.loads(slot_sizing.state_path(b.sr).read_text())
        self.assertEqual(state["peaks"]["r1"], {"kind": "background", "peak_bytes": 7 * GIB})
        b.store().transition("r1", ["running"], "done")
        b.tick()
        usage = [json.loads(x) for x in slot_sizing.usage_path(b.sr).read_text().splitlines()]
        self.assertEqual([(u["run_id"], u["peak_bytes"]) for u in usage], [("r1", 7 * GIB)])

    def test_slot_ac22_integer_config_writes_no_sizing_files_in_a_tick(self):
        """[SLOT.AC22] integer slots: a tick leaves no slot-sizing file."""
        b = self.base
        b.config(enabled=True, slots={"background": 2})
        self.running()
        b.tick()
        self.assertFalse(slot_sizing.state_path(b.sr).exists())

    def test_slot_ac23_quota_cap_follows_the_pace_score(self):
        """[SLOT.AC23] negative pace of the pool the tick would use caps background; unknown quota does not."""
        import quota_runs
        import scheduling
        from datetime import datetime, timezone
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        sr = self.base.sr
        self.assertIsNone(self.autopilot._quota_cap(sr, None, now))
        pick = self.mock.patch.object(quota_runs, "quota_pick", return_value={"pool": "p"})
        for surplus, want in ((-0.1, 0), (0.2, None), (None, None)):
            with pick, self.mock.patch.object(scheduling, "pool_summary", return_value={"pace_surplus": surplus}):
                self.assertEqual(self.autopilot._quota_cap(sr, {"pools": {}}, now), want)
        with self.mock.patch.object(quota_runs, "quota_pick", side_effect=RuntimeError("no snapshot")):
            self.assertIsNone(self.autopilot._quota_cap(sr, {"pools": {}}, now))


if __name__ == "__main__":
    unittest.main()
