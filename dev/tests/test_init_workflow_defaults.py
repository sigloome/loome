"""Tests for IT-311a87b0 (IN-bdae8d01 / D-09615cd2):
- [IT-311a87b0.AC1] Complete, portable default workflow configuration at `loome init`
- [IT-311a87b0.AC2] setting-up-loome SU-13, loome-doctor DR-6, and updated examples
- [IT-311a87b0.AC3] loome doctor validation of intake rules, owner consistency, and callbacks

Uses isolated fake HOME / CODEX_HOME and temporary git repos only.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_install import LoomeTestCase, REPO, sh  # noqa: E402

IDENTITY = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


class InitWorkflowDefaultsTests(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.env = dict(self.env, **IDENTITY)
        self.code = self.home / "code"
        self.code.mkdir(parents=True, exist_ok=True)
        self.proj = self.code / "fresh-proj"

    def delivery(self, cwd: Path, *args: str) -> dict:
        script = self.home / ".loome" / "core" / "delivery-workflow" / "delivery.py"
        p = sh(cwd, sys.executable, "-B", str(script), *args, env=self.env)
        return json.loads(p.stdout)

    def test_ac1_fresh_init_scaffolds_complete_workflow_defaults_and_tapd_auto_accept(self):
        """[IT-311a87b0.AC1] Fresh init scaffolds project.json + intake-rules.json with adapter defaults."""
        p = self.loome("init", "--to", str(self.proj), "--owner", "alice", "--yes")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(sh(self.proj, "git", "status", "--porcelain", env=self.env).stdout, "")

        proj_cfg = json.loads((self.proj / ".loome/config/project.json").read_text(encoding="utf-8"))
        self.assertEqual(proj_cfg["paths"]["intake_rules"], ".loome/config/intake-rules.json")
        delivery = proj_cfg["delivery"]
        self.assertEqual(delivery["project"], "fresh-proj")
        self.assertEqual(delivery["roles"]["owner"], "alice")
        self.assertEqual(delivery["entrypoints"]["requirements"]["skill"], "requirements-management")
        self.assertEqual(delivery["entrypoints"]["requirements"]["provider"], "local")
        self.assertEqual(delivery["intake_processor"]["push"], {"times": ["09:30", "13:30"], "weekdays_only": True})
        cb_ids = [c["id"] for c in delivery["callbacks"]["defaults"]]
        self.assertEqual(cb_ids, ["cb-builtin-origin-notify", "cb-builtin-unblock", "cb-builtin-loop"])

        rules = json.loads((self.proj / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))
        self.assertEqual(rules["schema_version"], 1)
        self.assertEqual(rules["owner"], "alice")
        self.assertEqual(rules["default_priority"], "P2")
        rule_map = {r["id"]: r for r in rules["rules"]}
        self.assertEqual(rule_map["owner-bug"], {
            "id": "owner-bug",
            "when": {"requester": ["$owner"], "kind": ["bug"]},
            "then": {"priority": "P1", "auto_start": True},
        })
        self.assertEqual(rule_map["owner-any"], {
            "id": "owner-any",
            "when": {"requester": ["$owner"]},
            "then": {"auto_start": True},
        })
        self.assertEqual(rule_map["tapd-assigned-to-owner"], {
            "id": "tapd-assigned-to-owner",
            "when": {"source": ["tapd"], "assignee": ["$owner"]},
            "then": {"auto_start": False},
        })

        # Verify rules and callbacks work end-to-end via delivery.py intake add + show.
        tapd_added = self.delivery(
            self.proj, "intake", "add",
            "--source", "tapd", "--ref", "story:11001", "--title", "PM assigned TAPD story",
            "--requester", "pm_user", "--assignee", "alice", "--kind", "feature",
            "--priority", "P1", "--by", "collector",
        )["data"]
        tapd_item = self.delivery(self.proj, "intake", "show", tapd_added["id"])["data"]
        self.assertEqual(tapd_item["status"], "accepted")
        self.assertFalse(tapd_item["auto_start"])
        self.assertEqual(tapd_item["priority"], "P1")
        self.assertTrue(any(c["id"] == "cb-tapd-completion" for c in tapd_item["callbacks"]))

        # Owner-raised item auto-starts.
        owner_added = self.delivery(
            self.proj, "intake", "add",
            "--source", "manual", "--ref", "2026-12-22-owner-task", "--title", "Owner feature",
            "--requester", "alice", "--kind", "feature", "--by", "alice",
        )["data"]
        owner_item = self.delivery(self.proj, "intake", "show", owner_added["id"])["data"]
        self.assertEqual(owner_item["status"], "accepted")
        self.assertTrue(owner_item["auto_start"])

        # GitLab item assigned to owner stays new (manual confirmation default), with GitLab callback attached.
        gl_added = self.delivery(
            self.proj, "intake", "add",
            "--source", "gitlab", "--ref", "team/app#42", "--title", "GitLab issue",
            "--requester", "colleague", "--assignee", "alice", "--kind", "feature",
            "--by", "collector",
        )["data"]
        gl_item = self.delivery(self.proj, "intake", "show", gl_added["id"])["data"]
        self.assertEqual(gl_item["status"], "new")
        self.assertTrue(any(c["id"] == "cb-gitlab-completion" for c in gl_item["callbacks"]))

        # Doctor passes with zero workflow problems or warnings.
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("WARN    workflow", doc.stdout)
        self.assertNotIn("PROBLEM", doc.stdout)

    def test_ac1_dry_run_preview_owner_resolution_and_idempotent_edit_protection(self):
        """[IT-311a87b0.AC1] Dry-run prints full defaults; --answers/--owner/git-config resolve; edits are preserved."""
        # Dry-run on nonexistent repo prints proposed full config and writes nothing.
        dry = self.ok(self.loome("init", "--to", str(self.proj), "--owner", "bob", "--dry-run"))
        self.assertFalse(self.proj.exists())
        self.assertIn("workflow defaults: project=fresh-proj owner=bob", dry.stdout)
        self.assertIn("proposed .loome/config/project.json:", dry.stdout)
        self.assertIn("proposed .loome/config/intake-rules.json:", dry.stdout)
        self.assertIn("tapd-assigned-to-owner", dry.stdout)

        # Invalid/placeholder --owner exits 2.
        for bad_owner in ("", "<username>"):
            bad = self.loome("init", "--to", str(self.proj), "--owner", bad_owner)
            self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)

        # --answers sets owner cleanly.
        ans = self.tmp / "answers.json"
        ans.write_text(json.dumps({"owner": "carol"}), encoding="utf-8")
        p1 = self.loome("init", "--to", str(self.proj), "--answers", str(ans), "--yes")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        self.assertEqual(
            json.loads((self.proj / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))["owner"],
            "carol",
        )

        # Rerun is 100% idempotent.
        head1 = sh(self.proj, "git", "rev-parse", "HEAD", env=self.env).stdout
        p2 = self.loome("init", "--to", str(self.proj), "--yes")
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertIn("unchanged .loome/config/project.json", p2.stdout)
        self.assertIn("unchanged .loome/config/intake-rules.json", p2.stdout)
        self.assertEqual(sh(self.proj, "git", "rev-parse", "HEAD", env=self.env).stdout, head1)

        # User edits project.json and intake-rules.json (even keeping generated_by): init preserves both.
        pj_path = self.proj / ".loome/config/project.json"
        pj_data = json.loads(pj_path.read_text(encoding="utf-8"))
        pj_data["delivery"]["roles"]["owner"] = "custom_owner"
        pj_path.write_text(json.dumps(pj_data, indent=2) + "\n", encoding="utf-8")

        ir_path = self.proj / ".loome/config/intake-rules.json"
        ir_data = json.loads(ir_path.read_text(encoding="utf-8"))
        ir_data["owner"] = "custom_owner"
        ir_data["default_priority"] = "P1"
        ir_path.write_text(json.dumps(ir_data, indent=2) + "\n", encoding="utf-8")

        sh(self.proj, "git", "add", "-A", env=self.env)
        sh(self.proj, "git", "commit", "-qm", "user customization", env=self.env)

        p3 = self.loome("init", "--to", str(self.proj), "--owner", "dave", "--yes")
        self.assertEqual(p3.returncode, 0, p3.stdout + p3.stderr)
        self.assertIn("KEPT    .loome/config/project.json: edited in the project repo", p3.stdout)
        self.assertIn("KEPT    .loome/config/intake-rules.json: edited in the project repo", p3.stdout)
        self.assertEqual(json.loads(pj_path.read_text(encoding="utf-8"))["delivery"]["roles"]["owner"], "custom_owner")
        self.assertEqual(json.loads(ir_path.read_text(encoding="utf-8"))["default_priority"], "P1")

    def test_ac1_kept_project_json_owner_wins_over_cli_for_owned_intake_rules(self):
        """[IT-311a87b0.AC1] Editing only project.json keeps intake-rules.json owner aligned on rerun."""
        self.assertEqual(self.loome("init", "--to", str(self.proj), "--owner", "alice", "--yes").returncode, 0)
        pj_path = self.proj / ".loome/config/project.json"
        ir_path = self.proj / ".loome/config/intake-rules.json"
        pj_data = json.loads(pj_path.read_text(encoding="utf-8"))
        pj_data["delivery"]["roles"]["owner"] = "kept_owner"
        pj_path.write_text(json.dumps(pj_data, indent=2) + "\n", encoding="utf-8")
        sh(self.proj, "git", "add", "-A", env=self.env)
        sh(self.proj, "git", "commit", "-qm", "edit project.json owner only", env=self.env)

        p = self.loome("init", "--to", str(self.proj), "--owner", "other_owner", "--yes")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("KEPT    .loome/config/project.json: edited in the project repo", p.stdout)
        self.assertIn("workflow config (owner kept_owner,", p.stdout)
        self.assertEqual(json.loads(ir_path.read_text(encoding="utf-8"))["owner"], "kept_owner")
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("PROBLEM", doc.stdout)
        self.assertNotIn("WARN    workflow", doc.stdout)

    def test_ac1_from_workspace_with_intake_rules_only_links_existing_rules(self):
        """[IT-311a87b0.AC1] --from with project/delivery/intake-rules.json but no project.json avoids dangling path."""
        ws = self.git_init(self.tmp / "ws-ir-only")
        (ws / "AGENTS.md").write_text("# ws rules\n", encoding="utf-8")
        ir_file = ws / "project/delivery/intake-rules.json"
        ir_file.parent.mkdir(parents=True, exist_ok=True)
        ir_file.write_text(json.dumps({
            "schema_version": 1,
            "owner": "ws_owner",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }, indent=2) + "\n", encoding="utf-8")
        sh(ws, "git", "add", "-A", env=self.env)
        sh(ws, "git", "commit", "-qm", "ws intake rules only", env=self.env)

        p = self.loome("init", "--to", str(self.proj), "--from", str(ws), "--yes")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        proj_cfg = json.loads((self.proj / ".loome/config/project.json").read_text(encoding="utf-8"))
        self.assertEqual(proj_cfg["paths"]["intake_rules"], "project/delivery/intake-rules.json")
        self.assertTrue((self.proj / "project/delivery/intake-rules.json").is_file())
        self.assertFalse((self.proj / ".loome/config/intake-rules.json").exists())
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("PROBLEM", doc.stdout)
        self.assertNotIn("WARN    workflow", doc.stdout)

    def test_ac1_owner_fallback_git_user_name_and_provider_detection(self):
        """[IT-311a87b0.AC1] Owner falls back to git config user.name; provider auto-detects from connectors."""
        env_repo = self.git_init(self.code / "loome-env")
        (env_repo / "connectors.json").write_text(json.dumps({
            "servers": {
                "mcp-server-tapd": {"command": "npx", "args": ["-y", "mcp-server-tapd"]},
            },
        }), encoding="utf-8")
        sh(env_repo, "git", "add", "-A", env=self.env)
        sh(env_repo, "git", "commit", "-qm", "add tapd connector", env=self.env)

        repo = self.git_init(self.code / "git-owner-proj")
        sh(repo, "git", "config", "user.name", "git_alice", env=self.env)
        p = self.loome("init", "--to", str(repo), "--person", str(env_repo), "--yes")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

        proj_cfg = json.loads((repo / ".loome/config/project.json").read_text(encoding="utf-8"))
        self.assertEqual(proj_cfg["delivery"]["roles"]["owner"], "git_alice")
        self.assertEqual(proj_cfg["delivery"]["entrypoints"]["requirements"]["provider"], "tapd")
        rules = json.loads((repo / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))
        self.assertEqual(rules["owner"], "git_alice")
        self.ok(self.loome("doctor", "--user"))

    def test_ac1_dynamic_adapter_discovery_without_hardcoding(self):
        """[IT-311a87b0.AC1] New intake adapter channel.json default_rules are discovered dynamically."""
        src_copy = self.tmp / "loome-copy"
        shutil.copytree(REPO, src_copy, ignore=shutil.ignore_patterns(".git", "__pycache__", ".loome"))
        custom = src_copy / "adapters" / "customtracker"
        (custom / "intake").mkdir(parents=True)
        (custom / "callback").mkdir(parents=True)
        (custom / "intake" / "hooks.py").write_text("def default_callbacks(item): return []\n", encoding="utf-8")
        (custom / "callback" / "handler.py").write_text("# handler\n", encoding="utf-8")
        (custom / "intake" / "channel.json").write_text(json.dumps({
            "source": "customtracker",
            "default_rules": [
                {
                    "id": "customtracker-assigned-to-owner",
                    "when": {"source": ["customtracker"], "assignee": ["$owner"]},
                    "then": {"auto_start": False},
                }
            ],
            "callback_hooks": "intake/hooks.py",
            "callback_handler": "callback/handler.py",
        }), encoding="utf-8")

        p = self.loome("init", "--to", str(self.proj), "--owner", "alice", "--yes",
                       script=src_copy / "install" / "loome.py")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        rules = json.loads((self.proj / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))
        rule_ids = [r["id"] for r in rules["rules"]]
        self.assertIn("customtracker-assigned-to-owner", rule_ids)
        self.ok(self.loome("doctor", "--user", script=src_copy / "install" / "loome.py"))

    def test_ac2_skills_and_examples_updated(self):
        """[IT-311a87b0.AC2] setting-up-loome SU-13, loome-doctor DR-6, and config examples."""
        su_skill = (REPO / "core/skills/setting-up-loome/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("| `SU-13` |", su_skill)
        self.assertIn("auto_start: false", su_skill)
        self.assertNotIn("tapd", su_skill.lower())

        dr_skill = (REPO / "core/skills/loome-doctor/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("| `DR-6` |", dr_skill)

        ir_ex = json.loads((REPO / "core/delivery-workflow/config/intake-rules.example.json").read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in ir_ex["rules"]],
                         ["owner-bug", "owner-any", "platform-assigned-to-owner"])

        pj_ex = json.loads((REPO / "core/delivery-workflow/config/project.example.json").read_text(encoding="utf-8"))
        self.assertIn("roles", pj_ex["delivery"])
        self.assertIn("intake_processor", pj_ex["delivery"])
        self.assertIn("callbacks", pj_ex["delivery"])

    def test_ac3_doctor_validates_intake_rules_owner_consistency_and_callbacks(self):
        """[IT-311a87b0.AC3] doctor warns on missing/placeholder/provider gaps and fails on broken config."""
        self.ok(self.loome("init", "--to", str(self.proj), "--owner", "alice", "--yes"))
        pj_path = self.proj / ".loome/config/project.json"
        ir_path = self.proj / ".loome/config/intake-rules.json"
        base_pj = json.loads(pj_path.read_text(encoding="utf-8"))
        base_ir = json.loads(ir_path.read_text(encoding="utf-8"))

        def run_doc():
            return subprocess.run(
                [sys.executable, "-B", str(self.home / ".loome/install/loome.py"), "doctor", "--user"],
                cwd=self.proj, env=self.env, capture_output=True, text=True,
            )

        # 1. Missing paths.intake_rules -> WARN (exit 0) with repair hint.
        pj = json.loads(json.dumps(base_pj))
        pj["paths"].pop("intake_rules")
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)
        self.assertIn("WARN    workflow", d.stdout)
        self.assertIn("paths.intake_rules is not configured", d.stdout)

        # 2. Placeholder owner & enabled provider missing assignee rule -> WARN (exit 0) with repair hint.
        pj = json.loads(json.dumps(base_pj))
        pj["delivery"]["entrypoints"]["requirements"]["provider"] = "tapd"
        pj["delivery"]["roles"]["owner"] = "<username>"
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        ir = json.loads(json.dumps(base_ir))
        ir["owner"] = "<username>"
        ir["rules"] = [r for r in ir["rules"] if r["id"] != "tapd-assigned-to-owner"]
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)
        self.assertIn("delivery.roles.owner is unset", d.stdout)
        self.assertIn("intake rules owner is unset", d.stdout)
        self.assertIn("missing rule 'tapd-assigned-to-owner'", d.stdout)

        # 3. Owner mismatch between delivery.roles.owner and intake_rules.owner -> PROBLEM (exit 1).
        pj = json.loads(json.dumps(base_pj))
        pj["delivery"]["roles"]["owner"] = "alice"
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        ir = json.loads(json.dumps(base_ir))
        ir["owner"] = "bob"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("PROBLEM workflow", d.stdout)
        self.assertIn("conflicts with intake_rules owner", d.stdout)

        # 4. Syntactically broken intake-rules.json / invalid callback spec -> PROBLEM (exit 1).
        ir_path.write_text("{not valid json", encoding="utf-8")
        pj["delivery"]["callbacks"]["defaults"] = [{"kind": "bogus", "on": ["intake.done"]}]
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("invalid JSON", d.stdout)
        self.assertIn("callback kind must be one of", d.stdout)

        # 5. Bool schema_version, invalid provider path, and callback adapter missing callback/handler.py -> PROBLEM.
        ir_bool = json.loads(json.dumps(base_ir))
        ir_bool["schema_version"] = True
        ir_path.write_text(json.dumps(ir_bool), encoding="utf-8")
        pj = json.loads(json.dumps(base_pj))
        pj["delivery"]["entrypoints"]["requirements"]["provider"] = "../evil"
        (self.home / ".loome/adapters/hooksonly/intake").mkdir(parents=True, exist_ok=True)
        (self.home / ".loome/adapters/hooksonly/intake/hooks.py").write_text("def default_callbacks(i): return []\n",
                                                                             encoding="utf-8")
        pj["delivery"]["callbacks"]["defaults"] = [{
            "kind": "notify",
            "adapter": "hooksonly",
            "on": ["intake.done"],
        }]
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("unsupported schema_version True", d.stdout)
        self.assertIn("invalid requirements provider '../evil'", d.stdout)
        self.assertIn("callback adapter 'hooksonly' has no valid handler", d.stdout)

        # 6. Broken adapter callback reference in installed copy -> PROBLEM (exit 1).
        pj_path.write_text(json.dumps(base_pj), encoding="utf-8")
        ir_path.write_text(json.dumps(base_ir), encoding="utf-8")
        installed_ch = self.home / ".loome/adapters/tapd/intake/channel.json"
        ch_data = json.loads(installed_ch.read_text(encoding="utf-8"))
        ch_data["callback_hooks"] = "intake/nonexistent.py"
        installed_ch.write_text(json.dumps(ch_data), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("broken callback_hooks reference", d.stdout)


if __name__ == "__main__":
    unittest.main()
