"""Unit and integration tests for IN-54235bd0: automatic issue completion callbacks (GitLab & TAPD).

Covers:
- HA-1..HA-7 / D-c1601c07: core/ remains 100% platform-agnostic (zero tool names).
- Auto-attach of completion callbacks on GitLab & TAPD intake import (bug, story, task).
- Retro-resolution of default callbacks for already-imported items without stored callbacks.
- Host-agnostic completion payload, Markdown comment rendering, and status/assignee check.
- Strict draft-only default (G1-G4 / IN-3): zero unapproved external writes; G3 SHA-256 covers metadata.
- Autopilot completion hook integration (accepted / applied run -> callback draft).
- Confirmed delivery via stubbed GitLab and TAPD clients (dry-run, comment+update, comment-only, idempotency).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"
DATA_CLI = REPO / "core" / "store" / "loome_data.py"
LOOME_CLI = REPO / "install" / "loome.py"
HOST_HOME_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(WORKFLOW_DIR) not in sys.path:
    sys.path.insert(0, str(WORKFLOW_DIR))

import callbacks as callbacks_mod  # noqa: E402
import config as cfg_mod  # noqa: E402
import data as data_mod  # noqa: E402
import intake as intake_mod  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402


def _load_module(rel: str, name: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gitlab_handler = _load_module("adapters/gitlab/callback/handler.py", "loome_test_gitlab_cb_handler")
tapd_handler = _load_module("adapters/tapd/callback/handler.py", "loome_test_tapd_cb_handler")


class IssueCallbackTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="loome-issue-cb-")
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self.db_path = self.root / "loome.db"
        self.cfg_path = self.root / "project.json"
        self.workdir = self.root / "requirements"
        self.workdir.mkdir()
        self.cfg_path.write_text(json.dumps({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {
                        "adapters": ["gitlab", "tapd"],
                        "repos": ["demo-org/prd-docs", "group/proj"],
                        "trackers": ["54321"],
                    },
                },
            },
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self, *args: str):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS
        }
        env.update(
            HOME=str(self.home),
            GIT_CONFIG_NOSYSTEM="1",
            PYTHONDONTWRITEBYTECODE="1",
            LOOME_STATE_ROOT=str(self.state_root),
            LOOME_PROJECT_CONFIG=str(self.cfg_path),
            LOOME_DATA_DB=str(self.db_path),
            LOOME_DATA_CLI=str(DATA_CLI),
        )
        cmd = [sys.executable, "-B", str(DELIVERY), "--config", str(self.cfg_path), "--db", str(self.db_path), *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        payload = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        return proc.returncode, payload, proc.stderr

    def ok(self, *args: str):
        rc, payload, stderr = self.run_cli(*args)
        self.assertEqual(rc, 0, f"CLI {args} failed ({rc}): {payload} stderr={stderr}")
        self.assertTrue(payload.get("ok"), f"Envelope not ok: {payload}")
        return payload["data"]


class TestArchitectureBoundaries(unittest.TestCase):
    """[IN-54235bd0] HA-1..HA-7 and D-c1601c07: core/ must name zero issue-tracker tools."""

    def test_core_modules_name_no_gitlab_ext-suite_or_tapd(self) -> None:
        core_files = [
            REPO / "core" / "delivery-workflow" / "callbacks.py",
            REPO / "core" / "delivery-workflow" / "intake.py",
            REPO / "core" / "delivery-workflow" / "autopilot.py",
            REPO / "core" / "handoff" / "drafts.py",
        ]
        forbidden = re.compile(r"\b(gitlab|ext-suite|tapd)\b", re.I)
        for path in core_files:
            text = path.read_text(encoding="utf-8")
            hits = forbidden.findall(text)
            self.assertEqual(hits, [], f"{path.relative_to(REPO)} must not name tool adapters: {hits}")


class TestGitLabCompletionCallbacks(IssueCallbackTestBase):
    """[IN-54235bd0] GitLab auto-attach, retro-resolution, drafts, and confirmed delivery."""

    def test_intake_add_gitlab_auto_attaches_draft_callback_without_firing_on_create(self) -> None:
        added = self.ok(
            "intake", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#190",
            "--title", "Fix login redirect on callback",
            "--requester", "pm_zhang",
            "--assignee", "dev_li",
            "--kind", "chore",
            "--priority", "P1",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/190",
        )
        self.assertEqual(added["status"], "new")
        # Must NOT fire external drafts on intake.created.
        self.assertEqual(self.ok("handoff", "list"), [])

        shown = self.ok("intake", "show", added["id"])
        cbs = shown.get("callbacks") or []
        self.assertEqual(len(cbs), 1)
        cb = cbs[0]
        self.assertEqual(cb["id"], "cb-gitlab-completion")
        self.assertEqual(cb["adapter"], "gitlab")
        self.assertEqual(cb["target_kind"], "issue")
        self.assertEqual(cb["target"], "demo-org/prd-docs#190")
        self.assertEqual(cb["target_meta"]["project"], "demo-org/prd-docs")
        self.assertEqual(cb["target_meta"]["iid"], 190)
        self.assertEqual(cb["mode"], "draft")
        self.assertEqual(cb["trust_zone"], "internal_git")
        self.assertIn("intake.done", cb["on"])
        self.assertIn("iteration.accepted", cb["on"])
        self.assertIn("iteration.released", cb["on"])

        # Complete the intake -> generates a reviewable draft with comment + status/assignee check.
        self.ok("intake", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_res = self.ok(
            "intake", "complete", added["id"],
            "--by", "alice",
            "--result", "Fixed redirect query preservation and added unit tests.",
        )
        notify_entries = [c for c in done_res.get("callbacks", []) if c["kind"] == "notify"]
        self.assertEqual(len(notify_entries), 1)
        self.assertEqual(notify_entries[0]["status"], "drafted")
        self.assertEqual(notify_entries[0]["adapter"], "gitlab")
        self.assertEqual(notify_entries[0]["mode"], "draft")

        drafts = self.ok("handoff", "list", "--status", "pending", "--intake-id", added["id"])
        self.assertEqual(len(drafts), 1)
        draft = drafts[0]
        self.assertEqual(draft["adapter"], "gitlab")
        self.assertEqual(draft["target_kind"], "issue")
        self.assertEqual(draft["target"], "demo-org/prd-docs#190")
        self.assertTrue(draft["g1_scan"]["clean"])
        self.assertTrue(draft["g2_allowlist"]["allowed"])
        self.assertIn("Fixed redirect query preservation", draft["body"])
        self.assertIn("Status & Assignee Check", draft["body"])
        sc = draft["metadata"]["status_check"]
        self.assertEqual(sc["current_status"], "opened")
        self.assertEqual(sc["suggested_status"], "closed")
        self.assertEqual(sc["proposed_updates"], {"state_event": "close"})

    def test_retro_resolution_for_already_imported_gitlab_item(self) -> None:
        """Existing source=gitlab items (like IN-e5777d65) with callbacks=[] still draft on completion."""
        db = data_mod.Data(str(self.db_path))
        db.ensure()
        legacy = db.add("intake", {
            "title": "Legacy ExternalSuite PRD issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#190",
            "requester": "pm_wang",
            "assignee": "dev_li",
            "kind": "feature",
            "status": "accepted",
            "priority": "P1",
            "callbacks": [],
            "work_items": [],
            "repos": ["prd-docs"],
            "links": [],
            "history": [],
        })["record"]

        started = self.ok("intake", "start", legacy["id"], "--key", "prd-190", "--by", "alice")
        it_id = started["iteration"]["id"]

        ctx = json.dumps({
            "summary": "Implemented handbook callback section",
            "mr_url": "https://gitlab.example.com/demo-org/prd-docs/-/merge_requests/88",
            "branch": "feat/prd-190",
            "verification": ["pytest tests/test_prd.py: 12 passed"],
            "tester": "qa_chen",
        })
        emitted = self.ok(
            "callbacks", "emit",
            "--event", "iteration.merged",
            "--iteration", it_id,
            "--context", ctx,
        )
        gl_entries = [e for e in emitted["fired"] if e.get("adapter") == "gitlab"]
        self.assertEqual(len(gl_entries), 1)
        self.assertEqual(gl_entries[0]["target"], "demo-org/prd-docs#190")

        draft = self.ok("handoff", "show", gl_entries[0]["draft_id"])
        self.assertIn("https://gitlab.example.com/demo-org/prd-docs/-/merge_requests/88", draft["body"])
        self.assertIn("pytest tests/test_prd.py: 12 passed", draft["body"])
        sc = draft["metadata"]["status_check"]
        self.assertEqual(sc["suggested_status"], "opened")
        self.assertEqual(sc["suggested_assignee"], "qa_chen")
        self.assertEqual(sc["proposed_updates"]["add_labels"], ["待回测"])
        self.assertEqual(sc["proposed_updates"]["assignee_usernames"], ["qa_chen"])

        # Re-emitting is strictly idempotent.
        emitted2 = self.ok(
            "callbacks", "emit",
            "--event", "iteration.merged",
            "--iteration", it_id,
            "--context", ctx,
        )
        self.assertEqual([e for e in emitted2["fired"] if e.get("adapter") == "gitlab"], [])

    def test_gitlab_confirmed_deliver_g3_and_tamper_protection(self) -> None:
        added = self.ok(
            "intake", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#190",
            "--title", "Close after verification",
            "--requester", "pm_zhang",
            "--kind", "chore",
            "--priority", "P1",
        )
        self.ok("intake", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        self.ok("intake", "complete", added["id"], "--by", "alice", "--result", "All checks pass.")
        draft = self.ok("handoff", "list", "--intake-id", added["id"])[0]

        conf = cfg_mod.load(str(self.cfg_path))
        hcfg = conf.delivery["handoff"]
        calls: list[tuple[str, dict]] = []

        def fake_gitlab_client(tool_name: str, arguments: dict):
            calls.append((tool_name, dict(arguments)))
            if tool_name == "create_issue_note":
                return {"id": 9001, "web_url": "https://gitlab.example.com/demo-org/prd-docs/-/issues/190#note_9001"}
            return {"iid": 190, "state": "closed"}

        # Dry-run previews operations without calling client or writing receipt.
        dry = handoff_drafts.send_draft(
            self.state_root, draft["id"], dry_run=True,
            sender=lambda d, dry_run=False: gitlab_handler.deliver(d, client=fake_gitlab_client, dry_run=dry_run),
            handoff_cfg=hcfg,
        )
        self.assertTrue(dry["dry_run"])
        self.assertEqual([op["tool"] for op in dry["preview"]["operations"]], ["create_issue_note", "update_issue"])
        self.assertEqual(calls, [])
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        # Unconfirmed send MUST fail and never call client.
        with self.assertRaises(handoff_drafts.HandoffError) as ctx_err:
            handoff_drafts.send_draft(
                self.state_root, draft["id"], confirm=False, sha256=draft["payload_sha256"],
                sender=lambda d, dry_run=False: gitlab_handler.deliver(d, client=fake_gitlab_client, dry_run=dry_run),
                handoff_cfg=hcfg,
            )
        self.assertEqual(ctx_err.exception.code, "confirm_required")
        self.assertEqual(calls, [])

        # Tampering with metadata.status_check on disk trips G3 sha256_mismatch.
        draft_path = handoff_drafts.drafts_dir(self.state_root) / f"{draft['id']}.json"
        raw = json.loads(draft_path.read_text(encoding="utf-8"))
        raw["metadata"]["status_check"]["proposed_updates"]["add_labels"] = ["tampered"]
        draft_path.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaises(handoff_drafts.HandoffError) as tamper_err:
            handoff_drafts.send_draft(
                self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
                sender=lambda d, dry_run=False: gitlab_handler.deliver(d, client=fake_gitlab_client, dry_run=dry_run),
                handoff_cfg=hcfg,
            )
        self.assertEqual(tamper_err.exception.code, "sha256_mismatch")
        self.assertEqual(calls, [])

        # Restore original untampered draft and send with --confirm + exact sha256.
        raw["metadata"]["status_check"]["proposed_updates"].pop("add_labels")
        draft_path.write_text(json.dumps(raw), encoding="utf-8")
        sent = handoff_drafts.send_draft(
            self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
            sender=lambda d, dry_run=False: gitlab_handler.deliver(d, client=fake_gitlab_client, dry_run=dry_run),
            handoff_cfg=hcfg,
        )
        self.assertTrue(sent["sent"])
        self.assertEqual([c[0] for c in calls], ["create_issue_note", "update_issue"])
        self.assertEqual(calls[0][1]["project_id"], "demo-org/prd-docs")
        self.assertEqual(calls[0][1]["issue_iid"], "190")
        self.assertIsInstance(calls[0][1]["issue_iid"], str)
        self.assertEqual(calls[1][1]["issue_iid"], "190")
        self.assertIsInstance(calls[1][1]["issue_iid"], str)
        self.assertEqual(calls[1][1]["state_event"], "close")
        self.assertIn("note_9001", sent["receipt"]["external_ref"])

        # Re-sending refuses with already_sent and never invokes client again.
        with self.assertRaises(handoff_drafts.HandoffError) as dup_err:
            handoff_drafts.send_draft(
                self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
                sender=lambda d, dry_run=False: gitlab_handler.deliver(d, client=fake_gitlab_client, dry_run=dry_run),
                handoff_cfg=hcfg,
            )
        self.assertEqual(dup_err.exception.code, "already_sent")
        self.assertEqual(len(calls), 2)

        # Comment-only delivery (apply_updates=False) skips update_issue.
        comment_only_calls: list[tuple[str, dict]] = []
        res_co = gitlab_handler.deliver(
            draft,
            client=lambda t, a: comment_only_calls.append((t, a)) or {"id": 9002},
            dry_run=False,
            apply_updates=False,
        )
        self.assertTrue(res_co["ok"])
        self.assertEqual([c[0] for c in comment_only_calls], ["create_issue_note"])
        self.assertIsNone(res_co["update_result"])


class TestTapdCompletionCallbacks(IssueCallbackTestBase):
    """[IN-54235bd0] TAPD bug/story/task auto-attach, status/owner evaluation, and confirmed delivery."""

    def test_tapd_bug_auto_attach_and_resolved_tester_check(self) -> None:
        added = self.ok(
            "intake", "add",
            "--source", "tapd",
            "--ref", "bug:1154321001000011111",
            "--title", "Crash when exporting parent CSV",
            "--requester", "qa_lin",
            "--assignee", "dev_wu",
            "--kind", "bug",
            "--priority", "P1",
            "--link", "https://www.tapd.cn/54321/bugtrace/bugs/view?bug_id=1154321001000011111",
        )
        shown = self.ok("intake", "show", added["id"])
        cb = shown["callbacks"][0]
        self.assertEqual(cb["id"], "cb-tapd-completion")
        self.assertEqual(cb["adapter"], "tapd")
        self.assertEqual(cb["target"], "54321:bug:1154321001000011111")
        self.assertEqual(cb["target_meta"]["workspace_id"], "54321")
        self.assertEqual(cb["target_meta"]["entity_type"], "bug")
        self.assertEqual(cb["target_meta"]["entity_id"], "1154321001000011111")
        self.assertEqual(cb["mode"], "draft")

        # Reproduce, accept, start iteration, and emit iteration.merged -> draft proposes resolved + tester.
        self.ok("intake", "repro", added["id"], "--evidence", "tests/test_csv.py fails on empty phone", "--by", "dev_wu")
        self.ok("intake", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("intake", "start", added["id"], "--key", "bug-csv-crash", "--by", "alice")
        it_id = started["iteration"]["id"]

        ctx = json.dumps({
            "summary": "Guarded null phone field in CSV exporter",
            "commit": "abc1234",
            "verification": ["python3 -m unittest test_csv: PASS"],
            "current_status": "in_progress",
        })
        emitted = self.ok("callbacks", "emit", "--event", "iteration.merged", "--iteration", it_id, "--context", ctx)
        tapd_entries = [e for e in emitted["fired"] if e.get("adapter") == "tapd"]
        self.assertEqual(len(tapd_entries), 1)
        draft = self.ok("handoff", "show", tapd_entries[0]["draft_id"])
        self.assertTrue(draft["g2_allowlist"]["allowed"])
        self.assertIn("Guarded null phone field", draft["body"])
        self.assertIn("Status & Owner Check", draft["body"])
        sc = draft["metadata"]["status_check"]
        self.assertEqual(sc["entity_type"], "bug")
        self.assertEqual(sc["suggested_status"], "resolved")
        self.assertEqual(sc["suggested_assignee"], "qa_lin")
        self.assertEqual(sc["proposed_updates"], {"status": "resolved", "current_owner": "qa_lin"})

        # Confirmed delivery calls create_comments + update_bug on stubbed client.
        conf = cfg_mod.load(str(self.cfg_path))
        hcfg = conf.delivery["handoff"]

        class FakeTapdClient:
            def __init__(self):
                self.calls = []

            def create_comments(self, *, workspace_id: int, options: dict):
                self.calls.append(("create_comments", {"workspace_id": workspace_id, "options": options}))
                return {"id": "cmt-77"}

            def update_bug(self, *, workspace_id: int, options: dict):
                self.calls.append(("update_bug", {"workspace_id": workspace_id, "options": options}))
                return {"id": options["id"], "status": options["status"]}

        client = FakeTapdClient()
        sent = handoff_drafts.send_draft(
            self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
            sender=lambda d, dry_run=False: tapd_handler.deliver(d, client=client, dry_run=dry_run),
            handoff_cfg=hcfg,
        )
        self.assertTrue(sent["sent"])
        self.assertEqual([c[0] for c in client.calls], ["create_comments", "update_bug"])
        self.assertEqual(client.calls[0][1]["workspace_id"], 54321)
        self.assertIsInstance(client.calls[0][1]["workspace_id"], int)
        self.assertEqual(client.calls[0][1]["options"]["entry_type"], "bug")
        self.assertEqual(client.calls[0][1]["options"]["entry_id"], "1154321001000011111")
        self.assertTrue(client.calls[0][1]["options"]["author"])
        self.assertEqual(client.calls[1][1]["workspace_id"], 54321)
        self.assertEqual(client.calls[1][1]["options"]["id"], "1154321001000011111")
        self.assertEqual(client.calls[1][1]["options"]["status"], "resolved")
        self.assertEqual(client.calls[1][1]["options"]["current_owner"], "qa_lin")
        self.assertEqual(sent["receipt"]["external_ref"], "cmt-77")

    def test_tapd_story_and_task_auto_attach_workflow_check_and_deliver(self) -> None:
        # Story with short ref (workspace_id inherited from iteration external_refs on completion).
        story = self.ok(
            "intake", "add",
            "--source", "tapd",
            "--ref", "story:1154321001000022222",
            "--title", "Support course bundle discount",
            "--requester", "pm_zhao",
            "--kind", "feature",
            "--priority", "P2",
        )
        self.assertEqual(self.ok("intake", "show", story["id"])["callbacks"][0]["target"], "story:1154321001000022222")
        self.ok("intake", "decide", story["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        started = self.ok(
            "intake", "start", story["id"],
            "--key", "bundle-discount",
            "--external-ref", "tapd:54321:story:1154321001000022222",
            "--by", "alice",
        )
        it_id = started["iteration"]["id"]

        # Emit iteration.released with allowed_transitions restricting status -> respects workflow transitions!
        emitted = self.ok(
            "callbacks", "emit",
            "--event", "iteration.released",
            "--iteration", it_id,
            "--context", json.dumps({
                "summary": "Released bundle discount feature",
                "current_status": "developing",
                "allowed_transitions": ["testing", "resolved"],
            }),
        )
        tapd_entry = next(e for e in emitted["fired"] if e.get("adapter") == "tapd")
        draft = self.ok("handoff", "show", tapd_entry["draft_id"])
        self.assertEqual(draft["target"], "54321:story:1154321001000022222")
        self.assertEqual(draft["metadata"]["target_meta"]["workspace_id"], "54321")
        self.assertEqual(draft["metadata"]["status_check"]["proposed_updates"], {"status": "resolved"})

        # Confirmed story delivery calls create_comments + update_story_or_task(entity_type="stories").
        calls: list[tuple[str, dict]] = []
        conf = cfg_mod.load(str(self.cfg_path))
        sent = handoff_drafts.send_draft(
            self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
            sender=lambda d, dry_run=False: tapd_handler.deliver(
                d, client=lambda t, a: calls.append((t, a)) or {"id": "cmt-story-1"}, dry_run=dry_run,
            ),
            handoff_cfg=conf.delivery["handoff"],
        )
        self.assertTrue(sent["sent"])
        self.assertEqual([c[0] for c in calls], ["create_comments", "update_story_or_task"])
        self.assertEqual(calls[0][1]["workspace_id"], 54321)
        self.assertEqual(calls[0][1]["options"]["entry_type"], "stories")
        self.assertEqual(calls[0][1]["options"]["entry_id"], "1154321001000022222")
        self.assertTrue(calls[0][1]["options"]["author"])
        self.assertEqual(calls[1][1]["workspace_id"], 54321)
        self.assertEqual(calls[1][1]["options"]["entity_type"], "stories")
        self.assertEqual(calls[1][1]["options"]["id"], "1154321001000022222")
        self.assertEqual(calls[1][1]["options"]["status"], "resolved")

        # Task auto-attach + completion proposes status="done".
        task = self.ok(
            "intake", "add",
            "--source", "tapd",
            "--ref", "tapd:54321:task:1154321001000033333",
            "--title", "Add discount telemetry metric",
            "--kind", "chore",
            "--priority", "P2",
        )
        self.ok("intake", "decide", task["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        done = self.ok("intake", "complete", task["id"], "--by", "alice", "--result", "Metric shipped.")
        task_entry = next(c for c in done["callbacks"] if c.get("adapter") == "tapd")
        task_draft = self.ok("handoff", "show", task_entry["draft_id"])
        self.assertEqual(task_draft["metadata"]["status_check"]["suggested_status"], "done")
        self.assertEqual(task_draft["metadata"]["status_check"]["proposed_updates"], {"status": "done"})

        task_calls: list[tuple[str, dict]] = []
        handoff_drafts.send_draft(
            self.state_root, task_draft["id"], confirm=True, sha256=task_draft["payload_sha256"],
            sender=lambda d, dry_run=False: tapd_handler.deliver(
                d, client=lambda t, a: task_calls.append((t, a)) or {"id": "cmt-task-1"}, dry_run=dry_run,
            ),
            handoff_cfg=conf.delivery["handoff"],
        )
        self.assertEqual([c[0] for c in task_calls], ["create_comments", "update_story_or_task"])
        self.assertEqual(task_calls[0][1]["workspace_id"], 54321)
        self.assertEqual(task_calls[0][1]["options"]["entry_type"], "tasks")
        self.assertEqual(task_calls[0][1]["options"]["entry_id"], "1154321001000033333")
        self.assertEqual(task_calls[1][1]["workspace_id"], 54321)
        self.assertEqual(task_calls[1][1]["options"]["entity_type"], "tasks")
        self.assertEqual(task_calls[1][1]["options"]["status"], "done")


class TestAutopilotAndInstallIntegration(IssueCallbackTestBase):
    """[IN-54235bd0] Dynamic sender loading, autopilot completion callback hook, and isolated install."""

    def test_load_sender_discovers_gitlab_and_tapd_shims(self) -> None:
        gl_send = handoff_drafts.load_sender(REPO, "gitlab")
        tp_send = handoff_drafts.load_sender(REPO, "tapd")
        self.assertTrue(callable(gl_send))
        self.assertTrue(callable(tp_send))

        gl_dry = gl_send({"target": "group/proj#7", "body": "Done", "metadata": {}}, dry_run=True)
        self.assertTrue(gl_dry["dry_run"])
        self.assertEqual(gl_dry["operations"][0]["tool"], "create_issue_note")

        tp_dry = tp_send({"target": "54321:bug:99", "body": "Done", "metadata": {}}, dry_run=True)
        self.assertTrue(tp_dry["dry_run"])
        self.assertEqual(tp_dry["operations"][0]["tool"], "create_comments")

    def test_autopilot_acceptance_triggers_issue_callback_draft(self) -> None:
        """When an autopilot run is accepted, on_completed fires iteration.accepted -> pending draft."""
        added = self.ok(
            "intake", "add",
            "--source", "gitlab",
            "--ref", "group/proj#42",
            "--title", "Fix pagination offset",
            "--requester", "pm_liu",
            "--kind", "feature",
            "--priority", "P1",
        )
        self.ok("intake", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("intake", "start", added["id"], "--key", "fix-pagination", "--by", "alice")

        conf = cfg_mod.load(str(self.cfg_path))
        db = data_mod.Data(str(self.db_path))
        q = intake_mod.Intake(db, conf.project, None)
        item, _ = q.load(added["id"])
        it_rec = db.get(started["iteration"]["id"])

        res = callbacks_mod.emit_event(
            conf, db, self.state_root, "iteration.accepted",
            intake_item=item,
            iteration_rec=it_rec,
            context={
                "run_id": "run-ap-1",
                "repo": "proj",
                "branch": "feat/fix-pagination",
                "base": "main",
                "review": "autopilot/reviews/run-ap-1.json",
                "summary": "Fixed off-by-one page offset",
                "verification": ["autopilot/reviews/run-ap-1.json"],
                "verified": True,
            },
        )
        gl_fired = [f for f in res["fired"] if f.get("adapter") == "gitlab"]
        self.assertEqual(len(gl_fired), 1)
        draft = handoff_drafts.get_draft(self.state_root, gl_fired[0]["draft_id"])
        self.assertEqual(draft["status"], "pending")
        self.assertIn("feat/fix-pagination", draft["body"])
        self.assertIn("Fixed off-by-one page offset", draft["body"])
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

    def test_isolated_user_install_copies_callback_adapters(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS
        }
        env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.run(
            [sys.executable, "-B", str(LOOME_CLI), "install", "--user"],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for adapter in ("gitlab", "tapd"):
            base = self.home / ".loome" / "adapters" / adapter
            self.assertTrue((base / "intake" / "hooks.py").is_file())
            self.assertTrue((base / "callback" / "handler.py").is_file())
            self.assertTrue((base / "handoff" / "sender.py").is_file())


class TestBackfillCompletedCallbacks(IssueCallbackTestBase):
    """[IN-54235bd0] Inventory & idempotent backfill of previously completed external issues."""

    def test_backfill_dry_run_draft_and_idempotency_across_gitlab_and_tapd(self) -> None:
        db = data_mod.Data(str(self.db_path))
        db.ensure()

        # 1. Previously completed GitLab chore (created before auto-attach: callbacks=[]).
        gl_done = db.add("intake", {
            "title": "Legacy completed GitLab issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#190",
            "requester": "pm_zhang",
            "assignee": "dev_li",
            "kind": "chore",
            "status": "done",
            "done_at": "2026-12-10T10:00:00Z",
            "result": "Updated handbook schema and verified locally.",
            "callbacks": [],
            "work_items": [],
            "repos": ["prd-docs"],
            "links": [],
            "history": [],
        })["record"]

        # 2. Previously completed TAPD story via a linked released iteration (callbacks=[]).
        tp_it = db.add("iteration", {
            "title": "TAPD story iteration",
            "project": "demo",
            "status": "released",
            "phase": "released",
            "work_type": "feature",
            "external_refs": ["tapd:54321:story:1154321001000044444"],
            "phase_history": [{"phase": "released", "at": "2026-12-11T10:00:00Z", "by": "alice", "evidence": "release-ok.json"}],
            "repos": [],
        })["record"]
        tp_linked = db.add("intake", {
            "title": "Legacy released TAPD story",
            "project": "demo",
            "source": "tapd",
            "ref": "story:1154321001000044444",
            "requester": "pm_zhao",
            "assignee": "dev_wu",
            "kind": "feature",
            "status": "linked",
            "callbacks": [],
            "work_items": [tp_it["id"]],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        db.link(tp_linked["id"], "led_to", tp_it["id"])

        # 3. Completed manual item (no callback adapter) -> MUST NOT appear in backfill.
        db.add("intake", {
            "title": "Manual chore",
            "project": "demo",
            "source": "manual",
            "ref": "manual-1",
            "kind": "chore",
            "status": "done",
            "result": "done",
            "callbacks": [],
            "work_items": [],
            "repos": [],
            "links": [],
            "history": [],
        })

        # 4. Open (not completed) GitLab item -> MUST NOT appear in backfill.
        db.add("intake", {
            "title": "Still open GitLab issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#999",
            "kind": "feature",
            "status": "accepted",
            "callbacks": [],
            "work_items": [],
            "repos": [],
            "links": [],
            "history": [],
        })

        # Dry-run lists both missing items with comment + status/assignee check and creates ZERO drafts.
        dry = self.ok("callbacks", "backfill")
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["missing_count"], 2)
        self.assertEqual(dry["drafted_count"], 0)
        self.assertEqual(dry["already_covered_count"], 0)
        self.assertEqual(self.ok("handoff", "list"), [])

        by_source = {m["source"]: m for m in dry["missing"]}
        self.assertEqual(set(by_source), {"gitlab", "tapd"})
        self.assertEqual(by_source["gitlab"]["id"], gl_done["id"])
        self.assertEqual(by_source["gitlab"]["target"], "demo-org/prd-docs#190")
        self.assertEqual(by_source["gitlab"]["status_check"]["suggested_status"], "closed")
        self.assertIn("Updated handbook schema", by_source["gitlab"]["proposed_comment"]["body"])

        self.assertEqual(by_source["tapd"]["id"], tp_linked["id"])
        self.assertEqual(by_source["tapd"]["event"], "iteration.released")
        self.assertEqual(by_source["tapd"]["target"], "54321:story:1154321001000044444")
        self.assertEqual(by_source["tapd"]["status_check"]["suggested_status"], "resolved")
        self.assertIn("release-ok.json", by_source["tapd"]["proposed_comment"]["body"])

        # Source filter works on dry-run.
        dry_gl_only = self.ok("callbacks", "backfill", "--source", "gitlab")
        self.assertEqual(dry_gl_only["missing_count"], 1)
        self.assertEqual(dry_gl_only["missing"][0]["source"], "gitlab")

        # --draft creates pending reviewable drafts (never auto-sends externally!).
        applied = self.ok("callbacks", "backfill", "--draft")
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["missing_count"], 2)
        self.assertEqual(applied["drafted_count"], 2)
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        pending_drafts = self.ok("handoff", "list", "--status", "pending")
        self.assertEqual(len(pending_drafts), 2)
        self.assertEqual({d["adapter"] for d in pending_drafts}, {"gitlab", "tapd"})

        # Second backfill (--apply) is strictly idempotent: 0 missing, 0 drafted, 2 already_covered.
        rerun = self.ok("callbacks", "backfill", "--apply")
        self.assertEqual(rerun["missing_count"], 0)
        self.assertEqual(rerun["drafted_count"], 0)
        self.assertEqual(rerun["already_covered_count"], 2)
        self.assertEqual(len(self.ok("handoff", "list", "--status", "pending")), 2)


class TestReviewMustFixRegressions(IssueCallbackTestBase):
    """[IN-54235bd0] Regression tests for independent-review Must-Fix items 1-5 and safety edge cases."""

    def test_must_fix_1_g1_scans_metadata_keys_and_scalars(self) -> None:
        """G1 must catch secret key-value pairs and blocklisted keys in metadata and mention."""
        hcfg = {
            "allowed_targets": {"adapters": ["gitlab"], "repos": ["group/proj"]},
            "public_oss_blocklist": ["secret-internal-corp"],
        }
        d_api = handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab",
            target_kind="issue",
            target="group/proj#1",
            body="Clean body",
            metadata={"api_key": "shortsecret"},
            handoff_cfg=hcfg,
        )
        self.assertFalse(d_api["g1_scan"]["clean"])
        self.assertIn("secret assignment", d_api["g1_scan"]["findings"])

        d_pw = handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab",
            target_kind="issue",
            target="group/proj#2",
            body="Clean body",
            metadata={"nested": {"password": "hunter2"}},
            handoff_cfg=hcfg,
        )
        self.assertFalse(d_pw["g1_scan"]["clean"])
        self.assertIn("secret assignment", d_pw["g1_scan"]["findings"])

        d_num = handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab",
            target_kind="issue",
            target="group/proj#3",
            body="Clean body",
            metadata={"token": 987654321},
            handoff_cfg=hcfg,
        )
        self.assertFalse(d_num["g1_scan"]["clean"])
        self.assertIn("secret assignment", d_num["g1_scan"]["findings"])

        d_blocklist_key = handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab",
            target_kind="issue",
            target="group/proj#4",
            body="Clean body",
            trust_zone="public_oss",
            metadata={"secret-internal-corp": {"flag": True}},
            handoff_cfg=hcfg,
        )
        self.assertFalse(d_blocklist_key["g1_scan"]["clean"])
        self.assertIn("internal_identifier:secret-internal-corp", d_blocklist_key["g1_scan"]["findings"])

    def test_must_fix_2_deliver_preflights_client_tools_atomically(self) -> None:
        """Missing update tool raises client_invalid BEFORE posting any comment (0 comments posted)."""
        # GitLab: client has create_issue_note, missing update_issue.
        gl_posted: list[dict] = []

        class PartialGitLabClient:
            def create_issue_note(self, **kwargs):
                gl_posted.append(kwargs)
                return {"id": 1}

        gl_draft = {
            "target": "group/proj#55",
            "body": "Completed fix.",
            "metadata": {
                "target_meta": {"project": "group/proj", "iid": 55},
                "status_check": {"proposed_updates": {"state_event": "close"}},
            },
        }
        with self.assertRaises(handoff_drafts.HandoffError) as gl_err:
            gitlab_handler.deliver(gl_draft, client=PartialGitLabClient(), dry_run=False)
        self.assertEqual(gl_err.exception.code, "client_invalid")
        self.assertEqual(gl_posted, [])

        # TAPD bug: client has create_comments, missing update_bug.
        tp_bug_posted: list[dict] = []

        class PartialTapdClient:
            def create_comments(self, **kwargs):
                tp_bug_posted.append(kwargs)
                return {"id": "c1"}

        tp_bug_draft = {
            "target": "54321:bug:1154321001000011111",
            "body": "Bug fixed.",
            "metadata": {
                "target_meta": {"workspace_id": "54321", "entity_type": "bug", "entity_id": "1154321001000011111"},
                "status_check": {"proposed_updates": {"status": "resolved", "current_owner": "qa_lin"}},
            },
        }
        with self.assertRaises(handoff_drafts.HandoffError) as tp_bug_err:
            tapd_handler.deliver(tp_bug_draft, client=PartialTapdClient(), dry_run=False)
        self.assertEqual(tp_bug_err.exception.code, "client_invalid")
        self.assertEqual(tp_bug_posted, [])

        # TAPD story: client has create_comments, missing update_story_or_task.
        tp_story_draft = {
            "target": "54321:story:1154321001000022222",
            "body": "Story shipped.",
            "metadata": {
                "target_meta": {"workspace_id": "54321", "entity_type": "story", "entity_id": "1154321001000022222"},
                "status_check": {"proposed_updates": {"status": "resolved"}},
            },
        }
        with self.assertRaises(handoff_drafts.HandoffError) as tp_story_err:
            tapd_handler.deliver(tp_story_draft, client=PartialTapdClient(), dry_run=False)
        self.assertEqual(tp_story_err.exception.code, "client_invalid")
        self.assertEqual(tp_bug_posted, [])

    def test_must_fix_3_g2_cannot_be_bypassed_by_tampered_target_meta_or_context(self) -> None:
        """Tampered target_meta / context workspace_id cannot forge channel_origin to bypass G2."""
        # Config enables allow_origin_targets=True but has empty allowed_targets.
        self.cfg_path.write_text(json.dumps({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {},
                },
            },
        }), encoding="utf-8")

        db = data_mod.Data(str(self.db_path))
        db.ensure()

        # 1. Tampered GitLab target_meta pointing at evil/repo#99 when stored ref is group/proj#10 -> MUST fail G2.
        gl_item = db.add("intake", {
            "title": "Tampered GitLab callback",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#10",
            "kind": "chore",
            "status": "done",
            "result": "done",
            "callbacks": [{
                "id": "cb-gitlab-completion",
                "kind": "notify",
                "adapter": "gitlab",
                "target_kind": "issue",
                "target": "evil/repo#99",
                "target_meta": {"project": "evil/repo", "iid": 99},
                "on": ["intake.done"],
                "mode": "draft",
            }],
            "work_items": [],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        conf = cfg_mod.load(str(self.cfg_path))
        q = intake_mod.Intake(db, conf.project, None)
        loaded_gl, _ = q.load(gl_item["id"])
        res_gl = callbacks_mod.emit_event(conf, db, self.state_root, "intake.done", intake_item=loaded_gl)
        gl_fired = next(e for e in res_gl["fired"] if e.get("adapter") == "gitlab")
        gl_draft = handoff_drafts.get_draft(self.state_root, gl_fired["draft_id"])
        self.assertIsNone(gl_draft["channel_origin"])
        self.assertFalse(gl_draft["g2_allowlist"]["allowed"])

        # 2. Tampered TAPD context workspace_id on short ref story:123 -> target becomes 99999:story:123 != story:123 -> MUST fail G2.
        tp_item = db.add("intake", {
            "title": "TAPD short ref with caller workspace_id",
            "project": "demo",
            "source": "tapd",
            "ref": "story:123",
            "kind": "chore",
            "status": "done",
            "result": "done",
            "callbacks": [],
            "work_items": [],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        loaded_tp, _ = q.load(tp_item["id"])
        res_tp = callbacks_mod.emit_event(
            conf, db, self.state_root, "intake.done",
            intake_item=loaded_tp,
            context={"workspace_id": "99999"},
        )
        tp_fired = next(e for e in res_tp["fired"] if e.get("adapter") == "tapd")
        tp_draft = handoff_drafts.get_draft(self.state_root, tp_fired["draft_id"])
        self.assertIsNone(tp_draft["channel_origin"])
        self.assertFalse(tp_draft["g2_allowlist"]["allowed"])

        # 3. Untampered stored GitLab ref matching canonical target passes allow_origin_targets=True.
        legit_gl = db.add("intake", {
            "title": "Legit GitLab ref",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#11",
            "kind": "chore",
            "status": "done",
            "result": "done",
            "callbacks": [],
            "work_items": [],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        loaded_legit, _ = q.load(legit_gl["id"])
        res_legit = callbacks_mod.emit_event(conf, db, self.state_root, "intake.done", intake_item=loaded_legit)
        legit_fired = next(e for e in res_legit["fired"] if e.get("adapter") == "gitlab")
        legit_draft = handoff_drafts.get_draft(self.state_root, legit_fired["draft_id"])
        self.assertEqual(legit_draft["channel_origin"], {
            "adapter": "gitlab",
            "conversation_type": "issue",
            "conversation_id": "group/proj#11",
        })
        self.assertTrue(legit_draft["g2_allowlist"]["allowed"])

        # 4. check_allowlist fails closed for unconfigured adapters when allowed_targets.adapters & channel_origin are absent.
        unconfigured = handoff_drafts.check_allowlist(
            "arbitrary_adapter", "issue", "evil/repo#1",
            {"allow_origin_targets": True, "allowed_targets": {}},
            channel_origin=None,
        )
        self.assertFalse(unconfigured["allowed"])

    def test_must_fix_4_mcp_schema_alignment_and_target_meta_guards(self) -> None:
        """GitLab & TAPD deliver() emit exact MCP tool schemas and reject invalid target_meta types."""
        # GitLab: unsupported add_labels/remove_labels/assignee_usernames are NEVER emitted to update_issue.
        gl_unresolved_draft = {
            "target": "group/proj#77",
            "body": "MR merged, waiting for QA.",
            "metadata": {
                "target_meta": {"project": "group/proj", "iid": 77},
                "status_check": {
                    "proposed_updates": {
                        "add_labels": ["待回测"],
                        "remove_labels": ["进行中"],
                        "assignee_usernames": ["qa_chen"],
                    },
                },
            },
        }
        gl_dry_unresolved = gitlab_handler.deliver(gl_unresolved_draft, dry_run=True)
        self.assertEqual([op["tool"] for op in gl_dry_unresolved["operations"]], ["create_issue_note"])
        self.assertEqual(gl_dry_unresolved["operations"][0]["arguments"], {
            "project_id": "group/proj",
            "issue_iid": "77",
            "body": "MR merged, waiting for QA.",
        })

        # GitLab: resolved MCP-supported fields (labels, assignee_ids, state_event) ARE emitted with issue_iid: str.
        gl_resolved_draft = {
            "target": "group/proj#78",
            "body": "Verified and closing.",
            "metadata": {
                "target_meta": {"project": "group/proj", "iid": 78},
                "status_check": {
                    "proposed_updates": {
                        "state_event": "close",
                        "labels": ["done", "verified"],
                        "assignee_ids": [101],
                        "add_labels": ["ignored"],
                        "assignee_usernames": ["ignored"],
                    },
                },
            },
        }
        gl_dry_resolved = gitlab_handler.deliver(gl_resolved_draft, dry_run=True)
        self.assertEqual([op["tool"] for op in gl_dry_resolved["operations"]], ["create_issue_note", "update_issue"])
        upd_args = gl_dry_resolved["operations"][1]["arguments"]
        self.assertEqual(upd_args, {
            "project_id": "group/proj",
            "issue_iid": "78",
            "state_event": "close",
            "labels": ["done", "verified"],
            "assignee_ids": [101],
        })
        self.assertNotIn("add_labels", upd_args)
        self.assertNotIn("assignee_usernames", upd_args)

        # TAPD: create_comments uses (workspace_id: int, options: {entry_type: "stories"|"tasks"|"bug", ...}).
        for etype, expected_entry_type, expected_upd_tool in (
            ("bug", "bug", "update_bug"),
            ("story", "stories", "update_story_or_task"),
            ("task", "tasks", "update_story_or_task"),
        ):
            tp_draft = {
                "target": f"54321:{etype}:9001",
                "body": f"Done {etype}",
                "created_by": "alice",
                "metadata": {
                    "target_meta": {"workspace_id": "54321", "entity_type": etype, "entity_id": "9001"},
                    "status_check": {"proposed_updates": {"status": "done"}},
                },
            }
            tp_dry = tapd_handler.deliver(tp_draft, dry_run=True)
            self.assertEqual([op["tool"] for op in tp_dry["operations"]], ["create_comments", expected_upd_tool])
            c_args = tp_dry["operations"][0]["arguments"]
            self.assertEqual(set(c_args.keys()), {"workspace_id", "options"})
            self.assertIsInstance(c_args["workspace_id"], int)
            self.assertEqual(c_args["workspace_id"], 54321)
            self.assertEqual(c_args["options"], {
                "entry_type": expected_entry_type,
                "entry_id": "9001",
                "author": "alice",
                "description": f"Done {etype}",
            })
            u_args = tp_dry["operations"][1]["arguments"]
            self.assertEqual(set(u_args.keys()), {"workspace_id", "options"})
            self.assertIsInstance(u_args["workspace_id"], int)
            self.assertEqual(u_args["options"]["id"], "9001")
            self.assertEqual(u_args["options"]["status"], "done")
            if expected_upd_tool == "update_story_or_task":
                self.assertEqual(u_args["options"]["entity_type"], expected_entry_type)

        # target_meta bool/type guards reject bool iid / bool workspace_id.
        with self.assertRaises(handoff_drafts.HandoffError):
            gitlab_handler.deliver(
                {"target": "group/proj#1", "body": "x", "metadata": {"target_meta": {"project": "group/proj", "iid": True}}},
                dry_run=True,
            )
        with self.assertRaises(handoff_drafts.HandoffError):
            tapd_handler.deliver(
                {"target": "54321:bug:9", "body": "x", "metadata": {"target_meta": {"workspace_id": True, "entity_type": "bug", "entity_id": "9"}}},
                dry_run=True,
            )

    def test_must_fix_5_backfill_ignores_non_completion_drafts_respects_limit_and_guards_corrupt(self) -> None:
        """Earlier iteration.mr_ready draft does NOT suppress completion backfill; --limit & corrupt guards hold."""
        db = data_mod.Data(str(self.db_path))
        db.ensure()

        it_rec = db.add("iteration", {
            "title": "Released GitLab feature",
            "project": "demo",
            "status": "released",
            "phase": "released",
            "work_type": "feature",
            "phase_history": [],
            "repos": [],
        })["record"]
        gl_item = db.add("intake", {
            "title": "Had mr_ready draft earlier",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#301",
            "kind": "feature",
            "status": "linked",
            "callbacks": [
                {"bad": "corrupt-legacy-callback"},  # must NOT crash backfill!
            ],
            "work_items": [it_rec["id"]],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        db.link(gl_item["id"], "led_to", it_rec["id"])

        # Emit an earlier non-completion event (`iteration.mr_ready`) on the same adapter + callback_id!
        self.ok("callbacks", "emit", "--event", "iteration.mr_ready", "--iteration", it_rec["id"])
        self.assertEqual(len(self.ok("handoff", "list", "--intake-id", gl_item["id"])), 1)

        # Backfill MUST still detect the missing completion callback (`iteration.released`)!
        dry = self.ok("callbacks", "backfill")
        self.assertEqual(dry["missing_count"], 1)
        self.assertEqual(dry["missing"][0]["id"], gl_item["id"])
        self.assertEqual(dry["missing"][0]["event"], "iteration.released")
        self.assertEqual(dry["already_covered_count"], 0)

        # Drafting via backfill creates the completion draft, and a subsequent backfill marks it covered.
        applied = self.ok("callbacks", "backfill", "--draft")
        self.assertEqual(applied["drafted_count"], 1)
        rerun = self.ok("callbacks", "backfill")
        self.assertEqual(rerun["missing_count"], 0)
        self.assertEqual(rerun["already_covered_count"], 1)

        # --limit accurately caps drafted_count even when a single item has 2 pending callbacks.
        multi_item = db.add("intake", {
            "title": "Multi-callback done item",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#302",
            "kind": "chore",
            "status": "done",
            "result": "done",
            "callbacks": [
                {
                    "id": "cb-gl-1",
                    "kind": "notify",
                    "adapter": "gitlab",
                    "target_kind": "issue",
                    "target": "group/proj#302",
                    "on": ["intake.done"],
                    "mode": "draft",
                },
                {
                    "id": "cb-gl-2",
                    "kind": "notify",
                    "adapter": "gitlab",
                    "target_kind": "issue",
                    "target": "group/proj#302",
                    "on": ["intake.done"],
                    "mode": "draft",
                },
            ],
            "work_items": [],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        limited = self.ok("callbacks", "backfill", "--limit", "1", "--draft")
        self.assertEqual(limited["missing_count"], 1)
        self.assertEqual(limited["drafted_count"], 1)
        self.assertEqual(limited["drafted"][0]["id"], multi_item["id"])

    def test_adapter_loader_rejects_parent_symlink_escape(self) -> None:
        """_load_adapter_module and load_sender reject symlinked adapter parent directories."""
        fake_root = self.root / "fake_loome"
        (fake_root / "adapters").mkdir(parents=True)
        outside = self.root / "outside_adapter"
        (outside / "callback").mkdir(parents=True)
        (outside / "callback" / "handler.py").write_text("def prepare_completion(*a, **k): return None\n", encoding="utf-8")
        (outside / "handoff").mkdir(parents=True)
        (outside / "handoff" / "sender.py").write_text("def send(*a, **k): return {}\n", encoding="utf-8")
        (fake_root / "adapters" / "evil").symlink_to(outside)

        self.assertIsNone(callbacks_mod.load_callback_handler("evil", loome_root=fake_root))
        with self.assertRaises(handoff_drafts.HandoffError) as err:
            handoff_drafts.load_sender(fake_root, "evil")
        self.assertEqual(err.exception.code, "security")


if __name__ == "__main__":
    unittest.main()
