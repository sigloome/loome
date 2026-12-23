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

        # Verify rules and callbacks work end-to-end via delivery.py work-item add + show.
        tapd_added = self.delivery(
            self.proj, "work-item", "add",
            "--source", "tapd", "--ref", "story:11001", "--title", "PM assigned TAPD story",
            "--requester", "pm_user", "--assignee", "alice", "--kind", "feature",
            "--priority", "P1", "--by", "collector",
        )["data"]
        tapd_item = self.delivery(self.proj, "work-item", "show", tapd_added["id"])["data"]
        self.assertEqual(tapd_item["status"], "ready")
        self.assertFalse(tapd_item["auto_start"])
        self.assertEqual(tapd_item["priority"], "P1")
        self.assertTrue(any(c["id"] == "cb-tapd-completion" for c in tapd_item["callbacks"]))

        # Owner-raised item auto-starts.
        owner_added = self.delivery(
            self.proj, "work-item", "add",
            "--source", "manual", "--ref", "2026-12-22-owner-task", "--title", "Owner feature",
            "--requester", "alice", "--kind", "feature", "--by", "alice",
        )["data"]
        owner_item = self.delivery(self.proj, "work-item", "show", owner_added["id"])["data"]
        self.assertEqual(owner_item["status"], "ready")
        self.assertTrue(owner_item["auto_start"])

        # GitLab item assigned to owner stays intake (manual confirmation default), with GitLab callback attached.
        gl_added = self.delivery(
            self.proj, "work-item", "add",
            "--source", "gitlab", "--ref", "team/app#42", "--title", "GitLab issue",
            "--requester", "colleague", "--assignee", "alice", "--kind", "feature",
            "--by", "collector",
        )["data"]
        gl_item = self.delivery(self.proj, "work-item", "show", gl_added["id"])["data"]
        self.assertEqual(gl_item["status"], "intake")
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

    def test_ac1_kept_target_intake_rules_owner_conflict_and_alignment(self):
        """[IT-311a87b0.AC1] Kept target intake-rules.json rejects conflicting --owner and aligns otherwise."""
        self.assertEqual(self.loome("init", "--to", str(self.proj), "--owner", "alice", "--yes").returncode, 0)
        pj_path = self.proj / ".loome/config/project.json"
        ir_path = self.proj / ".loome/config/intake-rules.json"
        ir_data = json.loads(ir_path.read_text(encoding="utf-8"))
        ir_data["owner"] = "custom_ir_owner"
        ir_path.write_text(json.dumps(ir_data, indent=2) + "\n", encoding="utf-8")
        sh(self.proj, "git", "add", "-A", env=self.env)
        sh(self.proj, "git", "commit", "-qm", "edit intake-rules.json owner only", env=self.env)

        # Conflicting explicit --owner fails with exit 2 before writing anything to target, env repo, or HOME.
        pj_before = pj_path.read_bytes()
        snap_proj = self.snapshot(self.proj)
        snap_env_repo = self.snapshot(self.code / "loome-env")
        snap_home_loome = self.snapshot(self.home / ".loome")
        p_bad = self.loome("init", "--to", str(self.proj), "--owner", "other_owner", "--yes")
        self.assertEqual(p_bad.returncode, 2, p_bad.stdout + p_bad.stderr)
        self.assertIn("conflicts with existing kept .loome/config/intake-rules.json owner", p_bad.stderr)
        self.assertEqual(pj_path.read_bytes(), pj_before)
        self.assertEqual(self.snapshot(self.proj), snap_proj)
        self.assertEqual(self.snapshot(self.code / "loome-env"), snap_env_repo)
        self.assertEqual(self.snapshot(self.home / ".loome"), snap_home_loome)

        # Rerun without conflicting --owner aligns owned project.json to kept intake-rules.json owner.
        p_ok = self.loome("init", "--to", str(self.proj), "--yes")
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertEqual(
            json.loads(pj_path.read_text(encoding="utf-8"))["delivery"]["roles"]["owner"],
            "custom_ir_owner",
        )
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
        self.assertEqual(proj_cfg["delivery"]["roles"]["owner"], "ws_owner")
        self.assertTrue((self.proj / "project/delivery/intake-rules.json").is_file())
        self.assertFalse((self.proj / ".loome/config/intake-rules.json").exists())
        doc = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("PROBLEM", doc.stdout)
        self.assertNotIn("WARN    workflow", doc.stdout)

        # --drop project/delivery/intake-rules.json scaffolds .loome/config/intake-rules.json instead of dangling.
        proj_drop = self.code / "proj-drop-ir"
        p_drop = self.loome("init", "--to", str(proj_drop), "--from", str(ws),
                            "--drop", "project/delivery/intake-rules.json", "--owner", "alice", "--yes")
        self.assertEqual(p_drop.returncode, 0, p_drop.stdout + p_drop.stderr)
        drop_cfg = json.loads((proj_drop / ".loome/config/project.json").read_text(encoding="utf-8"))
        self.assertEqual(drop_cfg["paths"]["intake_rules"], ".loome/config/intake-rules.json")
        self.assertTrue((proj_drop / ".loome/config/intake-rules.json").is_file())
        self.assertFalse((proj_drop / "project/delivery/intake-rules.json").exists())

    def test_ac1_from_workspace_owner_alignment_both_directions(self):
        """[IT-311a87b0.AC1] --from + --owner aligns project.json and intake-rules.json in both directions."""
        # Case A: ws project.json sets roles.owner='ws_owner' and has no intake-rules.json -> --owner alice wins.
        ws_a = self.git_init(self.tmp / "ws-proj-owner")
        (ws_a / "AGENTS.md").write_text("# ws a\n", encoding="utf-8")
        pj_a = ws_a / "project/delivery/project.json"
        pj_a.parent.mkdir(parents=True, exist_ok=True)
        pj_a.write_text(json.dumps({
            "schema_version": 1,
            "project_id": "ws-a",
            "roles": {"owner": "ws_owner"},
        }), encoding="utf-8")
        sh(ws_a, "git", "add", "-A", env=self.env)
        sh(ws_a, "git", "commit", "-qm", "ws a", env=self.env)

        proj_a = self.code / "proj-a"
        pa = self.loome("init", "--to", str(proj_a), "--from", str(ws_a), "--owner", "alice", "--yes")
        self.assertEqual(pa.returncode, 0, pa.stdout + pa.stderr)
        self.assertEqual(
            json.loads((proj_a / ".loome/config/project.json").read_text(encoding="utf-8"))["delivery"]["roles"]["owner"],
            "alice",
        )
        self.assertEqual(
            json.loads((proj_a / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))["owner"],
            "alice",
        )
        doc_a = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("PROBLEM", doc_a.stdout)
        self.assertNotIn("WARN    workflow", doc_a.stdout)

        # Plain rerun without --owner replays saved owner ('alice') instead of reverting to 'ws_owner'.
        head_a = sh(proj_a, "git", "rev-parse", "HEAD", env=self.env).stdout
        pa_rerun = self.loome("init", "--to", str(proj_a), "--from", str(ws_a), "--yes")
        self.assertEqual(pa_rerun.returncode, 0, pa_rerun.stdout + pa_rerun.stderr)
        self.assertEqual(
            json.loads((proj_a / ".loome/config/project.json").read_text(encoding="utf-8"))["delivery"]["roles"]["owner"],
            "alice",
        )
        self.assertEqual(
            json.loads((proj_a / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))["owner"],
            "alice",
        )
        self.assertEqual(sh(proj_a, "git", "rev-parse", "HEAD", env=self.env).stdout, head_a)

        # Case B: ws intake-rules.json sets owner='ws_owner' and ws project.json omits roles.owner.
        ws_b = self.git_init(self.tmp / "ws-ir-owner")
        (ws_b / "AGENTS.md").write_text("# ws b\n", encoding="utf-8")
        (ws_b / "project/delivery").mkdir(parents=True, exist_ok=True)
        (ws_b / "project/delivery/project.json").write_text(json.dumps({
            "schema_version": 1,
            "project_id": "ws-b",
        }), encoding="utf-8")
        (ws_b / "project/delivery/intake-rules.json").write_text(json.dumps({
            "schema_version": 1,
            "owner": "ws_owner",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }), encoding="utf-8")
        sh(ws_b, "git", "add", "-A", env=self.env)
        sh(ws_b, "git", "commit", "-qm", "ws b", env=self.env)

        # Explicit conflicting --owner bob exits 2 cleanly before writing.
        proj_b = self.code / "proj-b"
        pb_bad = self.loome("init", "--to", str(proj_b), "--from", str(ws_b), "--owner", "bob", "--yes")
        self.assertEqual(pb_bad.returncode, 2, pb_bad.stdout + pb_bad.stderr)
        self.assertIn("conflicts with copied project/delivery/intake-rules.json owner", pb_bad.stderr)
        self.assertFalse(proj_b.exists())

        # Without conflicting --owner, project.json aligns roles.owner with copied intake-rules.json ('ws_owner').
        pb = self.loome("init", "--to", str(proj_b), "--from", str(ws_b), "--yes")
        self.assertEqual(pb.returncode, 0, pb.stdout + pb.stderr)
        self.assertEqual(
            json.loads((proj_b / ".loome/config/project.json").read_text(encoding="utf-8"))["delivery"]["roles"]["owner"],
            "ws_owner",
        )
        doc_b = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("PROBLEM", doc_b.stdout)
        self.assertNotIn("WARN    workflow", doc_b.stdout)

        # Case C: updating owner in src/project/delivery/intake-rules.json (alice -> bob) and rerunning
        # --from with --owner bob uses the updated source owner cleanly (no stale target cache conflict).
        ws_c = self.git_init(self.tmp / "ws-ir-update")
        (ws_c / "AGENTS.md").write_text("# ws c\n", encoding="utf-8")
        (ws_c / "project/delivery").mkdir(parents=True, exist_ok=True)
        (ws_c / "project/delivery/project.json").write_text(json.dumps({
            "schema_version": 1,
            "project_id": "ws-c",
        }), encoding="utf-8")
        ws_c_ir = ws_c / "project/delivery/intake-rules.json"
        ws_c_ir.write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }), encoding="utf-8")
        sh(ws_c, "git", "add", "-A", env=self.env)
        sh(ws_c, "git", "commit", "-qm", "ws c alice", env=self.env)

        proj_c = self.code / "proj-c"
        self.assertEqual(
            self.loome("init", "--to", str(proj_c), "--from", str(ws_c), "--owner", "alice", "--yes").returncode,
            0,
        )
        ws_c_ir.write_text(json.dumps({
            "schema_version": 1,
            "owner": "bob",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }), encoding="utf-8")
        sh(ws_c, "git", "add", "-A", env=self.env)
        sh(ws_c, "git", "commit", "-qm", "ws c update owner to bob", env=self.env)

        pc2 = self.loome("init", "--to", str(proj_c), "--from", str(ws_c), "--owner", "bob", "--yes")
        self.assertEqual(pc2.returncode, 0, pc2.stdout + pc2.stderr)
        self.assertEqual(
            json.loads((proj_c / "project/delivery/intake-rules.json").read_text(encoding="utf-8"))["owner"],
            "bob",
        )
        self.assertEqual(
            json.loads((proj_c / ".loome/config/project.json").read_text(encoding="utf-8"))["delivery"]["roles"]["owner"],
            "bob",
        )
        doc_c = self.ok(self.loome("doctor", "--user"))
        self.assertNotIn("PROBLEM", doc_c.stdout)
        self.assertNotIn("WARN    workflow", doc_c.stdout)

    def test_ac1_hand_edited_nondict_or_incomplete_project_json_no_crash_and_no_false_pass(self):
        """[IT-311a87b0.AC1] Non-dict or incomplete kept project.json never crashes and never emits false PASS."""
        # 1. Incomplete hand-written project.json (omits roles.owner and paths.intake_rules).
        incomplete = self.git_init(self.code / "proj-incomplete")
        (incomplete / ".loome/config").mkdir(parents=True)
        (incomplete / ".loome/config/project.json").write_text(
            json.dumps({"delivery": {"project": "proj-incomplete"}}) + "\n", encoding="utf-8",
        )
        sh(incomplete, "git", "add", "-A", env=self.env)
        sh(incomplete, "git", "commit", "-qm", "incomplete project.json", env=self.env)

        p1 = self.loome("init", "--to", str(incomplete), "--owner", "alice", "--yes")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        self.assertIn("KEPT    .loome/config/project.json", p1.stdout)
        self.assertNotIn("PASS      workflow config", p1.stdout)
        self.assertIn("NOTE      workflow (", p1.stdout)

        # 2. Kept project.json declaring paths.intake_rules without roles.owner scaffolds intake-rules
        # with resolved --owner ('alice', not '<username>') and still avoids false PASS workflow config.
        no_role_owner = self.git_init(self.code / "proj-ir-path-only")
        (no_role_owner / ".loome/config").mkdir(parents=True)
        (no_role_owner / ".loome/config/project.json").write_text(json.dumps({
            "paths": {"intake_rules": ".loome/config/intake-rules.json"},
            "delivery": {"project": "proj-ir-path-only"},
        }) + "\n", encoding="utf-8")
        sh(no_role_owner, "git", "add", "-A", env=self.env)
        sh(no_role_owner, "git", "commit", "-qm", "intake_rules without roles.owner", env=self.env)

        p4 = self.loome("init", "--to", str(no_role_owner), "--owner", "alice", "--yes")
        self.assertEqual(p4.returncode, 0, p4.stdout + p4.stderr)
        ir_written = json.loads((no_role_owner / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))
        self.assertEqual(ir_written["owner"], "alice")
        self.assertNotIn("PASS      workflow config", p4.stdout)
        self.assertIn("NOTE      workflow (", p4.stdout)

        # 3. Malformed non-dict fields inside hand-written project.json must not raise AttributeError.
        malformed = self.git_init(self.code / "proj-malformed")
        (malformed / ".loome/config").mkdir(parents=True)
        (malformed / ".loome/config/project.json").write_text(
            json.dumps({"delivery": [], "paths": "not-an-object"}) + "\n", encoding="utf-8",
        )
        sh(malformed, "git", "add", "-A", env=self.env)
        sh(malformed, "git", "commit", "-qm", "malformed project.json", env=self.env)

        p2 = self.loome("init", "--to", str(malformed), "--owner", "alice", "--yes")
        self.assertEqual(p2.returncode, 3, p2.stdout + p2.stderr)  # doctor --user flags PROBLEM
        self.assertIn("KEPT    .loome/config/project.json", p2.stdout)
        self.assertNotIn("PASS      workflow config", p2.stdout)

        # 4. Kept project.json + conflicting intake-rules.json owner triggers PROBLEM workflow (...) -> no PASS.
        conflict = self.git_init(self.code / "proj-conflict")
        (conflict / ".loome/config").mkdir(parents=True)
        (conflict / ".loome/config/project.json").write_text(json.dumps({
            "paths": {"intake_rules": ".loome/config/intake-rules.json"},
            "delivery": {"project": "proj-conflict", "roles": {"owner": "alice"}},
        }) + "\n", encoding="utf-8")
        (conflict / ".loome/config/intake-rules.json").write_text(json.dumps({
            "schema_version": 1,
            "owner": "bob",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }) + "\n", encoding="utf-8")
        sh(conflict, "git", "add", "-A", env=self.env)
        sh(conflict, "git", "commit", "-qm", "conflicting owners", env=self.env)

        p3 = self.loome("init", "--to", str(conflict), "--yes")
        self.assertEqual(p3.returncode, 3, p3.stdout + p3.stderr)
        self.assertIn("PROBLEM workflow", p3.stdout)
        self.assertNotIn("PASS      workflow config", p3.stdout)

    def test_ac1_invalid_callbacks_suppresses_pass_workflow_config(self):
        """[IT-311a87b0.AC1] Invalid callbacks.defaults[0] PROBLEM suppresses PASS workflow config."""
        bad_cb = self.git_init(self.code / "proj-bad-cb")
        (bad_cb / ".loome/config").mkdir(parents=True)
        (bad_cb / ".loome/config/project.json").write_text(json.dumps({
            "paths": {"intake_rules": ".loome/config/intake-rules.json"},
            "delivery": {
                "project": "proj-bad-cb",
                "roles": {"owner": "alice"},
                "callbacks": {"defaults": [{"kind": "bogus", "on": ["work_item.done"]}]},
            },
        }) + "\n", encoding="utf-8")
        (bad_cb / ".loome/config/intake-rules.json").write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }) + "\n", encoding="utf-8")
        sh(bad_cb, "git", "add", "-A", env=self.env)
        sh(bad_cb, "git", "commit", "-qm", "bad callbacks.defaults[0]", env=self.env)

        p5 = self.loome("init", "--to", str(bad_cb), "--yes")
        self.assertEqual(p5.returncode, 3, p5.stdout + p5.stderr)
        self.assertIn("callbacks.defaults[0]", p5.stdout)
        self.assertNotIn("PASS      workflow config", p5.stdout)

    def test_ac1_registered_business_repo_does_not_mask_target_wf_issue(self):
        """[IT-311a87b0.AC1] Registered business repo in Step 8b does not clobber target_wf_paths check."""
        biz = self.git_init(self.tmp / "remote" / "biz_svc")
        (biz / "README.md").write_text("# biz\n", encoding="utf-8")
        sh(biz, "git", "add", "-A", env=self.env)
        sh(biz, "git", "commit", "-qm", "init biz", env=self.env)

        proj_reg = self.git_init(self.code / "proj-with-biz")
        (proj_reg / "project").mkdir(parents=True)
        (proj_reg / "project/repositories.md").write_text(
            f"| repo | path |\n|---|---|\n| [biz_svc]({biz}) | `../biz_svc` |\n",
            encoding="utf-8",
        )
        (proj_reg / ".loome/config").mkdir(parents=True)
        (proj_reg / ".loome/config/project.json").write_text(json.dumps({
            "paths": {
                "repositories": "project/repositories.md",
                "intake_rules": ".loome/config/intake-rules.json",
            },
            "delivery": {
                "project": "proj-with-biz",
                "roles": {"owner": "alice"},
                "callbacks": {"defaults": [{"kind": "bogus", "on": ["work_item.done"]}]},
            },
        }) + "\n", encoding="utf-8")
        (proj_reg / ".loome/config/intake-rules.json").write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]}, "then": {"auto_start": True}}],
        }) + "\n", encoding="utf-8")
        sh(proj_reg, "git", "add", "-A", env=self.env)
        sh(proj_reg, "git", "commit", "-qm", "proj with biz and invalid callbacks", env=self.env)

        p = self.loome("init", "--to", str(proj_reg), "--clone-repos", "--yes")
        self.assertEqual(p.returncode, 3, p.stdout + p.stderr)
        self.assertIn("callbacks.defaults[0]", p.stdout)
        self.assertNotIn("PASS      workflow config", p.stdout)

    def test_ac1_invalid_intake_rule_suppresses_pass_workflow_config(self):
        """[IT-311a87b0.AC1] Invalid intake-rules.json[0] PROBLEM suppresses PASS workflow config."""
        bad_rule = self.git_init(self.code / "proj-bad-rule")
        (bad_rule / ".loome/config").mkdir(parents=True)
        (bad_rule / ".loome/config/project.json").write_text(json.dumps({
            "paths": {"intake_rules": ".loome/config/intake-rules.json"},
            "delivery": {"project": "proj-bad-rule", "roles": {"owner": "alice"}},
        }) + "\n", encoding="utf-8")
        (bad_rule / ".loome/config/intake-rules.json").write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [{"id": "bad-cond", "when": {"unknown_key": ["x"]}}],
        }) + "\n", encoding="utf-8")
        sh(bad_rule, "git", "add", "-A", env=self.env)
        sh(bad_rule, "git", "commit", "-qm", "bad intake-rules.json[0]", env=self.env)

        p6 = self.loome("init", "--to", str(bad_rule), "--yes")
        self.assertEqual(p6.returncode, 3, p6.stdout + p6.stderr)
        self.assertIn("intake-rules.json)[0]", p6.stdout)
        self.assertNotIn("PASS      workflow config", p6.stdout)

    def test_ac1_bot_env_rerun_with_new_owner_updates_owned_intake_rules(self):
        """[IT-311a87b0.AC1] Rerunning fresh --env bot init with a new --owner updates owned intake-rules.json."""
        bot_proj = self.code / "bot-proj"
        p1 = self.loome("init", "--env", "bot", "--to", str(bot_proj), "--owner", "alice", "--yes")
        self.assertEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        self.assertEqual(
            json.loads((bot_proj / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))["owner"],
            "alice",
        )
        p2 = self.loome("init", "--env", "bot", "--to", str(bot_proj), "--owner", "bob", "--yes")
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertEqual(
            json.loads((bot_proj / ".loome/config/project.json").read_text(encoding="utf-8"))["delivery"]["roles"]["owner"],
            "bob",
        )
        self.assertEqual(
            json.loads((bot_proj / ".loome/config/intake-rules.json").read_text(encoding="utf-8"))["owner"],
            "bob",
        )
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
        pj["delivery"]["callbacks"]["defaults"] = [{"kind": "bogus", "on": ["work_item.done"]}]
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
            "on": ["work_item.done"],
        }]
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("unsupported schema_version True", d.stdout)
        self.assertIn("invalid requirements provider '../evil'", d.stdout)
        self.assertIn("callback adapter 'hooksonly' has no valid handler", d.stdout)

        # 6. Unhashable JSON values (lists/dicts) in rule/callback enums produce PROBLEM, never TypeError;
        # trust_zone=None is allowed per callbacks.py default.
        ir_unhash = json.loads(json.dumps(base_ir))
        ir_unhash["default_priority"] = ["P1"]
        ir_unhash["rules"] = [{
            "id": "bad-prio-obj",
            "when": {"requester": ["$owner"]},
            "then": {"priority": {"bad": 1}},
        }]
        ir_path.write_text(json.dumps(ir_unhash), encoding="utf-8")
        pj = json.loads(json.dumps(base_pj))
        pj["delivery"]["callbacks"]["defaults"] = [
            {"kind": ["notify"], "on": ["work_item.done"]},
            {"kind": "notify", "trust_zone": {"bad": 1}, "mode": ["draft"], "on": ["work_item.done"]},
            {"kind": "loop", "actions": [{"bad": 1}], "on": ["work_item.merged"]},
            {"kind": "notify", "trust_zone": None, "on": ["work_item.done"]},
        ]
        pj_path.write_text(json.dumps(pj), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("invalid default_priority", d.stdout)
        self.assertIn("invalid priority {'bad': 1}", d.stdout)
        self.assertIn("callback kind must be one of", d.stdout)
        self.assertIn("unknown callback trust_zone {'bad': 1}", d.stdout)
        self.assertIn("callback mode must be one of", d.stdout)
        self.assertIn("loop callback needs valid 'actions'", d.stdout)
        self.assertNotIn("TypeError", d.stderr)

        # 7. Broken adapter callback reference in installed copy -> PROBLEM (exit 1).
        pj_path.write_text(json.dumps(base_pj), encoding="utf-8")
        ir_path.write_text(json.dumps(base_ir), encoding="utf-8")
        installed_ch = self.home / ".loome/adapters/tapd/intake/channel.json"
        ch_data = json.loads(installed_ch.read_text(encoding="utf-8"))
        ch_data["callback_hooks"] = "intake/nonexistent.py"
        installed_ch.write_text(json.dumps(ch_data), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("broken callback_hooks reference", d.stdout)

    def test_ac3_doctor_validates_trusted_requesters_whitelist(self):
        self.ok(self.loome("init", "--to", str(self.proj), "--owner", "alice", "--yes"))
        ir_path = self.proj / ".loome/config/intake-rules.json"
        base_ir = json.loads(ir_path.read_text(encoding="utf-8"))

        def run_doc():
            return subprocess.run(
                [sys.executable, "-B", str(self.home / ".loome/install/loome.py"), "doctor", "--user"],
                cwd=self.proj, env=self.env, capture_output=True, text=True,
            )

        # Valid inline empty/populated + relative/absolute trusted_requesters_file -> exit 0.
        wl_rel = ir_path.parent / "trusted.json"
        wl_rel.write_text(json.dumps({"schema_version": 1, "requesters": []}), encoding="utf-8")
        ir = json.loads(json.dumps(base_ir))
        ir["trusted_requesters"] = ["$owner", "bob"]
        ir["trusted_requesters_file"] = "trusted.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)

        wl_abs = self.tmp / "abs-trusted.json"
        wl_abs.write_text(json.dumps({"schema_version": 1, "requesters": ["carol"]}), encoding="utf-8")
        ir["trusted_requesters"] = []
        ir["trusted_requesters_file"] = str(wl_abs)
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 0, d.stdout + d.stderr)

        # Invalid inline trusted_requesters -> PROBLEM (exit 1).
        for bad_inline in ("bob", [123], [""], ["   "], None):
            ir = json.loads(json.dumps(base_ir))
            ir["trusted_requesters"] = bad_inline
            ir_path.write_text(json.dumps(ir), encoding="utf-8")
            d = run_doc()
            self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
            self.assertIn("PROBLEM workflow", d.stdout)
            self.assertIn("'trusted_requesters' must be a list of non-empty strings", d.stdout)

        # Invalid trusted_requesters_file: empty/non-string, missing, symlink, bad JSON, non-object, schema, requesters.
        for bad_ref in ("", "   ", 123, None):
            ir = json.loads(json.dumps(base_ir))
            ir["trusted_requesters_file"] = bad_ref
            ir_path.write_text(json.dumps(ir), encoding="utf-8")
            d = run_doc()
            self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
            self.assertIn("'trusted_requesters_file' must be a non-empty string", d.stdout)

        ir = json.loads(json.dumps(base_ir))
        ir["trusted_requesters_file"] = "missing.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("does not exist", d.stdout)

        sym_wl = ir_path.parent / "sym-trusted.json"
        sym_wl.symlink_to(wl_rel)
        ir["trusted_requesters_file"] = "sym-trusted.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("must not be a symlink", d.stdout)

        # Symlinked intermediate directory and non-regular directory target.
        real_dir = ir_path.parent / "real-dir"
        real_dir.mkdir()
        (real_dir / "wl.json").write_text(json.dumps({"schema_version": 1, "requesters": ["bob"]}), encoding="utf-8")
        sym_dir = ir_path.parent / "sym-dir"
        sym_dir.symlink_to(real_dir)
        ir["trusted_requesters_file"] = "sym-dir/wl.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("must not be a symlink", d.stdout)

        ir["trusted_requesters_file"] = "real-dir"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("must be a regular file", d.stdout)

        bad_wl = ir_path.parent / "bad-trusted.json"
        ir["trusted_requesters_file"] = "bad-trusted.json"
        ir_path.write_text(json.dumps(ir), encoding="utf-8")
        bad_wl.write_text("{not valid json", encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("invalid trusted_requesters_file", d.stdout)

        for payload, needle in (
            (["alice"], "must be a JSON object"),
            (None, "must be a JSON object"),
            ({"schema_version": True, "requesters": []}, "unsupported schema_version True"),
            ({"schema_version": 1.0, "requesters": []}, "unsupported schema_version 1.0"),
            ({"schema_version": 2, "requesters": []}, "unsupported schema_version 2"),
            ({"schema_version": 1}, "'requesters' must be a list of non-empty strings"),
            ({"schema_version": 1, "requesters": "alice"}, "'requesters' must be a list of non-empty strings"),
            ({"schema_version": 1, "requesters": [""]}, "'requesters' must be a list of non-empty strings"),
        ):
            bad_wl.write_text(json.dumps(payload), encoding="utf-8")
            d = run_doc()
            self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
            self.assertIn(needle, d.stdout)

        # Float schema_version 1.0 on intake-rules.json is also rejected.
        ir_float = json.loads(json.dumps(base_ir))
        ir_float["schema_version"] = 1.0
        ir_path.write_text(json.dumps(ir_float), encoding="utf-8")
        d = run_doc()
        self.assertEqual(d.returncode, 1, d.stdout + d.stderr)
        self.assertIn("unsupported schema_version 1.0", d.stdout)


if __name__ == "__main__":
    unittest.main()
