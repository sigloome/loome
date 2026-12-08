"""The minimal plugin contract: registry, manifest, config layers and loading (IN-980fbf76)."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from plugin_harness import call_point, stub_context  # noqa: E402

from core.runner.port import RunnerRequest  # noqa: E402
from core.workflow import plugins  # noqa: E402
from core.workflow.registry import PluginBlocked, Registry  # noqa: E402

MODES = ["off", "observe", "suggest", "enforce"]
SCHEMA = {
    "type": "object",
    "properties": {
        "gates": {"type": "object", "properties": {
            "edit": {"type": "string", "x-loome-tighten": MODES},
            "extra": {"type": "string", "x-loome-tighten": MODES, "x-loome-optional": True},
        }},
        "strict": {"type": "boolean", "default": False, "x-loome-tighten": True},
        "limit": {"type": "integer", "default": 3, "minimum": 1},
    },
}


def layer(kind, section, **kw):
    return plugins.Layer(kind, f"{kind}.json", section, **kw)


def project(section):
    return layer(plugins.PROJECT, section)


class RegistryTests(unittest.TestCase):
    def test_runs_in_registration_order_and_chains(self):
        reg = Registry()
        reg.register("a", [("polish", lambda draft: draft + "a")])
        reg.register("b", [("polish", lambda ctx, draft: draft + "b")])
        self.assertEqual(reg.call("polish", ctx=None, draft="-").value, "-ab")

    def test_argument_mismatch_registers_nothing_of_the_plugin(self):
        reg = Registry()
        with self.assertRaisesRegex(ValueError, "'other'"):
            reg.register("a", [("record", lambda ctx: 1), ("prepare", lambda other: 1)])
        self.assertEqual(reg.implementations("record"), [])
        with self.assertRaisesRegex(ValueError, "unknown extension point"):
            reg.register("a", [("sanitize", lambda ctx: 1)])

    def test_authorize_runs_all_and_any_deny_or_error_wins(self):
        reg, seen = Registry(), []

        def broken(ctx):
            raise RuntimeError("boom")

        reg.register("deny", [("authorize", lambda ctx: False)])
        reg.register("broken", [("authorize", broken)])
        reg.register("last", [("authorize", lambda ctx: seen.append(1) or True)])
        with self.assertLogs("loome.plugins", "WARNING"):
            got = reg.call("authorize", ctx=None)
        self.assertEqual((got.value, got.denied_by, seen), (False, ["deny", "broken"], [1]))
        silent = Registry()
        silent.register("none", [("authorize", lambda ctx: None)])
        self.assertFalse(silent.call("authorize", ctx=None).value)
        self.assertTrue(Registry().call("authorize", ctx=None).value)

    def test_skip_and_block_policies(self):
        def broken(ctx):
            raise RuntimeError("boom")

        reg = Registry()
        reg.register("broken", [("record", broken), ("prepare", broken)])
        reg.register("ok", [("record", lambda ctx: "note")])
        with self.assertLogs("loome.plugins", "WARNING"):
            got = reg.call("record", ctx=None)
            self.assertEqual(got.value, [("ok", "note")])
            self.assertEqual(got.errors[0][0], "broken")
            with self.assertRaises(PluginBlocked):
                reg.call("prepare", ctx=None)

    def test_runner_request_may_only_add(self):
        base = RunnerRequest(prompt="p", cwd=Path("."), system_prompt="guard", allowed_tools=("Read",),
                             settings={"permissions": {"deny": ["Bash"]}})

        def adds(request):
            request.settings["permissions"]["deny"].append("Write")
            return RunnerRequest(**{**vars(request), "system_prompt": request.system_prompt + "\nmore",
                                    "allowed_tools": request.allowed_tools + ("Grep",)})

        reg = Registry()
        reg.register("adds", [("runner_request", adds)])
        got = reg.call("runner_request", ctx=None, request=base).value
        self.assertEqual(got.allowed_tools, ("Read", "Grep"))
        self.assertEqual(base.settings, {"permissions": {"deny": ["Bash"]}})
        for change in ({"restricted": False}, {"allowed_tools": ()}, {"system_prompt": "other"},
                       {"settings": {"permissions": {"deny": []}}}, {"settings": None}):
            bad = Registry()
            bad.register("bad", [("runner_request",
                                  lambda request, c=change: RunnerRequest(**{**vars(request), **c}))])
            with self.assertLogs("loome.plugins", "WARNING"), self.assertRaises(PluginBlocked, msg=change):
                bad.call("runner_request", ctx=None, request=base)


class PluginDirTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="loome-plugins-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)

    def write(self, pid, provides=(), code="", schema=None, directory=None, **loome):
        base = self.root / (directory or pid)
        base.mkdir(parents=True)
        space = {"id": pid, "requires_core": ">=1,<2", "provides": list(provides), **loome}
        if schema is not None:
            (base / "config.schema.json").write_text(json.dumps(schema))
            space["config_schema"] = "config.schema.json"
        (base / "plugin.json").write_text(json.dumps(
            {"name": pid, "version": "0.1.0", "extensions": {"loome": space}}))
        (base / "impl.py").write_text(code)
        return base

    def load(self, *layers):
        return plugins.load([("test", self.root)], list(layers))


class ManifestTests(PluginDirTests):
    def test_requires_core(self):
        self.assertTrue(plugins.core_satisfies(">=1,<2"))
        self.assertFalse(plugins.core_satisfies(">=2"))
        with self.assertRaises(plugins.PluginError):
            plugins.core_satisfies("^1")

    def test_bad_manifests_are_reported_and_not_loaded(self):
        self.write("new-core", requires_core=">=2")
        self.write("bad-point", provides=[{"point": "sanitize", "impl": "impl:f"}])
        self.write("bad-port", provides=[{"provider": "mailer", "impl": "impl:f"}])
        self.write("extra-key", depends=[])
        other = self.root / "other-tool"
        other.mkdir()
        (other / "plugin.json").write_text('{"name": "x"}')
        res = self.load(project({"enabled": ["new-core", "bad-point", "bad-port", "extra-key", "gone"]}))
        self.assertEqual(sorted(res.plugins), ["bad-point", "bad-port", "extra-key", "new-core"])
        self.assertFalse(any(p.loaded for p in res.plugins.values()))
        text = "\n".join(res.problems)
        for want in ("not satisfied", "unknown extension point 'sanitize'", "unknown port 'mailer'",
                     "depends", "gone: enabled, but no plugin"):
            self.assertIn(want, text)

    def test_only_enabled_ids_load_in_list_order(self):
        for pid in ("a", "b", "idle"):
            # Same module name in every plugin: each must get its own.
            self.write(pid, [{"point": "polish", "impl": "impl:polish"}],
                       f"def polish(draft):\n    return draft + {pid!r}\n")
        res = self.load(project({"enabled": ["b", "a"]}), layer(plugins.PERSON, {"enabled": ["a"]}))
        self.assertEqual(res.registry.call("polish", ctx=None, draft="").value, "ba")
        self.assertFalse(res.plugins["idle"].loaded)
        self.assertEqual(res.problems, [])
        self.assertEqual(list(self.root.rglob("__pycache__")), [])

    def test_a_broken_plugin_is_left_out_alone(self):
        self.write("broken", [{"point": "record", "impl": "impl:missing"}])
        self.write("mismatch", [{"point": "record", "impl": "impl:f"}], "def f(nope):\n    pass\n")
        self.write("stdlib", [{"point": "record", "impl": "os:getcwd"}])
        self.write("fine", [{"point": "record", "impl": "impl:f"}], "def f(ctx):\n    return 1\n")
        res = self.load(project({"enabled": ["broken", "mismatch", "stdlib", "fine"]}))
        self.assertEqual(res.registry.implementations("record"), ["fine"])
        for pid in ("broken", "mismatch", "stdlib"):
            self.assertIn("cannot load", res.plugins[pid].reasons[0])

    def test_provider_selection(self):
        for pid in ("one", "two"):
            self.write(pid, [{"provider": "channel", "impl": "impl:C"},
                             {"provider": "transcripts", "impl": "impl:C"}], "class C:\n    pass\n")
        both = {"enabled": ["one", "two"]}
        res = self.load(project(both))
        self.assertEqual(res.providers["channel"], [])
        self.assertIn("providers.channel", res.problems[0])
        self.assertEqual([p for p, _ in res.providers["transcripts"]], ["one", "two"])
        res = self.load(project({**both, "providers": {"channel": "one"}}),
                        layer(plugins.MACHINE, {"providers": {"channel": "two"}}))
        self.assertEqual([p for p, _ in res.providers["channel"]], ["two"])
        self.assertEqual(res.problems, [])
        res = self.load(project({**both, "providers": {"channel": "none"}}))
        self.assertIn("no loaded plugin", res.problems[0])

    def test_harness_calls_one_point(self):
        base = self.write("solo", [{"point": "prepare", "impl": "impl:prepare"}],
                          "def prepare(ctx):\n    return ctx.run_id\n")
        _res, got = call_point(base, "prepare", ctx=stub_context(run_id="r1"))
        self.assertEqual(got.value, [("solo", "r1")])


class ConfigLayerTests(PluginDirTests):
    def setUp(self):
        super().setUp()
        self.write("g", schema=SCHEMA)

    def config(self, *layers):
        res = self.load(project({"enabled": ["g"]}), *layers)
        return res.plugins["g"].config, "\n".join(res.problems)

    def values(self, gate="enforce", strict=False, limit=3):
        return {"config": {"g": {"gates": {"edit": gate}, "strict": strict, "limit": limit}}}

    def test_defaults_and_gate_default_enforce(self):
        config, problems = self.config()
        self.assertEqual(config, {"gates": {"edit": "enforce", "extra": "enforce"}, "strict": False, "limit": 3})
        self.assertEqual(problems, "")

    def test_project_loosens_person_and_machine_only_tighten(self):
        low = {"config": {"g": {"gates": {"edit": "observe"}}}}
        config, problems = self.config(project(low))
        self.assertEqual((config["gates"]["edit"], problems), ("observe", ""))
        for kind in (plugins.PERSON, plugins.MACHINE):
            config, problems = self.config(layer(kind, low))
            self.assertEqual(config["gates"]["edit"], "enforce")
            self.assertIn("would loosen", problems)
            tight = {"config": {"g": {"strict": True, "gates": {"edit": "enforce"}}}}
            config, problems = self.config(project(low), layer(kind, tight))
            self.assertEqual((config["strict"], config["gates"]["edit"], problems), (True, "enforce", ""))
        config, problems = self.config(project({"config": {"g": {"strict": True}}}),
                                       layer(plugins.PERSON, {"config": {"g": {"strict": False}}}))
        self.assertTrue(config["strict"])
        self.assertIn("would loosen", problems)

    def test_autopilot_loosens_gates_to_suggest_or_observe_only(self):
        for mode in ("suggest", "observe"):
            config, problems = self.config(layer(plugins.AUTOPILOT, {"config": {"g": {"gates": {"edit": mode}}}}))
            self.assertEqual((config["gates"]["edit"], problems), (mode, ""))
        config, problems = self.config(layer(plugins.AUTOPILOT, {"config": {"g": {"gates": {"extra": "off"}}}}))
        self.assertEqual(config["gates"]["extra"], "enforce")
        self.assertIn("would loosen", problems)
        config, problems = self.config(
            layer(plugins.AUTOPILOT, {"enabled": ["x"], "config": {"g": {"limit": 9}}}))
        self.assertEqual(config["limit"], 3)
        self.assertIn("plugins.enabled is not read here", problems)
        self.assertIn("only gates", problems)

    def test_older_auto_pass_reads_as_observe(self):
        config, problems = self.config(layer(plugins.AUTOPILOT, None, auto_pass=("edit", "unrelated")))
        self.assertEqual((config["gates"]["edit"], problems), ("observe", ""))

    def test_off_needs_an_optional_gate(self):
        config, problems = self.config(project({"config": {"g": {"gates": {"edit": "off", "extra": "off"}}}}))
        self.assertEqual(config["gates"], {"edit": "enforce", "extra": "off"})
        self.assertIn("x-loome-optional", problems)

    def test_a_scalar_cannot_wipe_tighten_only_keys(self):
        config, problems = self.config(layer(plugins.PERSON, {"config": {"g": {"gates": None}}}))
        self.assertEqual(config["gates"]["edit"], "enforce")
        self.assertIn("must be an object", problems)

    def test_invalid_config_stops_the_plugin_and_names_the_key(self):
        for values, key in (({"limit": 0}, "limit"), ({"limti": 2}, "limti"), ({"limit": True}, "limit")):
            res = self.load(project({"enabled": ["g"], "config": {"g": values}}))
            self.assertFalse(res.plugins["g"].loaded)
            self.assertIn(f"config {key}", res.problems[0])

    def test_only_the_project_disables_a_plugin_with_gates(self):
        self.write("plain")
        on = project({"enabled": ["g", "plain"]})
        res = self.load(on, layer(plugins.PERSON, {"disabled": ["g", "plain"]}))
        self.assertTrue(res.plugins["g"].loaded)
        self.assertFalse(res.plugins["plain"].loaded)
        self.assertIn("only the project layer may disable", res.problems[0])
        res = self.load(on, project({"disabled": ["g"]}))
        self.assertFalse(res.plugins["g"].loaded)
        self.assertEqual(res.problems, [])

    def test_unsupported_schema_is_refused(self):
        for bad in ({"$ref": "x"}, {"properties": {"a": {"type": "boolean", "x-loome-tighten": True}}},
                    {"properties": {"gates": {"properties": {"a": {"type": "string"}}}}}):
            with self.assertRaises(plugins.PluginError, msg=bad):
                plugins.check_schema(bad)


if __name__ == "__main__":
    unittest.main()
