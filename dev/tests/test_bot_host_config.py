"""Tests for per-host DingTalk bot enable/disable gating (WI-961b74aa)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from core.workflow import autopilot_config  # noqa: E402

MANAGER_PATH = REPO / "adapters" / "macos" / "trigger" / "manager.py"


def _load_manager():
    spec = importlib.util.spec_from_file_location("test_macos_trigger_mgr_bot", MANAGER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _plist(label: str, program: str = "/bin/echo") -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        f"  <key>Label</key><string>{label}</string>\n"
        f"  <key>ProgramArguments</key><array><string>{program}</string></array>\n"
        "</dict></plist>\n"
    )


class BotHostConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.sr = self.root / "state"
        self.sr.mkdir()

    def _write_cfg(self, data: dict) -> Path:
        path = autopilot_config.config_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_defaults_disabled(self) -> None:
        cfg = autopilot_config.load(self.sr)
        self.assertEqual(cfg["bot"], {"enabled": None, "enabled_hosts": []})
        status = autopilot_config.bot_status(self.sr, hostname="workstation.local")
        self.assertFalse(status["enabled"])
        self.assertEqual(status["host"], "workstation")
        self.assertEqual(status["reason"], "disabled_by_default")
        self.assertFalse(autopilot_config.is_bot_enabled(self.sr, hostname="macmini"))

    def test_missing_bot_section_defaults_disabled(self) -> None:
        self._write_cfg({"enabled": True})
        self.assertFalse(autopilot_config.is_bot_enabled(self.sr, hostname="workstation.local"))

    def test_enabled_true_without_allowlist(self) -> None:
        self._write_cfg({"bot": {"enabled": True}})
        status = autopilot_config.bot_status(self.sr, hostname="macmini.local")
        self.assertTrue(status["enabled"])
        self.assertEqual(status["reason"], "enabled_by_config")

    def test_enabled_hosts_allowlist_and_normalization(self) -> None:
        self._write_cfg({"bot": {"enabled_hosts": ["MacMini.local"]}})
        on_mini = autopilot_config.bot_status(self.sr, hostname="macmini")
        self.assertTrue(on_mini["enabled"])
        self.assertEqual(on_mini["reason"], "enabled_by_host_allowlist")
        on_mbp = autopilot_config.bot_status(self.sr, hostname="workstation.local")
        self.assertFalse(on_mbp["enabled"])
        self.assertEqual(on_mbp["reason"], "disabled_host_not_allowed")

    def test_explicit_enabled_false_kill_switch_overrides_allowlist(self) -> None:
        self._write_cfg({"bot": {"enabled": False, "enabled_hosts": ["macmini"]}})
        status = autopilot_config.bot_status(self.sr, hostname="macmini")
        self.assertFalse(status["enabled"])
        self.assertEqual(status["reason"], "disabled_by_config")

    def test_raw_dict_invalid_bot_or_enabled_hosts_fails_closed(self) -> None:
        for bad in ({"bot": None}, {"bot": {"enabled": True, "enabled_hosts": None}}):
            status = autopilot_config.bot_status(bad, hostname="macmini")
            self.assertFalse(status["enabled"])
            self.assertTrue(status["reason"].startswith("invalid_config"))

    def test_enabled_hosts_overrides_enabled_true_fail_closed(self) -> None:
        # Protects primary laptop if a config with enabled=true is copied over.
        self._write_cfg({"bot": {"enabled": True, "enabled_hosts": ["macmini"]}})
        self.assertTrue(autopilot_config.is_bot_enabled(self.sr, hostname="macmini.local"))
        status = autopilot_config.bot_status(self.sr, hostname="primary-laptop.local")
        self.assertFalse(status["enabled"])
        self.assertEqual(status["reason"], "disabled_host_not_allowed")

    def test_invalid_bot_config_raises(self) -> None:
        for bad in (
            {"bot": True},
            {"bot": {"enabled": "yes"}},
            {"bot": {"enabled_hosts": "macmini"}},
            {"bot": {"enabled_hosts": [""]}},
            {"bot": {"enabled_hosts": ["."]}},
            {"bot": {"enabled_hosts": ["..."]}},
            {"bot": {"enabled_hosts": [".local"]}},
            {"bot": {"enabled_hosts": [" .local. "]}},
            {"bot": {"enabled_hosts": [123]}},
        ):
            self._write_cfg(bad)
            with self.subTest(bad=bad), self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.sr)

    def test_bot_status_raw_dict_fails_closed_on_invalid_hosts(self) -> None:
        for bad in (
            {"bot": True},
            {"bot": {"enabled": True, "enabled_hosts": "macmini"}},
            {"bot": {"enabled": True, "enabled_hosts": ["."]}},
            {"bot": {"enabled": True, "enabled_hosts": [".local"]}},
            {"bot": {"enabled": True, "enabled_hosts": [123]}},
            {"bot": {"enabled": "yes"}},
        ):
            with self.subTest(bad=bad):
                status = autopilot_config.bot_status(bad, hostname="macmini")
                self.assertFalse(status["enabled"])
                self.assertTrue(status["reason"].startswith("invalid_config"), status)

    def test_loome_host_env_override(self) -> None:
        with patch.dict(os.environ, {"LOOME_HOST": "MacMini.local."}):
            self.assertEqual(autopilot_config.current_host(), "macmini")


class BotLaunchdGateTests(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.sr = self.root / "state"
        self.sr.mkdir()
        self.mgr = _load_manager()

    def _write_cfg(self, data: dict) -> None:
        path = autopilot_config.config_path(self.sr)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def test_install_refuses_bot_agent_when_disabled_and_allows_when_enabled(self) -> None:
        with patch.dict(os.environ, {"LOOME_HOST": "workstation"}):
            with self.assertRaisesRegex(ValueError, "channel bot is disabled"):
                self.mgr.install_agent(
                    "com.loome.bot.dws",
                    _plist("com.loome.bot.dws"),
                    home=self.home,
                    state_root=self.sr,
                    load=False,
                )
            # state_root=None must also fail closed using <home>/.loome/local (or $LOOME_STATE_ROOT).
            with self.assertRaisesRegex(ValueError, "channel bot is disabled"):
                self.mgr.install_agent(
                    "com.loome.bot.dws",
                    _plist("com.loome.bot.dws"),
                    home=self.home,
                    state_root=None,
                    load=False,
                )
            # Non-bot agents are unaffected.
            ok_non_bot = self.mgr.install_agent(
                "com.loome.autopilot.tick",
                _plist("com.loome.autopilot.tick"),
                home=self.home,
                state_root=self.sr,
                load=False,
            )
            self.assertTrue(ok_non_bot["ok"])

        self._write_cfg({"bot": {"enabled_hosts": ["macmini"]}})
        with patch.dict(os.environ, {"LOOME_HOST": "macmini"}):
            ok_bot = self.mgr.install_agent(
                "com.loome.bot.dws",
                _plist("com.loome.bot.dws"),
                home=self.home,
                state_root=self.sr,
                load=False,
            )
            self.assertTrue(ok_bot["ok"])
        with patch.dict(os.environ, {"LOOME_HOST": "macmini", "LOOME_STATE_ROOT": str(self.sr)}):
            ok_env = self.mgr.install_agent(
                "com.loome.bot.dws",
                _plist("com.loome.bot.dws"),
                home=self.home,
                state_root=None,
                load=False,
            )
            self.assertTrue(ok_env["ok"])

    def test_doctor_uses_core_autopilot_config_without_repo_on_sys_path(self) -> None:
        # Simulate install/loome.py where REPO is not on sys.path.
        self._write_cfg({"bot": {"enabled": True, "enabled_hosts": [".local"]}})
        with patch.dict(os.environ, {"LOOME_HOST": "macmini"}):
            # Install using a valid config first.
            valid_sr = self.root / "valid-state"
            valid_sr.mkdir()
            valid_cfg = autopilot_config.config_path(valid_sr)
            valid_cfg.parent.mkdir(parents=True, exist_ok=True)
            valid_cfg.write_text(json.dumps({"bot": {"enabled": True, "enabled_hosts": ["macmini"]}}), encoding="utf-8")
            self.mgr.install_agent(
                "com.loome.bot.dws",
                _plist("com.loome.bot.dws"),
                home=self.home,
                state_root=valid_sr,
                load=False,
            )
        saved_sys_path = list(sys.path)
        try:
            sys.path = [p for p in sys.path if Path(p or ".").resolve() != REPO.resolve()]
            self.mgr._AUTOPILOT_CONFIG_CACHE.clear()
            with patch.dict(os.environ, {"LOOME_HOST": "macmini"}):
                problems, warnings, _info = self.mgr.doctor_check(
                    {"host": self.home, "root": REPO, "state_root": self.sr}
                )
        finally:
            sys.path = saved_sys_path
        self.assertEqual(problems, [])
        self.assertTrue(any("invalid_config" in w for w in warnings), warnings)

    def test_doctor_warns_when_bot_agent_installed_on_disabled_host(self) -> None:
        self._write_cfg({"bot": {"enabled": True, "enabled_hosts": ["macmini"]}})
        with patch.dict(os.environ, {"LOOME_HOST": "macmini"}):
            self.mgr.install_agent(
                "com.loome.bot.callbacks-drain",
                _plist("com.loome.bot.callbacks-drain"),
                home=self.home,
                state_root=self.sr,
                load=False,
            )
        with patch.dict(os.environ, {"LOOME_HOST": "workstation"}):
            problems, warnings, info = self.mgr.doctor_check(
                {"host": self.home, "root": REPO, "state_root": self.sr}
            )
        self.assertEqual(problems, [])
        self.assertTrue(any("com.loome.bot.callbacks-drain" in w for w in warnings), warnings)
        self.assertTrue(any("com.loome.bot.callbacks-drain" in i for i in info), info)

    def test_resolve_state_root_reads_loome_json_and_fails_closed(self) -> None:
        # load() accepts explicit null for bot.enabled (matches DEFAULTS["bot"]["enabled"] = None).
        self._write_cfg({"bot": {"enabled": None, "enabled_hosts": ["macmini"]}})
        loaded = autopilot_config.load(self.sr)
        self.assertIsNone(loaded["bot"]["enabled"])

        # Absolute and relative state_root from <home>/.loome/config/loome.json.
        cfg_file = self.home / ".loome" / "config" / "loome.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        custom_sr = self.home / "custom-state"
        with patch.dict(os.environ, {"LOOME_STATE_ROOT": ""}):
            cfg_file.write_text(json.dumps({"state_root": str(custom_sr)}), encoding="utf-8")
            self.assertEqual(self.mgr._resolve_state_root(None, home=self.home), custom_sr)
            cfg_file.write_text(json.dumps({"state_root": "rel-state"}), encoding="utf-8")
            self.assertEqual(self.mgr._resolve_state_root(None, home=self.home), self.home / "rel-state")
            # Symlinked loome.json fails closed inside _bot_status_for_state_root().
            target = self.home / "real.json"
            target.write_text("{}", encoding="utf-8")
            cfg_file.unlink()
            cfg_file.symlink_to(target)
            bstat = self.mgr._bot_status_for_state_root(None, home=self.home, hostname="macmini")
            self.assertFalse(bstat["enabled"])
            self.assertTrue(bstat["reason"].startswith("invalid_config"))
            # Corrupt JSON loome.json fails closed inside _bot_status_for_state_root().
            cfg_file.unlink()
            cfg_file.write_text("{bad json", encoding="utf-8")
            bstat2 = self.mgr._bot_status_for_state_root(None, home=self.home, hostname="macmini")
            self.assertFalse(bstat2["enabled"])
            self.assertTrue(bstat2["reason"].startswith("invalid_config"))


if __name__ == "__main__":
    unittest.main()
