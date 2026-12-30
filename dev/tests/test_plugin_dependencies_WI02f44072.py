"""Tests for WI-02f44072 / D-b316daef: plugin dependency mechanism, `sysmon` & `scheduling` ports,
bounded depth-2 discovery, `loome plugins list`, and `doctor` plugin checks."""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "install"))

import loome as loome_cli  # noqa: E402
from core.workflow import plugins, scheduling_history, slot_sizing  # noqa: E402
from core.workflow.ports import SchedulingProvider, SysmonProvider  # noqa: E402
from core.workflow.registry import EXCLUSIVE_PORTS, PORTS  # noqa: E402
from loome_install import doctor  # noqa: E402
from loome_install.common import LEDGER_NAME, Scope  # noqa: E402

MODES = ["off", "observe", "suggest", "enforce"]
GATE_SCHEMA = {
    "type": "object",
    "properties": {
        "gates": {
            "type": "object",
            "properties": {
                "protect": {"type": "string", "x-loome-tighten": MODES},
            },
        },
    },
}


def layer(kind: str, section, **kw):
    return plugins.Layer(kind, f"{kind}.json", section, **kw)


def project(section):
    return layer(plugins.PROJECT, section)


class _PluginTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="loome-plugdeps-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)

    def write(
        self,
        pid: str,
        provides=(),
        code: str = "",
        *,
        version: str = "0.1.0",
        requires=None,
        schema=None,
        directory: str | None = None,
        **loome_extra,
    ) -> Path:
        base = self.root / (directory or pid)
        base.mkdir(parents=True, exist_ok=True)
        space = {"id": pid, "requires_core": ">=1,<2", "provides": list(provides), **loome_extra}
        if requires is not None:
            space["requires"] = requires
        if schema is not None:
            (base / "config.schema.json").write_text(json.dumps(schema), encoding="utf-8")
            space["config_schema"] = "config.schema.json"
        (base / "plugin.json").write_text(
            json.dumps({"name": pid, "version": version, "extensions": {"loome": space}}),
            encoding="utf-8",
        )
        if code:
            (base / "impl.py").write_text(code, encoding="utf-8")
        return base

    def resolve(self, *layers):
        return plugins.resolve([("test", self.root)], list(layers))

    def load(self, *layers):
        return plugins.load([("test", self.root)], list(layers))


class SemVerTests(unittest.TestCase):
    """WI-02f44072 / D-b316daef: stdlib SemVer 2.0.0 comparator support."""

    def test_comparators_and_compound_ranges(self) -> None:
        self.assertTrue(plugins.semver_satisfies("0.1.0", ">=0.1.0,<1.0.0"))
        self.assertTrue(plugins.semver_satisfies("0.9.9", ">= 0.1.0 , < 1.0.0"))
        self.assertFalse(plugins.semver_satisfies("1.0.0", ">=0.1.0,<1.0.0"))
        self.assertTrue(plugins.semver_satisfies("1.2.3", "==1.2.3"))
        self.assertFalse(plugins.semver_satisfies("1.2.3", "!=1.2.3"))
        self.assertTrue(plugins.semver_satisfies("1.2.4", ">1.2.3,<=1.2.4"))
        self.assertTrue(plugins.semver_satisfies("1.0.0+build.42", "==1.0.0+other"))

    def test_prerelease_precedence(self) -> None:
        self.assertFalse(plugins.semver_satisfies("1.0.0-alpha.1", ">=1.0.0"))
        self.assertTrue(plugins.semver_satisfies("1.0.0-alpha.1", ">=1.0.0-alpha,<1.0.0"))
        self.assertTrue(plugins.semver_satisfies("1.0.0-beta.2", "<1.0.0-beta.11"))
        self.assertTrue(plugins.semver_satisfies("1.0.0-1", "<1.0.0-alpha"))

    def test_invalid_semver_and_specs_rejected(self) -> None:
        for bad_spec in ("", "   ", "^1.0.0", "~1.0.0", "=1.0.0", "1.0.0", ">=1.0", ">=1.0.0,"):
            with self.assertRaises(plugins.PluginError, msg=bad_spec):
                plugins.semver_satisfies("1.0.0", bad_spec)
        for bad_ver in ("1.0", "1.0.0-", "1.0.0-a..b", "1.0.0-01"):
            with self.assertRaises(plugins.PluginError, msg=bad_ver):
                plugins.semver_satisfies(bad_ver, ">=0.1.0")


class ManifestRequiresTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef: strict canonical `requires` schema validation."""

    def test_valid_requires_parses_canonically(self) -> None:
        base = self.write(
            "tuner",
            requires={
                "ports": [{"port": "sysmon"}, {"port": "scheduling", "optional": True}],
                "plugins": [{"id": "helper", "version": ">=0.2.0,<1.0.0", "optional": True}],
            },
        )
        plugin = plugins.read_manifest(base, "test")
        assert plugin is not None
        self.assertEqual(plugin.reasons, [])
        self.assertEqual(
            plugin.requires.ports,
            (plugins.PortDep("sysmon", False), plugins.PortDep("scheduling", True)),
        )
        self.assertEqual(
            plugin.requires.plugins,
            (plugins.PluginDep("helper", ">=0.2.0,<1.0.0", True),),
        )

    def test_rejects_shorthands_unknown_keys_self_deps_and_duplicates(self) -> None:
        cases = [
            ("req-str", [], "sysmon", "must be an object"),
            ("req-extra", [], {"ports": [], "extra": 1}, "unknown keys in requires"),
            ("port-shorthand", [], {"ports": ["sysmon"]}, "must be an object"),
            ("port-extra", [], {"ports": [{"port": "sysmon", "extra": 1}]}, "unknown keys in requires.ports"),
            ("port-unknown", [], {"ports": [{"port": "nonexistent"}]}, "unknown port"),
            ("port-opt-str", [], {"ports": [{"port": "sysmon", "optional": "yes"}]}, "optional must be true or false"),
            ("port-dup", [], {"ports": [{"port": "sysmon"}, {"port": "sysmon"}]}, "duplicate port"),
            (
                "port-self",
                [{"provider": "sysmon", "impl": "impl:P"}],
                {"ports": [{"port": "sysmon"}]},
                "cannot require port 'sysmon' that it provides",
            ),
            ("plug-shorthand", [], {"plugins": ["foo"]}, "must be an object"),
            ("plug-extra", [], {"plugins": [{"id": "foo", "min": "1.0.0"}]}, "unknown keys in requires.plugins"),
            ("plug-bad-id", [], {"plugins": [{"id": "Bad_ID"}]}, "invalid plugin id"),
            ("plug-self", [], {"plugins": [{"id": "plug-self"}]}, "cannot require itself"),
            ("plug-dup", [], {"plugins": [{"id": "foo"}, {"id": "foo"}]}, "duplicate plugin"),
            ("plug-bad-ver", [], {"plugins": [{"id": "foo", "version": "^0.1.0"}]}, "version range"),
            ("plug-empty-ver", [], {"plugins": [{"id": "foo", "version": ""}]}, "version range"),
            ("plug-opt-int", [], {"plugins": [{"id": "foo", "optional": 1}]}, "optional must be true or false"),
        ]
        for pid, provides, req, want in cases:
            base = self.write(pid, provides, requires=req)
            plugin = plugins.read_manifest(base, "test")
            assert plugin is not None
            self.assertTrue(plugin.reasons, msg=f"{pid} should have failed validation")
            self.assertIn(want, plugin.reasons[0], msg=f"{pid}: {plugin.reasons}")


class StaticDependencyResolutionTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef: plugin-ID deps, port deps, hints, optional degradation, transitive cascade."""

    def test_plugin_id_missing_disabled_version_mismatch_and_satisfied(self) -> None:
        self.write("dep", version="0.5.0")
        self.write("consumer-missing", requires={"plugins": [{"id": "nope"}]})
        self.write("consumer-disabled", requires={"plugins": [{"id": "dep"}]})
        self.write("consumer-ver", requires={"plugins": [{"id": "dep", "version": ">=1.0.0"}]})
        self.write("consumer-ok", requires={"plugins": [{"id": "dep", "version": ">=0.5.0,<1.0.0"}]})

        res1 = self.resolve(project({"enabled": ["consumer-missing", "consumer-disabled"]}))
        self.assertEqual(res1.load_order, [])
        self.assertIn("not installed", res1.plugins["consumer-missing"].reasons[0])
        self.assertIn("disabled", res1.plugins["consumer-disabled"].reasons[0])
        self.assertIn("add 'dep' to plugins.enabled", res1.plugins["consumer-disabled"].reasons[0])

        res2 = self.resolve(project({"enabled": ["consumer-ver", "consumer-ok", "dep"]}))
        self.assertEqual(res2.load_order, ["dep", "consumer-ok"])
        self.assertIn("installed version is 0.5.0", res2.plugins["consumer-ver"].reasons[0])
        self.assertEqual(res2.plugins["consumer-ok"].resolved_deps, {"plugin:dep": ["dep"]})

    def test_port_dep_disabled_hint_ambiguity_and_selection(self) -> None:
        self.write("sysmon-a", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n")
        self.write("sysmon-b", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n")
        self.write("tuner", requires={"ports": [{"port": "sysmon"}]})

        # Installed but disabled candidate hint surfaced cleanly.
        res_off = self.resolve(project({"enabled": ["tuner"]}))
        self.assertEqual(res_off.load_order, [])
        msg = res_off.plugins["tuner"].reasons[0]
        self.assertIn("requires port 'sysmon'", msg)
        self.assertIn("available disabled provider(s): sysmon-a, sysmon-b", msg)

        # Ambiguous when two exclusive providers enabled without selection.
        res_amb = self.resolve(project({"enabled": ["tuner", "sysmon-a", "sysmon-b"]}))
        self.assertEqual(res_amb.load_order, ["sysmon-a", "sysmon-b"])
        self.assertIn("multiple enabled plugins provide it", res_amb.plugins["tuner"].reasons[0])
        self.assertIn("plugins.providers.sysmon", res_amb.plugins["tuner"].reasons[0])

        # Explicit selection resolves ambiguity and orders provider before consumer.
        res_sel = self.load(project({
            "enabled": ["tuner", "sysmon-a", "sysmon-b"],
            "providers": {"sysmon": "sysmon-b"},
        }))
        self.assertEqual(res_sel.problems, [])
        self.assertEqual(res_sel.load_order, ["sysmon-a", "sysmon-b", "tuner"])
        self.assertTrue(res_sel.plugins["tuner"].loaded)
        self.assertEqual(res_sel.plugins["tuner"].resolved_deps, {"port:sysmon": ["sysmon-b"]})

    def test_collect_port_dep_orders_all_providers_before_consumer(self) -> None:
        self.write("t1", [{"provider": "scheduled_task", "impl": "impl:P"}], "P = object()\n")
        self.write("t2", [{"provider": "scheduled_task", "impl": "impl:P"}], "P = object()\n")
        self.write("agg", requires={"ports": [{"port": "scheduled_task"}]})

        res = self.load(project({"enabled": ["agg", "t1", "t2"]}))
        self.assertEqual(res.problems, [])
        self.assertEqual(res.load_order, ["t1", "t2", "agg"])
        self.assertEqual(res.plugins["agg"].resolved_deps, {"port:scheduled_task": ["t1", "t2"]})
        self.assertEqual([pid for pid, _ in res.active_providers("scheduled_task")], ["t1", "t2"])

    def test_transitive_static_failure_and_optional_degradation(self) -> None:
        self.write("b", requires={"plugins": [{"id": "missing-a"}]})
        self.write("c", requires={"plugins": [{"id": "b"}]})
        self.write("opt-user", requires={"plugins": [{"id": "b", "optional": True}],
                                         "ports": [{"port": "sysmon", "optional": True}]})
        self.write("z")

        res = self.load(project({"enabled": ["c", "b", "opt-user", "z"]}))
        self.assertEqual(res.load_order, ["opt-user", "z"])
        self.assertFalse(res.plugins["b"].loaded)
        self.assertFalse(res.plugins["c"].loaded)
        self.assertTrue(res.plugins["opt-user"].loaded)
        self.assertTrue(res.plugins["z"].loaded)
        self.assertEqual(len(res.plugins["opt-user"].degraded_reasons), 2)
        self.assertEqual(len(res.warnings), 2)


class TopologicalOrderTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef: priority-queue Kahn's sort preserving `plugins.enabled` tie-breaking."""

    def test_preserves_enabled_order_for_independent_plugins_and_reorders_dependents(self) -> None:
        for pid in ("a", "b"):
            self.write(pid, [{"point": "polish", "impl": "impl:p"}], f"def p(draft): return draft + {pid!r}\n")
        self.write(
            "c",
            [{"point": "polish", "impl": "impl:p"}],
            "def p(draft): return draft + 'c'\n",
            requires={"plugins": [{"id": "a"}]},
        )

        # Enabled order is c, b, a; c requires a -> b stays before a, a before c => b, a, c.
        res = self.load(project({"enabled": ["c", "b", "a"]}))
        self.assertEqual(res.problems, [])
        self.assertEqual(res.load_order, ["b", "a", "c"])
        self.assertEqual(res.plugins["c"].position, 1)
        self.assertEqual(res.plugins["c"].load_position, 3)
        self.assertEqual(res.registry.call("polish", ctx=None, draft="").value, "bac")

    def test_satisfied_optional_dependency_orders_provider_first(self) -> None:
        self.write("opt-dep", [{"point": "polish", "impl": "impl:p"}], "def p(draft): return draft + 'D'\n")
        self.write(
            "consumer",
            [{"point": "polish", "impl": "impl:p"}],
            "def p(draft): return draft + 'C'\n",
            requires={"plugins": [{"id": "opt-dep", "optional": True}]},
        )
        res = self.load(project({"enabled": ["consumer", "opt-dep"]}))
        self.assertEqual(res.problems, [])
        self.assertEqual(res.warnings, [])
        self.assertEqual(res.load_order, ["opt-dep", "consumer"])
        self.assertEqual(res.registry.call("polish", ctx=None, draft="").value, "DC")


class CycleDetectionTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef: strict DAG cycle detection with exact cycle paths."""

    def test_three_node_cycle_reports_exact_path_and_keeps_unrelated_plugins(self) -> None:
        self.write("a", requires={"plugins": [{"id": "b"}]})
        self.write("b", requires={"plugins": [{"id": "c"}]})
        self.write("c", requires={"plugins": [{"id": "a"}]})
        self.write("downstream-req", requires={"plugins": [{"id": "a"}]})
        self.write("downstream-opt", requires={"plugins": [{"id": "a", "optional": True}]})
        self.write("unrelated")

        res = self.load(project({"enabled": ["a", "b", "c", "downstream-req", "downstream-opt", "unrelated"]}))
        self.assertEqual(res.load_order, ["downstream-opt", "unrelated"])
        for pid in ("a", "b", "c"):
            self.assertFalse(res.plugins[pid].loaded)
            self.assertIn("dependency cycle: a -> b -> c -> a", res.plugins[pid].reasons[0])
        self.assertFalse(res.plugins["downstream-req"].loaded)
        self.assertIn("dependency cycle", res.plugins["downstream-req"].reasons[0])
        self.assertTrue(res.plugins["downstream-opt"].loaded)
        self.assertTrue(res.plugins["downstream-opt"].degraded_reasons)
        self.assertTrue(res.plugins["unrelated"].loaded)

    def test_cycle_through_port_and_optional_edge_rejected(self) -> None:
        self.write("p", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n",
                   requires={"plugins": [{"id": "q", "optional": True}]})
        self.write("q", requires={"ports": [{"port": "sysmon"}]})

        res = self.resolve(project({"enabled": ["p", "q"]}))
        self.assertEqual(res.load_order, [])
        self.assertIn("dependency cycle: p -> q -> p", res.plugins["p"].reasons[0])
        self.assertIn("dependency cycle: p -> q -> p", res.plugins["q"].reasons[0])

    def test_secondary_cycle_revealed_after_pruning_initial_cycle(self) -> None:
        # Cycle 1: c1 <-> c2 (c1 provides sysmon). While c1 is active alongside a (also sysmon),
        # b's optional port:sysmon is ambiguous so a <-> b has no edge yet. After pruning c1 & c2,
        # a becomes sole provider of sysmon and reveals secondary Cycle 2: a <-> b.
        self.write("c1", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n",
                   requires={"plugins": [{"id": "c2"}]})
        self.write("c2", requires={"plugins": [{"id": "c1"}]})
        self.write("a", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n",
                   requires={"plugins": [{"id": "b", "optional": True}]})
        self.write("b", requires={"ports": [{"port": "sysmon", "optional": True}]})
        self.write("unrelated")

        res = self.load(project({"enabled": ["c1", "c2", "a", "b", "unrelated"]}))
        self.assertEqual(res.load_order, ["unrelated"])
        self.assertTrue(res.plugins["unrelated"].loaded)
        for pid in ("c1", "c2"):
            self.assertFalse(res.plugins[pid].loaded)
            self.assertIn("dependency cycle: c1 -> c2 -> c1", res.plugins[pid].reasons[0])
        for pid in ("a", "b"):
            self.assertFalse(res.plugins[pid].loaded)
            self.assertTrue(res.plugins[pid].reasons, msg=f"{pid} must not be silently dropped")
            self.assertIn("dependency cycle: a -> b -> a", res.plugins[pid].reasons[0])


class RuntimeLoadCascadeTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef: runtime import failures cascade to required dependents, degrade optional ones."""

    def test_runtime_failure_cascades_without_importing_required_dependents(self) -> None:
        sentinel = self.root / "imported_marker.txt"
        self.write("broken-dep", [{"provider": "sysmon", "impl": "impl:P"}], "raise RuntimeError('boom')\n")
        self.write(
            "req-by-id",
            [{"point": "record", "impl": "impl:f"}],
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('req-by-id')\ndef f(ctx): return 1\n",
            requires={"plugins": [{"id": "broken-dep"}]},
        )
        self.write(
            "req-by-port",
            [{"point": "record", "impl": "impl:f"}],
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('req-by-port')\ndef f(ctx): return 1\n",
            requires={"ports": [{"port": "sysmon"}]},
        )
        self.write(
            "transitive",
            [{"point": "record", "impl": "impl:f"}],
            f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('transitive')\ndef f(ctx): return 1\n",
            requires={"plugins": [{"id": "req-by-id"}]},
        )
        self.write(
            "opt-by-port",
            [{"point": "record", "impl": "impl:f"}],
            "def f(ctx): return 'degraded-ok'\n",
            requires={"ports": [{"port": "sysmon", "optional": True}]},
        )

        res = self.load(project({"enabled": ["transitive", "req-by-id", "req-by-port", "opt-by-port", "broken-dep"]}))
        self.assertFalse(sentinel.exists(), "required dependents must never be imported after dependency crash")
        self.assertFalse(res.plugins["broken-dep"].loaded)
        self.assertFalse(res.plugins["req-by-id"].loaded)
        self.assertFalse(res.plugins["req-by-port"].loaded)
        self.assertFalse(res.plugins["transitive"].loaded)
        self.assertIn("failed to load", res.plugins["req-by-id"].reasons[0])
        self.assertIn("failed to load", res.plugins["req-by-port"].reasons[0])
        self.assertIn("failed to load", res.plugins["transitive"].reasons[0])

        self.assertTrue(res.plugins["opt-by-port"].loaded)
        self.assertEqual(res.plugins["opt-by-port"].resolved_deps, {"port:sysmon": []})
        self.assertIn("optional port sysmon", res.plugins["opt-by-port"].degraded_reasons[0])
        self.assertEqual(res.registry.call("record", ctx=None).value, [("opt-by-port", "degraded-ok")])

    def test_collect_port_partial_vs_total_runtime_failure(self) -> None:
        self.write("ok-task", [{"provider": "scheduled_task", "impl": "impl:P"}], "P = object()\n")
        self.write("bad-task", [{"provider": "scheduled_task", "impl": "impl:P"}], "raise ImportError('no')\n")
        self.write("consumer", [{"point": "record", "impl": "impl:f"}], "def f(ctx): return 'ok'\n",
                   requires={"ports": [{"port": "scheduled_task"}]})

        # Partial failure: ok-task still satisfies collect port, warning recorded.
        res_partial = self.load(project({"enabled": ["consumer", "ok-task", "bad-task"]}))
        self.assertTrue(res_partial.plugins["consumer"].loaded)
        self.assertEqual(res_partial.plugins["consumer"].resolved_deps, {"port:scheduled_task": ["ok-task"]})
        self.assertTrue(res_partial.plugins["consumer"].degraded_reasons)

        # Total failure: consumer fails closed.
        res_total = self.load(project({"enabled": ["consumer", "bad-task"]}))
        self.assertFalse(res_total.plugins["consumer"].loaded)
        self.assertIn("failed to load", res_total.plugins["consumer"].reasons[0])


class GateTransitiveDisableTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef / D-9e917fe7 Q4: PERSON/MACHINE cannot bypass gates by disabling deps."""

    def setUp(self) -> None:
        super().setUp()
        self.write("sys1", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n")
        self.write("sys2", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n")
        self.write("leaf", requires={"ports": [{"port": "sysmon"}]})
        self.write("mid", requires={"plugins": [{"id": "leaf"}]})
        self.write("opt-helper")
        self.write(
            "gate-plug",
            schema=GATE_SCHEMA,
            requires={"plugins": [{"id": "mid"}, {"id": "opt-helper", "optional": True}]},
        )

    def test_person_and_machine_cannot_disable_transitive_required_plugin_or_sole_port_provider(self) -> None:
        base = project({"enabled": ["gate-plug", "mid", "leaf", "sys1", "opt-helper"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            for target in ("mid", "leaf", "sys1"):
                res = self.load(base, layer(kind, {"disabled": [target]}))
                self.assertTrue(res.plugins[target].loaded, msg=f"{kind} must not disable {target}")
                self.assertTrue(res.plugins["gate-plug"].loaded)
                self.assertTrue(
                    any("required by gate-bearing plugin gate-plug" in p for p in res.problems),
                    msg=res.problems,
                )

        # Optional dependency CAN be disabled by PERSON without breaking gate-plug.
        res_opt = self.load(base, layer(plugins.PERSON, {"disabled": ["opt-helper"]}))
        self.assertFalse(res_opt.plugins["opt-helper"].loaded)
        self.assertTrue(res_opt.plugins["gate-plug"].loaded)
        self.assertEqual(res_opt.problems, [])

        # PROJECT layer MAY disable a required dependency of a gate plugin.
        res_proj = self.load(base, project({"disabled": ["mid"]}))
        self.assertFalse(res_proj.plugins["mid"].loaded)
        self.assertFalse(res_proj.plugins["gate-plug"].loaded)

    def test_two_port_providers_allow_disabling_one_but_block_disabling_last_or_selected(self) -> None:
        both = project({"enabled": ["gate-plug", "mid", "leaf", "sys1", "sys2"]})
        # Disabling sys1 leaves sys2 as sole provider -> allowed.
        res_one = self.load(both, layer(plugins.PERSON, {"disabled": ["sys1"]}))
        self.assertFalse(res_one.plugins["sys1"].loaded)
        self.assertTrue(res_one.plugins["sys2"].loaded)
        self.assertTrue(res_one.plugins["gate-plug"].loaded)
        self.assertEqual(res_one.problems, [])

        # Disabling both sys1 and sys2 -> sys1 disabled, sys2 protected as last surviving provider.
        res_both = self.load(both, layer(plugins.PERSON, {"disabled": ["sys1", "sys2"]}))
        self.assertFalse(res_both.plugins["sys1"].loaded)
        self.assertTrue(res_both.plugins["sys2"].loaded)
        self.assertTrue(res_both.plugins["gate-plug"].loaded)
        self.assertTrue(any("sys2 is required by gate-bearing plugin gate-plug" in p for p in res_both.problems))

        # When sys1 is explicitly selected via providers.sysmon, disabling sys1 is blocked.
        sel = project({"enabled": ["gate-plug", "mid", "leaf", "sys1", "sys2"],
                       "providers": {"sysmon": "sys1"}})
        res_sel = self.load(sel, layer(plugins.PERSON, {"disabled": ["sys1"]}))
        self.assertTrue(res_sel.plugins["sys1"].loaded)
        self.assertTrue(res_sel.plugins["gate-plug"].loaded)
        self.assertTrue(any("sys1 is required by gate-bearing plugin gate-plug" in p for p in res_sel.problems))

    def test_broken_or_unsatisfiable_second_provider_cannot_bypass_gate_protection(self) -> None:
        # Provider 1 is viable and depends on `sys1-dep`.
        self.write("sys1-dep")
        self.write(
            "sys-viable",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"plugins": [{"id": "sys1-dep"}]},
        )
        # Case A: second provider has an invalid manifest (bad requires after provides).
        self.write(
            "sys-bad-manifest",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"ports": ["shorthand-invalid"]},
        )
        # Case B: second provider has a config validation error (missing required config key).
        self.write(
            "sys-bad-config",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            schema={"type": "object", "required": ["api_key"], "properties": {"api_key": {"type": "string"}}},
        )
        # Case C: second provider has an unsatisfied required plugin dependency.
        self.write(
            "sys-missing-dep",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"plugins": [{"id": "does-not-exist"}]},
        )

        for broken in ("sys-bad-manifest", "sys-bad-config", "sys-missing-dep"):
            base = project({"enabled": ["gate-plug", "mid", "leaf", "sys-viable", "sys1-dep", broken]})
            for kind in (plugins.PERSON, plugins.MACHINE):
                for target in ("sys-viable", "sys1-dep"):
                    res = self.load(base, layer(kind, {"disabled": [target]}))
                    self.assertTrue(
                        res.plugins[target].loaded,
                        msg=f"{kind} must not disable {target} when only alternative {broken} is non-viable",
                    )
                    self.assertTrue(res.plugins["gate-plug"].loaded)
                    self.assertTrue(
                        any(f"{target} is required by gate-bearing plugin gate-plug" in p for p in res.problems),
                        msg=res.problems,
                    )

    def test_duplicate_non_project_disable_ids_emit_single_problem(self) -> None:
        base = project({"enabled": ["gate-plug", "mid", "leaf", "sys1"]})
        res = self.load(
            base,
            layer(plugins.PERSON, {"disabled": ["mid", "mid"]}),
            layer(plugins.MACHINE, {"disabled": ["mid"]}),
        )
        matches = [p for p in res.problems if "mid is required by gate-bearing plugin gate-plug" in p]
        self.assertEqual(len(matches), 1, msg=res.problems)

    def test_person_and_machine_cannot_bypass_gates_via_providers_or_extra_enabled(self) -> None:
        self.write("plain")
        self.write(
            "sys-broken",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"plugins": [{"id": "missing-dep"}]},
        )
        base = project({"enabled": ["gate-plug", "mid", "leaf", "sys1", "plain", "sys-broken"]})

        # Vector 1: non-PROJECT plugins.providers.<port> pointing to missing, disabled, non-providing, or broken id.
        for kind in (plugins.PERSON, plugins.MACHINE):
            for bad_target in ("nonexistent", "sys2", "plain", "sys-broken"):
                res = self.load(base, layer(kind, {"providers": {"sysmon": bad_target}}))
                self.assertTrue(
                    res.plugins["gate-plug"].loaded,
                    msg=f"{kind} setting providers.sysmon={bad_target!r} must not drop gate-plug",
                )
                self.assertTrue(res.plugins["sys1"].loaded)
                self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
                self.assertTrue(
                    any(f"plugins.providers.sysmon: {bad_target!r}" in p and "gate-plug" in p for p in res.problems),
                    msg=res.problems,
                )

        # Vector 2: non-PROJECT plugins.enabled adding a second viable provider for a PROJECT-unambiguous
        # gate-required exclusive port must not make the port ambiguous and drop gate-plug.
        proj_only = project({"enabled": ["gate-plug", "mid", "leaf", "sys1"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            res = self.load(proj_only, layer(kind, {"enabled": ["sys2"]}))
            self.assertTrue(
                res.plugins["gate-plug"].loaded,
                msg=f"{kind} enabling extra sysmon provider must not drop gate-plug",
            )
            self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
            self.assertTrue(
                any("enabling sys2" in p and "gate-plug" in p for p in res.problems),
                msg=res.problems,
            )

        # Legitimate switch: PERSON enables viable sys2 AND explicitly selects sys2 -> allowed cleanly.
        res_ok = self.load(
            proj_only,
            layer(plugins.PERSON, {"enabled": ["sys2"], "providers": {"sysmon": "sys2"}}),
        )
        self.assertEqual(res_ok.problems, [])
        self.assertTrue(res_ok.plugins["gate-plug"].loaded)
        self.assertEqual([p for p, _ in res_ok.providers["sysmon"]], ["sys2"])

    def test_provider_override_to_ambiguous_target_rejected_for_gate_port(self) -> None:
        # PROJECT enables gate-direct (requires sysmon), sys1, and sched1.
        # PERSON/MACHINE enables sys-ambig (provides sysmon, requires unselected exclusive scheduling)
        # + sched2 (making scheduling ambiguous) and selects providers.sysmon = "sys-ambig".
        self.write("gate-direct", schema=GATE_SCHEMA, requires={"ports": [{"port": "sysmon"}]})
        self.write("sched1", [{"provider": "scheduling", "impl": "impl:P"}], "P = object()\n")
        self.write("sched2", [{"provider": "scheduling", "impl": "impl:P"}], "P = object()\n")
        self.write(
            "sys-ambig",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"ports": [{"port": "scheduling"}]},
        )
        base = project({"enabled": ["gate-direct", "sys1", "sched1"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            res = self.load(
                base,
                layer(kind, {"enabled": ["sys-ambig", "sched2"], "providers": {"sysmon": "sys-ambig"}}),
            )
            self.assertTrue(
                res.plugins["gate-direct"].loaded,
                msg=f"{kind} override to ambiguous-dep sys-ambig must not drop gate-direct",
            )
            self.assertTrue(res.plugins["sys1"].loaded)
            self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
            self.assertTrue(
                any("plugins.providers.sysmon: 'sys-ambig'" in p and "gate-direct" in p for p in res.problems),
                msg=res.problems,
            )

    def test_enabled_plus_disabled_ambiguity_bypass_blocked_direct_and_transitive(self) -> None:
        # PERSON/MACHINE enables two extra providers (sys2, sys3) and disables
        # PROJECT's sole provider (sys1) without selecting providers.sysmon.
        self.write("sys3", [{"provider": "sysmon", "impl": "impl:P"}], "P = object()\n")

        # Direct: gate-direct -> port:sysmon (PROJECT enables sys1).
        self.write("gate-direct", schema=GATE_SCHEMA, requires={"ports": [{"port": "sysmon"}]})
        direct_base = project({"enabled": ["gate-direct", "sys1"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            res = self.load(
                direct_base,
                layer(kind, {"enabled": ["sys2", "sys3"], "disabled": ["sys1"]}),
            )
            self.assertTrue(res.plugins["sys1"].loaded, msg=f"{kind} must not disable sys1 (direct)")
            self.assertTrue(res.plugins["gate-direct"].loaded)
            self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
            self.assertTrue(
                any("sys1 is required by gate-bearing plugin gate-direct" in p for p in res.problems),
                msg=res.problems,
            )

        # Transitive: gate-trans -> port:scheduling -> sched-mid -> port:sysmon (PROJECT enables sys1).
        self.write(
            "sched-mid",
            [{"provider": "scheduling", "impl": "impl:P"}],
            "P = object()\n",
            requires={"ports": [{"port": "sysmon"}]},
        )
        self.write("gate-trans", schema=GATE_SCHEMA, requires={"ports": [{"port": "scheduling"}]})
        trans_base = project({"enabled": ["gate-trans", "sched-mid", "sys1"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            res = self.load(
                trans_base,
                layer(kind, {"enabled": ["sys2", "sys3"], "disabled": ["sys1"]}),
            )
            self.assertTrue(res.plugins["sys1"].loaded, msg=f"{kind} must not disable sys1 (transitive)")
            self.assertTrue(res.plugins["sched-mid"].loaded)
            self.assertTrue(res.plugins["gate-trans"].loaded)
            self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
            self.assertTrue(
                any("sys1 is required by gate-bearing plugin gate-trans" in p for p in res.problems),
                msg=res.problems,
            )

    def test_indirect_viability_cannot_make_gate_port_ambiguous(self) -> None:
        # Dormant PROJECT alternative providers must not turn a PROJECT-unambiguous gate-required
        # exclusive port ambiguous when PERSON/MACHINE supplies a missing dependency or config key.
        self.write("gate-direct", schema=GATE_SCHEMA, requires={"ports": [{"port": "sysmon"}]})
        self.write("helper")
        self.write(
            "sys-dormant-dep",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"plugins": [{"id": "helper"}]},
        )
        self.write(
            "sys-dormant-cfg",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            schema={"type": "object", "required": ["api_key"], "properties": {"api_key": {"type": "string"}}},
        )

        # (a) Enabling a missing dependency of a dormant PROJECT alternative provider.
        dep_base = project({"enabled": ["gate-direct", "sys1", "sys-dormant-dep"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            res = self.load(dep_base, layer(kind, {"enabled": ["helper"]}))
            self.assertTrue(res.plugins["gate-direct"].loaded, msg=f"{kind}: {res.problems}")
            self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
            self.assertTrue(
                any("sys-dormant-dep" in p and "keeping project provider 'sys1'" in p for p in res.problems),
                msg=res.problems,
            )

        # (b) Supplying a missing required config key of a dormant PROJECT alternative provider.
        cfg_base = project({"enabled": ["gate-direct", "sys1", "sys-dormant-cfg"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            res = self.load(cfg_base, layer(kind, {"config": {"sys-dormant-cfg": {"api_key": "k"}}}))
            self.assertTrue(res.plugins["gate-direct"].loaded, msg=f"{kind}: {res.problems}")
            self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])
            self.assertTrue(
                any("sys-dormant-cfg" in p and "keeping project provider 'sys1'" in p for p in res.problems),
                msg=res.problems,
            )

    def test_transitively_ambiguous_alternative_provider_pruned_before_consumer(self) -> None:
        # An alternative sysmon provider whose dependency chain hits an unselected exclusive port
        # (scheduling: sched1 vs sched2) is pruned before consumers resolve sysmon.
        self.write("gate-direct", schema=GATE_SCHEMA, requires={"ports": [{"port": "sysmon"}]})
        self.write("plain-consumer", requires={"ports": [{"port": "sysmon"}]})
        self.write("sched1", [{"provider": "scheduling", "impl": "impl:P"}], "P = object()\n")
        self.write("sched2", [{"provider": "scheduling", "impl": "impl:P"}], "P = object()\n")
        self.write("mid-sched", requires={"ports": [{"port": "scheduling"}]})
        self.write(
            "sys-bad",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"plugins": [{"id": "mid-sched"}]},
        )

        # Normal non-gate consumer resolves sysmon cleanly to sys1.
        res_plain = self.load(
            project({"enabled": ["plain-consumer", "sys1", "sched1", "sys-bad", "mid-sched", "sched2"]})
        )
        self.assertTrue(res_plain.plugins["plain-consumer"].loaded, msg=res_plain.problems)
        self.assertFalse(res_plain.plugins["mid-sched"].loaded)
        self.assertFalse(res_plain.plugins["sys-bad"].loaded)
        self.assertEqual([p for p, _ in res_plain.providers["sysmon"]], ["sys1"])

        # Gate-bearing consumer stays loaded via sys1 when PERSON/MACHINE enables the transitively
        # ambiguous chain (with or without a providers.sysmon override attempt).
        gate_base = project({"enabled": ["gate-direct", "sys1", "sched1"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            for extra_section in (
                {"enabled": ["sys-bad", "mid-sched", "sched2"]},
                {"enabled": ["sys-bad", "mid-sched", "sched2"], "providers": {"sysmon": "sys-bad"}},
            ):
                res = self.load(gate_base, layer(kind, extra_section))
                self.assertTrue(res.plugins["gate-direct"].loaded, msg=f"{kind} {extra_section}: {res.problems}")
                self.assertFalse(res.plugins["mid-sched"].loaded)
                self.assertFalse(res.plugins["sys-bad"].loaded)
                self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])

    def test_cyclic_alternative_provider_pruned_before_ambiguity_check(self) -> None:
        # An alternative sysmon provider trapped in a dependency cycle is pruned before ambiguity
        # checks so consumers still resolve sysmon cleanly to the viable provider.
        self.write("gate-direct", schema=GATE_SCHEMA, requires={"ports": [{"port": "sysmon"}]})
        self.write("plain-consumer", requires={"ports": [{"port": "sysmon"}]})
        self.write(
            "sys-cyc",
            [{"provider": "sysmon", "impl": "impl:P"}],
            "P = object()\n",
            requires={"plugins": [{"id": "cyc-partner"}]},
        )
        self.write("cyc-partner", requires={"plugins": [{"id": "sys-cyc"}]})

        # Normal non-gate consumer resolves sysmon cleanly to sys1.
        res_plain = self.load(
            project({"enabled": ["plain-consumer", "sys1", "sys-cyc", "cyc-partner"]})
        )
        self.assertTrue(res_plain.plugins["plain-consumer"].loaded, msg=res_plain.problems)
        self.assertFalse(res_plain.plugins["sys-cyc"].loaded)
        self.assertFalse(res_plain.plugins["cyc-partner"].loaded)
        self.assertIn("dependency cycle", res_plain.plugins["sys-cyc"].reasons[0])
        self.assertEqual([p for p, _ in res_plain.providers["sysmon"]], ["sys1"])

        # Gate-bearing consumer stays loaded via sys1 when PERSON/MACHINE enables a cyclic provider
        # (with or without a providers.sysmon override attempt).
        gate_base = project({"enabled": ["gate-direct", "sys1"]})
        for kind in (plugins.PERSON, plugins.MACHINE):
            for extra_section in (
                {"enabled": ["sys-cyc", "cyc-partner"]},
                {"enabled": ["sys-cyc", "cyc-partner"], "providers": {"sysmon": "sys-cyc"}},
            ):
                res = self.load(gate_base, layer(kind, extra_section))
                self.assertTrue(res.plugins["gate-direct"].loaded, msg=f"{kind} {extra_section}: {res.problems}")
                self.assertFalse(res.plugins["sys-cyc"].loaded)
                self.assertFalse(res.plugins["cyc-partner"].loaded)
                self.assertEqual([p for p, _ in res.providers["sysmon"]], ["sys1"])


class AdaptersAndPortsTests(_PluginTestBase):
    """WI-02f44072 / D-b316daef: depth-2 discovery, `sysmon` & `scheduling` ports, real adapters."""

    def test_ports_registered_as_exclusive(self) -> None:
        self.assertIn("sysmon", EXCLUSIVE_PORTS)
        self.assertIn("scheduling", EXCLUSIVE_PORTS)
        self.assertIn("sysmon", PORTS)
        self.assertIn("scheduling", PORTS)

    def test_bounded_depth2_discovery_skips_depth3_and_hidden_dirs(self) -> None:
        self.write("depth1")
        self.write("depth2", directory="group/depth2")
        self.write("depth3", directory="group/sub/depth3")
        self.write("hidden", directory=".git/hidden")
        self.write("pycache-plug", directory="__pycache__/plug")
        # Depth-1 plugin containing a nested plugin.json should not descend into its subdir.
        self.write("parent", directory="parent")
        self.write("child", directory="parent/child")

        found, probs = plugins.discover([("test", self.root)])
        self.assertEqual(probs, [])
        self.assertEqual(sorted(found), ["depth1", "depth2", "parent"])

    def test_discover_skips_symlinks_and_root_escape(self) -> None:
        outside = Path(tempfile.mkdtemp(prefix="loome-outside-plug-")).resolve()
        self.addCleanup(shutil.rmtree, outside, True)
        ext_plugin = outside / "escaped"
        ext_plugin.mkdir()
        ext_manifest = ext_plugin / "plugin.json"
        ext_manifest.write_text(
            json.dumps({
                "name": "escaped",
                "version": "0.1.0",
                "extensions": {"loome": {"id": "escaped", "requires_core": ">=1,<2", "provides": []}},
            }),
            encoding="utf-8",
        )
        self.write("safe")
        # Symlinked depth-1 dir escaping root.
        (self.root / "sym-d1").symlink_to(ext_plugin, target_is_directory=True)
        # Symlinked depth-2 dir escaping root.
        (self.root / "group").mkdir()
        (self.root / "group" / "sym-d2").symlink_to(ext_plugin, target_is_directory=True)
        # Real depth-1 and depth-2 dirs containing symlinked plugin.json escaping root.
        (self.root / "sym-manifest-d1").mkdir()
        (self.root / "sym-manifest-d1" / "plugin.json").symlink_to(ext_manifest)
        (self.root / "group" / "sym-manifest-d2").mkdir()
        (self.root / "group" / "sym-manifest-d2" / "plugin.json").symlink_to(ext_manifest)

        found, probs = plugins.discover([("test", self.root)])
        self.assertEqual(probs, [])
        self.assertEqual(sorted(found), ["safe"])

        # Symlinked root itself is refused.
        sym_root = outside / "sym-root"
        sym_root.symlink_to(self.root, target_is_directory=True)
        found_sym, probs_sym = plugins.discover([("sym", sym_root)])
        self.assertEqual((found_sym, probs_sym), ({}, []))

    def test_bundled_adapters_discover_and_load_with_stub_dependent(self) -> None:
        # Discover real repo adapters (including depth-2 adapters/macos/sysmon and depth-1 adapters/scheduling).
        found, probs = plugins.discover([("adapters", REPO / "adapters")])
        self.assertEqual(probs, [])
        self.assertIn("macos-sysmon", found)
        self.assertIn("scheduling", found)

        # Stub scheduling-tuner depending on BOTH new exclusive ports.
        self.write(
            "stub-tuner",
            [{"provider": "scheduled_task", "impl": "impl:PROVIDER"}],
            "class StubTuner:\n    plugin_id = 'stub-tuner'\nPROVIDER = StubTuner()\n",
            requires={"ports": [{"port": "sysmon"}, {"port": "scheduling"}]},
        )

        # List stub-tuner FIRST in enabled to prove topological sort moves providers ahead of it.
        res = plugins.load(
            [("adapters", REPO / "adapters"), ("test", self.root)],
            [project({"enabled": ["stub-tuner", "macos-sysmon", "scheduling"]})],
        )
        self.assertEqual(res.problems, [])
        self.assertEqual(res.warnings, [])
        self.assertEqual(res.load_order, ["macos-sysmon", "scheduling", "stub-tuner"])
        self.assertTrue(res.plugins["macos-sysmon"].loaded)
        self.assertTrue(res.plugins["scheduling"].loaded)
        self.assertTrue(res.plugins["stub-tuner"].loaded)

        sysmon_prov = res.provider("sysmon")
        sched_prov = res.provider("scheduling")
        self.assertIsInstance(sysmon_prov, SysmonProvider)
        self.assertIsInstance(sched_prov, SchedulingProvider)
        assert sysmon_prov is not None and sched_prov is not None
        self.assertEqual(sysmon_prov.plugin_id, "macos-sysmon")
        self.assertEqual(sched_prov.plugin_id, "scheduling")

        # Exercise both providers against an isolated temp state root (zero real HOME writes).
        sr = self.root / "state"
        sr.mkdir()

        class _FakeReader:
            def read(self, state_root=None):
                return {"ram": 32 * 1024**3, "compressed": 1024**3, "pressure": "normal", "load_1m": 1.5, "cpu_count": 8}

            def boot_time(self):
                return "boot-test"

        snap = sysmon_prov.collect_sample(sr, now_s=1000.0, reader=_FakeReader(), runner=lambda *a: "")
        self.assertEqual(snap["plugin"], "macos-sysmon")
        self.assertEqual(len(sysmon_prov.load_history(sr)), 1)
        self.assertEqual(sysmon_prov.summarize(sr)["sample_count"], 1)

        rec = scheduling_history.build_record(now=1000.0, admit=True, started=1)
        scheduling_history.append_record(sr, rec)
        usage_file = slot_sizing.usage_path(sr)
        usage_file.parent.mkdir(parents=True, exist_ok=True)
        usage_file.write_text(
            "\n".join([
                json.dumps({"kind": "background", "run_id": "r0", "peak_bytes": 1 * 1024**3, "ended_at": 990.0}),
                '{"kind": "background", "run_id": "nan-row", "peak_bytes": NaN, "ended_at": 995.0}',
                '{"kind": "background", "run_id": "inf-row", "peak_bytes": Infinity, "ended_at": 996.0}',
                '{"kind": "background", "run_id": "ninf-row", "peak_bytes": -Infinity, "ended_at": 997.0}',
                json.dumps({"kind": "background", "run_id": "r1", "peak_bytes": 2 * 1024**3, "ended_at": 1000.0}),
            ]) + "\n",
            encoding="utf-8",
        )

        self.assertEqual(len(sched_prov.load_history(sr)), 1)
        summary = sched_prov.summarize_history(sr, window_min=60, now=1010.0)
        self.assertEqual(summary["total_ticks"], 1)
        usage = sched_prov.load_run_usage(sr, kind="background")
        self.assertEqual([u["run_id"] for u in usage], ["r0", "r1"])
        self.assertEqual(sched_prov.load_run_usage(sr, kind="background", limit=0), [])
        self.assertEqual([u["run_id"] for u in sched_prov.load_run_usage(sr, kind="background", limit=1)], ["r1"])
        sizing_state = sched_prov.slot_sizing_state(sr, readings={"ram": 32 * 1024**3})
        self.assertIn("background", sizing_state["kinds"])
        self.assertEqual(sizing_state["kinds"]["background"]["mode"], "fixed")
        cfg_snap = sched_prov.active_config(sr)
        self.assertIn("slots", cfg_snap)


class CliAndDoctorTests(unittest.TestCase):
    """WI-02f44072 / D-b316daef: `loome.py plugins list` and `doctor.plugin_checks()` with fake HOME."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="loome-cli-plug-")
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name).resolve()
        self.install_root = self.home / ".loome"
        (self.install_root / "local").mkdir(parents=True)
        (self.install_root / "user" / "plugins").mkdir(parents=True)
        (self.install_root / LEDGER_NAME).write_text(json.dumps({"files": {}}), encoding="utf-8")
        self.scope = Scope("user", self.home, self.install_root)

    def _write_user_plugin(self, pid: str, **loome) -> None:
        d = self.install_root / "user" / "plugins" / pid
        d.mkdir(parents=True, exist_ok=True)
        space = {"id": pid, "requires_core": ">=1,<2", "provides": [], **loome}
        (d / "plugin.json").write_text(
            json.dumps({"name": pid, "version": "0.1.0", "extensions": {"loome": space}}),
            encoding="utf-8",
        )

    def test_plugins_list_json_and_text_and_doctor_diagnostics(self) -> None:
        # Plugin requiring sysmon (installed in adapters, disabled) + optional missing plugin.
        self._write_user_plugin(
            "demo-tuner",
            requires={
                "ports": [{"port": "sysmon"}],
                "plugins": [{"id": "opt-extra", "optional": True}],
            },
        )
        self._write_user_plugin(
            "opt-only",
            requires={"ports": [{"port": "sysmon", "optional": True}]},
        )
        proj_cfg = self.home / "proj" / ".loome" / "config" / "project.json"
        proj_cfg.parent.mkdir(parents=True)
        proj_cfg.write_text(
            json.dumps({"plugins": {"enabled": ["demo-tuner", "opt-only"]}}),
            encoding="utf-8",
        )

        # CLI `plugins list --json`
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex")}):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = loome_cli.main(["plugins", "list", "--user", "--project", str(proj_cfg), "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            by_id = {p["id"]: p for p in data["plugins"]}
            self.assertIn("macos-sysmon", by_id)
            self.assertIn("scheduling", by_id)
            self.assertIn("demo-tuner", by_id)
            self.assertIn("available disabled provider(s): macos-sysmon", "\n".join(by_id["demo-tuner"]["reasons"]))
            self.assertEqual(data["load_order"], ["opt-only"])
            self.assertTrue(any("optional requires port 'sysmon'" in w for w in data["warnings"]))

            # CLI human-readable output
            buf_txt = io.StringIO()
            with mock.patch("sys.stdout", buf_txt):
                rc_txt = loome_cli.main(["plugins", "list", "--user", "--project", str(proj_cfg)])
            self.assertEqual(rc_txt, 0)
            txt = buf_txt.getvalue()
            self.assertIn("demo-tuner", txt)
            self.assertIn("PROBLEM demo-tuner:", txt)
            self.assertIn("WARN    opt-only:", txt)

            # Now enable macos-sysmon in project.json and verify doctor.plugin_checks() passes cleanly!
            proj_cfg.write_text(
                json.dumps({"plugins": {"enabled": ["demo-tuner", "opt-only", "macos-sysmon"]}}),
                encoding="utf-8",
            )
            (self.install_root / "local" / "restored-clones.json").write_text(
                json.dumps({"clones": [str(self.home / "proj")]}),
                encoding="utf-8",
            )
            probs, warns = doctor.plugin_checks(self.scope, code_root=REPO)
            self.assertEqual(probs, [])
            self.assertTrue(any("demo-tuner: optional requires plugin 'opt-extra'" in w for w in warns))

            # Verify no bytecode was written into user plugin directory.
            self.assertEqual(list((self.install_root / "user" / "plugins").rglob("__pycache__")), [])

            # Symlinked --project path is refused cleanly before resolving.
            sym_proj = self.home / "proj-link.json"
            sym_proj.symlink_to(proj_cfg)
            err_buf = io.StringIO()
            with mock.patch("sys.stderr", err_buf):
                rc_sym = loome_cli.main(["plugins", "list", "--user", "--project", str(sym_proj)])
            self.assertEqual(rc_sym, 2)
            self.assertIn("refusing symlinked path", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
