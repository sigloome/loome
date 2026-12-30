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
        self.clock = 1_000_000.0

    def lim(self, kind="background", config=None, readings=HEALTHY, **kw):
        return slot_sizing.limit(kind, state_root=self.sr, config=config, readings=readings, **kw)

    def tick_n(self, n, config, readings=HEALTHY, admitted=True, kind="background", step=1200, **kw):
        """`n` recorded ticks, `step` seconds apart (the default is past the 15 min swap window)."""
        for _ in range(n):
            self.clock += step
            out = self.lim(kind, config, readings, record=True, admitted=admitted, now=self.clock, **kw)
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
        """[SLOT.AC5] critical pressure, configured compressed >= 75% of the threshold and swap growth >= 50% each halve."""
        base_c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        comp_c = {**base_c, "admission": {**base_c["admission"], "compressed_max_pct_of_ram": 40}}
        for name, c, bad in (("pressure", base_c, {"pressure": "critical"}),
                             ("compressed", comp_c, {"compressed": int(0.76 * 0.40 * 64 * GIB)}),
                             ("swap", base_c, {"swap_used": int(0.5 * GIB)})):
            with self.subTest(name):
                slot_sizing.state_path(self.sr).unlink(missing_ok=True)
                (self.sr / "workflow" / "admission-samples.jsonl").unlink(missing_ok=True)
                self.tick_n(3 * 7, c)  # 1 -> 8
                self.assertEqual(self.level(), 8)
                (self.sr / "workflow").mkdir(parents=True, exist_ok=True)
                (self.sr / "workflow" / "admission-samples.jsonl").write_text(
                    json.dumps({"t": self.clock + 1200 - 60, "swap_used": 0}) + "\n")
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
        """[SLOT.AC5] compressed just under 75% of an explicit threshold does not halve."""
        c = cfg(background=auto(min=1, max=8))
        c = {**c, "admission": {**c["admission"], "compressed_max_pct_of_ram": 40}}
        self.tick_n(3, c)
        self.tick_n(1, c, readings={**HEALTHY, "compressed": int(0.74 * 0.40 * 64 * GIB)})
        self.assertEqual(self.level(), 2)

    def test_slot_ac5c_default_config_ignores_high_compressed_memory(self):
        """[SLOT.AC5] with default admission config, high compressed memory does not trigger early_pressure or halve."""
        from core.workflow import admission
        c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        high_comp = {**HEALTHY, "compressed": int(0.50 * 64 * GIB)}
        self.assertEqual(admission.early_pressure(c["admission"], high_comp, self.sr, self.clock), [])
        self.tick_n(3, c, readings=high_comp)
        self.assertEqual(self.level(), 2)

    def test_slot_ac5d_warning_pressure_does_not_trigger_early_pressure_or_halve(self):
        """[D-f2a234f8] pressure='warning' does not trigger early_pressure or halve feedback slots."""
        from core.workflow import admission
        c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        warn = {**HEALTHY, "pressure": "warning"}
        self.assertEqual(admission.early_pressure(c["admission"], warn, self.sr, self.clock), [])
        self.tick_n(3 * 3, c, readings=HEALTHY)
        self.assertEqual(self.level(), 4)
        self.tick_n(1, c, readings=warn)
        self.assertEqual(self.level(), 4)
        self.tick_n(2, c, readings=warn)
        self.assertEqual(self.level(), 5)

    def test_crash_protection_swap_used_early_pressure_at_75_pct(self):
        """[D-9d1085dc] swap_used >= 75% of swap_used_max_gib triggers early_pressure and halves feedback."""
        from core.workflow import admission
        c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        adm = c["admission"]
        # Default swap_used_max_gib=12 -> 75% is 9 GiB
        self.assertEqual(admission.early_pressure(adm, {**HEALTHY, "swap_used": int(8.9 * GIB)}, self.sr, self.clock), [])
        signs = admission.early_pressure(adm, {**HEALTHY, "swap_used": 9 * GIB}, self.sr, self.clock)
        self.assertEqual(len(signs), 1)
        self.assertIn("75%", signs[0])
        self.assertEqual(admission.early_pressure({**adm, "swap_used_max_gib": None}, {**HEALTHY, "swap_used": 10 * GIB}, self.sr, self.clock), [])

        self.tick_n(3 * 7, c)
        self.assertEqual(self.level(), 8)
        self.tick_n(1, c, readings={**HEALTHY, "swap_used": 9 * GIB})
        self.assertEqual(self.level(), 4)

    def test_slot_ac6_denied_admission_halves(self):
        """[SLOT.AC6] [WI-8958909f] denied admission without early pressure debounces 2 ticks before halving; floor min."""
        c = cfg(background=auto(min=2, max=8))
        self.tick_n(3 * 6, c)
        self.assertEqual(self.level(), 8)
        # Single transient denial (no early pressure signs) does not collapse level.
        self.tick_n(1, c, admitted=False)
        self.assertEqual(self.level(), 8)
        state = json.loads(slot_sizing.state_path(self.sr).read_text())["levels"]["background"]
        self.assertEqual(state["unhealthy"], 1)
        # A subsequent healthy tick resets the unhealthy counter.
        self.tick_n(1, c, admitted=True)
        state = json.loads(slot_sizing.state_path(self.sr).read_text())["levels"]["background"]
        self.assertEqual((state["level"], state["unhealthy"]), (8, 0))
        # Two consecutive denied ticks halve level to 4 and reset healthy/unhealthy.
        self.tick_n(1, c, admitted=False)
        self.assertEqual(self.level(), 8)
        self.tick_n(1, c, admitted=False)
        state = json.loads(slot_sizing.state_path(self.sr).read_text())["levels"]["background"]
        self.assertEqual((state["level"], state["healthy"], state["unhealthy"]), (4, 0, 0))
        # Repeated denials still clamp at min.
        self.tick_n(6, c, admitted=False, readings={})
        self.assertEqual(self.level(), 2)

    def test_wi_8958909f_immediate_pressure_still_halves_on_first_tick(self):
        """[WI-8958909f] [D-dd216e3c] early pressure signs still halve immediately on the 1st tick."""
        c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        self.tick_n(3 * 7, c)
        self.assertEqual(self.level(), 8)
        self.tick_n(1, c, admitted=False, readings={**HEALTHY, "pressure": "critical"})
        state = json.loads(slot_sizing.state_path(self.sr).read_text())["levels"]["background"]
        self.assertEqual((state["level"], state["healthy"], state["unhealthy"]), (4, 0, 0))

    def test_wi_8958909f_unhealthy_edge_cases(self):
        """[WI-8958909f] unhealthy resets on no-demand/window ticks; bad or missing values normalize to 0."""
        c = cfg(background=auto(min=1, max=8, reserve_gib=0, default_run_gib=1))
        path = slot_sizing.state_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Healthy tick with no demand still resets unhealthy from 1 to 0.
        self.tick_n(1, c, admitted=True, running=1, waiting=2)
        self.tick_n(1, c, admitted=False, running=1, waiting=2)
        self.assertEqual(json.loads(path.read_text())["levels"]["background"]["unhealthy"], 1)
        self.tick_n(1, c, admitted=True, running=0, waiting=0)
        self.assertEqual(json.loads(path.read_text())["levels"]["background"]["unhealthy"], 0)
        # Healthy tick inside swap_window_min resets unhealthy from 1 to 0 without advancing healthy.
        self.tick_n(1, c, admitted=True, running=1, waiting=2)
        before_healthy = json.loads(path.read_text())["levels"]["background"]["healthy"]
        self.tick_n(1, c, step=60, admitted=False, running=1, waiting=2)
        self.assertEqual(json.loads(path.read_text())["levels"]["background"]["unhealthy"], 1)
        self.tick_n(1, c, step=60, admitted=True, running=1, waiting=2)
        state = json.loads(path.read_text())["levels"]["background"]
        self.assertEqual((state["healthy"], state["unhealthy"]), (before_healthy, 0))
        # Corrupted non-int or negative unhealthy values normalize to 0 (no immediate collapse).
        for bad in ("bad", True, -2):
            with self.subTest(unhealthy=bad):
                path.write_text(json.dumps({"levels": {"background": {"level": 6, "healthy": 1, "unhealthy": bad}}}))
                self.tick_n(1, c, admitted=False)
                state = json.loads(path.read_text())["levels"]["background"]
                self.assertEqual((state["level"], state["unhealthy"]), (6, 1))
        # Legacy entry missing "unhealthy" debounces properly on the first transient denial.
        path.write_text(json.dumps({"levels": {"background": {"level": 6, "healthy": 1}}}))
        self.tick_n(1, c, admitted=False)
        state = json.loads(path.read_text())["levels"]["background"]
        self.assertEqual((state["level"], state["unhealthy"]), (6, 1))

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


class DefaultsTests(Case):
    def test_slot_ac42_every_kind_has_an_explicit_run_estimate(self):
        """[SLOT.AC42] the estimate table covers every default slot kind; scheduled is 4 GiB."""
        self.assertEqual(set(autopilot_config.SLOT_DEFAULT_RUN_GIB), set(autopilot_config.DEFAULTS["slots"]))
        self.assertEqual(autopilot_config.SLOT_DEFAULT_RUN_GIB["scheduled"], 4)
        doc = (REPO / "docs" / "design" / "autopilot-and-hitl-loop.md").read_text(encoding="utf-8")
        self.assertIn("Defaults: background 1, chat 2, scheduled 1", doc)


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
        self.assertEqual(autopilot_config.DEFAULTS["slots"], {"background": 1, "chat": 2, "scheduled": 1})
        got = self.load({"background": auto(max=4, reserve_gib=8), "chat": 3})
        self.assertEqual(got["slots"]["chat"], 3)
        self.assertEqual(slot_sizing.spec("background", got)["reserve_gib"], 8)
        self.assertEqual(slot_sizing.spec("chat", {"slots": {"chat": {"mode": "auto", "max": 4}}})["min"], 2)

    def test_slot_ac24_fixed_form_accepts_what_int_accepted(self):
        """[SLOT.AC24] non-object values keep the old int() semantics ("2", 2.0, true)."""
        got = self.load({"background": "2", "chat": 3.0, "scheduled": True})
        self.assertEqual([slot_sizing.limit(k, state_root=self.sr, config=got)
                          for k in ("background", "chat", "scheduled")], [2, 3, 1])
        self.assertTrue(slot_sizing.is_enabled("background", got))

    def test_slot_ac41_unknown_keys_and_null_load_as_on_main(self):
        """[SLOT.AC41] only object values of known kinds are validated; `_note` and null never disable autopilot."""
        got = self.load({"background": 2, "_note": "why", "_x": {"mode": "nonsense"}, "chat": None})
        self.assertEqual(got["slots"]["background"], 2)
        self.assertFalse(slot_sizing.any_auto(got))
        self.assertEqual(slot_sizing.limit("chat", state_root=self.sr, config=got), 2)  # null: the kind's default
        self.assertEqual(slot_sizing.limit("background", state_root=self.sr, config=got), 2)
        self.assertTrue(slot_sizing.is_enabled("chat", got))
        # a value `int()` cannot read loads (as on main) and fails where it is used, like main's `int()` did
        got = self.load({"background": "many"})
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            slot_sizing.limit("background", state_root=self.sr, config=got)

    def test_slot_ac13_bad_values_raise_clear_errors(self):
        """[SLOT.AC13] bad slots values give an AutopilotConfigError naming the key."""
        bad = [
            ({"scheduled": {"max": 2}}, "slots.scheduled.mode"),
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


class ReviewFixTests(Case):
    """Review round: demand and rate of healthy ticks, robust state, labels, shared helpers."""

    def test_slot_ac26_growth_needs_demand(self):
        """[SLOT.AC26] a tick has demand only when running + waiting exceeds the level."""
        c = cfg(background=auto(min=1, max=8, grow_after_ticks=1))
        self.tick_n(3, c, running=0, waiting=0)
        self.tick_n(3, c, running=0, waiting=1)  # one waiting item fits the free slot
        self.tick_n(3, c, running=1, waiting=0)  # the slot is busy, nobody waits
        self.assertEqual(self.lim(config=c), 1)
        self.tick_n(1, c, running=1, waiting=1)  # one running and one more waiting: a second slot would be used
        self.assertEqual(self.lim(config=c), 2)
        self.tick_n(1, c, running=1, waiting=1)  # level 2 has room for both
        self.assertEqual(self.lim(config=c), 2)
        self.tick_n(1, c, running=2, waiting=1)
        self.assertEqual(self.lim(config=c), 3)

    def test_slot_ac49_level_does_not_climb_while_another_layer_binds(self):
        """[SLOT.AC49] growth needs device and quota to allow more than the level; halving is unchanged."""
        c = cfg(background=auto(min=1, max=8, grow_after_ticks=1))
        busy = {"running": 9, "waiting": 9}
        self.tick_n(5, c, quota_cap=0, **busy)
        self.assertEqual(self.level(), 1)
        self.tick_n(2, c, **busy)  # the cap cleared: one step per counted tick
        self.assertEqual(self.level(), 3)
        slot_sizing.state_path(self.sr).unlink()
        small = {**HEALTHY, "ram": 40 * GIB}  # (40 - 16) / 6 = 4
        self.tick_n(10, c, readings=small, **busy)
        self.assertEqual(self.level(), 4)
        self.tick_n(1, c, readings={**small, "pressure": "critical"}, **busy)
        self.assertEqual(self.level(), 2)

    def test_slot_ac27_growth_is_rate_limited_by_the_swap_window(self):
        """[SLOT.AC27][WI-02f44072][D-b316daef] at most one healthy tick per grow_window_min (default 5m); halving is not rate limited."""
        c = cfg(background=auto(min=1, max=8, grow_after_ticks=1))
        busy = {"running": 3, "waiting": 5}
        self.tick_n(5, c, step=60, **busy)  # a wake burst: one minute apart (< 5m window)
        self.assertEqual(self.lim(config=c), 2)
        self.tick_n(1, c, step=5 * 60, **busy)  # 5m later counts a new healthy tick
        self.assertEqual(self.lim(config=c), 3)
        self.tick_n(1, c, step=60, readings={**HEALTHY, "pressure": "critical"})
        self.assertEqual(self.level(), 1)

    def test_wi02f44072_grow_window_decoupled_from_swap_window_and_light_cpu_step_down(self):
        """[WI-02f44072][D-b316daef] 5m grow_window_min allows 1->2 recovery in ~15m (not 45m) and light CPU step-down does not halve AIMD."""
        c = cfg(background=auto(min=1, max=4, grow_after_ticks=3))
        busy = {"running": 2, "waiting": 3}
        # Single-tick light CPU step-down (78% all-core, 100% top-tier) must not halve or block healthy growth.
        light_cpu = {**HEALTHY, "all_cpu_active_pct": 78.0, "cpu_pct": 78.0, "top_tier_active_pct": 100.0, "thermal_pressure": 0}
        self.tick_n(3, c, step=5 * 60, readings=light_cpu, **busy)
        self.assertEqual(self.level(), 2)
        # Another light CPU tick keeps level=2 (never halves).
        self.tick_n(1, c, step=5 * 60, readings=light_cpu, **busy)
        self.assertEqual(self.level(), 2)
        # Custom grow_window_min is honored and invalid values fail validation.
        c_custom = cfg(background=auto(min=1, max=4, grow_after_ticks=1, grow_window_min=10))
        slot_sizing.state_path(self.sr).unlink()
        self.tick_n(1, c_custom, step=60, **busy)
        self.assertEqual(self.level(), 2)
        self.tick_n(1, c_custom, step=5 * 60, **busy)  # < 10m -> no growth yet
        self.assertEqual(self.level(), 2)
        self.tick_n(1, c_custom, step=5 * 60, **busy)  # >= 10m -> grows
        self.assertEqual(self.level(), 3)
        for bad_gw in (0, -5, True, "5", float("nan")):
            with self.subTest(bad_gw=bad_gw):
                with self.assertRaises(autopilot_config.AutopilotConfigError):
                    autopilot_config.parse_slot("background", auto(grow_window_min=bad_gw))

    def test_slot_ac28_malformed_state_entries_are_dropped(self):
        """[SLOT.AC28] junk in slot-sizing.json never raises; sampling carries on."""
        path = slot_sizing.state_path(self.sr)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"levels": {"background": "x", "chat": {"level": "a"}},
                                    "peaks": {"r1": 5, "r2": {"kind": "background", "peak_bytes": "abc"},
                                              "r3": {"kind": "chat", "peak_bytes": GIB}}}))
        c = cfg(background=auto())
        self.assertEqual(self.lim(config=c, record=True, now=self.clock), 1)
        reader = MeasuringTests.Reader({7: 2 * GIB})
        slot_sizing.sample_runs(self.sr, [{"run_id": "r2", "kind": "background", "pid": 7}], reader=reader)
        peaks = json.loads(path.read_text())["peaks"]
        self.assertEqual(peaks, {"r2": {"kind": "background", "peak_bytes": 2 * GIB}})

    def test_slot_ac29_label_names_the_cause_when_min_applies(self):
        """[SLOT.AC29] min because of quota or a zero device capacity says so."""
        c = cfg(background=auto(min=1, max=8))
        q = slot_sizing.explain("background", state_root=self.sr, config=c, readings=HEALTHY, quota_cap=0)
        self.assertEqual(slot_sizing.label(q), "auto: bound by min (quota)")
        tiny = slot_sizing.explain("background", state_root=self.sr, config=c, readings={**HEALTHY, "ram": 8 * GIB})
        self.assertEqual(slot_sizing.label(tiny), "auto: bound by min (device)")

    def test_slot_ac30_early_pressure_respects_a_disabled_pressure_rule(self):
        """[SLOT.AC30] pause_on_pressure null/"off" means even critical pressure is no early sign; warning is never an early sign."""
        from core.workflow import admission
        adm = autopilot_config.DEFAULTS["admission"]
        self.assertEqual(admission.early_pressure(adm, {**HEALTHY, "pressure": "warning"}, self.sr, 1e6), [])
        crit = {**HEALTHY, "pressure": "critical"}
        self.assertTrue(admission.early_pressure(adm, crit, self.sr, 1e6))
        for off in (None, "off"):
            self.assertEqual(admission.early_pressure({**adm, "pause_on_pressure": off}, crit, self.sr, 1e6), [])

    def test_slot_ac31_swap_window_helper_is_shared(self):
        """[SLOT.AC31] one helper picks the baseline samples: the newest before the window plus those inside."""
        from core.workflow import admission
        samples = [{"t": 10.0, "swap_used": 5}, {"t": 50.0, "swap_used": 7}, {"t": 900.0, "swap_used": 9},
                   {"t": 2000.0, "swap_used": 1}]
        kept = admission.swap_window_samples(samples, 1000.0, 600.0)
        self.assertEqual([x["t"] for x in kept], [50.0, 900.0])
        self.assertEqual(admission.swap_window_samples([], 1000.0, 600.0), [])
        self.assertTrue(callable(admission.epoch))
        self.assertEqual(admission.epoch(12.5), 12.5)

    def test_slot_ac32_same_run_peaks_merge_across_resumes(self):
        """[SLOT.AC32] a run that leaves running and returns keeps one usage line with the larger peak."""
        row = [{"run_id": "a", "kind": "background", "pid": 10}]
        for gib, ended in ((3, 100.0), (5, 200.0), (4, 300.0)):
            slot_sizing.sample_runs(self.sr, row, reader=MeasuringTests.Reader({10: gib * GIB}))
            slot_sizing.sample_runs(self.sr, [], reader=MeasuringTests.Reader({}), now=ended)
        lines = [json.loads(x) for x in slot_sizing.usage_path(self.sr).read_text().splitlines()]
        self.assertEqual([(u["run_id"], u["peak_bytes"]) for u in lines], [("a", 5 * GIB)])

    def test_slot_ac33_usage_history_is_capped_per_kind(self):
        """[SLOT.AC33] a busy kind cannot push another kind's history out of the file."""
        path = slot_sizing.usage_path(self.sr)
        path.parent.mkdir(parents=True)
        path.write_text("".join(json.dumps({"kind": "chat", "run_id": f"c{i}", "peak_bytes": GIB, "ended_at": i})
                                + "\n" for i in range(5)))
        for i in range(slot_sizing.USAGE_KEEP + 5):
            slot_sizing.sample_runs(self.sr, [{"run_id": f"b{i}", "kind": "background", "pid": 1}],
                                    reader=MeasuringTests.Reader({1: GIB}))
        slot_sizing.sample_runs(self.sr, [], reader=MeasuringTests.Reader({}))
        kinds = [json.loads(x)["kind"] for x in path.read_text().splitlines()]
        self.assertEqual((kinds.count("chat"), kinds.count("background")), (5, slot_sizing.USAGE_KEEP))

    def test_slot_ac34_no_private_admission_calls(self):
        """[SLOT.AC34] slot_sizing uses admission's public helpers only."""
        text = (REPO / "core" / "workflow" / "slot_sizing.py").read_text(encoding="utf-8")
        self.assertNotIn("admission._", text)

    def test_slot_ac35_any_auto(self):
        """[SLOT.AC35] any_auto tells the tick whether sizing has anything to do."""
        self.assertFalse(slot_sizing.any_auto(cfg()))
        self.assertTrue(slot_sizing.any_auto(cfg(chat={"mode": "auto", "max": 3})))


class QuotaRunsTests(Case):
    """Run start and resume-due honour the quota cap and read the machine outside the scheduling lock."""

    def setUp(self):
        super().setUp()
        import quota_runs
        from unittest import mock
        self.qr, self.mock = quota_runs, mock
        path = autopilot_config.config_path(self.sr)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"slots": {"background": auto(min=1, max=8, grow_after_ticks=1)}}))
        # level 8 and plenty of RAM, so only the quota can hold the limit down
        slot_sizing.state_path(self.sr).parent.mkdir(parents=True, exist_ok=True)
        slot_sizing.state_path(self.sr).write_text(json.dumps({"levels": {"background": {"level": 8, "healthy": 0}}}))
        patcher = mock.patch.object(slot_sizing.admission, "read_readings", return_value=HEALTHY)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_slot_ac37_slot_limit_applies_the_quota_cap(self):
        """[SLOT.AC37] slot_limit holds auto background at min while quota is capped; scheduled is never capped."""
        with self.mock.patch.object(self.qr, "quota_cap", return_value=None), \
                self.mock.patch.object(self.qr, "load_config", return_value={"pools": {}}):
            self.assertEqual(self.qr.slot_limit(self.sr, "background"), 8)
        with self.mock.patch.object(self.qr, "quota_cap", return_value=0), \
                self.mock.patch.object(self.qr, "load_config", return_value={"pools": {}}):
            self.assertEqual(self.qr.slot_limit(self.sr, "background"), 1)
            self.assertEqual(self.qr.slot_limit(self.sr, "scheduled"), 1)

    def test_slot_ac38_resume_due_sizes_slots_before_taking_the_scheduling_lock(self):
        """[SLOT.AC38] no slot_limit (reader calls) while leases.Lock is held in resume_due."""
        held, seen = [], []

        class Lock:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                held.append(1)

            def __exit__(self, *a):
                held.pop()

        def fake_limit(state_root, kind, **kw):
            seen.append((kind, bool(held)))
            return 1

        self.waiting_row("w1", "background")
        with self.mock.patch.object(self.qr.leases, "Lock", Lock), \
                self.mock.patch.object(self.qr, "slot_limit", fake_limit), \
                self.mock.patch.object(self.qr, "_resume_claimed", return_value={}):
            self.qr.resume_due(self.sr, {"auto_continue": {"enabled": True}})
        self.assertTrue(seen)
        self.assertFalse(any(h for _kind, h in seen))

    def waiting_row(self, run_id, kind):
        from core.workflow.run_store import RunStore, default_db_path
        RunStore(default_db_path(self.sr)).create_run(
            run_id, kind=kind, status="waiting", wait_reason="quota", resume_after="2020-01-01T00:00:00Z",
            start_args={"autopilot": {}})

    def test_slot_ac47_resume_due_sizes_only_the_kinds_it_needs(self):
        """[SLOT.AC47] an unreadable `scheduled` value does not stop a background resume."""
        path = autopilot_config.config_path(self.sr)
        path.write_text(json.dumps({"slots": {"background": 2, "scheduled": "many"}}))
        self.waiting_row("w1", "background")
        with self.mock.patch.object(self.qr, "_resume_claimed", return_value={"ok": True}):
            out = self.qr.resume_due(self.sr, {"auto_continue": {"enabled": True}})
        self.assertEqual(out["resumed"], {"ok": True})


class MeasurableRowsTests(unittest.TestCase):
    def test_slot_ac36_only_unshared_verified_pids_are_sampled(self):
        """[SLOT.AC36] a pid shared by rows (the bot's), without a start time or not matching is skipped."""
        import autopilot
        from core.workflow import liveness
        me, started = os.getpid(), liveness.process_started_at(os.getpid())
        rows = [
            {"run_id": "ok", "kind": "background", "pid": me, "pid_started_at": started},
            {"run_id": "s1", "kind": "chat", "pid": 4242, "pid_started_at": "x"},
            {"run_id": "s2", "kind": "chat", "pid": 4242, "pid_started_at": "x"},
            {"run_id": "reused", "kind": "background", "pid": os.getppid(), "pid_started_at": "Thu Jan  1 00:00:00 1970"},
            {"run_id": "unknown", "kind": "background", "pid": os.getppid(), "pid_started_at": None},
            {"run_id": "nopid", "kind": "background", "pid": None},
        ]
        got = {r["run_id"]: r["pid"] for r in autopilot._measurable_rows(rows)}
        # every row stays listed (its peak is still settled); only "ok" keeps a pid to measure
        self.assertEqual(got, {"ok": me, "s1": None, "s2": None, "reused": None, "unknown": None, "nopid": None})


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

    ONE_REPO = {"id": "i1", "repos": ["repo"], "title": "t"}

    def work(self, *items):
        """tick() keywords: ready intake items, all repos resolvable."""
        return {"intake_ready": lambda: [dict(i) for i in items], "resolve_repo": lambda name: Path("/nonexistent")}

    def tick_at(self, i, **kw):
        """A tick `i` x 20 min after the first: past the swap window, so each counts as its own sample."""
        import datetime as dt
        return self.base.tick(now=dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=20 * i), **kw)

    def test_slot_ac19_tick_grows_the_level_and_status_shows_the_bound(self):
        """[SLOT.AC19] healthy ticks raise the level; status prints `auto: bound by ...` and writes nothing."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4, grow_after_ticks=2, reserve_gib=0)})
        self.running()  # demand: one running and one startable item waiting beyond level 1
        self.tick_at(0, **self.work(self.ONE_REPO))
        entry = json.loads(slot_sizing.state_path(b.sr).read_text())["levels"]["background"]
        self.assertEqual((entry["level"], entry["healthy"]), (1, 1))
        self.tick_at(1, **self.work(self.ONE_REPO))
        st = self.autopilot.status(b.sr, reader=b.reader)
        self.assertEqual(st["slots"]["background"]["limit"], 2)
        self.assertEqual(st["slots"]["background"]["bound"], "feedback")
        self.assertIn("background 1/2 (auto: bound by feedback)", st["text"])
        self.assertEqual(st["slots"]["chat"], {"used": 0, "limit": 2})
        before = {p: p.read_bytes() for p in b.sr.rglob("*") if p.is_file()}
        self.autopilot.status(b.sr, reader=b.reader)
        self.assertEqual(before, {p: p.read_bytes() for p in b.sr.rglob("*") if p.is_file()})

    def test_slot_ac20_tick_halves_on_pressure_and_never_stops_runs(self):
        """[SLOT.AC20] warning pressure leaves level unchanged; early swap pressure halves the level and running runs stay running."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4, grow_after_ticks=1, reserve_gib=0)})
        for i in range(4):
            self.running(f"r{i}")  # demand at every level up to 4
        for i in range(3):
            self.tick_at(i, **self.work(self.ONE_REPO))
        self.assertEqual(self.level(), 4)
        b.reader.pressure = "warning"
        out_warn = self.tick_at(3, **self.work(self.ONE_REPO))
        self.assertTrue(out_warn["admission"]["admit"])
        self.assertEqual(self.level(), 4)
        b.reader.pressure = "normal"
        orig_read = b.reader.read
        b.reader.read = lambda: {**orig_read(), "swap_used": int(0.5 * GIB)}
        out = self.tick_at(4, **self.work(self.ONE_REPO))
        self.assertTrue(out["admission"]["admit"])
        self.assertEqual(self.level(), 2)
        self.assertEqual(b.row("r1")["status"], "running")

    def test_slot_ac25_idle_ticks_do_not_grow_the_level(self):
        """[SLOT.AC25] a tick with nothing running and nothing waiting is not counted as healthy."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4, grow_after_ticks=1)})
        for i in range(3):
            self.tick_at(i)
        self.assertEqual(self.level(), 1)

    def test_slot_ac39_unstartable_or_unmoved_work_is_not_demand(self):
        """[SLOT.AC39] an item with an unresolvable repo, or one startable item with a free slot, never raises the level; 2 resolvable repos count as demand."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=8, grow_after_ticks=1)})
        for i in range(4):  # one startable item, nothing running: the free slot takes it, no more is needed
            self.tick_at(i, **self.work(self.ONE_REPO))
        self.assertEqual(self.level(), 1)
        unresolved = {"intake_ready": lambda: [dict(self.ONE_REPO)], "resolve_repo": lambda name: None}
        self.running()
        for i in range(4, 8):
            self.tick_at(i, **unresolved)
        self.assertEqual(self.level(), 1)
        partial_unresolved = {
            "intake_ready": lambda: [{"id": "im", "repos": ["a", "missing"], "title": "partial"}],
            "resolve_repo": lambda name: None if name == "missing" else Path("/nonexistent"),
        }
        for i in range(8, 12):
            self.tick_at(i, **partial_unresolved)
        self.assertEqual(self.level(), 1)
        # 2 resolvable repos DO count as demand when 1 run is already running
        two = {"id": "i2", "repos": ["a", "b"], "title": "two repos"}
        self.tick_at(12, **self.work(two))
        self.assertEqual(self.level(), 2)

    def test_slot_ac43_full_chat_grows_although_chat_never_queues(self):
        """[SLOT.AC43] a full chat slot denies instead of queueing, so chat grows when its level is full."""
        b = self.base
        b.config(enabled=True, slots={"chat": auto(min=2, max=4, grow_after_ticks=1)})
        for i, expected in enumerate((2, 3, 3)):  # one running: room left; two: full; then room again
            if i < 2:
                b.store().create_run(f"c{i}", kind="chat", status="running")
            self.tick_at(i)
            self.assertEqual(json.loads(slot_sizing.state_path(b.sr).read_text())["levels"]["chat"]["level"], expected)

    def tick_survives(self, slots, background_starts=True):
        """A full tick with these `slots` returns, writes last_tick and (when asked) starts nothing."""
        b = self.base
        b.config(enabled=True, slots=slots)
        out = self.tick_at(0, **self.work(self.ONE_REPO))
        self.assertTrue(self.autopilot.last_tick_path(b.sr).exists())
        return out

    def test_slot_ac44_unreadable_background_value_is_a_phase_error_not_a_crash(self):
        """[SLOT.AC44] "many" or [2] under slots.background: errors recorded, nothing started, last_tick written."""
        for bad in ("many", [2]):
            with self.subTest(bad=bad):
                b = self.base
                b.launched.clear()
                out = self.tick_survives({"background": bad})
                self.assertTrue(out["errors"])
                self.assertEqual(b.launched, [])
                self.assertEqual(out["started"], [])

    def test_slot_ac45_unreadable_chat_or_scheduled_does_not_stop_background_sizing(self):
        """[SLOT.AC45] a bad chat or scheduled value never stops the tick or background sizing."""
        for kind in ("chat", "scheduled"):
            with self.subTest(kind=kind):
                self.tick_survives({"background": auto(min=1, max=4), kind: "many"})
                self.assertIn("background", json.loads(slot_sizing.state_path(self.base.sr).read_text())["levels"])
                slot_sizing.state_path(self.base.sr).unlink()

    def test_slot_ac46_queued_chat_rows_are_not_demand(self):
        """[SLOT.AC46] stale queued chat rows do not raise chat; only the one assumed request counts."""
        b = self.base
        b.config(enabled=True, slots={"chat": auto(min=2, max=6, grow_after_ticks=1)})
        for i in range(5):
            b.store().create_run(f"q{i}", kind="chat", status="queued")
        for i in range(3):
            self.tick_at(i)
        self.assertEqual(json.loads(slot_sizing.state_path(b.sr).read_text())["levels"]["chat"]["level"], 2)

    def test_slot_ac48_tick_does_not_grow_while_quota_holds_runs_back(self):
        """[SLOT.AC48] with the quota cap active the level stays; it then grows one step per tick."""
        import quota_runs
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=8, grow_after_ticks=1, reserve_gib=0)})
        self.running()
        items = [dict(self.ONE_REPO, id=f"i{n}") for n in range(10)]
        with self.mock.patch.object(quota_runs, "quota_cap", return_value=0):
            for i in range(4):
                self.tick_at(i, **self.work(*items))
        self.assertEqual(self.level(), 1)
        for i, want in ((4, 2), (5, 3)):
            self.tick_at(i, **self.work(*items))
            self.assertEqual(self.level(), want)

    def test_slot_ac40_intake_is_read_for_demand_only_when_background_is_auto(self):
        """[SLOT.AC40] with background fixed, sizing never reads the intake."""
        b = self.base
        b.config(enabled=True, slots={"background": 0, "chat": {"mode": "auto", "max": 4}})
        calls = []
        self.tick_at(0, intake_ready=lambda: calls.append(1) or [], resolve_repo=lambda n: None)
        self.assertEqual(calls, [])

    def test_slot_ac21_tick_measures_running_runs_and_settles_peaks(self):
        """[SLOT.AC21] the tick samples running rows through the reader and settles a finished run."""
        b = self.base
        b.config(enabled=True, slots={"background": auto(min=1, max=4)})
        self.rss_reader({os.getpid(): 7 * GIB})
        self.running()
        self.tick_at(0)
        state = json.loads(slot_sizing.state_path(b.sr).read_text())
        self.assertEqual(state["peaks"]["r1"], {"kind": "background", "peak_bytes": 7 * GIB})
        b.store().transition("r1", ["running"], "done")
        self.tick_at(1)
        usage = [json.loads(x) for x in slot_sizing.usage_path(b.sr).read_text().splitlines()]
        self.assertEqual([(u["run_id"], u["peak_bytes"]) for u in usage], [("r1", 7 * GIB)])

    def test_slot_ac22_integer_config_writes_no_sizing_files_in_a_tick(self):
        """[SLOT.AC22] integer slots: a tick leaves no slot-sizing file."""
        b = self.base
        b.config(enabled=True, slots={"background": 2})
        calls = []
        b.reader.process_rss = lambda pids: calls.append(pids) or {p: GIB for p in pids}
        self.running()
        b.tick()
        self.assertEqual(calls, [])
        self.assertFalse(slot_sizing.state_path(b.sr).exists())
        self.assertFalse(slot_sizing.usage_path(b.sr).exists())

    def real_cap(self, snap):
        """quota_cap against a real snapshot file, balancing on, one pool `p`."""
        import quota_runs
        from datetime import datetime, timezone
        sr = Path(tempfile.mkdtemp(dir=self.base.tmp))
        if snap is not None:
            d = quota_runs.sched_dir(sr)
            d.mkdir(parents=True)
            (d / "quota.json").write_text(json.dumps({"refreshed_at": "2026-06-01T00:00:00Z", **snap}))
        sched = {"pools": {"p": {"host": "h", "enabled": True, "primary": True}},
                 "task_types": {"implement": ["p"]}, "balancing": {"enabled": True}}
        return quota_runs.quota_cap(sr, sched, datetime(2026, 6, 1, 0, 5, tzinfo=timezone.utc))

    def test_slot_ac23_quota_cap_follows_the_pace_score(self):
        """[SLOT.AC23] negative pace of the pool the tick would use caps background; unknown quota does not."""
        import quota_runs
        import scheduling
        from datetime import datetime, timezone
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        sr = self.base.sr
        cap = quota_runs.quota_cap
        self.assertIsNone(cap(sr, None, now))
        pick = self.mock.patch.object(quota_runs, "quota_pick", return_value={"pool": "p"})
        for surplus, want in ((-0.1, 0), (0.2, None), (None, None)):
            with pick, self.mock.patch.object(scheduling, "pool_summary", return_value={"pace_surplus": surplus}):
                self.assertEqual(cap(sr, {"pools": {}}, now), want)
        with self.mock.patch.object(quota_runs, "quota_pick", side_effect=RuntimeError("no snapshot")):
            self.assertIsNone(cap(sr, {"pools": {}}, now))
        # every pool exhausted (rejected, none eligible): cap; no pools configured: unknown, no cap
        with self.mock.patch.object(quota_runs, "quota_pick",
                                    return_value={"pool": None, "rejected": [{"pool": "p", "reason": "5h"}]}):
            self.assertEqual(cap(sr, {"pools": {}}, now), 0)
        with self.mock.patch.object(quota_runs, "quota_pick", return_value={"pool": None, "rejected": []}):
            self.assertIsNone(cap(sr, {"pools": {}}, now))
        self.assertIsNone(self.real_cap({"errors": {"p": "boom"}, "buckets": []}))  # failed probe: unknown
        exhausted = {"errors": {}, "buckets": [{"pool": "p", "window": "5h", "remaining_fraction": 0.0,
                                                "reset_at": "2026-06-01T03:00:00Z", "read_at": "2026-06-01T00:00:00Z"}]}
        self.assertEqual(self.real_cap(exhausted), 0)  # a known exhausted pool
        self.assertIsNone(self.real_cap(None))  # no snapshot
        # the task type is the caller's choice
        with self.mock.patch.object(quota_runs, "quota_pick", return_value={"pool": None}) as pick2:
            cap(sr, {"pools": {}}, now, task_type="repro")
            self.assertEqual(pick2.call_args.args[2], "repro")


if __name__ == "__main__":
    unittest.main()
