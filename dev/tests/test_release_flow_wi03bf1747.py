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
            LOOME_DATA_DB=str(self.db_path),
            LOOME_DATA_CLI=DATA_CLI,
        )
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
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
            },
        })
        self.db = data_mod.Data(str(self.db_path), home=self.home, no_sync=True)
        self.db.ensure()

    def run_cli(self, *args):
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            text=True,
        )
        lines = proc.stdout.strip().splitlines()
        self.assertTrue(lines, f"empty stdout for {args}: stderr={proc.stderr!r}")
        env = json.loads(lines[-1])
        return proc.returncode, env, proc.stderr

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

    def _make_evidence(self, req_id: str, phase: str = "released", extra_ev: dict | None = None) -> Path:
        ev = {
            "requirement_id": req_id,
            "phase": phase,
            "branches": ["main"],
            "evidence": {
                "tests": {"status": "passed", "evidence": "ok"},
                "review": {"status": "passed", "evidence": "ok"},
                "specs": {"status": "passed", "evidence": "ok"},
                "human_acceptance": {"status": "passed", "evidence": "ok", "person": "alice", "confirmed_at": "2026-12-28T00:00:00Z"},
                "merge": {"status": "passed", "evidence": "ok", "commit": "abc123"},
                "production": {"status": "passed", "evidence": "ok"},
                "documents_delivered": {"status": "passed", "evidence": "ok"},
                "requirements_synced": {"status": "passed", "evidence": "ok"},
                **(extra_ev or {}),
            },
        }
        ev_path = self.tmp / f"evidence-{req_id}" / "gate-evidence.json"
        write_json(ev_path, ev)
        return ev_path

    # -- AC1: blocks_completion semantics (and D-437780a9 preservation)
    def test_ac1_blocks_completion_warns_released_blocks_completed(self):
        target = self._add_wi("req-1", "Main feature", "--type", "feature", "--visibility", "shared")
        blocker = self._add_wi(
            "post-1", "Verify telemetry after deploy",
            "--type", "chore",
            "--blocks-completion", target["alias"],
        )
        self.assertEqual([x["id"] for x in blocker["blocks_completion"]], [target["id"]])

        # gate pre-release surfaces completion blocker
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

        block_c, _warns_c = gates.check_pre_release("completed", pre_out)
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
        block_c3, _ = gates.check_pre_release("completed", pre_done)
        self.assertIsNone(block_c3)

    def test_ac1_blocks_release_still_blocks_released_and_completed(self):
        target = self._add_wi("req-2", "Release gated feature", "--type", "feature")
        self._add_wi("pre-1", "Approve firewall rule", "--type", "chore", "--blocks-release", target["alias"])
        pre = wi_mod.collect_pre_release_items(self.db, target["id"])
        block_r, _ = gates.check_pre_release("released", pre)
        block_c, _ = gates.check_pre_release("completed", pre)
        block_m, warns_m = gates.check_pre_release("merged", pre)
        self.assertIsNotNone(block_r)
        self.assertIsNotNone(block_c)
        self.assertIsNone(block_m)
        self.assertTrue(any("blocks_release" in w for w in warns_m))

    # -- AC2: declarative release-checks.json + gate checks add|list|record|escalate
    def test_ac2_release_checks_manifest_and_escalation(self):
        target = self._add_wi("req-rc", "Feature with checks", "--type", "feature")
        ev_path = self._make_evidence(target["alias"])
        rc_path = ev_path.parent / "release-checks.json"

        # No manifest -> backward-compatible pass (empty blocks/warns)
        blocks, warns = gates.evaluate_release_checks_gate(str(ev_path), "released", db=self.db)
        self.assertEqual((blocks, warns), ([], []))

        # Add pre_release/block, post_deploy/block, and post_deploy/warn
        self.ok(
            "gate", "checks", "add",
            "--evidence", str(ev_path),
            "--id", "RC-PRE",
            "--when", "pre_release",
            "--mode", "block",
            "--verify", "curl -sf https://example.invalid/health",
            "--fallback", "Abort release",
            "--title", "Health check",
        )
        self.ok(
            "gate", "checks", "add",
            "--evidence", str(ev_path),
            "--id", "RC-POST",
            "--when", "post_deploy",
            "--mode", "block",
            "--verify", "SELECT count(*) FROM events",
            "--title", "Telemetry count",
        )
        self.ok(
            "gate", "checks", "add",
            "--evidence", str(ev_path),
            "--id", "RC-WARN",
            "--when", "post_deploy",
            "--mode", "warn",
            "--verify", "Check dashboard chart",
        )
        self.assertTrue(rc_path.is_file())

        listed = self.ok("gate", "checks", "list", "--evidence", str(ev_path))
        self.assertEqual(listed["summary"]["total"], 3)
        self.assertEqual(listed["summary"]["pending"], 3)

        # released blocks because RC-PRE is not passed (RC-POST never blocks released)
        with self.assertRaises(gates.GateError) as ctx:
            gates.evaluate_release_checks_gate(str(ev_path), "released", db=self.db)
        self.assertIn("RC-PRE", str(ctx.exception))
        self.assertNotIn("RC-POST", str(ctx.exception))

        # Record RC-PRE passed -> released passes
        self.ok(
            "gate", "checks", "record",
            "--evidence", str(ev_path),
            "--id", "RC-PRE",
            "--status", "passed",
            "--proof", "HTTP 200 OK",
            "--by", "alice",
        )
        blocks_r, warns_r = gates.evaluate_release_checks_gate(str(ev_path), "released", db=self.db)
        self.assertEqual((blocks_r, warns_r), ([], []))

        # completed blocks on RC-POST (and warns on RC-WARN)
        with self.assertRaises(gates.GateError) as ctx2:
            gates.evaluate_release_checks_gate(str(ev_path), "completed", db=self.db)
        self.assertIn("RC-POST", str(ctx2.exception))
        self.assertTrue(any("RC-WARN" in w for w in ctx2.exception.extra.get("warnings") or []))

        # Escalate RC-POST (block) -> creates follow-up work_item with blocks_completion + derived_from
        esc = self.ok(
            "gate", "checks", "escalate",
            "--evidence", str(ev_path),
            "--id", "RC-POST",
            "--work-item", target["alias"],
            "--reason", "Zero rows after 15m; investigate ingestion",
            "--by", "alice",
        )
        self.assertTrue(esc["blocks_completion"])
        esc_wi_id = esc["work_item"]["id"]

        # While escalated work_item is open, completed is blocked
        with self.assertRaises(gates.GateError):
            gates.evaluate_release_checks_gate(str(ev_path), "completed", db=self.db)

        # Escalate RC-WARN (warn) -> creates work_item WITHOUT blocks_completion
        esc_w = self.ok(
            "gate", "checks", "escalate",
            "--evidence", str(ev_path),
            "--id", "RC-WARN",
            "--work-item", target["alias"],
            "--reason", "Chart refresh lagged",
            "--by", "alice",
        )
        self.assertFalse(esc_w["blocks_completion"])

        # Closing RC-POST's escalated work_item unblocks completed
        self.db.update(esc_wi_id, {"status": "done"})
        blocks_c, warns_c = gates.evaluate_release_checks_gate(str(ev_path), "completed", db=self.db)
        self.assertEqual(blocks_c, [])
        self.assertTrue(any("RC-WARN" in w for w in warns_c))

        # Check manifest rejects duplicate check IDs
        with self.assertRaises(rc_mod.ReleaseCheckError):
            rc_mod.validate_manifest({
                "schema_version": 1,
                "checks": [
                    {"id": "DUP", "when": "pre_release", "mode": "block", "verify": "echo 1"},
                    {"id": "DUP", "when": "post_deploy", "mode": "warn", "verify": "echo 2"},
                ],
            })

    # -- AC3: unblock_delay -> revisit_at via _run_unblock
    def test_ac3_unblock_delay_validation_and_run_unblock_idempotent(self):
        # Invalid durations rejected
        for bad in ("0d", "-3d", "14x", "abc", ""):
            self.fails("work-item", "add", "--source", "manual", "--ref", f"bad-{bad or 'empty'}",
                       "--title", "Bad", "--unblock-delay", bad, "--by", "alice", code=2)

        upstream = self._add_wi("up-1", "Launch feature", "--type", "feature")
        downstream = self._add_wi(
            "down-1", "Remove legacy fallback",
            "--type", "chore",
            "--derived-from", upstream["alias"],
        )
        # Accept downstream so it is `ready`
        self.ok("work-item", "decide", downstream["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        # Link depends_on with --unblock-delay 14d
        linked = self.ok("work-item", "link", downstream["alias"], "depends_on", upstream["alias"], "--unblock-delay", "14d")
        self.assertEqual(linked["unblock_delay"], "14d")

        # While upstream is still open, _run_unblock does not set revisit_at or unblock
        self.assertEqual(callbacks_mod._run_unblock(self.db, [upstream["id"]]), [])
        down_rec = self.db.get(downstream["id"])
        self.assertIsNone(down_rec["data"].get("revisit_at"))

        # Upstream released in the future-relative recent past: anchor = released_at
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.update(upstream["id"], {"status": "released", "released_at": recent})
        unblocked = callbacks_mod._run_unblock(self.db, [upstream["id"]])
        self.assertEqual(unblocked, [])

        down_rec = self.db.get(downstream["id"])
        expected_dt = dt.datetime.fromisoformat(recent.replace("Z", "+00:00")) + dt.timedelta(days=14)
        expected_iso = expected_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(down_rec["data"]["revisit_at"], expected_iso)
        self.assertEqual(down_rec["data"]["unblock_delay_anchor"], recent)
        hist_len = len([h for h in down_rec["data"].get("history") or [] if h.get("event") == "unblock_delay_applied"])
        self.assertEqual(hist_len, 1)

        # Calling _run_unblock again is idempotent (no shift, no duplicate history)
        self.assertEqual(callbacks_mod._run_unblock(self.db, [upstream["id"]]), [])
        down_rec2 = self.db.get(downstream["id"])
        self.assertEqual(down_rec2["data"]["revisit_at"], expected_iso)
        hist_len2 = len([h for h in down_rec2["data"].get("history") or [] if h.get("event") == "unblock_delay_applied"])
        self.assertEqual(hist_len2, 1)

        # When anchor + delay is already in the past, item IS unblocked
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.db.update(upstream["id"], {"status": "released", "released_at": old})
        unblocked_now = callbacks_mod._run_unblock(self.db, [upstream["id"]])
        self.assertEqual([x["id"] for x in unblocked_now], [downstream["id"]])

        # Upstream is NOT blocked by downstream's depends_on + derived_from + unblock_delay
        pre_up = wi_mod.collect_pre_release_items(self.db, upstream["id"])
        self.assertEqual(pre_up["open_hard"], [])
        self.assertEqual(pre_up["open_completion"], [])
        block_up_r, _ = gates.check_pre_release("released", pre_up)
        block_up_c, _ = gates.check_pre_release("completed", pre_up)
        self.assertIsNone(block_up_r)
        self.assertIsNone(block_up_c)

    # -- AC4: rubric rules and docs present and consistent
    def test_ac4_rubrics_and_docs_present(self):
        dp_skill = (REPO / "core" / "skills" / "following-development-process" / "SKILL.md").read_text(encoding="utf-8")
        dv_dim = (REPO / "core" / "skills" / "reviewing-changes" / "references" / "dimensions" / "verification.md").read_text(encoding="utf-8")
        stages_doc = (REPO / "core" / "delivery-workflow" / "docs" / "stages.md").read_text(encoding="utf-8")
        intake_doc = (REPO / "core" / "delivery-workflow" / "docs" / "intake.md").read_text(encoding="utf-8")

        for text in (dp_skill, dv_dim):
            self.assertIn("external domains", text)
            self.assertIn("environment variables", text)
            self.assertIn("telemetry", text)
            self.assertIn("DML", text)
            self.assertIn("temporary tables", text)
            self.assertIn("blocks_completion", text)
            self.assertIn("unblock_delay", text)
            self.assertIn("release-checks.json", text)
        self.assertIn("DP-10", dp_skill)
        self.assertIn("DV-12", dv_dim)
        self.assertIn("blocks_completion", stages_doc)
        self.assertIn("release-checks.json", stages_doc)
        self.assertIn("blocks_completion", intake_doc)
        self.assertIn("unblock_delay", intake_doc)


if __name__ == "__main__":
    unittest.main()
