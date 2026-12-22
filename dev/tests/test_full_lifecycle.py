"""Full install -> managed launchd trigger -> run -> doctor -> uninstall -> reinstall lifecycle tests.

Every test runs in an isolated fake HOME with a stub `launchctl` binary and temporary git repos.
Nothing touches the real `$HOME` or real macOS launchd domain.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import plistlib
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "install"))
from test_install import LoomeTestCase  # noqa: E402
from loome_install import installer as installer_mod  # noqa: E402
from loome_install.common import Scope  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
MANAGER_PATH = REPO / "adapters" / "macos" / "trigger" / "manager.py"


def _load_manager():
    spec = importlib.util.spec_from_file_location("macos_trigger_manager_test", MANAGER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_stub_launchctl(tmp: Path) -> tuple[Path, Path]:
    """Create an executable stub `launchctl` that logs every invocation."""
    log = tmp / "launchctl-calls.jsonl"
    bin_path = tmp / "launchctl"
    script = f"""#!{sys.executable}
import json, sys
from pathlib import Path

log = Path({str(log)!r})
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")
sys.exit(0)
"""
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_path, log


class LaunchdManagerUnitTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.mgr = _load_manager()
        self.stub_ctl, self.ctl_log = _make_stub_launchctl(self.tmp)

    def _sample_plist(self, label: str, target_script: Path) -> str:
        payload = {
            "Label": label,
            "ProgramArguments": [sys.executable, "-B", str(target_script), "autopilot", "tick"],
            "WorkingDirectory": str(self.home),
            "RunAtLoad": False,
        }
        return plistlib.dumps(payload).decode("utf-8")

    def test_manager_refuses_non_loome_labels_and_preserves_other_plists(self):
        other_plist = self.home / "Library" / "LaunchAgents" / "com.example.other.plist"
        other_plist.parent.mkdir(parents=True, exist_ok=True)
        other_bytes = b"<plist><dict><key>Label</key><string>com.example.other</string></dict></plist>\n"
        other_plist.write_bytes(other_bytes)

        with self.assertRaises(ValueError):
            self.mgr.install_agent(
                "com.example.other",
                self._sample_plist("com.example.other", self.tmp / "x.py"),
                home=self.home,
                launchctl_bin=self.stub_ctl,
            )
        with self.assertRaises(ValueError):
            self.mgr.uninstall_agents(home=self.home, label="com.example.other", launchctl_bin=self.stub_ctl)

        script = self.tmp / "ok.py"
        script.write_text("print('ok')\n", encoding="utf-8")
        sr = self.home / ".loome" / "local"
        res = self.mgr.install_agent(
            "com.loome.autopilot.tick",
            self._sample_plist("com.loome.autopilot.tick", script),
            home=self.home,
            state_root=sr,
            launchctl_bin=self.stub_ctl,
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["loaded"])
        self.assertTrue(self.mgr.manifest_path(sr).is_file())

        st = self.mgr.status_agents(home=self.home, state_root=sr, launchctl_bin=self.stub_ctl, check_loaded=True)
        self.assertEqual(st["count"], 1)
        self.assertEqual(st["agents"][0]["label"], "com.loome.autopilot.tick")
        self.assertTrue(st["agents"][0]["managed"])
        self.assertTrue(st["agents"][0]["loaded"])

        un = self.mgr.uninstall_agents(home=self.home, state_root=sr, launchctl_bin=self.stub_ctl)
        self.assertTrue(un["ok"])
        self.assertEqual([r["label"] for r in un["removed"]], ["com.loome.autopilot.tick"])
        self.assertEqual([b["label"] for b in un["booted_out"]], ["com.loome.autopilot.tick"])
        self.assertFalse((self.home / "Library" / "LaunchAgents" / "com.loome.autopilot.tick.plist").exists())
        self.assertFalse(self.mgr.manifest_path(sr).exists())
        # Non-loome plist is completely untouched.
        self.assertEqual(other_plist.read_bytes(), other_bytes)

    def test_manifest_path_traversal_and_invalid_labels_rejected(self):
        agents_dir = self.home / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)

        outside_dir = self.tmp / "outside"
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_plist = outside_dir / "com.loome.outside.plist"
        outside_plist.write_text("outside\n", encoding="utf-8")

        parent_plist = self.home / "Library" / "com.loome.parent.plist"
        parent_plist.write_text("parent\n", encoding="utf-8")

        nested_dir = agents_dir / "nested"
        nested_dir.mkdir(parents=True, exist_ok=True)
        nested_plist = nested_dir / "com.loome.nested.plist"
        nested_plist.write_text("nested\n", encoding="utf-8")

        external_target = self.tmp / "external-target.plist"
        external_target.write_text("external-target\n", encoding="utf-8")
        symlink_plist = agents_dir / "com.loome.symlink.plist"
        symlink_plist.symlink_to(external_target)

        sr = self.home / ".loome" / "local"
        mpath = self.mgr.manifest_path(sr)
        mpath.parent.mkdir(parents=True, exist_ok=True)
        mpath.write_text(
            json.dumps({
                "agents": {
                    "com.loome.outside": {"label": "com.loome.outside", "plist": str(outside_plist)},
                    "com.loome.parent": {
                        "label": "com.loome.parent",
                        "plist": str(agents_dir / ".." / "com.loome.parent.plist"),
                    },
                    "com.loome.nested": {"label": "com.loome.nested", "plist": str(nested_plist)},
                    "com.loome.bad/label": {"label": "com.loome.bad/label", "plist": str(outside_plist)},
                    "com.loome.symlink": {"label": "com.loome.symlink", "plist": str(symlink_plist)},
                }
            }),
            encoding="utf-8",
        )

        un = self.mgr.uninstall_agents(home=self.home, state_root=sr, launchctl_bin=self.stub_ctl)
        self.assertTrue(un["ok"], un)

        # Outside / traversal / nested files are NEVER deleted.
        self.assertTrue(outside_plist.is_file())
        self.assertTrue(parent_plist.is_file())
        self.assertTrue(nested_plist.is_file())
        # Symlink inside LaunchAgents is unlinked without touching its external target.
        self.assertFalse(symlink_plist.exists() or symlink_plist.is_symlink())
        self.assertTrue(external_target.is_file())

        calls = [json.loads(line) for line in self.ctl_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        bootout_paths = [c[2] for c in calls if c[:1] == ["bootout"]]
        self.assertEqual(bootout_paths, [str(symlink_plist)])
        for forbidden in (outside_plist, parent_plist, nested_plist, external_target):
            self.assertNotIn(str(forbidden), bootout_paths)

    def test_uninstall_when_launchagents_dir_missing_succeeds_cleanly(self):
        agents_dir = self.home / "Library" / "LaunchAgents"
        self.assertFalse(agents_dir.exists())
        sr = self.home / ".loome" / "local"
        with mock.patch.object(self.mgr, "gui_domain", side_effect=AssertionError("gui_domain should not be called")):
            un = self.mgr.uninstall_agents(home=self.home, state_root=sr, launchctl_bin=self.stub_ctl)
        self.assertTrue(un["ok"], un)
        self.assertEqual(un["removed"], [])
        self.assertEqual(un["booted_out"], [])
        self.assertEqual(un["errors"], [])

    def test_resolve_launchctl_requires_executable_and_queue_dirs_guard(self):
        non_exec = self.tmp / "launchctl-nonexec"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        self.assertIsNone(self.mgr.resolve_launchctl(non_exec))

        plist_str = plistlib.dumps({
            "Label": "com.loome.qdir.guard",
            "ProgramArguments": [sys.executable, "-c", "pass"],
            "QueueDirectories": "not-a-list",
        }).decode("utf-8")
        res = self.mgr.install_agent(
            "com.loome.qdir.guard",
            plist_str,
            home=self.home,
            load=False,
        )
        self.assertTrue(res["ok"], res)
        self.assertFalse((Path.cwd() / "n").exists())


class FullLifecycleTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.stub_ctl, self.ctl_log = _make_stub_launchctl(self.tmp)
        self.env["LOOME_LAUNCHCTL_BIN"] = str(self.stub_ctl)

    def _delivery(self, *args, cwd=None, script=None):
        installed_delivery = script or (self.home / ".loome" / "core" / "delivery-workflow" / "delivery.py")
        return subprocess.run(
            [sys.executable, "-B", str(installed_delivery), *args],
            cwd=str(cwd or self.outside),
            env=self.env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )

    def _ctl_calls(self) -> list[list[str]]:
        if not self.ctl_log.is_file():
            return []
        return [json.loads(line) for line in self.ctl_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_full_install_trigger_run_doctor_uninstall_reinstall_lifecycle(self):
        # 1. Pre-install baseline: seed one non-loome LaunchAgent and snapshot fake HOME.
        agents_dir = self.home / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        foreign_plist = agents_dir / "com.thirdparty.keepme.plist"
        foreign_bytes = plistlib.dumps({"Label": "com.thirdparty.keepme", "ProgramArguments": ["/bin/true"]})
        foreign_plist.write_bytes(foreign_bytes)
        before_home = self.snapshot(self.home)
        self.assertEqual(set(before_home), {"Library/LaunchAgents/com.thirdparty.keepme.plist"})

        # 2. `loome install --user` -> verify managed files, pointers, and clean doctor.
        self.ok(self.install_user("--user"))
        root = self.home / ".loome"
        self.assertTrue((root / "install-ledger.json").is_file())
        self.assertTrue((root / "adapters" / "macos" / "trigger" / "manager.py").is_file())
        self.assertTrue((root / "adapters" / "orca" / "plugin.json").is_file())
        self.assertTrue((self.home / ".claude" / "skills" / "loome-doctor").is_symlink())
        self.assertTrue((self.home / ".agents" / "skills" / "loome-doctor").is_symlink())
        doc_clean = self.ok(self.loome("doctor", "--user", script=root / "install" / "loome.py"))
        self.assertIn("loome doctor: ok", doc_clean.stdout)
        # Install alone NEVER writes a LaunchAgent.
        self.assertEqual(sorted(p.name for p in agents_dir.iterdir()), ["com.thirdparty.keepme.plist"])

        # 3. Opt-in managed launchd install (`--install` with stub launchctl) + autopilot state generation.
        p_print = self._delivery("autopilot", "trigger", "--print")
        self.assertEqual(p_print.returncode, 0, p_print.stdout + p_print.stderr)
        self.assertTrue(json.loads(p_print.stdout)["ok"])
        self.assertEqual(sorted(p.name for p in agents_dir.iterdir()), ["com.thirdparty.keepme.plist"])

        p_inst = self._delivery("autopilot", "trigger", "--install")
        self.assertEqual(p_inst.returncode, 0, p_inst.stdout + p_inst.stderr)
        inst_data = json.loads(p_inst.stdout)["data"]
        self.assertTrue(inst_data["ok"])
        self.assertTrue(inst_data["loaded"])
        self.assertEqual(inst_data["label"], "com.loome.autopilot.tick")
        managed_plist = agents_dir / "com.loome.autopilot.tick.plist"
        self.assertTrue(managed_plist.is_file())
        self.assertTrue((root / "local" / "launchd" / "managed-agents.json").is_file())

        # Verify stub launchctl bootstrap was invoked for the managed plist.
        calls_after_install = self._ctl_calls()
        self.assertTrue(
            any(c[0] == "bootstrap" and c[2] == str(managed_plist) for c in calls_after_install),
            calls_after_install,
        )

        # Run autopilot status/tick to generate runtime state under <state-root>/autopilot/.
        p_ap_status = self._delivery("autopilot", "status", "--json")
        self.assertEqual(p_ap_status.returncode, 0, p_ap_status.stdout + p_ap_status.stderr)
        (root / "local" / "autopilot" / "wake").mkdir(parents=True, exist_ok=True)
        (root / "local" / "autopilot" / "logs").mkdir(parents=True, exist_ok=True)
        (root / "local" / "autopilot" / "logs" / "launchd.out.log").write_text("tick\n", encoding="utf-8")

        # 4. Verify `autopilot trigger --status` and `loome doctor` detect the managed trigger cleanly.
        p_st = self._delivery("autopilot", "trigger", "--status")
        self.assertEqual(p_st.returncode, 0, p_st.stdout + p_st.stderr)
        st_data = json.loads(p_st.stdout)["data"]
        self.assertEqual(st_data["count"], 1)
        self.assertEqual(st_data["triggers"][0]["label"], "com.loome.autopilot.tick")
        self.assertEqual(st_data["triggers"][0]["missing_targets"], [])

        doc_with_trig = self.ok(self.loome("doctor", "--user", script=root / "install" / "loome.py"))
        self.assertIn("INFO    trigger (com.loome.autopilot.tick): installed", doc_with_trig.stdout)
        self.assertIn("loome doctor: ok", doc_with_trig.stdout)

        # Also verify `loome doctor` detects an orphaned/stale com.loome.*.plist and corrupt plist cleanly.
        stale_plist = agents_dir / "com.loome.orphan.plist"
        stale_plist.write_bytes(plistlib.dumps({
            "Label": "com.loome.orphan",
            "ProgramArguments": [sys.executable, "-B", str(root / "core" / "missing-script.py")],
        }))
        corrupt_plist = agents_dir / "com.loome.corrupt.plist"
        corrupt_plist.write_text("not valid xml plist", encoding="utf-8")
        doc_stale = self.loome("doctor", "--user", script=root / "install" / "loome.py")
        self.assertEqual(doc_stale.returncode, 1, doc_stale.stdout + doc_stale.stderr)
        self.assertIn("PROBLEM stale trigger: com.loome.orphan", doc_stale.stdout)
        self.assertIn("PROBLEM stale trigger: com.loome.corrupt", doc_stale.stdout)
        corrupt_plist.unlink()

        # Dry-run uninstall reports both managed triggers without deleting anything.
        dry = self.ok(self.loome("uninstall", "--user", "--dry-run"))
        self.assertIn("trigger  - com.loome.autopilot.tick", dry.stdout)
        self.assertIn("trigger  - com.loome.orphan", dry.stdout)
        self.assertTrue(managed_plist.is_file())
        self.assertTrue(stale_plist.is_file())

        # 5. `loome uninstall --user` -> boots out + deletes all com.loome.*.plist, preserves non-loome plist,
        # removes all managed files and host pointers, and leaves only expected user/runtime files.
        un = self.ok(self.loome("uninstall", "--user"))
        self.assertIn("trigger  - com.loome.autopilot.tick", un.stdout)
        self.assertIn("trigger  - com.loome.orphan", un.stdout)

        all_calls = self._ctl_calls()
        bootouts = [c for c in all_calls if c[0] == "bootout"]
        self.assertTrue(any(c[2] == str(managed_plist) for c in bootouts), bootouts)
        self.assertTrue(any(c[2] == str(stale_plist) for c in bootouts), bootouts)
        self.assertFalse(any(str(foreign_plist) in c for c in all_calls), all_calls)

        self.assertFalse(managed_plist.exists())
        self.assertFalse(stale_plist.exists())
        self.assertEqual(foreign_plist.read_bytes(), foreign_bytes)
        self.assertFalse((root / "install-ledger.json").exists())
        self.assertFalse((root / "local" / "launchd").exists())

        # Explicitly audit EVERY leftover file in fake HOME after uninstall!
        after_uninstall = self.snapshot(self.home)
        for rel in after_uninstall:
            self.assertFalse(rel.startswith(".claude/"), f"leftover host pointer: {rel}")
            self.assertFalse(rel.startswith(".agents/"), f"leftover host pointer: {rel}")
            self.assertFalse(rel.startswith(".codex/"), f"leftover host pointer: {rel}")
            self.assertFalse(rel.startswith(".gemini/"), f"leftover host pointer: {rel}")
            self.assertFalse(rel.startswith(".loome/core/"), f"leftover managed file: {rel}")
            self.assertFalse(rel.startswith(".loome/adapters/"), f"leftover managed file: {rel}")
            self.assertFalse(rel.startswith(".loome/install/"), f"leftover managed file: {rel}")
            self.assertFalse(rel.startswith(".loome/profiles/"), f"leftover managed file: {rel}")
            self.assertFalse(rel.startswith(".loome/practices/"), f"leftover managed file: {rel}")
        self.assertEqual(
            set(after_uninstall),
            {
                "Library/LaunchAgents/com.thirdparty.keepme.plist",
                ".loome/config/loome.json",
                ".loome/local/autopilot/logs/launchd.out.log",
            },
        )

        # 6. Re-install round-trip succeeds cleanly.
        self.ok(self.install_user("--user"))
        doc_reinstall = self.ok(self.loome("doctor", "--user", script=root / "install" / "loome.py"))
        self.assertIn("loome doctor: ok", doc_reinstall.stdout)
        self.assertEqual(foreign_plist.read_bytes(), foreign_bytes)

    def test_autopilot_trigger_uninstall_cli_removes_installed_agent(self):
        self.ok(self.install_user("--user"))
        self.assertEqual(self._delivery("autopilot", "trigger", "--install").returncode, 0)
        plist = self.home / "Library" / "LaunchAgents" / "com.loome.autopilot.tick.plist"
        self.assertTrue(plist.is_file())

        un = self._delivery("autopilot", "trigger", "--uninstall")
        self.assertEqual(un.returncode, 0, un.stdout + un.stderr)
        data = json.loads(un.stdout)["data"]
        self.assertTrue(data["ok"])
        self.assertEqual([r["label"] for r in data["removed"]], ["com.loome.autopilot.tick"])
        self.assertFalse(plist.exists())

    def test_uninstall_with_root_only_trigger_manager_removes_trigger_before_deleting_root(self):
        self.ok(self.install_user("--user"))
        self.assertEqual(self._delivery("autopilot", "trigger", "--install").returncode, 0)
        plist = self.home / "Library" / "LaunchAgents" / "com.loome.autopilot.tick.plist"
        self.assertTrue(plist.is_file())
        root = self.home / ".loome"
        root_mgr = root / "adapters" / "macos" / "trigger" / "manager.py"
        self.assertTrue(root_mgr.is_file())

        # Construct a source checkout that does NOT contain adapters/macos/trigger/manager.py
        # so trigger discovery & cleanup MUST use root's copy BEFORE p.deletes removes root.
        source_without_mgr = self.tmp / "source-no-trigger-mgr"
        (source_without_mgr / "install").mkdir(parents=True, exist_ok=True)
        (source_without_mgr / "install" / "loome.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")

        scope = Scope("user", self.home, root)
        buf = io.StringIO()
        prev_ctl = os.environ.get("LOOME_LAUNCHCTL_BIN")
        os.environ["LOOME_LAUNCHCTL_BIN"] = str(self.stub_ctl)
        try:
            rc = installer_mod.run(
                source_without_mgr,
                scope,
                skip_conflicts=False,
                dry_run=False,
                uninstall=True,
                out=buf,
            )
        finally:
            if prev_ctl is None:
                os.environ.pop("LOOME_LAUNCHCTL_BIN", None)
            else:
                os.environ["LOOME_LAUNCHCTL_BIN"] = prev_ctl

        self.assertEqual(rc, installer_mod.EXIT_OK, buf.getvalue())
        self.assertIn("trigger  - com.loome.autopilot.tick", buf.getvalue())
        self.assertFalse(plist.exists())
        self.assertFalse(root_mgr.exists())
        bootouts = [c for c in self._ctl_calls() if c[:1] == ["bootout"]]
        self.assertTrue(any(c[2] == str(plist) for c in bootouts), bootouts)

    def test_autopilot_trigger_uninstall_failure_returns_nonzero_and_ok_false(self):
        self.ok(self.install_user("--user"))
        self.assertEqual(self._delivery("autopilot", "trigger", "--install").returncode, 0)
        agents_dir = self.home / "Library" / "LaunchAgents"
        plist = agents_dir / "com.loome.autopilot.tick.plist"
        self.assertTrue(plist.is_file())

        # Make LaunchAgents directory read-only so unlinking the plist fails with PermissionError.
        agents_dir.chmod(0o555)
        try:
            un = self._delivery("autopilot", "trigger", "--uninstall")
            self.assertNotEqual(un.returncode, 0, un.stdout + un.stderr)
            payload = json.loads(un.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"]["code"], "runtime")
            self.assertTrue(plist.is_file())
        finally:
            agents_dir.chmod(0o755)

    def test_autopilot_trigger_manager_rejects_escaped_symlink(self):
        sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
        import autopilot as autopilot_mod  # noqa: PLC0415

        adapters_root = self.tmp / "fake-adapters"
        trig_dir = adapters_root / "evil" / "trigger"
        trig_dir.mkdir(parents=True, exist_ok=True)
        outside = self.tmp / "outside-manager.py"
        outside.write_text("def status_triggers(**kw): return {}\n", encoding="utf-8")
        (trig_dir / "manager.py").symlink_to(outside)

        with self.assertRaises(autopilot_mod.AutopilotError):
            autopilot_mod.trigger_manager(adapters_root=adapters_root)


if __name__ == "__main__":
    unittest.main()
