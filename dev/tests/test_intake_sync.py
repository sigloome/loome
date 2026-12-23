"""Sociable end-to-end tests for multi-device intake sync (IT-fec9040a.AC1..AC7).

Uses real SQLite stores, real bare git remotes, real `loome_data.py` merge-driver,
real `loome.py sync`, and real `delivery.py intake` subprocesses under fake HOMEs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_sync import SyncTestCase, USER_RECORDS  # noqa: E402
from test_install import REPO, sh  # noqa: E402

if str(REPO / "install") not in sys.path:
    sys.path.insert(0, str(REPO / "install"))
if str(REPO / "core" / "delivery-workflow") not in sys.path:
    sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
if str(REPO / "core" / "store") not in sys.path:
    sys.path.insert(0, str(REPO / "core" / "store"))

from loome_install import common, sync  # noqa: E402
import config as delivery_cfg  # noqa: E402
import data as data_mod  # noqa: E402
import work_items as work_items_mod  # noqa: E402
import work_item_sync  # noqa: E402


class IntakeSyncTestCase(SyncTestCase):
    def setUp(self):
        super().setUp()
        self.first_machine()
        # Write a simple rules file on the project repo so auto-accept rules can be tested.
        self.rules_path = self.target / "project" / "delivery" / "intake-rules.json"
        self.rules_path.parent.mkdir(parents=True, exist_ok=True)
        self.rules_path.write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [
                {"id": "tapd-owner", "when": {"source": ["tapd"], "assignee": ["$owner"]},
                 "then": {"priority": "P1", "auto_start": False}},
            ],
        }, indent=2) + "\n", encoding="utf-8")
        proj_cfg_path = self.target / ".loome" / "config" / "project.json"
        proj_cfg = json.loads(proj_cfg_path.read_text(encoding="utf-8"))
        proj_cfg.setdefault("paths", {})["intake_rules"] = "project/delivery/intake-rules.json"
        proj_cfg_path.write_text(json.dumps(proj_cfg, indent=2) + "\n", encoding="utf-8")
        self.g(self.target, "add", "project/delivery/intake-rules.json", ".loome/config/project.json")
        self.g(self.target, "commit", "-qm", "add intake rules")
        self.g(self.target, "push", "-q")

    def setup_machine(self, name: str, env_profile: str = "local") -> tuple[Path, dict, Path, Path]:
        home, env = self.home_env(name)
        target = home / "code" / "project-repo"
        p = self.loome("init", "--env", env_profile, "--to", str(target),
                       "--clone", str(self.project_remote),
                       "--person", f"file://{self.env_remote}", "--yes", env=env)
        self.assertIn(p.returncode, (0, 3), p.stdout + p.stderr)
        env_repo = home / "code" / "env"
        return home, env, target, env_repo

    def delivery(self, cwd: Path, env: dict, *args: str, expect: int = 0) -> dict:
        script = Path(env["HOME"]) / ".loome" / "core" / "delivery-workflow" / "delivery.py"
        proc = subprocess.run([sys.executable, "-B", str(script), *args],
                              cwd=cwd, env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout.strip().splitlines()[-1])

    def set_sync_cfg(self, home: Path, cfg: dict) -> None:
        path = home / ".loome" / "config" / "loome.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["sync"] = cfg
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def test_deterministic_id_and_cross_machine_convergence(self):
        """[IT-fec9040a.AC1] Two machines adding the same external source+ref offline converge with 0 duplicates/conflicts."""
        home_b, env_b, target_b, env_repo_b = self.setup_machine("home-ac1")

        # Validate loome_data --key determinism and canonical --id validation directly.
        data_a = self.home / ".loome" / "core" / "store" / "loome_data.py"
        for bad_id in ("dec-not-wi", "wi-{01a23129-4891-774e-a4ab-e441507bff85}",
                       "wi-01A23129-4891-774E-A4AB-E441507BFF85"):
            bad = subprocess.run([sys.executable, "-B", str(data_a), "add", "work_item",
                                  "--title", "bad", "--id", bad_id],
                                 cwd=self.target, env=self.env, capture_output=True, text=True)
            self.assertNotEqual(bad.returncode, 0, bad_id)

        # Both machines add the exact same external TAPD story offline across DIFFERENT timezones
        # (Mac +08:00 vs Cloud UTC), matching auto-accept rule.
        add_args = (
            "work-item", "add", "--no-sync",
            "--source", "tapd", "--ref", "story:1001",
            "--title", "Shared external story",
            "--summary", "From TAPD",
            "--assignee", "alice",
            "--received-at", "2026-12-01T10:00:00+08:00",
            "--by", "collector",
        )
        res_a = self.delivery(self.target, dict(self.env, TZ="Asia/Shanghai"), *add_args)["data"]
        time.sleep(0.05)  # ensure wall-clock differs between A and B
        res_b = self.delivery(target_b, dict(env_b, TZ="UTC"), *add_args)["data"]
        self.assertEqual(res_a["id"], res_b["id"])
        self.assertEqual(res_a["status"], "ready")
        self.assertEqual(res_b["status"], "ready")

        # Machine A pushes, then Machine B syncs via git pull --rebase + merge-driver: 0 conflicts, 1 record.
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.ok(self.loome("sync", "--records-only", env=env_b))
        self.ok(self.loome("sync", "--records-only", env=self.env))

        for cwd, env in ((self.target, self.env), (target_b, env_b)):
            # Verify leaf-subcommand `--no-sync` placement (CLI-1).
            items = self.delivery(cwd, env, "work-item", "list", "--no-sync")["data"]
            matched = [i for i in items if i.get("ref") == "story:1001"]
            self.assertEqual(len(matched), 1, matched)
            conflicts = self.delivery(cwd, env, "data", "conflicts")["data"]
            self.assertEqual(conflicts, [])

    def test_seen_auto_merge_and_real_business_conflict(self):
        """[IT-fec9040a.AC2] Divergent seen/seen_versions auto-merge cleanly; divergent business decisions stay conflicts."""
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-ac2")

        # Create one shared item and sync to both machines.
        created = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "chat", "--ref", "msg-42", "--title", "Flaky export",
            "--received-at", "2026-12-01T11:00:00+08:00",
        )["data"]
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.ok(self.loome("sync", "--records-only", "--pull-only", env=env_b))

        # Both machines record independent `_seen` observations offline.
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "chat", "--ref", "msg-42", "--title", "Flaky export",
            "--summary", "seen on A", "--subject-version", "v1.0.1",
        )
        self.delivery(
            target_b, env_b, "work-item", "--no-sync", "add",
            "--source", "chat", "--ref", "msg-42", "--title", "Flaky export",
            "--summary", "seen on B", "--subject-version", "v1.0.2",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.ok(self.loome("sync", "--records-only", env=env_b))
        self.ok(self.loome("sync", "--records-only", env=self.env))

        # Zero conflicts and both machines hold the union of `seen` and `seen_versions`.
        for cwd, env in ((self.target, self.env), (target_b, env_b)):
            self.assertEqual(self.delivery(cwd, env, "data", "conflicts")["data"], [])
            shown = self.delivery(cwd, env, "work-item", "--no-sync", "show", created["alias"])["data"]
            notes = {s.get("note") for s in shown.get("seen", [])}
            self.assertEqual(notes, {"seen on A", "seen on B"})
            self.assertEqual(shown.get("seen_versions"), ["v1.0.1", "v1.0.2"])

        # Negative case: divergent business decisions MUST remain a real conflict and warn on `work-item list`.
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "decide", created["alias"],
            "--decision", "accept", "--priority", "P1", "--by", "alice",
        )
        self.delivery(
            target_b, env_b, "work-item", "--no-sync", "decide", created["alias"],
            "--decision", "defer", "--reason", "wait next sprint", "--by", "alice",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))
        res_b = self.loome("sync", "--records-only", env=env_b)
        self.assertEqual(res_b.returncode, 3, res_b.stdout + res_b.stderr)
        list_env = self.delivery(target_b, env_b, "work-item", "--no-sync", "list")
        self.assertTrue(any("unresolved merge conflicts" in w for w in list_env["warnings"]), list_env["warnings"])

    def test_records_only_bot_and_dirty_env_repo_safety(self):
        """[IT-fec9040a.AC3] --records-only works in bot, serializes with lock, and preserves dirty env_repo edits."""
        # 1. Bot environment: plain `loome sync` still skips env_repo, while `--records-only` syncs records only.
        home_bot, env_bot, target_bot, bot_env_repo = self.setup_machine("home-ac3-bot", env_profile="bot")
        (self.env_repo / "README.md").write_text("owner readme\n")
        self.g(self.env_repo, "add", "README.md")
        self.g(self.env_repo, "commit", "-qm", "readme")
        self.ok(self.loome("sync", env=self.env))

        bot_head_before = self.g(bot_env_repo, "rev-parse", "HEAD", env=env_bot).stdout
        self.ok(self.loome("sync", env=env_bot))  # plain sync still does not touch env_repo
        self.assertEqual(self.g(bot_env_repo, "rev-parse", "HEAD", env=env_bot).stdout, bot_head_before)

        # CLI flag validation for --pull-only / --debounce combinations.
        for bad_flags in (("--pull-only",), ("--debounce", "1"),
                          ("--records-only", "--pull-only", "--debounce", "1"),
                          ("--records-only", "--debounce", "inf")):
            p_bad = self.loome("sync", *bad_flags, env=self.env)
            self.assertEqual(p_bad.returncode, 2, f"{bad_flags}: {p_bad.stdout}{p_bad.stderr}")

        # Bot adds an intake item while A also pushed a new item to remote: bot's very first
        # `--records-only` registers the merge driver BEFORE pulling, so diverged commits merge cleanly.
        self.delivery(
            self.target, self.env, "work-item", "add", "--no-sync",
            "--source", "manual", "--ref", "2026-12-01-owner-diverge", "--title", "Owner diverged item",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))
        bot_item = self.delivery(
            target_bot, env_bot, "work-item", "add", "--no-sync",
            "--source", "bot", "--ref", "run:abc123456789", "--title", "From bot host",
            "--received-at", "2026-12-01T12:00:00+08:00",
        )["data"]
        self.ok(self.loome("sync", "--records-only", env=env_bot))
        self.assertEqual(self.g(bot_env_repo, "status", "--porcelain", env=env_bot).stdout, "")

        # 2. Dirty non-overlapping file in Machine A's env_repo: `--records-only` autostashes safely and pulls bot_item.
        (self.env_repo / "README.md").write_text("local uncommitted wip\n")
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.assertEqual((self.env_repo / "README.md").read_text(), "local uncommitted wip\n")
        a_items = self.delivery(self.target, self.env, "work-item", "--no-sync", "list")["data"]
        self.assertIn(bot_item["id"], {i["id"] for i in a_items})

        # 3. Dirty OVERLAPPING file in Machine A's env_repo: refuses pull safely without touching local WIP.
        home_c, env_c, _target_c, env_repo_c = self.setup_machine("home-ac3-c")
        (env_repo_c / "README.md").write_text("upstream readme change\n")
        self.g(env_repo_c, "add", "README.md", env=env_c)
        self.g(env_repo_c, "commit", "-qm", "upstream readme", env=env_c)
        self.g(env_repo_c, "push", "-q", env=env_c)

        blocked = self.loome("sync", "--records-only", env=self.env)
        self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
        self.assertIn("overlapping upstream", blocked.stdout)
        self.assertEqual((self.env_repo / "README.md").read_text(), "local uncommitted wip\n")

        # Restore clean README and verify concurrent --records-only processes serialize cleanly under sync.lock.
        self.g(self.env_repo, "checkout", "--", "README.md")
        codes: list[int] = []

        def run_sync():
            codes.append(self.loome("sync", "--records-only", env=self.env).returncode)

        threads = [threading.Thread(target=run_sync) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(codes, [0, 0, 0, 0])

    def test_raw_telemetry_excluded_promoted_telemetry_synced(self):
        """[IT-fec9040a.AC4] Raw telemetry stays local; promoted telemetry and manual items sync across machines."""
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-ac4")

        raw_tel = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "telemetry", "--ref", "fp:raw111", "--title", "[tool_error] transient noise",
            "--type", "bug", "--received-at", "2026-12-01T13:00:00+08:00",
        )["data"]
        promoted_tel = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "telemetry", "--ref", "fp:real222", "--title", "[tool_error] promoted bug",
            "--type", "bug", "--received-at", "2026-12-01T13:01:00+08:00",
        )["data"]
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "decide", promoted_tel["alias"],
            "--decision", "accept", "--priority", "P1", "--repro", "pytest tests/test_x.py", "--by", "alice",
        )
        human_item = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "2026-12-01-real-task", "--title", "Human task",
        )["data"]

        self.ok(self.loome("sync", "--records-only", env=self.env))
        exported_text = (self.env_repo / USER_RECORDS).read_text(encoding="utf-8")
        self.assertNotIn(raw_tel["id"], exported_text)
        self.assertIn(promoted_tel["id"], exported_text)
        self.assertIn(human_item["id"], exported_text)

        self.ok(self.loome("sync", "--records-only", "--pull-only", env=env_b))
        b_ids = {i["id"] for i in self.delivery(target_b, env_b, "work-item", "list", "--no-sync", "--bucket", "all")["data"]}
        self.assertNotIn(raw_tel["id"], b_ids)
        self.assertIn(promoted_tel["id"], b_ids)
        self.assertIn(human_item["id"], b_ids)

        # Demoting a previously promoted telemetry item (`ready` -> `deferred`) MUST still sync so
        # Machine B does not keep a stale `ready` copy (no split-brain).
        self.delivery(
            self.target, self.env, "work-item", "decide", "--no-sync", promoted_tel["alias"],
            "--decision", "defer", "--reason", "postponed after triage", "--by", "alice",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.ok(self.loome("sync", "--records-only", "--pull-only", env=env_b))
        b_shown = self.delivery(target_b, env_b, "work-item", "show", "--no-sync", promoted_tel["alias"])["data"]
        self.assertEqual(b_shown["status"], "deferred")

        # Explicit --include-telemetry export still includes raw telemetry for full backups.
        data_a = self.home / ".loome" / "core" / "store" / "loome_data.py"
        full_exp = sh(self.target, sys.executable, "-B", str(data_a),
                      "export", "--user", "--include-telemetry", "--stable", env=self.env)
        self.assertEqual(full_exp.returncode, 0, full_exp.stderr)
        self.assertIn(raw_tel["id"], full_exp.stdout)

    def test_intake_does_not_restore_pending_person_config(self):
        """[IT-5d48a84c.AC4] Records reads and claims must not alter the installed person layer."""
        home, env, target, repo = self.setup_machine("records-boundary")
        self.set_sync_cfg(home, {"auto": True, "push": True, "intake_auto": True, "pull_ttl_seconds": 0})
        item = self.delivery(self.target, self.env, "work-item", "--no-sync", "add", "--source", "manual",
                             "--ref", "records-only", "--title", "Claimable")["data"]
        self.delivery(self.target, self.env, "work-item", "--no-sync", "decide", item["alias"],
                      "--decision", "accept", "--priority", "P1", "--auto-start", "--by", "alice")
        self.ok(self.loome("sync", "--records-only"))
        skill = self.tmp / "pending-skill"
        skill.mkdir()
        (skill / "SKILL.md").write_text("---\nname: pending-skill\ndescription: pending\n---\n")
        self.ok(self.loome("ext", "add", "skill", "pending-skill", "--from", str(skill)))
        meta = home / ".loome/local/person-landed.json"
        policy = home / ".loome/local/environment.json"
        before = (meta.read_bytes(), policy.read_bytes())
        items = self.delivery(target, env, "work-item", "list")["data"]
        self.assertIn(item["id"], {i["id"] for i in items})
        self.assertTrue((repo / "skills/pending-skill/SKILL.md").exists())

        def unchanged():
            self.assertFalse((home / ".loome/user/skills/pending-skill").exists())
            self.assertFalse((home / ".agents/skills/pending-skill").is_symlink())
            self.assertEqual((meta.read_bytes(), policy.read_bytes()), before)

        unchanged()
        claim = self.delivery(target, env, "work-item", "start", item["alias"],
                              "--key", "records-only", "--by", "bob")["data"]
        self.assertTrue(claim["claim"]["pushed"])
        unchanged()
        for flags in (("--pull-only",), ("--debounce", "0"), ("--no-push",)):
            self.ok(self.loome("sync", "--records-only", *flags, env=env))
            unchanged()

    def test_read_ttl_pull_and_offline_degradation(self):
        """[IT-fec9040a.AC5] Read commands auto-pull when stale, skip within TTL, and degrade gracefully offline."""
        home_b, env_b, target_b, env_repo_b = self.setup_machine("home-ac5")
        self.set_sync_cfg(home_b, {"auto": True, "push": True, "intake_auto": True,
                                   "pull_ttl_seconds": 300, "push_debounce_seconds": 0})
        # Clear any initial last_pull_at so Machine B's first read is stale.
        state_file = home_b / ".loome" / "local" / "records-sync-state.json"
        if state_file.exists():
            state_file.unlink()

        item1 = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "2026-12-01-ttl-1", "--title", "First remote item",
        )["data"]
        self.ok(self.loome("sync", "--records-only", env=self.env))

        # First read on B is stale -> auto-pulls item1.
        b_list1 = self.delivery(target_b, env_b, "work-item", "list")["data"]
        self.assertIn(item1["id"], {i["id"] for i in b_list1})

        # Push item2 from A; B reads within 300s TTL -> skips network pull, does not see item2 yet.
        item2 = self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "2026-12-01-ttl-2", "--title", "Second remote item",
        )["data"]
        self.ok(self.loome("sync", "--records-only", env=self.env))
        b_list2 = self.delivery(target_b, env_b, "work-item", "list")["data"]
        self.assertNotIn(item2["id"], {i["id"] for i in b_list2})

        # With TTL=0 -> pulls immediately and sees item2.
        b_list3 = self.delivery(target_b, dict(env_b, LOOME_INTAKE_PULL_TTL="0"), "work-item", "list")["data"]
        self.assertIn(item2["id"], {i["id"] for i in b_list3})

        # LOOME_INTAKE_SYNC=0 disables read pull even with TTL=0.
        item3 = self.delivery(
            self.target, self.env, "work-item", "add", "--no-sync",
            "--source", "manual", "--ref", "2026-12-01-ttl-3", "--title", "Third remote item",
        )["data"]
        self.ok(self.loome("sync", "--records-only", env=self.env))
        b_disabled = self.delivery(target_b, dict(env_b, LOOME_INTAKE_PULL_TTL="0", LOOME_INTAKE_SYNC="0"),
                                   "work-item", "list")["data"]
        self.assertNotIn(item3["id"], {i["id"] for i in b_disabled})

        # Offline degradation: break remote URL, read with TTL=0 -> still exits 0 with local items + warning.
        self.g(env_repo_b, "remote", "set-url", "origin", str(self.tmp / "nonexistent-remote.git"), env=env_b)
        offline_env = self.delivery(target_b, dict(env_b, LOOME_INTAKE_PULL_TTL="0"), "work-item", "list")
        self.assertTrue(offline_env["ok"])
        self.assertIn(item2["id"], {i["id"] for i in offline_env["data"]})
        self.assertTrue(offline_env["warnings"], "expected offline pull warning")

        cfg_b = home_b / ".loome" / "config" / "loome.json"
        orig_cfg = cfg_b.read_text(encoding="utf-8")
        cfg_b.write_text("{broken json", encoding="utf-8")
        try:
            malformed_db = self.delivery(
                target_b, dict(env_b, LOOME_INTAKE_PULL_TTL="0"),
                "--db", str(home_b / ".loome" / "local" / "data" / "loome.db"),
                "work-item", "list",
            )
            self.assertTrue(malformed_db["ok"])
            self.assertIn(item2["id"], {i["id"] for i in malformed_db["data"]})
            self.assertTrue(any("work-item sync skipped" in w for w in malformed_db["warnings"]), malformed_db["warnings"])
            malformed_no_db = self.delivery(
                target_b, dict(env_b, LOOME_INTAKE_PULL_TTL="0"), "work-item", "list", expect=1,
            )
            self.assertFalse(malformed_no_db["ok"])
            self.assertIn("loome.json", malformed_no_db["error"]["message"])
        finally:
            cfg_b.write_text(orig_cfg, encoding="utf-8")

    def test_write_after_push_bot_immediate_and_local_debounced(self):
        """[IT-fec9040a.AC6] Bot pushes synchronously after write; local coalesces writes via debounced background sync."""
        home_bot, env_bot, target_bot, _bot_env_repo = self.setup_machine("home-ac6-bot", env_profile="bot")

        # 1. Bot write pushes immediately before returning (both `add` and non-`add` `decide`).
        head_before = self.g(self.env_remote, "rev-parse", "main").stdout
        bot_item = self.delivery(
            target_bot, env_bot, "work-item", "add",
            "--source", "bot", "--ref", "run:deadbeef0001", "--title", "Urgent bot request",
            "--received-at", "2026-12-01T14:00:00+08:00",
        )["data"]
        head_after_bot = self.g(self.env_remote, "rev-parse", "main").stdout
        self.assertNotEqual(head_after_bot, head_before)

        self.delivery(
            target_bot, env_bot, "work-item", "decide", bot_item["alias"],
            "--decision", "accept", "--priority", "P1", "--by", "alice",
        )
        head_after_decide = self.g(self.env_remote, "rev-parse", "main").stdout
        self.assertNotEqual(head_after_decide, head_after_bot)

        # Raw telemetry add in bot does NOT push to remote.
        self.delivery(
            target_bot, env_bot, "work-item", "add",
            "--source", "telemetry", "--ref", "fp:botnoise", "--title", "[nudge] local only",
            "--type", "bug",
        )
        self.assertEqual(self.g(self.env_remote, "rev-parse", "main").stdout, head_after_decide)

        # 2. Local debounced async push coalesces rapid writes into one background push.
        self.set_sync_cfg(self.home, {"auto": True, "push": True, "intake_auto": True,
                                      "pull_ttl_seconds": 60, "push_debounce_seconds": 0.4})
        m1 = self.delivery(
            self.target, self.env, "work-item", "add",
            "--source", "manual", "--ref", "2026-12-01-deb-1", "--title", "Debounced 1",
        )["data"]
        m2 = self.delivery(
            self.target, self.env, "work-item", "add",
            "--source", "manual", "--ref", "2026-12-01-deb-2", "--title", "Debounced 2",
        )["data"]

        # Wait up to 8s for background debounced worker to push both items to remote.
        deadline = time.time() + 8.0
        remote_has_both = False
        while time.time() < deadline:
            blob = self.g(self.env_remote, "show", f"main:{USER_RECORDS}").stdout
            if m1["id"] in blob and m2["id"] in blob and bot_item["id"] in blob:
                remote_has_both = True
                break
            time.sleep(0.15)
        self.assertTrue(remote_has_both, "background debounced sync did not push both items in time")

    def test_optimistic_claim_start_pre_pull_and_concurrent_push_race(self):
        """[IT-fec9040a.AC7] intake start detects remote claims on pre-pull and recovers from true push races."""
        # Configure dedicated central worktrees on both hosts (production multi-machine sync
        # architecture: `records_sync()` only syncs dedicated env + central repos, never active
        # working project checkouts).
        self.ok(self.loome("sync", "--central-from", str(self.target), "--no-push", env=self.env))
        self.ok(self.loome("sync", env=self.env))
        home_b, env_b, target_b, _env_repo_b = self.setup_machine("home-ac7")
        self.ok(self.loome("sync", "--central-from", str(target_b), "--no-push", env=env_b))
        for h in (self.home, home_b):
            self.set_sync_cfg(h, {"auto": True, "push": True, "intake_auto": True,
                                  "pull_ttl_seconds": 60, "push_debounce_seconds": 0})

        # Create three ready auto_start items and sync them to both A and B.
        items = []
        for idx, prio in ((1, "P1"), (2, "P2"), (3, "P3")):
            it = self.delivery(
                self.target, self.env, "work-item", "--no-sync", "add",
                "--source", "manual", "--ref", f"2026-12-01-claim-{idx}", "--title", f"Claimable {idx}",
                "--received-at", f"2026-12-01T15:0{idx}:00+08:00",
            )["data"]
            self.delivery(
                self.target, self.env, "work-item", "--no-sync", "decide", it["alias"],
                "--decision", "accept", "--priority", prio, "--auto-start", "--by", "alice",
            )
            items.append(it)
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.ok(self.loome("sync", "--records-only", "--pull-only", env=env_b))

        # Case 1: Pre-pull detection — A claims item 1 and pushes; B tries to claim item 1 -> exit 3 `claimed` + next=item 2.
        won_a = self.delivery(
            self.target, self.env, "work-item", "start", items[0]["alias"],
            "--key", "claim-feat-1", "--by", "alice",
        )["data"]
        self.assertEqual(won_a["status"], "in_progress")
        self.assertTrue(won_a["claim"]["pushed"])

        lost_b = self.delivery(
            target_b, env_b, "work-item", "start", items[0]["alias"],
            "--key", "claim-feat-1-b", "--by", "bob", expect=3,
        )
        self.assertFalse(lost_b["ok"])
        self.assertEqual(lost_b["error"]["code"], "claimed")
        self.assertEqual(lost_b["error"]["next_item"]["id"], items[1]["id"])

        # Case 2: True concurrent push race on item 2 — A pushes between B's pre-pull and B's push.
        orig_records_sync = sync.records_sync
        raced = False

        def raced_sync(user_scope, *, pull_only=False, no_push=False, out=None):
            nonlocal raced
            if not pull_only and not no_push and not raced:
                raced = True
                # Simulate Machine A winning the remote push right before Machine B pushes.
                self.delivery(
                    self.target, self.env, "work-item", "start", items[1]["alias"],
                    "--key", "claim-feat-2-winner", "--by", "alice",
                )
            return orig_records_sync(user_scope, pull_only=pull_only, no_push=no_push, out=out)

        # Regression guard (WI-abba7f7f): simulate a caller environment with LOOME_STATE_ROOT /
        # LOOME_DATA_DB / LOOME_PROJECT_CONFIG set and verify clear=True prevents any leak into it.
        sentinel_state = self.tmp / "sentinel-state-root"
        outer_env = {
            **os.environ,
            "LOOME_STATE_ROOT": str(sentinel_state),
            "LOOME_DATA_DB": str(sentinel_state / "data" / "loome.db"),
            "LOOME_PROJECT_CONFIG": str(sentinel_state / "project.json"),
        }
        inproc_env = {
            **env_b,
            "LOOME_DATA_CLI": str(home_b / ".loome" / "core" / "store" / "loome_data.py"),
        }
        old_cwd = os.getcwd()
        with mock.patch.dict(os.environ, outer_env, clear=True):
            with mock.patch.dict(os.environ, inproc_env, clear=True), \
                    mock.patch.object(sync, "records_sync", raced_sync):
                os.chdir(target_b)
                try:
                    conf_b = delivery_cfg.load(str(target_b / ".loome" / "config" / "project.json"), cwd=target_b)
                    db_b = data_mod.Data(None)
                    q_b = work_items_mod.WorkItems(db_b, conf_b.project, None)
                    args_b = SimpleNamespace(
                        id=items[1]["alias"], by="bob", key="claim-feat-2-loser",
                        parent=None, title=None, status="in_progress", external_ref=None,
                    )
                    with self.assertRaises(work_items_mod.WorkItemError) as ctx:
                        work_item_sync.claim_start(q_b, args_b, conf_b.workdir, conf_b.root, None)
                finally:
                    os.chdir(old_cwd)
        self.assertFalse(sentinel_state.exists(), f"in-process claim_start leaked into {sentinel_state}")

        self.assertEqual(ctx.exception.code, "claimed")
        self.assertEqual(ctx.exception.extra["next_item"]["id"], items[2]["id"])
        # Both machines have 0 open conflicts and agree item 2 is in_progress under A's winner key.
        self.assertEqual(self.delivery(target_b, env_b, "data", "conflicts")["data"], [])
        self.ok(self.loome("sync", "--records-only", env=self.env))
        self.assertEqual(self.delivery(self.target, self.env, "data", "conflicts")["data"], [])
        a_show = self.delivery(self.target, self.env, "work-item", "--no-sync", "show", items[1]["alias"])["data"]
        b_show = self.delivery(target_b, env_b, "work-item", "--no-sync", "show", items[1]["alias"])["data"]
        self.assertEqual(a_show["status"], "in_progress")
        self.assertEqual(b_show["status"], "in_progress")
        self.assertEqual(a_show.get("legacy"), b_show.get("legacy"))

        # Case 3: Pre-pull conflict (B edited item 3 locally unpushed while A claimed item 3 and pushed)
        # -> B returns `claimed` with 0 conflicts.
        self.delivery(
            target_b, env_b, "work-item", "edit", "--no-sync", items[2]["alias"],
            "--by", "bob", "--note", "local unpushed note",
        )
        self.delivery(
            self.target, self.env, "work-item", "start", items[2]["alias"],
            "--key", "claim-feat-3-winner", "--by", "alice",
        )
        lost_conflict = self.delivery(
            target_b, env_b, "work-item", "start", items[2]["alias"],
            "--key", "claim-feat-3-orphan", "--by", "bob", expect=3,
        )
        self.assertEqual(lost_conflict["error"]["code"], "claimed")
        self.assertEqual(self.delivery(target_b, env_b, "data", "conflicts")["data"], [])

    def test_records_sync_never_pushes_unpushed_user_commits_in_project_repo(self):
        """MF-6 regression: without a central worktree, records_sync() must never commit/rebase/push project_repo."""
        remote_head_before = self.g(self.project_remote, "rev-parse", "main").stdout.strip()
        (self.target / "wip-unreviewed.txt").write_text("do not push this from background hook\n", encoding="utf-8")
        self.g(self.target, "add", "wip-unreviewed.txt")
        self.g(self.target, "commit", "-qm", "wip: unreviewed user commit")
        local_head = self.g(self.target, "rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(local_head, remote_head_before)

        # Create a shared work_item so the store has project-part changes, then run records_sync().
        self.delivery(
            self.target, self.env, "work-item", "--no-sync", "add",
            "--source", "manual", "--ref", "2026-12-01-shared-no-central",
            "--title", "Shared item without central", "--visibility", "shared",
        )
        self.ok(self.loome("sync", "--records-only", env=self.env))

        # Project remote MUST NOT have received the user's unpushed commit or any background sync commit.
        self.assertEqual(self.g(self.project_remote, "rev-parse", "main").stdout.strip(), remote_head_before)
        self.assertEqual(self.g(self.target, "rev-parse", "HEAD").stdout.strip(), local_head)

    def test_hostile_loome_env_never_leaks_to_external_state_root(self):
        """[WI-02be2751] Hostile LOOME_STATE_ROOT/LOOME_DATA_DB/LOOME_PROJECT_CONFIG never leak out of temp HOMEs."""
        hostile_sr = self.tmp / "hostile-state-root"
        hostile_sr.mkdir()
        hostile_db = self.tmp / "hostile-db" / "loome.db"
        hostile_cfg = self.tmp / "hostile-project.json"
        hostile_cfg.write_text('{"delivery": {"project": "hostile"}}\n', encoding="utf-8")
        hostile_vars = {
            "LOOME_STATE_ROOT": str(hostile_sr),
            "LOOME_DATA_DB": str(hostile_db),
            "LOOME_PROJECT_CONFIG": str(hostile_cfg),
        }
        with mock.patch.dict(os.environ, hostile_vars):
            self.test_optimistic_claim_start_pre_pull_and_concurrent_push_race()
        self.assertEqual(list(hostile_sr.rglob("*")), [])
        self.assertFalse(hostile_db.exists())


if __name__ == "__main__":
    unittest.main()
