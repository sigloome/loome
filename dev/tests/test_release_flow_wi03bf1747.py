"""Tests for WI-03bf1747: blocks_completion, declarative release_checks, unblock_delay, and auto-discovery rubrics.

Uses a fake HOME, throwaway git repo, and temporary data store. Never touches real $HOME.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY_DIR = REPO / "core" / "delivery-workflow"
DELIVERY = DELIVERY_DIR / "delivery.py"
CHECK_GATE = REPO / "core" / "skills" / "development-workflow" / "scripts" / "check_gate.py"
DATA_CLI = os.environ.get("LOOME_TEST_DATA_CLI") or str(REPO / "core" / "store" / "loome_data.py")

if str(DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_DIR))

import callbacks as callbacks_mod  # noqa: E402
import data as data_mod  # noqa: E402
import gates  # noqa: E402
import release_checks as rc_mod  # noqa: E402
import work_items as wi_mod  # noqa: E402


def write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class ReleaseFlowWI03bf1747Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wi03bf1747-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.db_path = self.tmp / "data.db"
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_"))
            and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")
        }
        self.env.update(
            HOME=str(self.home),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="alice",
            GIT_AUTHOR_EMAIL="alice@example.invalid",
            GIT_COMMITTER_NAME="alice",
            GIT_COMMITTER_EMAIL="alice@example.invalid",
            LOOME_DATA_DB=str(self.db_path),
            LOOME_DATA_CLI=DATA_CLI,
        )
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo, env=self.env, check=True)
        (self.repo / "README.md").write_text("demo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=self.repo, env=self.env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, env=self.env, check=True)
        self.head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [],
        })
        write_json(self.repo / ".loome" / "config" / "project.json", {
            "paths": {
                "intake_rules": "project/delivery/intake-rules.json",
                "intake_guide": "project/delivery/intake.md",
                "requirements": "local/requirements",
            },
            "delivery": {
                "project": "demo",
                "entrypoints": {
                    "requirements": {"skill": "requirements-management", "provider": "local"},
                    "development": {"skill": "development-workflow", "method": "plain"},
                },
                "tests": {
                    "demo": {"command": f"{sys.executable} -c \"print('1 passed')\"", "count": "python"},
                },
            },
        })
        self.db = data_mod.Data(str(self.db_path), home=self.home, no_sync=True)
        self.db.ensure()

    def run_cli(self, *args):
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        lines = proc.stdout.strip().splitlines()
        self.assertTrue(lines, f"empty stdout for {args}: stderr={proc.stderr!r}")
        env = json.loads(lines[-1])
        return proc.returncode, env, proc.stderr

    def run_check_gate(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(CHECK_GATE), *args],
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def ok(self, *args):
        rc, env, _stderr = self.run_cli(*args)
        self.assertEqual(rc, 0, f"{args} failed: {env}")
        self.assertTrue(env["ok"], env)
        return env["data"]

    def fails(self, *args, code=None):
        rc, env, _stderr = self.run_cli(*args)
        self.assertNotEqual(rc, 0, f"{args} unexpectedly succeeded: {env}")
        self.assertFalse(env["ok"], env)
        if code is not None:
            self.assertEqual(rc, code, env)
        return env["error"]

    def _add_wi(self, ref: str, title: str, *extra: str) -> dict:
        return self.ok(
            "work-item", "add", "--source", "manual", "--ref", ref, "--title", title, "--by", "alice", *extra
        )

    def _make_evidence(self, req_id: str, phase: str = "released", run_alias: str | None = None,
                       extra_ev: dict | None = None) -> Path:
        tests_item: dict = {"status": "passed", "evidence": "ok"}
        if run_alias:
            tests_item["runs"] = [run_alias]
        else:
            tests_item["repo"] = "demo"
            tests_item["exception"] = {
                "kind": "no_registered_command",
                "reason": "test",
                "approved_by": "alice",
                "approved_at": "2026-12-28T00:00:00Z",
            }
        ev = {
            "requirement_id": req_id,
            "phase": phase,
            "branches": ["main"],
            "evidence": {
                "tests": tests_item,
                "review": {"status": "passed", "evidence": "ok"},
                "specs": {"status": "passed", "evidence": "ok"},
                "human_acceptance": {
                    "status": "passed",
                    "evidence": "ok",
                    "person": "alice",
                    "confirmed_at": "2026-12-28T00:00:00Z",
                },
                "merge": {"status": "passed", "evidence": "ok", "commit": self.head_sha},
                "production": {"status": "passed", "evidence": "ok"},
                "documents_delivered": {"status": "passed", "evidence": "ok"},
                "requirements_synced": {"status": "passed", "evidence": "ok"},
                **(extra_ev or {}),
            },
        }
        ev_path = self.tmp / f"evidence-{req_id}" / "gate-evidence.json"
        write_json(ev_path, ev)
        return ev_path

    def _make_green_run(self, wi_alias: str) -> str:
        rec = self.db.add("testrun", {
            "title": "demo unit test run",
            "repo": "demo",
            "command": "unit",
            "source": "run",
            "outcome": "passed",
            "exit_code": 0,
            "counts": {"total": 1, "passed": 1, "failed": 0, "errors": 0, "skipped": 0},
            "dirty": False,
            "changed_during_run": False,
            "log": "logs/demo.log",
            "root": str(self.repo),
            "commit": self.head_sha,
            "verifies": [wi_alias],
        })["record"]
        return rec["alias"]

    # -- AC1: blocks_completion semantics (and D-437780a9 preservation)
    def test_ac1_blocks_completion_warns_released_blocks_completed(self):
        """[WI-03bf1747.AC1] blocks_completion warns on released, blocks completed, keeps released open."""
        target = self._add_wi("req-1", "Main feature", "--type", "feature", "--visibility", "shared")
        blocker = self._add_wi(
            "post-1", "Verify telemetry after deploy",
            "--type", "chore",
            "--blocks-completion", target["alias"],
        )
        self.assertEqual([x["id"] for x in blocker["blocks_completion"]], [target["id"]])

        pre_out = self.ok("gate", "pre-release", target["alias"])
        self.assertFalse(pre_out["summary"]["release_blocked"])
        self.assertTrue(pre_out["summary"]["completion_blocked"])
        self.assertEqual(pre_out["summary"]["completion_open"], 1)
        self.assertEqual(pre_out["summary"]["hard_open"], 0)

        # check_pre_release: merged silent, released warns (no block), completed blocks
        block_m, warns_m = gates.check_pre_release("merged", pre_out)
        self.assertIsNone(block_m)
        self.assertEqual(warns_m, [])

        block_r, warns_r = gates.check_pre_release("released", pre_out)
        self.assertIsNone(block_r)
        self.assertTrue(any("blocks_completion" in w for w in warns_r), warns_r)

        block_c, _ = gates.check_pre_release("completed", pre_out)
        self.assertIsNotNone(block_c)
        self.assertIn("blocks_completion", block_c)

        # A completion blocker in `released` status is still OPEN for blocks_completion
        self.db.update(blocker["id"], {"status": "released"})
        pre_rel_st = wi_mod.collect_pre_release_items(self.db, target["id"])
        self.assertEqual(len(pre_rel_st["open_completion"]), 1)
        block_c2, _ = gates.check_pre_release("completed", pre_rel_st)
        self.assertIsNotNone(block_c2)

        # Closing as `done` unblocks completed
        self.db.update(blocker["id"], {"status": "done"})
        pre_done = wi_mod.collect_pre_release_items(self.db, target["id"])
        self.assertEqual(pre_done["open_completion"], [])
        self.assertIsNone(gates.check_pre_release("completed", pre_done)[0])

    def test_ac1_blocks_release_still_blocks_released_and_completed(self):
        """[WI-03bf1747.AC1] Preserve D-437780a9 blocks_release semantics."""
        target = self._add_wi("req-2", "Release gated feature", "--type", "feature")
        self._add_wi("pre-1", "Approve firewall rule", "--type", "chore", "--blocks-release", target["alias"])
        pre = wi_mod.collect_pre_release_items(self.db, target["id"])
        self.assertIsNotNone(gates.check_pre_release("released", pre)[0])
        self.assertIsNotNone(gates.check_pre_release("completed", pre)[0])
        block_m, warns_m = gates.check_pre_release("merged", pre)
        self.assertIsNone(block_m)
        self.assertTrue(any("blocks_release" in w for w in warns_m))

    # -- AC2: declarative release-checks.json + gate checks + CLI/check_gate integration
    def test_ac2_release_checks_manifest_escalation_and_reescalation(self):
        """[WI-03bf1747.AC2] release-checks.json, pre_release escalation, re-escalation after close, stderr merging."""
        target = self._add_wi("req-rc", "Feature with checks", "--type", "feature")
        run_alias = self._make_green_run(target["alias"])
        ev_path = self._make_evidence(target["alias"], phase="released", run_alias=run_alias)
        rc_path = ev_path.parent / "release-checks.json"

        # No manifest -> backward-compatible pass
        self.assertEqual(gates.evaluate_release_checks_gate(str(ev_path), "released", db=self.db), ([], []))

        self.ok(
            "gate", "checks", "add", "--evidence", str(ev_path),
            "--id", "RC-PRE", "--when", "pre_release", "--mode", "block",
            "--verify", "curl -sf https://example.invalid/health",
            "--fallback", "Abort release", "--title", "Health check",
        )
        self.ok(
            "gate", "checks", "add", "--evidence", str(ev_path),
            "--id", "RC-POST", "--when", "post_deploy", "--mode", "block",
            "--verify", "SELECT count(*) FROM events", "--title", "Telemetry count",
        )
        self.ok(
            "gate", "checks", "add", "--evidence", str(ev_path),
            "--id", "RC-WARN", "--when", "post_deploy", "--mode", "warn",
            "--verify", "Check dashboard chart",
        )
        self.assertTrue(rc_path.is_file())

        listed = self.ok("gate", "checks", "list", "--evidence", str(ev_path))
        self.assertEqual(listed["summary"]["total"], 3)
        self.assertEqual(listed["summary"]["pending"], 3)

        # CLI gate check --phase released blocks on RC-PRE and prints BLOCK on stderr (not RC-POST)
        rc_cli, env_cli, stderr_cli = self.run_cli(
            "gate", "check", "--evidence", str(ev_path), "--phase", "released", "--work-item", target["alias"]
        )
        self.assertEqual(rc_cli, 1)
        self.assertFalse(env_cli["ok"])
        self.assertIn("RC-PRE", stderr_cli)
        self.assertNotIn("RC-POST", stderr_cli)

        # check_gate.py also blocks with RC-PRE on stdout
        cg = self.run_check_gate(
            "--evidence", str(ev_path), "--phase", "released",
            "--work-item", target["alias"], "--checks", str(rc_path),
        )
        self.assertEqual(cg.returncode, 1)
        self.assertIn("RC-PRE", cg.stdout)

        # Escalate pre_release/block -> links blocks_release (not blocks_completion); closing unblocks released
        esc_pre = self.ok(
            "gate", "checks", "escalate", "--evidence", str(ev_path),
            "--id", "RC-PRE", "--work-item", target["alias"],
            "--reason", "Waiting for firewall ticket", "--by", "alice",
        )
        self.assertTrue(esc_pre["blocks_release"])
        self.assertFalse(esc_pre["blocks_completion"])
        self.db.update(esc_pre["work_item"]["id"], {"status": "done"})
        self.assertEqual(gates.evaluate_release_checks_gate(str(ev_path), "released", db=self.db), ([], []))

        # gate advance --phase released persists released_at and passes (with post_deploy not blocking)
        self.db.update(target["id"], {"phase": "merged", "status": "verifying", "verifying_stage": "awaiting_release"})
        adv = self.ok(
            "gate", "advance", target["alias"], "--phase", "released",
            "--evidence", str(ev_path), "--by", "alice",
        )
        self.assertEqual(adv["phase"], "released")
        self.assertTrue(bool(self.db.get(target["id"])["data"].get("released_at")))

        # Escalate RC-POST (post_deploy/block) -> blocks completed
        esc_post = self.ok(
            "gate", "checks", "escalate", "--evidence", str(ev_path),
            "--id", "RC-POST", "--work-item", target["alias"],
            "--reason", "Zero rows after 15m", "--by", "alice",
        )
        self.assertTrue(esc_post["blocks_completion"])
        self.assertFalse(esc_post["blocks_release"])
        self.assertEqual(self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                             "--work-item", target["alias"]).returncode, 1)

        # Closing RC-POST's escalated item unblocks completed (RC-WARN warns)
        self.db.update(esc_post["work_item"]["id"], {"status": "done"})
        cg_ok = self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                    "--work-item", target["alias"])
        self.assertEqual(cg_ok.returncode, 0, cg_ok.stdout + cg_ok.stderr)
        self.assertIn("RC-WARN", cg_ok.stderr)

        # Re-escalating RC-POST after previous escalated item is closed allocates a NEW open work item
        esc_post2 = self.ok(
            "gate", "checks", "escalate", "--evidence", str(ev_path),
            "--id", "RC-POST", "--work-item", target["alias"],
            "--reason", "Regression after retry", "--by", "alice",
        )
        self.assertNotEqual(esc_post2["work_item"]["id"], esc_post["work_item"]["id"])
        self.assertEqual(self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                             "--work-item", target["alias"]).returncode, 1)

        # Re-escalating WHILE esc_post2 is still open reuses esc_post2 (does NOT revert to closed esc_post)
        esc_post3 = self.ok(
            "gate", "checks", "escalate", "--evidence", str(ev_path),
            "--id", "RC-POST", "--work-item", target["alias"],
            "--reason", "Still investigating", "--by", "alice",
        )
        self.assertEqual(esc_post3["work_item"]["id"], esc_post2["work_item"]["id"])
        self.assertEqual(self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                             "--work-item", target["alias"]).returncode, 1)

        # Close esc_post3 so subsequent checks exercise release_checks directly
        self.db.update(esc_post3["work_item"]["id"], {"status": "done"})

        # gate checks record: empty proof and unknown check id fail cleanly
        self.fails("gate", "checks", "record", "--evidence", str(ev_path),
                   "--id", "RC-POST", "--status", "passed", "--proof", "   ", code=2)
        self.fails("gate", "checks", "record", "--evidence", str(ev_path),
                   "--id", "RC-UNKNOWN", "--status", "passed", "--proof", "ok", code=1)

        # gate checks record --status failed keeps completed blocked with proof
        self.ok("gate", "checks", "record", "--evidence", str(ev_path),
                "--id", "RC-POST", "--status", "failed", "--proof", "row_count=0", "--by", "alice")
        cg_fail = self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                      "--work-item", target["alias"])
        self.assertEqual(cg_fail.returncode, 1)
        self.assertIn("row_count=0", cg_fail.stdout)

        # gate checks record --status passed unblocks completed (RC-WARN still warns)
        self.ok("gate", "checks", "record", "--evidence", str(ev_path),
                "--id", "RC-POST", "--status", "passed", "--proof", "row_count=42", "--by", "alice")
        cg_pass = self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                      "--work-item", target["alias"])
        self.assertEqual(cg_pass.returncode, 0, cg_pass.stdout + cg_pass.stderr)
        self.assertIn("RC-WARN", cg_pass.stderr)

        # Malformed non-string work_item in gate-evidence.json fails closed cleanly (no TypeError crash)
        ev_data = json.loads(ev_path.read_text(encoding="utf-8"))
        ev_data["evidence"]["release_checks"]["RC-POST"] = {"status": "escalated", "work_item": 12345}
        write_json(ev_path, ev_data)
        cg_bad_ref = self.run_check_gate("--evidence", str(ev_path), "--phase", "completed",
                                         "--work-item", target["alias"])
        self.assertEqual(cg_bad_ref.returncode, 1)
        self.assertIn("invalid_ref", cg_bad_ref.stdout)

        # Duplicate ID rejected in manifest validation
        with self.assertRaises(rc_mod.ReleaseCheckError):
            rc_mod.validate_manifest({
                "schema_version": 1,
                "checks": [
                    {"id": "DUP", "when": "pre_release", "mode": "block", "verify": "echo 1"},
                    {"id": "DUP", "when": "post_deploy", "mode": "warn", "verify": "echo 2"},
                ],
            })

    # -- AC3: unblock_delay -> revisit_at via _run_unblock, bounds, state guards, deferred items
    def test_ac3_unblock_delay_validation_guards_and_run_unblock(self):
        """[WI-03bf1747.AC3] unblock_delay bounds, edit state guards, deferred & ready _run_unblock idempotency."""
        for bad in ("0d", "-3d", "14x", "abc", "", "99999999d", "3651d"):
            self.fails(
                "work-item", "add", "--source", "manual", "--ref", f"bad-{bad or 'empty'}",
                "--title", "Bad", "--unblock-delay", bad, "--by", "alice", code=2,
            )

        upstream = self._add_wi("up-1", "Launch feature", "--type", "feature")
        downstream = self._add_wi(
            "down-1", "Remove legacy fallback", "--type", "chore",
            "--derived-from", upstream["alias"], "--unblock-delay", "7d",
        )
        self.assertEqual(downstream["unblock_delay"], "7d")

        # Reject --unblock-delay on non-depends_on link and unlink
        self.fails("work-item", "link", downstream["alias"], "relates", upstream["alias"],
                   "--unblock-delay", "14d", code=2)
        self.fails("work-item", "unlink", downstream["alias"], "depends_on", upstream["alias"],
                   "--unblock-delay", "14d", code=2)

        # Edit --unblock-delay and --clear-unblock-delay on ready item
        self.ok("work-item", "decide", downstream["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        self.ok("work-item", "edit", downstream["alias"], "--unblock-delay", "10d", "--by", "alice")
        self.assertEqual(self.db.get(downstream["id"])["data"]["unblock_delay"], "10d")
        self.ok("work-item", "edit", downstream["alias"], "--clear-unblock-delay", "--by", "alice")
        self.assertNotIn("unblock_delay", self.db.get(downstream["id"])["data"])

        # State guard: cannot mutate unblock_delay on in_progress item
        in_prog = self._add_wi("ip-1", "In flight", "--type", "chore")
        self.db.update(in_prog["id"], {"status": "in_progress"})
        self.fails("work-item", "edit", in_prog["alias"], "--unblock-delay", "5d", "--by", "alice", code=1)

        # State guard: cannot mutate unblock_delay with --fixed-in on closed item
        closed_wi = self._add_wi("cl-1", "Closed", "--type", "chore")
        self.db.update(closed_wi["id"], {"status": "done"})
        self.fails("work-item", "edit", closed_wi["alias"], "--fixed-in", "v1", "--unblock-delay", "5d",
                   "--by", "alice", code=1)

        # Link depends_on with --unblock-delay 14d
        linked = self.ok("work-item", "link", downstream["alias"], "depends_on", upstream["alias"],
                         "--unblock-delay", "14d")
        self.assertEqual(linked["unblock_delay"], "14d")

        # Also add a deferred downstream item and an intake downstream item with unblock_delay
        deferred_wi = self._add_wi("def-1", "Deferred cleanup", "--type", "chore", "--unblock-delay", "14d")
        self.ok("work-item", "decide", deferred_wi["alias"], "--decision", "defer",
                "--reason", "wait for release", "--by", "alice")
        self.ok("work-item", "link", deferred_wi["alias"], "depends_on", upstream["alias"])
        intake_wi = self._add_wi("int-1", "Intake delayed cleanup", "--type", "chore",
                                 "--depends-on", upstream["alias"], "--unblock-delay", "14d")

        # Upstream open -> nothing set
        self.assertEqual(callbacks_mod._run_unblock(self.db, [upstream["id"]]), [])
        self.assertIsNone(self.db.get(downstream["id"])["data"].get("revisit_at"))

        # Upstream released recently -> revisit_at set for ready, deferred, and intake items; withheld from unblocked
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.update(upstream["id"], {"status": "released", "released_at": recent})
        self.assertEqual(callbacks_mod._run_unblock(self.db, [upstream["id"]]), [])
        expected_iso = (dt.datetime.fromisoformat(recent.replace("Z", "+00:00")) + dt.timedelta(days=14)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        for wid in (downstream["id"], deferred_wi["id"], intake_wi["id"]):
            rec = self.db.get(wid)["data"]
            self.assertEqual(rec["revisit_at"], expected_iso)
            self.assertEqual(rec["unblock_delay_anchor"], recent)

        # Idempotent re-run does not duplicate history or clobber manual revisit_at override
        manual_rev = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.update(downstream["id"], {"revisit_at": manual_rev})
        self.assertEqual(callbacks_mod._run_unblock(self.db, [upstream["id"]]), [])
        self.assertEqual(self.db.get(downstream["id"])["data"]["revisit_at"], manual_rev)

        # Anchor + delay in the past -> ready item IS unblocked (recompute after editing anchor)
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.update(upstream["id"], {"status": "released", "released_at": old})
        unblocked_now = callbacks_mod._run_unblock(self.db, [upstream["id"]])
        self.assertEqual([x["id"] for x in unblocked_now], [downstream["id"]])

        # Upstream is NOT blocked by downstream's depends_on + derived_from + unblock_delay
        pre_up = wi_mod.collect_pre_release_items(self.db, upstream["id"])
        self.assertEqual(pre_up["open_hard"], [])
        self.assertEqual(pre_up["open_completion"], [])
        self.assertIsNone(gates.check_pre_release("released", pre_up)[0])
        self.assertIsNone(gates.check_pre_release("completed", pre_up)[0])

    # -- AC4: rubric rules and docs present and consistent
    def test_ac4_rubrics_and_docs_present(self):
        """[WI-03bf1747.AC4] DP-10, DV-12, and docs stay complete and within skill budget."""
        dp_skill = (REPO / "core" / "skills" / "following-development-process" / "SKILL.md").read_text(encoding="utf-8")
        dp_ref = (
            REPO / "core" / "skills" / "following-development-process" / "references" / "development-process.md"
        ).read_text(encoding="utf-8")
        dv_dim = (
            REPO / "core" / "skills" / "reviewing-changes" / "references" / "dimensions" / "verification.md"
        ).read_text(encoding="utf-8")
        stages_doc = (REPO / "core" / "delivery-workflow" / "docs" / "stages.md").read_text(encoding="utf-8")
        intake_doc = (REPO / "core" / "delivery-workflow" / "docs" / "intake.md").read_text(encoding="utf-8")

        self.assertLessEqual(len(dp_skill), 8000)
        self.assertIn("DP-10", dp_skill)
        for text in (dp_ref, dv_dim):
            self.assertIn("external domains", text)
            self.assertIn("environment variables", text)
            self.assertIn("telemetry", text)
            self.assertIn("DML", text)
            self.assertIn("temporary tables", text)
            self.assertIn("blocks_completion", text)
            self.assertIn("unblock_delay", text)
            self.assertIn("release-checks.json", text)
        self.assertIn("DP-10", dp_ref)
        self.assertIn("DV-12", dv_dim)
        self.assertIn("blocks_completion", stages_doc)
        self.assertIn("release-checks.json", stages_doc)
        self.assertIn("blocks_completion", intake_doc)
        self.assertIn("unblock_delay", intake_doc)


if __name__ == "__main__":
    unittest.main()
