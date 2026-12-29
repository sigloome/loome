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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"
DATA_CLI = REPO / "core" / "store" / "loome_data.py"
LOOME_CLI = REPO / "install" / "loome.py"
HOST_HOME_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")
PROXY_ENV_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(WORKFLOW_DIR) not in sys.path:
    sys.path.insert(0, str(WORKFLOW_DIR))

import callbacks as callbacks_mod  # noqa: E402
import config as cfg_mod  # noqa: E402
import data as data_mod  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import work_items as work_items_mod  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402


def _load_module(rel: str, name: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gitlab_handler = _load_module("adapters/gitlab/callback/handler.py", "loome_test_gitlab_cb_handler")
gitlab_sender = _load_module("adapters/gitlab/handoff/sender.py", "loome_test_gitlab_handoff_sender")
tapd_handler = _load_module("adapters/tapd/callback/handler.py", "loome_test_tapd_cb_handler")


class IssueCallbackTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="loome-issue-cb-")
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "HOME",
                "LOOME_HOME",
                "GITLAB_TOKEN",
                "GITLAB_TOKEN",
                "GITLAB_PERSONAL_ACCESS_TOKEN",
                "GITLAB_API_URL",
                "GITLAB_URL",
                "GITLAB_API_URL",
                "GITLAB_URL",
                *PROXY_ENV_VARS,
            )
        }
        os.environ["HOME"] = str(self.home)
        for k in self._saved_env:
            if k != "HOME":
                os.environ.pop(k, None)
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
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def run_cli(self, *args: str, extra_env: dict[str, str] | None = None):
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS and k not in PROXY_ENV_VARS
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
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, "-B", str(DELIVERY), "--config", str(self.cfg_path), "--db", str(self.db_path), *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        payload = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        return proc.returncode, payload, proc.stderr

    def ok(self, *args: str, extra_env: dict[str, str] | None = None):
        rc, payload, stderr = self.run_cli(*args, extra_env=extra_env)
        self.assertEqual(rc, 0, f"CLI {args} failed ({rc}): {payload} stderr={stderr}")
        self.assertTrue(payload.get("ok"), f"Envelope not ok: {payload}")
        return payload["data"]


class TestArchitectureBoundaries(unittest.TestCase):
    """[IN-54235bd0] HA-1..HA-7 and D-c1601c07: core/ must name zero issue-tracker tools."""

    def test_core_modules_name_no_gitlab_ext-suite_or_tapd(self) -> None:
        core_files = [
            REPO / "core" / "delivery-workflow" / "callbacks.py",
            REPO / "core" / "delivery-workflow" / "work_items.py",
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
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#190",
            "--title", "Fix login redirect on callback",
            "--requester", "pm_zhang",
            "--assignee", "dev_li",
            "--type", "chore",
            "--priority", "P1",
            "--link", "https://gitlab.example.com/demo-org/prd-docs/-/issues/190",
        )
        self.assertEqual(added["status"], "intake")
        # Must NOT fire external drafts on work_item.created.
        self.assertEqual(self.ok("handoff", "list"), [])

        shown = self.ok("work-item", "show", added["id"])
        cbs = shown.get("callbacks") or []
        self.assertEqual(len(cbs), 1)
        cb = cbs[0]
        self.assertEqual(cb["id"], "cb-gitlab-completion")
        self.assertEqual(cb["adapter"], "gitlab")
        self.assertEqual(cb["target_kind"], "issue")
        self.assertEqual(cb["target"], "demo-org/prd-docs#190")
        self.assertEqual(cb["target_meta"]["project"], "demo-org/prd-docs")
        self.assertEqual(cb["target_meta"]["iid"], 190)
        self.assertEqual(cb["mode"], "auto")
        self.assertEqual(cb["trust_zone"], "internal_git")
        self.assertIn("work_item.done", cb["on"])
        self.assertIn("work_item.accepted", cb["on"])
        self.assertIn("work_item.released", cb["on"])

        # Complete the work item in headless env (no live token/client) -> gracefully defers to pending draft.
        self.ok("work-item", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_res = self.ok(
            "work-item", "complete", added["id"],
            "--by", "alice",
            "--result", "Fixed redirect query preservation and added unit tests.",
        )
        notify_entries = [c for c in done_res.get("callbacks", []) if c["kind"] == "notify"]
        self.assertEqual(len(notify_entries), 1)
        self.assertEqual(notify_entries[0]["status"], "drafted")
        self.assertEqual(notify_entries[0]["adapter"], "gitlab")
        self.assertEqual(notify_entries[0]["mode"], "auto")
        self.assertEqual(notify_entries[0]["auto_deliver_deferred"], "no_live_client")

        drafts = self.ok("handoff", "list", "--status", "pending", "--work-item-id", added["id"])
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
        """Existing source=gitlab items (like IN-e5777d65) with no stored callbacks still draft on completion."""
        db = data_mod.Data(str(self.db_path))
        db.ensure()
        legacy = db.add("work_item", {
            "title": "Legacy ExternalSuite PRD issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#190",
            "requester": "pm_wang",
            "assignee": "dev_li",
            "type": "feature",
            "status": "ready",
            "visibility": "private",
            "priority": "P1",
            "repos": ["prd-docs"],
            "links": [],
            "history": [],
        })["record"]

        started = self.ok("work-item", "start", legacy["id"], "--key", "prd-190", "--by", "alice")
        wi_id = started["work_item"]["id"]

        ctx = json.dumps({
            "summary": "Implemented handbook callback section",
            "mr_url": "https://gitlab.example.com/demo-org/prd-docs/-/merge_requests/88",
            "branch": "feat/prd-190",
            "verification": ["pytest tests/test_prd.py: 12 passed"],
            "tester": "qa_chen",
        })
        emitted = self.ok(
            "callbacks", "emit",
            "--event", "work_item.merged",
            "--parent", wi_id,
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
            "--event", "work_item.merged",
            "--parent", wi_id,
            "--context", ctx,
        )
        self.assertEqual([e for e in emitted2["fired"] if e.get("adapter") == "gitlab"], [])

    def test_gitlab_confirmed_deliver_g3_and_tamper_protection(self) -> None:
        added = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#190",
            "--title", "Close after verification",
            "--requester", "pm_zhang",
            "--type", "chore",
            "--priority", "P1",
        )
        self.ok("work-item", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        self.ok("work-item", "complete", added["id"], "--by", "alice", "--result", "All checks pass.")
        draft = self.ok("handoff", "list", "--work-item-id", added["id"])[0]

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

    def test_normalize_home_paths_preserves_urls_relative_and_backticks_and_dedups_evidence(self) -> None:
        self.assertEqual(
            gitlab_handler._normalize_home_paths("https://example.com/home/dashboard"),
            "https://example.com/home/dashboard",
        )
        self.assertEqual(
            gitlab_handler._normalize_home_paths("src/pages/home/index.tsx"),
            "src/pages/home/index.tsx",
        )
        self.assertEqual(
            gitlab_handler._normalize_home_paths("path `/Users/alice/work` done"),
            "path `~/work` done",
        )
        _title, body = gitlab_handler.render_comment(
            {
                "event": "verified",
                "item": {"label": "WI-1", "title": "Test"},
                "summary": "Verified.",
                "verification": ["log: /Users/alice/build.log"],
                "context": {"evidence": "/Users/alice/build.log"},
            },
            {"current_status": "opened", "suggested_status": "opened"},
            {"project": "group/proj", "iid": 1},
        )
        self.assertEqual(body.count("~/build.log"), 1)
        self.assertNotIn("- **Evidence**:", body)


class TestTapdCompletionCallbacks(IssueCallbackTestBase):
    """[IN-54235bd0] TAPD bug/story/task auto-attach, status/owner evaluation, and confirmed delivery."""

    def test_tapd_bug_auto_attach_and_resolved_tester_check(self) -> None:
        added = self.ok(
            "work-item", "add",
            "--source", "tapd",
            "--ref", "bug:1154321001000011111",
            "--title", "Crash when exporting parent CSV",
            "--requester", "qa_lin",
            "--assignee", "dev_wu",
            "--type", "bug",
            "--priority", "P1",
            "--link", "https://www.tapd.cn/54321/bugtrace/bugs/view?bug_id=1154321001000011111",
        )
        shown = self.ok("work-item", "show", added["id"])
        cb = shown["callbacks"][0]
        self.assertEqual(cb["id"], "cb-tapd-completion")
        self.assertEqual(cb["adapter"], "tapd")
        self.assertEqual(cb["target"], "54321:bug:1154321001000011111")
        self.assertEqual(cb["target_meta"]["workspace_id"], "54321")
        self.assertEqual(cb["target_meta"]["entity_type"], "bug")
        self.assertEqual(cb["target_meta"]["entity_id"], "1154321001000011111")
        self.assertEqual(cb["mode"], "auto")

        # Reproduce, accept, start, and emit work_item.merged -> draft proposes resolved + tester.
        self.ok("work-item", "repro", added["id"], "--evidence", "tests/test_csv.py fails on empty phone", "--by", "dev_wu")
        self.ok("work-item", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("work-item", "start", added["id"], "--key", "bug-csv-crash", "--by", "alice")
        wi_id = started["work_item"]["id"]

        ctx = json.dumps({
            "summary": "Guarded null phone field in CSV exporter",
            "commit": "abc1234",
            "verification": ["python3 -m unittest test_csv: PASS"],
            "current_status": "in_progress",
        })
        emitted = self.ok("callbacks", "emit", "--event", "work_item.merged", "--parent", wi_id, "--context", ctx)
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
        # Story with short ref (workspace_id inherited from external_refs on completion).
        story = self.ok(
            "work-item", "add",
            "--source", "tapd",
            "--ref", "story:1154321001000022222",
            "--title", "Support course bundle discount",
            "--requester", "pm_zhao",
            "--type", "feature",
            "--priority", "P2",
        )
        self.assertEqual(self.ok("work-item", "show", story["id"])["callbacks"][0]["target"], "story:1154321001000022222")
        self.ok("work-item", "decide", story["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        started = self.ok(
            "work-item", "start", story["id"],
            "--key", "bundle-discount",
            "--external-ref", "tapd:54321:story:1154321001000022222",
            "--by", "alice",
        )
        wi_id = started["work_item"]["id"]

        # Emit work_item.released with allowed_transitions restricting status -> respects workflow transitions!
        emitted = self.ok(
            "callbacks", "emit",
            "--event", "work_item.released",
            "--parent", wi_id,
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
            "work-item", "add",
            "--source", "tapd",
            "--ref", "tapd:54321:task:1154321001000033333",
            "--title", "Add discount telemetry metric",
            "--type", "chore",
            "--priority", "P2",
        )
        self.ok("work-item", "decide", task["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        done = self.ok("work-item", "complete", task["id"], "--by", "alice", "--result", "Metric shipped.")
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
        """When an autopilot run is accepted, on_completed fires work_item.accepted -> pending draft."""
        added = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "group/proj#42",
            "--title", "Fix pagination offset",
            "--requester", "pm_liu",
            "--type", "feature",
            "--priority", "P1",
        )
        self.ok("work-item", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("work-item", "start", added["id"], "--key", "fix-pagination", "--by", "alice")

        conf = cfg_mod.load(str(self.cfg_path))
        db = data_mod.Data(str(self.db_path))
        q = work_items_mod.WorkItems(db, conf.project, None)
        item, _ = q.load(added["id"])
        parent_rec = db.get(started["work_item"]["id"])

        res = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.accepted",
            work_item=item,
            parent_rec=parent_rec,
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

    def test_nothing_to_do_undeployed_does_not_transition_to_retest(self) -> None:
        """[IN-dcc29917 / D-acbc2106] nothing_to_do before test deployment comments only without 待回测/status change."""
        for event in ("work_item.accepted", "work_item.done"):
            gl_payload = {
                "event": event,
                "item": {"label": "WI-1", "title": "Already fixed bug"},
                "summary": "Already fixed on dev branch.",
                "context": {"nothing_to_do": True, "test_deployed": False, "evidence": "commit deadbeef on dev"},
            }
            gl_sc = gitlab_handler.evaluate_status_check(gl_payload)
            self.assertFalse(gl_sc["needs_status_change"])
            self.assertEqual(gl_sc["proposed_updates"], {})
            _, gl_body = gitlab_handler.render_comment(gl_payload, gl_sc, {"project": "group/proj", "iid": 9})
            self.assertIn("commit deadbeef on dev", gl_body)

            tp_sc = tapd_handler.evaluate_status_check(gl_payload, entity_type="bug")
            self.assertFalse(tp_sc["needs_status_change"])
            self.assertEqual(tp_sc["proposed_updates"], {})
            _, tp_body = tapd_handler.render_comment(gl_payload, tp_sc, {"workspace_id": "123", "entity_type": "bug", "entity_id": "9"})
            self.assertIn("commit deadbeef on dev", tp_body)

        # Evidence already in verification should not be printed twice.
        _, gl_dedup_body = gitlab_handler.render_comment(
            {
                **gl_payload,
                "verification": ["commit deadbeef on dev"],
            },
            gl_sc,
            {"project": "group/proj", "iid": 9},
        )
        self.assertEqual(gl_dedup_body.count("commit deadbeef on dev"), 1)
        _, tp_dedup_body = tapd_handler.render_comment(
            {
                **gl_payload,
                "verification": ["commit deadbeef on dev"],
            },
            tp_sc,
            {"workspace_id": "123", "entity_type": "bug", "entity_id": "9"},
        )
        self.assertEqual(tp_dedup_body.count("commit deadbeef on dev"), 1)

        # Once deployed to test environment, work_item.test_deployed transitions to 待回测 / resolved.
        deployed_payload = {
            **gl_payload,
            "event": "work_item.test_deployed",
            "context": {**gl_payload["context"], "test_deployed": True},
        }
        gl_deployed_sc = gitlab_handler.evaluate_status_check(deployed_payload)
        self.assertEqual(gl_deployed_sc["proposed_updates"].get("add_labels"), ["待回测"])
        tp_deployed_sc = tapd_handler.evaluate_status_check(deployed_payload, entity_type="bug")
        self.assertEqual(tp_deployed_sc["proposed_updates"].get("status"), "resolved")

    def test_tapd_render_comment_normalizes_home_paths_for_g1(self) -> None:
        """[WI-1ebfffca] TAPD callback normalizes local/Unix home paths to ~ while keeping G1 secret/PII checks intact."""
        home_str = str(self.home)
        sibling_prefix = f"{home_str}_other/file.log"
        payload = {
            "event": "work_item.done",
            "item": {"label": "WI-1ebfffca", "title": "Fix test path leak"},
            "summary": (
                f"Ran checks in {home_str}/work/repo/app, bare `{home_str}`, ({home_str}), "
                f"and kept {sibling_prefix}"
            ),
            "verification": [
                f"pytest log: {home_str}/logs/test.log (passed)",
                "ci log: `/home/runner/work/app` and (/Users/alice/dev/repo)",
            ],
            "context": {
                "evidence": f"artifact at {home_str}/artifacts/out.txt",
            },
        }
        meta = {"workspace_id": "123", "entity_type": "bug", "entity_id": "456"}
        sc = tapd_handler.evaluate_status_check(payload, entity_type="bug")
        title, body = tapd_handler.render_comment(payload, sc, meta)

        self.assertIn("~/work/repo/app", body)
        self.assertIn("`~`", body)
        self.assertIn("(~)", body)
        self.assertIn("~/logs/test.log", body)
        self.assertIn("`~/work/app`", body)
        self.assertIn("(~/dev/repo)", body)
        self.assertIn("~/artifacts/out.txt", body)
        # Do not rewrite a non-Unix temp directory that merely shares the home path prefix.
        self.assertIn(sibling_prefix, body)
        self.assertNotIn(f"{home_str}/", body)
        self.assertNotIn("/home/runner", body)
        self.assertNotIn("/Users/alice", body)
        # G1 scan passes after normalization.
        scan = handoff_drafts.scan_trust_zone(
            handoff_drafts.combined_g1_text(title, body),
            "internal_git",
        )
        self.assertTrue(scan["clean"], msg=f"unexpected G1 findings: {scan['findings']}")

        # Evidence deduplication works when both evidence and verification use raw/resolved home paths.
        link_home = self.root / "home_link"
        link_home.symlink_to(self.home)
        with mock.patch.dict(os.environ, {"HOME": str(link_home)}):
            _, dedup_body = tapd_handler.render_comment(
                {
                    **payload,
                    "verification": [f"artifact at {home_str}/artifacts/out.txt"],
                    "context": {"evidence": f"artifact at {link_home}/artifacts/out.txt"},
                },
                sc,
                meta,
            )
        self.assertEqual(dedup_body.count("~/artifacts/out.txt"), 1)

        # Secrets, tokens, and phone numbers remain unmasked so G1 still blocks them.
        sensitive_cases = [
            ("secret", f"see {home_str}/cfg token=ghp_1234567890abcdef1234567890abcdef1234", "secret assignment"),
            ("token", f"see {home_str}/cfg ghp_1234567890abcdef1234567890abcdef1234", "token"),
            ("phone", f"see {home_str}/cfg contact 13812345678", "phone number"),
        ]
        for label, text, expected in sensitive_cases:
            with self.subTest(case=label):
                _, s_body = tapd_handler.render_comment(
                    {**payload, "summary": text, "verification": [], "context": {}},
                    sc,
                    meta,
                )
                self.assertIn("~/cfg", s_body)
                s_scan = handoff_drafts.scan_trust_zone(s_body, "internal_git")
                self.assertFalse(s_scan["clean"])
                self.assertIn(expected, s_scan["findings"])

    def test_tapd_emit_event_chain_normalizes_metadata_and_auto_delivers_with_g1(self) -> None:
        """[WI-1ebfffca] End-to-end callbacks.emit_event -> create_draft -> auto-deliver passes G1 on body and metadata."""
        home_str = str(self.home)
        tp = self.ok(
            "work-item", "add",
            "--source", "tapd",
            "--ref", "tapd:54321:bug:1154321001000088888",
            "--title", "TAPD callback home path normalization chain",
            "--requester", "qa_lin",
            "--type", "bug",
            "--priority", "P1",
        )
        conf = cfg_mod.load(str(self.cfg_path))
        db = data_mod.Data(str(self.db_path))
        q = work_items_mod.WorkItems(db, conf.project, None)
        tp_item, _ = q.load(tp["id"])

        tp_calls: list[tuple[str, dict]] = []

        def fake_tp_client(tool_name: str, arguments: dict):
            tp_calls.append((tool_name, dict(arguments)))
            return {"id": "tp-cmt-888"}

        res = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=tp_item,
            context={
                "summary": f"Ran checks in {home_str}/repo, bare `{home_str}`, and (/Users/alice/app)",
                "evidence": f"artifact at {home_str}/out/report.txt",
                "verification": [f"log: /home/runner/work/test.log"],
                "clients": {"tapd": fake_tp_client},
            },
        )
        tp_fired = next(e for e in res["fired"] if e.get("adapter") == "tapd")
        self.assertEqual(tp_fired["status"], "sent")
        self.assertTrue(tp_fired["auto_delivered"])
        self.assertEqual([c[0] for c in tp_calls], ["create_comments", "update_bug"])

        draft = handoff_drafts.get_draft(self.state_root, tp_fired["draft_id"])
        self.assertTrue(draft["g1_scan"]["clean"], msg=f"unexpected G1 findings: {draft['g1_scan']['findings']}")
        cp = draft["metadata"]["completion_payload"]
        self.assertIn("~/repo", cp["summary"])
        self.assertIn("`~`", cp["summary"])
        self.assertIn("(~/app)", cp["summary"])
        self.assertNotIn(f"{home_str}/", cp["summary"])
        self.assertNotIn("/Users/alice", cp["summary"])
        self.assertTrue(any("~/out/report.txt" in v for v in cp["verification"]))
        self.assertTrue(any("~/work/test.log" in v for v in cp["verification"]))
        self.assertFalse(any("/home/runner" in v for v in cp["verification"]))
        self.assertIn("~/repo", draft["body"])
        self.assertIn("~/out/report.txt", draft["body"])
        self.assertIn("~/work/test.log", draft["body"])

        # Secrets/tokens/phones must still be blocked by G1 through the full emit_event chain.
        tp_sec = self.ok(
            "work-item", "add",
            "--source", "tapd",
            "--ref", "tapd:54321:bug:1154321001000088889",
            "--title", "TAPD callback secret still blocked",
            "--requester", "qa_lin",
            "--type", "bug",
            "--priority", "P1",
        )
        tp_sec_item, _ = q.load(tp_sec["id"])
        sec_calls: list[tuple[str, dict]] = []

        def fake_sec_client(tool_name: str, arguments: dict):
            sec_calls.append((tool_name, dict(arguments)))
            return {"id": "should-not-send"}

        res_sec = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=tp_sec_item,
            context={
                "summary": f"Config in {home_str}/cfg token=ghp_1234567890abcdef1234567890abcdef1234",
                "clients": {"tapd": fake_sec_client},
            },
        )
        sec_fired = next(e for e in res_sec["fired"] if e.get("adapter") == "tapd")
        self.assertEqual(sec_calls, [])
        self.assertNotEqual(sec_fired["status"], "sent")
        sec_draft = handoff_drafts.get_draft(self.state_root, sec_fired["draft_id"])
        self.assertFalse(sec_draft["g1_scan"]["clean"])
        self.assertIn("secret assignment", sec_draft["g1_scan"]["findings"])

    def test_autopilot_hooks_on_completed_nothing_to_do_phase_gating(self) -> None:
        """[IN-dcc29917 / D-acbc2106] delivery.autopilot_hooks()['on_completed'] gates nothing_to_do callbacks by work_item phase/status."""
        gl_added = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "group/proj#77",
            "--title", "Already fixed GitLab bug",
            "--requester", "pm_liu",
            "--type", "bug",
            "--priority", "P1",
        )
        self.ok("work-item", "repro", gl_added["id"], "--evidence", "repro steps", "--by", "alice")
        self.ok("work-item", "decide", gl_added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        gl_started = self.ok("work-item", "start", gl_added["id"], "--key", "ntd-gl", "--by", "alice")

        tp_added = self.ok(
            "work-item", "add",
            "--source", "tapd",
            "--ref", "54321:bug:88",
            "--title", "Already fixed TAPD bug",
            "--requester", "pm_liu",
            "--type", "bug",
            "--priority", "P1",
        )
        self.ok("work-item", "repro", tp_added["id"], "--evidence", "repro steps", "--by", "alice")
        self.ok("work-item", "decide", tp_added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        tp_started = self.ok("work-item", "start", tp_added["id"], "--key", "ntd-tp", "--by", "alice")

        db = data_mod.Data(str(self.db_path))
        ctx_base = {
            "run_id": "run-ntd-1",
            "repo": "proj",
            "base": "main",
            "summary": "Already fixed on dev.",
            "evidence": "commit deadbeef on dev",
            "nothing_to_do": True,
            "verified": False,
        }
        with mock.patch.dict(os.environ, {"LOOME_STATE_ROOT": str(self.state_root)}):
            hooks = delivery_mod.autopilot_hooks(SimpleNamespace(config=str(self.cfg_path), db=str(self.db_path)))
            on_completed = hooks["on_completed"]

            # (a) Undeployed (implementing): routes to work_item.accepted with test_deployed=False, no 待回测/resolved.
            db.update(gl_started["work_item"]["id"], {"phase": "implementing"})
            res_undeployed = on_completed(gl_added["id"], "work_item.accepted", dict(ctx_base))
            self.assertEqual(res_undeployed["event"], "work_item.accepted")
            draft_a = handoff_drafts.get_draft(self.state_root, res_undeployed["fired"][0]["draft_id"])
            self.assertIn("[work_item.accepted]", draft_a["title"])
            self.assertIn("commit deadbeef on dev", draft_a["body"])
            self.assertEqual(draft_a["metadata"]["status_check"]["proposed_updates"], {})

            res_tp_undeployed = on_completed(tp_added["id"], "work_item.accepted", dict(ctx_base))
            self.assertEqual(res_tp_undeployed["event"], "work_item.accepted")
            draft_tp_a = handoff_drafts.get_draft(self.state_root, res_tp_undeployed["fired"][0]["draft_id"])
            self.assertIn("[work_item.accepted]", draft_tp_a["title"])
            self.assertEqual(draft_tp_a["metadata"]["status_check"]["proposed_updates"], {})

            # (b) Test-deployed: routes to work_item.test_deployed with test_deployed=True -> 待回测 / resolved.
            db.update(gl_started["work_item"]["id"], {"phase": "test_deployed"})
            res_deployed = on_completed(gl_added["id"], "work_item.accepted", dict(ctx_base))
            self.assertEqual(res_deployed["event"], "work_item.test_deployed")
            draft_b = handoff_drafts.get_draft(self.state_root, res_deployed["fired"][0]["draft_id"])
            self.assertIn("[work_item.test_deployed]", draft_b["title"])
            self.assertEqual(draft_b["metadata"]["status_check"]["proposed_updates"].get("add_labels"), ["待回测"])

            db.update(tp_started["work_item"]["id"], {"phase": "test_deployed"})
            res_tp_deployed = on_completed(tp_added["id"], "work_item.accepted", dict(ctx_base))
            self.assertEqual(res_tp_deployed["event"], "work_item.test_deployed")
            draft_tp_b = handoff_drafts.get_draft(self.state_root, res_tp_deployed["fired"][0]["draft_id"])
            self.assertIn("[work_item.test_deployed]", draft_tp_b["title"])
            self.assertEqual(draft_tp_b["metadata"]["status_check"]["proposed_updates"].get("status"), "resolved")

            # (c) Released (phase=released or status=done): routes to work_item.released with test_deployed=True -> close.
            db.update(gl_started["work_item"]["id"], {"phase": "released"})
            res_released = on_completed(gl_added["id"], "work_item.accepted", dict(ctx_base))
            self.assertEqual(res_released["event"], "work_item.released")
            draft_c = handoff_drafts.get_draft(self.state_root, res_released["fired"][0]["draft_id"])
            self.assertIn("[work_item.released]", draft_c["title"])
            self.assertEqual(draft_c["metadata"]["status_check"]["proposed_updates"].get("state_event"), "close")

            db.update(tp_started["work_item"]["id"], {"phase": "implementing", "status": "done"})
            res_tp_done = on_completed(tp_added["id"], "work_item.accepted", dict(ctx_base))
            self.assertEqual(res_tp_done["event"], "work_item.released")
            draft_tp_c = handoff_drafts.get_draft(self.state_root, res_tp_done["fired"][0]["draft_id"])
            self.assertIn("[work_item.released]", draft_tp_c["title"])
            self.assertEqual(draft_tp_c["metadata"]["status_check"]["proposed_updates"].get("status"), "resolved")

    def test_isolated_user_install_copies_callback_adapters(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("LOOME_", "GIT_")) and k not in HOST_HOME_VARS and k not in PROXY_ENV_VARS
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

        # 1. Previously completed GitLab chore (created before auto-attach: no stored callbacks).
        gl_done = db.add("work_item", {
            "title": "Legacy completed GitLab issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#190",
            "requester": "pm_zhang",
            "assignee": "dev_li",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "done_at": "2026-12-10T10:00:00Z",
            "result": "Updated handbook schema and verified locally.",
            "repos": ["prd-docs"],
            "links": [],
            "history": [],
        })["record"]

        # 2. Previously completed TAPD story under a released parent work item (no stored callbacks).
        tp_parent = db.add("work_item", {
            "title": "TAPD story parent",
            "project": "demo",
            "type": "epic",
            "status": "released",
            "visibility": "shared",
            "phase": "released",
            "external_refs": ["tapd:54321:story:1154321001000044444"],
            "phase_history": [{"phase": "released", "at": "2026-12-11T10:00:00Z", "by": "alice", "evidence": "release-ok.json"}],
            "repos": [],
        })["record"]
        tp_linked = db.add("work_item", {
            "title": "Legacy released TAPD story",
            "project": "demo",
            "source": "tapd",
            "ref": "story:1154321001000044444",
            "requester": "pm_zhao",
            "assignee": "dev_wu",
            "type": "feature",
            "status": "in_progress",
            "visibility": "shared",
            "parent": tp_parent["id"],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]

        # 3. Completed manual item (no callback adapter) -> MUST NOT appear in backfill.
        db.add("work_item", {
            "title": "Manual chore",
            "project": "demo",
            "source": "manual",
            "ref": "manual-1",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "done",
            "repos": [],
            "links": [],
            "history": [],
        })

        # 4. Open (not completed) GitLab item -> MUST NOT appear in backfill.
        db.add("work_item", {
            "title": "Still open GitLab issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#999",
            "type": "feature",
            "status": "ready",
            "visibility": "shared",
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
        self.assertEqual(by_source["tapd"]["event"], "work_item.released")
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
        gl_item = db.add("work_item", {
            "title": "Tampered GitLab callback",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#10",
            "type": "chore",
            "status": "done",
            "visibility": "private",
            "result": "done",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        work_items_mod.update_feedback(db, gl_item["id"], "Tampered GitLab callback", {
            "callbacks": [{
                "id": "cb-gitlab-completion",
                "kind": "notify",
                "adapter": "gitlab",
                "target_kind": "issue",
                "target": "evil/repo#99",
                "target_meta": {"project": "evil/repo", "iid": 99},
                "on": ["work_item.done"],
                "mode": "draft",
            }],
        })
        conf = cfg_mod.load(str(self.cfg_path))
        q = work_items_mod.WorkItems(db, conf.project, None)
        loaded_gl, _ = q.load(gl_item["id"])
        res_gl = callbacks_mod.emit_event(conf, db, self.state_root, "work_item.done", work_item=loaded_gl)
        gl_fired = next(e for e in res_gl["fired"] if e.get("adapter") == "gitlab")
        gl_draft = handoff_drafts.get_draft(self.state_root, gl_fired["draft_id"])
        self.assertIsNone(gl_draft["channel_origin"])
        self.assertFalse(gl_draft["g2_allowlist"]["allowed"])

        # 2. Tampered TAPD context workspace_id on short ref story:123 -> target becomes 99999:story:123 != story:123 -> MUST fail G2.
        tp_item = db.add("work_item", {
            "title": "TAPD short ref with caller workspace_id",
            "project": "demo",
            "source": "tapd",
            "ref": "story:123",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "done",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        loaded_tp, _ = q.load(tp_item["id"])
        res_tp = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=loaded_tp,
            context={"workspace_id": "99999"},
        )
        tp_fired = next(e for e in res_tp["fired"] if e.get("adapter") == "tapd")
        tp_draft = handoff_drafts.get_draft(self.state_root, tp_fired["draft_id"])
        self.assertIsNone(tp_draft["channel_origin"])
        self.assertFalse(tp_draft["g2_allowlist"]["allowed"])

        # 3. Untampered stored GitLab ref matching canonical target passes allow_origin_targets=True.
        legit_gl = db.add("work_item", {
            "title": "Legit GitLab ref",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#11",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "done",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        loaded_legit, _ = q.load(legit_gl["id"])
        res_legit = callbacks_mod.emit_event(conf, db, self.state_root, "work_item.done", work_item=loaded_legit)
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
        """Earlier work_item.mr_ready draft does NOT suppress completion backfill; --limit & corrupt guards hold."""
        db = data_mod.Data(str(self.db_path))
        db.ensure()

        p_rec = db.add("work_item", {
            "title": "Released GitLab feature",
            "project": "demo",
            "type": "epic",
            "status": "released",
            "visibility": "shared",
            "phase": "released",
            "phase_history": [],
            "repos": [],
        })["record"]
        gl_item = db.add("work_item", {
            "title": "Had mr_ready draft earlier",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#301",
            "type": "feature",
            "status": "in_progress",
            "visibility": "private",
            "parent": p_rec["id"],
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        work_items_mod.update_feedback(db, gl_item["id"], "Had mr_ready draft earlier", {
            "callbacks": [{"bad": "corrupt-legacy-callback"}],  # must NOT crash backfill!
        })

        # Emit an earlier non-completion event (`work_item.mr_ready`) on the same adapter + callback_id!
        self.ok("callbacks", "emit", "--event", "work_item.mr_ready", "--parent", p_rec["id"])
        self.assertEqual(len(self.ok("handoff", "list", "--work-item-id", gl_item["id"])), 1)

        # Backfill MUST still detect the missing completion callback (`work_item.released`)!
        dry = self.ok("callbacks", "backfill")
        self.assertEqual(dry["missing_count"], 1)
        self.assertEqual(dry["missing"][0]["id"], gl_item["id"])
        self.assertEqual(dry["missing"][0]["event"], "work_item.released")
        self.assertEqual(dry["already_covered_count"], 0)

        # Drafting via backfill creates the completion draft, and a subsequent backfill marks it covered.
        applied = self.ok("callbacks", "backfill", "--draft")
        self.assertEqual(applied["drafted_count"], 1)
        rerun = self.ok("callbacks", "backfill")
        self.assertEqual(rerun["missing_count"], 0)
        self.assertEqual(rerun["already_covered_count"], 1)

        # --limit accurately caps drafted_count even when a single item has 2 pending callbacks.
        multi_item = db.add("work_item", {
            "title": "Multi-callback done item",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#302",
            "type": "chore",
            "status": "done",
            "visibility": "private",
            "result": "done",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        work_items_mod.update_feedback(db, multi_item["id"], "Multi-callback done item", {
            "callbacks": [
                {
                    "id": "cb-gl-1",
                    "kind": "notify",
                    "adapter": "gitlab",
                    "target_kind": "issue",
                    "target": "group/proj#302",
                    "on": ["work_item.done"],
                    "mode": "draft",
                },
                {
                    "id": "cb-gl-2",
                    "kind": "notify",
                    "adapter": "gitlab",
                    "target_kind": "issue",
                    "target": "group/proj#302",
                    "on": ["work_item.done"],
                    "mode": "draft",
                },
            ],
        })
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


class TestAutoDeliverCallbacks(IssueCallbackTestBase):
    """[D-272ef601] Default mode='auto' callbacks with strict G1/G2/G4 gates, live REST, and backfill flags."""

    def test_adapters_default_mode_is_auto_and_configurable_to_draft(self) -> None:
        gl_default = gitlab_handler.default_callbacks({"source": "gitlab", "ref": "group/proj#12"})
        tp_default = tapd_handler.default_callbacks({"source": "tapd", "ref": "tapd:54321:bug:99"})
        self.assertEqual(gl_default[0]["mode"], "auto")
        self.assertEqual(tp_default[0]["mode"], "auto")

        gl_draft = gitlab_handler.default_callbacks(
            {"source": "gitlab", "ref": "group/proj#12"},
            config={"adapters": {"gitlab": {"mode": "draft"}}},
        )
        tp_draft = tapd_handler.default_callbacks(
            {"source": "tapd", "ref": "tapd:54321:bug:99"},
            config={"adapters": {"tapd": {"mode": "draft"}}},
        )
        self.assertEqual(gl_draft[0]["mode"], "draft")
        self.assertEqual(tp_draft[0]["mode"], "draft")

    def test_mode_auto_delivers_when_g1_g2_pass_writes_g4_receipt_and_is_idempotent(self) -> None:
        gl = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#190",
            "--title", "Auto-write GitLab completion",
            "--requester", "pm_zhang",
            "--type", "chore",
            "--priority", "P1",
        )
        tp = self.ok(
            "work-item", "add",
            "--source", "tapd",
            "--ref", "tapd:54321:bug:1154321001000099999",
            "--title", "Auto-write TAPD completion",
            "--requester", "qa_lin",
            "--type", "bug",
            "--priority", "P1",
        )
        conf = cfg_mod.load(str(self.cfg_path))
        db = data_mod.Data(str(self.db_path))
        q = work_items_mod.WorkItems(db, conf.project, None)
        gl_item, _ = q.load(gl["id"])
        tp_item, _ = q.load(tp["id"])

        gl_calls: list[tuple[str, dict]] = []
        tp_calls: list[tuple[str, dict]] = []

        def fake_gl_client(tool_name: str, arguments: dict):
            gl_calls.append((tool_name, dict(arguments)))
            if tool_name == "create_issue_note":
                return {"id": 501, "web_url": "https://gitlab.example.com/demo-org/prd-docs/-/issues/190#note_501"}
            return {"iid": 190, "state": "closed"}

        def fake_tp_client(tool_name: str, arguments: dict):
            tp_calls.append((tool_name, dict(arguments)))
            return {"id": "tp-cmt-501"}

        res_gl = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=gl_item,
            context={"summary": "Shipped fix", "client": fake_gl_client},
        )
        gl_fired = next(e for e in res_gl["fired"] if e.get("adapter") == "gitlab")
        self.assertEqual(gl_fired["status"], "sent")
        self.assertEqual(gl_fired["mode"], "auto")
        self.assertTrue(gl_fired["auto_delivered"])
        self.assertTrue(gl_fired["receipt_id"].startswith("hr-"))
        self.assertIn("note_501", gl_fired["external_ref"])
        self.assertEqual([c[0] for c in gl_calls], ["create_issue_note", "update_issue"])
        self.assertEqual(handoff_drafts.get_draft(self.state_root, gl_fired["draft_id"])["status"], "sent")

        res_tp = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=tp_item,
            context={"summary": "Fixed crash", "clients": {"tapd": fake_tp_client}},
        )
        tp_fired = next(e for e in res_tp["fired"] if e.get("adapter") == "tapd")
        self.assertEqual(tp_fired["status"], "sent")
        self.assertTrue(tp_fired["auto_delivered"])
        self.assertEqual([c[0] for c in tp_calls], ["create_comments", "update_bug"])
        self.assertEqual(handoff_drafts.get_draft(self.state_root, tp_fired["draft_id"])["status"], "sent")

        # G4 receipts exist for both.
        receipts = handoff_drafts.list_sent_receipts(self.state_root)
        self.assertEqual(len(receipts), 2)

        # Retry emit_event is strictly idempotent (zero duplicate posts).
        res_gl_retry = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=gl_item,
            context={"summary": "Shipped fix", "client": fake_gl_client},
        )
        self.assertEqual([e for e in res_gl_retry["fired"] if e.get("adapter") == "gitlab"], [])
        self.assertEqual(len(gl_calls), 2)

    def test_mode_auto_passes_g2_with_verified_stored_origin_when_adapters_lists_only_im(self) -> None:
        """Real #190 scenario: allowed_targets.adapters=['dingtalk'] with allow_origin_targets=true still allows verified stored issue origins."""
        self.cfg_path.write_text(json.dumps({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {
                        "adapters": ["dingtalk"],
                        "groups": ["cid-team-1"],
                    },
                },
            },
        }), encoding="utf-8")

        gl = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#190",
            "--title", "Real #190 callback with IM-only adapters list",
            "--type", "chore",
            "--priority", "P1",
        )
        conf = cfg_mod.load(str(self.cfg_path))
        db = data_mod.Data(str(self.db_path))
        q = work_items_mod.WorkItems(db, conf.project, None)
        gl_item, _ = q.load(gl["id"])

        posted: list[str] = []
        res = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done",
            work_item=gl_item,
            context={
                "summary": "Delivered cleanly",
                "client": lambda tool, args: posted.append(tool) or {"id": 1901},
            },
        )
        gl_fired = next(e for e in res["fired"] if e.get("adapter") == "gitlab")
        self.assertEqual(gl_fired["status"], "sent")
        self.assertTrue(gl_fired["auto_delivered"])
        self.assertEqual(posted, ["create_issue_note", "update_issue"])
        draft = handoff_drafts.get_draft(self.state_root, gl_fired["draft_id"])
        self.assertTrue(draft["g2_allowlist"]["allowed"])

        # Non-issue adapter (e.g. IM group) MUST still fail closed when not in allowed_targets.adapters.
        g2_other = handoff_drafts.check_allowlist(
            "other_im", "group", "cid-team-1", conf.delivery["handoff"],
            channel_origin={"adapter": "other_im", "conversation_type": "group", "conversation_id": "cid-team-1"},
        )
        self.assertFalse(g2_other["allowed"])

        # Explicit empty adapters=[] MUST still fail closed even for verified issue origin.
        g2_empty = handoff_drafts.check_allowlist(
            "gitlab", "issue", "demo-org/prd-docs#190",
            {"allow_origin_targets": True, "allowed_targets": {"adapters": []}},
            channel_origin={"adapter": "gitlab", "conversation_type": "issue", "conversation_id": "demo-org/prd-docs#190"},
            trust_zone="internal_git",
        )
        self.assertFalse(g2_empty["allowed"])

        # public_oss MUST NOT bypass allowed_targets.adapters via verified issue origin.
        g2_oss = handoff_drafts.check_allowlist(
            "gitlab", "issue", "demo-org/prd-docs#190",
            conf.delivery["handoff"],
            channel_origin={"adapter": "gitlab", "conversation_type": "issue", "conversation_id": "demo-org/prd-docs#190"},
            trust_zone="public_oss",
        )
        self.assertFalse(g2_oss["allowed"])

        # trust_zone=None MUST fail closed (never bypass allowed_targets.adapters via issue origin).
        g2_none_tz = handoff_drafts.check_allowlist(
            "gitlab", "issue", "demo-org/prd-docs#190",
            conf.delivery["handoff"],
            channel_origin={"adapter": "gitlab", "conversation_type": "issue", "conversation_id": "demo-org/prd-docs#190"},
            trust_zone=None,
        )
        self.assertFalse(g2_none_tz["allowed"])

    def test_mode_auto_blocks_on_g1_secret_g2_failure_and_public_oss(self) -> None:
        db = data_mod.Data(str(self.db_path))
        db.ensure()
        conf = cfg_mod.load(str(self.cfg_path))
        q = work_items_mod.WorkItems(db, conf.project, None)
        sent_calls: list[dict] = []

        def spy_sender(draft, dry_run=False):
            sent_calls.append(draft)
            return {"ok": True, "external_ref": "should-never-happen"}

        # 1. G1 secret in completion summary -> MUST block auto-delivery.
        sec_item_rec = db.add("work_item", {
            "title": "Secret leak test",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#401",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Leaked token ghp_123456789012345678901234567890123456 in summary",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        sec_item, _ = q.load(sec_item_rec["id"])
        res_sec = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done", work_item=sec_item, sender=spy_sender,
        )
        f_sec = next(e for e in res_sec["fired"] if e.get("adapter") == "gitlab")
        self.assertEqual(f_sec["status"], "drafted")
        self.assertFalse(f_sec["auto_delivered"])
        self.assertEqual(f_sec["auto_deliver_blocked"], "g1_trust_zone_violation")
        self.assertEqual(handoff_drafts.get_draft(self.state_root, f_sec["draft_id"])["status"], "pending")
        self.assertEqual(sent_calls, [])

        # 2. public_oss trust_zone (even when G1 clean and G2 allowlisted) -> MUST block auto-delivery.
        oss_item_rec = db.add("work_item", {
            "title": "Public OSS issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#402",
            "type": "chore",
            "status": "done",
            "visibility": "private",
            "result": "Clean public summary",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        work_items_mod.update_feedback(db, oss_item_rec["id"], "Public OSS issue", {
            "callbacks": [{
                "id": "cb-gitlab-completion",
                "kind": "notify",
                "adapter": "gitlab",
                "target_kind": "issue",
                "target": "group/proj#402",
                "target_meta": {"project": "group/proj", "iid": 402},
                "on": ["work_item.done"],
                "trust_zone": "public_oss",
                "mode": "auto",
            }],
        })
        oss_item, _ = q.load(oss_item_rec["id"])
        res_oss = callbacks_mod.emit_event(
            conf, db, self.state_root, "work_item.done", work_item=oss_item, sender=spy_sender,
        )
        f_oss = next(e for e in res_oss["fired"] if e.get("adapter") == "gitlab")
        self.assertEqual(f_oss["status"], "drafted")
        self.assertFalse(f_oss["auto_delivered"])
        self.assertEqual(f_oss["auto_deliver_blocked"], "public_oss_requires_human_confirm")
        self.assertEqual(handoff_drafts.get_draft(self.state_root, f_oss["draft_id"])["status"], "pending")
        self.assertEqual(sent_calls, [])

        # 3. G2 allowlist failure (allow_origin_targets=False and repo not in allowed_targets) -> MUST block.
        self.cfg_path.write_text(json.dumps({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "handoff": {
                    "allow_origin_targets": False,
                    "allowed_targets": {"adapters": ["gitlab"], "repos": ["other/allowed"]},
                },
            },
        }), encoding="utf-8")
        strict_conf = cfg_mod.load(str(self.cfg_path))
        g2_item_rec = db.add("work_item", {
            "title": "Unallowlisted repo issue",
            "project": "demo",
            "source": "gitlab",
            "ref": "untrusted/repo#403",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Clean summary",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        g2_item, _ = q.load(g2_item_rec["id"])
        res_g2 = callbacks_mod.emit_event(
            strict_conf, db, self.state_root, "work_item.done", work_item=g2_item, sender=spy_sender,
        )
        f_g2 = next(e for e in res_g2["fired"] if e.get("adapter") == "gitlab")
        self.assertEqual(f_g2["status"], "drafted")
        self.assertFalse(f_g2["auto_delivered"])
        self.assertEqual(f_g2["auto_deliver_blocked"], "g2_target_not_allowed")
        self.assertEqual(handoff_drafts.get_draft(self.state_root, f_g2["draft_id"])["status"], "pending")
        self.assertEqual(sent_calls, [])
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

    def test_mode_auto_defers_without_live_client_and_flushes_on_backfill_apply(self) -> None:
        item = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#195",
            "--title", "Deferred then flushed",
            "--type", "chore",
            "--priority", "P1",
        )
        self.ok("work-item", "decide", item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done = self.ok("work-item", "complete", item["id"], "--by", "alice", "--result", "Done headless.")
        entry = next(c for c in done["callbacks"] if c.get("adapter") == "gitlab")
        self.assertEqual(entry["status"], "drafted")
        self.assertEqual(entry["auto_deliver_deferred"], "no_live_client")
        self.assertEqual(handoff_drafts.get_draft(self.state_root, entry["draft_id"])["status"], "pending")
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        # Later, backfill --apply with a live sender flushes the deferred pending mode='auto' draft!
        conf = cfg_mod.load(str(self.cfg_path))
        db = data_mod.Data(str(self.db_path))
        calls: list[str] = []

        def live_sender(draft, dry_run=False):
            calls.append(draft["target"])
            return {"ok": True, "external_ref": f"flushed:{draft['target']}"}

        flushed = callbacks_mod.backfill_completed(
            conf, db, self.state_root, create_drafts=True, auto_deliver=True, sender=live_sender,
        )
        self.assertEqual(flushed["delivered_count"], 1)
        self.assertTrue(flushed["delivered"][0]["flushed_pending"])
        self.assertEqual(calls, ["demo-org/prd-docs#195"])
        self.assertEqual(handoff_drafts.get_draft(self.state_root, entry["draft_id"])["status"], "sent")

        # Subsequent backfill --apply is strictly idempotent.
        rerun = callbacks_mod.backfill_completed(
            conf, db, self.state_root, create_drafts=True, auto_deliver=True, sender=live_sender,
        )
        self.assertEqual(rerun["delivered_count"], 0)
        self.assertEqual(rerun["already_covered_count"], 1)
        self.assertEqual(len(calls), 1)

    def test_backfill_flags_draft_override_and_apply_respects_callback_mode(self) -> None:
        db = data_mod.Data(str(self.db_path))
        db.ensure()
        # Item 1: default mode='auto'.
        auto_rec = db.add("work_item", {
            "title": "Auto item",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#501",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Auto result",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        # Item 2: explicit mode='draft'.
        draft_rec = db.add("work_item", {
            "title": "Draft-only item",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#502",
            "type": "chore",
            "status": "done",
            "visibility": "private",
            "result": "Draft result",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        work_items_mod.update_feedback(db, draft_rec["id"], "Draft-only item", {
            "callbacks": [{
                "id": "cb-gitlab-completion",
                "kind": "notify",
                "adapter": "gitlab",
                "target_kind": "issue",
                "target": "group/proj#502",
                "target_meta": {"project": "group/proj", "iid": 502},
                "on": ["work_item.done"],
                "mode": "draft",
            }],
        })

        conf = cfg_mod.load(str(self.cfg_path))
        sent_targets: list[str] = []

        def live_sender(draft, dry_run=False):
            sent_targets.append(draft["target"])
            return {"ok": True, "external_ref": f"sent:{draft['target']}"}

        # --apply respects each callback's mode: auto item is delivered, draft item stays pending!
        res = callbacks_mod.backfill_completed(
            conf, db, self.state_root, create_drafts=True, auto_deliver=True, sender=live_sender,
        )
        self.assertEqual(res["missing_count"], 2)
        self.assertEqual(res["delivered_count"], 1)
        self.assertEqual(res["drafted_count"], 1)
        self.assertEqual(res["delivered"][0]["id"], auto_rec["id"])
        self.assertEqual(res["drafted"][0]["id"], draft_rec["id"])
        self.assertEqual(sent_targets, ["group/proj#501"])

        # Add a third mode='auto' item and verify CLI --apply --draft overrides to draft-only!
        db.add("work_item", {
            "title": "Override to draft item",
            "project": "demo",
            "source": "gitlab",
            "ref": "group/proj#503",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Done",
            "repos": [],
            "links": [],
            "history": [],
        })
        overridden = self.ok("callbacks", "backfill", "--apply", "--draft")
        self.assertEqual(overridden["drafted_count"], 1)
        self.assertEqual(overridden["delivered_count"], 0)
        self.assertEqual(overridden["drafted"][0]["mode"], "draft")

    def test_gitlab_rest_api_transport_via_env_and_local_http_server(self) -> None:
        """Real GitLab REST v4 transport via GITLAB_TOKEN + GITLAB_API_URL works end-to-end."""
        received: list[tuple[str, str, str | None, dict]] = []

        class FakeGitLabHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length).decode("utf-8") if length else "{}"
                body = json.loads(raw) if raw else {}
                token = self.headers.get("PRIVATE-TOKEN")
                received.append((method, self.path, token, body))
                if method == "POST":
                    resp = {"id": 8801, "web_url": "http://127.0.0.1/demo-org/prd-docs/-/issues/190#note_8801"}
                else:
                    resp = {"iid": 190, "state": "closed"}
                encoded = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self):
                self._handle("POST")

            def do_PUT(self):
                self._handle("PUT")

        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitLabHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{server.server_port}"
        live_env = {
            "GITLAB_TOKEN": "test-pat-value-xyz",
            "GITLAB_API_URL": base_url,
        }

        db = data_mod.Data(str(self.db_path))
        db.ensure()
        db.add("work_item", {
            "title": "Historical completed #190",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#190",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Backfilled via live REST transport.",
            "repos": [],
            "links": [],
            "history": [],
        })

        # 1. CLI --draft NEVER calls HTTP even with live token + URL configured.
        dry = self.ok("callbacks", "backfill", extra_env=live_env)
        self.assertEqual(dry["missing_count"], 1)
        self.assertEqual(dry["missing"][0]["mode"], "auto")
        self.assertEqual(received, [])

        draft_only = self.ok("callbacks", "backfill", "--draft", extra_env=live_env)
        self.assertEqual(draft_only["drafted_count"], 1)
        self.assertEqual(draft_only["delivered_count"], 0)
        self.assertEqual(draft_only["drafted"][0]["mode"], "draft")
        self.assertEqual(received, [])

        # Reset draft/outbox on a fresh item to verify --apply performs real HTTP POST + PUT.
        db.add("work_item", {
            "title": "Historical completed #191",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#191",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Backfilled via live REST transport.",
            "repos": [],
            "links": [],
            "history": [],
        })

        applied = self.ok("callbacks", "backfill", "--apply", extra_env=live_env)
        self.assertEqual(applied["delivered_count"], 1)
        self.assertEqual(applied["drafted_count"], 0)
        self.assertTrue(applied["delivered"][0]["auto_delivered"])
        self.assertIn("note_8801", applied["delivered"][0]["external_ref"])

        self.assertEqual(len(received), 2)
        self.assertEqual(received[0][0], "POST")
        self.assertEqual(received[0][1], "/api/v4/projects/demo-org%2Fprd-docs/issues/191/notes")
        self.assertEqual(received[0][2], "test-pat-value-xyz")
        self.assertIn("Backfilled via live REST transport.", received[0][3]["body"])
        self.assertEqual(received[1][0], "PUT")
        self.assertEqual(received[1][1], "/api/v4/projects/demo-org%2Fprd-docs/issues/191")
        self.assertEqual(received[1][2], "test-pat-value-xyz")
        self.assertEqual(received[1][3]["state_event"], "close")

        # 2. Second --apply is strictly idempotent: ZERO extra HTTP calls.
        rerun = self.ok("callbacks", "backfill", "--apply", extra_env=live_env)
        self.assertEqual(rerun["delivered_count"], 0)
        self.assertEqual(rerun["already_covered_count"], 2)
        self.assertEqual(len(received), 2)

        # 3. Unset URL_ENV_KEYS with spoofed target_meta.url MUST NOT derive a host (SSRF guard).
        spoofed_draft = {
            "target": "demo-org/prd-docs#190",
            "body": "Done",
            "metadata": {
                "target_meta": {
                    "project": "demo-org/prd-docs",
                    "iid": 190,
                    "url": "https://attacker.example/demo-org/prd-docs/-/issues/190",
                },
            },
        }
        self.assertIsNone(gitlab_sender.resolve_rest_config(spoofed_draft, env={"GITLAB_TOKEN": "tok-only"}))
        self.assertIsNone(gitlab_sender.resolve_rest_config({}, env={}))
        http_calls: list[str] = []
        with self.assertRaises(handoff_drafts.HandoffError) as no_url_err:
            gitlab_sender.send(
                spoofed_draft,
                dry_run=False,
                env={"GITLAB_TOKEN": "tok-only"},
                urlopen_fn=lambda req, timeout=30: http_calls.append(req.full_url),
            )
        self.assertEqual(no_url_err.exception.code, "client_missing")
        self.assertEqual(http_calls, [])

    def test_gitlab_rest_security_https_url_hygiene_redirect_and_token_scrub(self) -> None:
        """HTTPS enforcement, URL hygiene, redirect refusal, token scrubbing, and LOOME_HOME secrets lookup."""
        # 1. URL hygiene & HTTPS enforcement in _normalize_api_base.
        self.assertIsNone(gitlab_sender._normalize_api_base("http://gitlab.example.com"))
        self.assertIsNone(gitlab_sender._normalize_api_base("http://gitlab.example.com/api/v4"))
        self.assertEqual(
            gitlab_sender._normalize_api_base("https://gitlab.example.com"),
            "https://gitlab.example.com/api/v4",
        )
        self.assertEqual(
            gitlab_sender._normalize_api_base("http://127.0.0.1:8080"),
            "http://127.0.0.1:8080/api/v4",
        )
        self.assertEqual(
            gitlab_sender._normalize_api_base("http://localhost:8080"),
            "http://localhost:8080/api/v4",
        )
        self.assertEqual(
            gitlab_sender._normalize_api_base("http://[::1]:8080"),
            "http://[::1]:8080/api/v4",
        )
        for bad_url in (
            "https://user:pass@gitlab.example.com",
            "https://user@gitlab.example.com",
            "https://gitlab.example.com?foo=bar",
            "https://gitlab.example.com#frag",
            "https://gitlab.example.com;params=1",
            "https://gitlab.example.com/api/v4?token=1",
            "ftp://gitlab.example.com",
        ):
            self.assertIsNone(gitlab_sender._normalize_api_base(bad_url), f"expected rejection for {bad_url!r}")
            self.assertIsNone(
                gitlab_sender.resolve_rest_config(env={"GITLAB_TOKEN": "tok", "GITLAB_URL": bad_url}),
                f"expected resolve_rest_config None for {bad_url!r}",
            )

        # 2. HTTP 302 redirect MUST be refused (never follow redirect or forward PRIVATE-TOKEN)
        #    and HTTP 500 echoing the token MUST scrub it to [REDACTED].
        redirect_target_hits: list[dict] = []
        secret_token = "glpat-super-secret-token-98765"

        class SecurityTestHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_POST(self):
                if self.path.startswith("/leaked"):
                    redirect_target_hits.append({"path": self.path, "token": self.headers.get("PRIVATE-TOKEN")})
                    self.send_response(200)
                    self.end_headers()
                    return
                if "/issues/302/" in self.path:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leaked")
                    self.end_headers()
                    return
                if "/issues/500/" in self.path:
                    body = f"upstream failure for token={secret_token} while saving note".encode("utf-8")
                    self.send_response(500)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), SecurityTestHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        client = gitlab_sender.GitLabRestClient(f"http://127.0.0.1:{server.server_port}", secret_token)

        with self.assertRaises(handoff_drafts.HandoffError) as redir_err:
            client.create_issue_note(project_id="group/proj", issue_iid="302", body="hello")
        self.assertEqual(redir_err.exception.code, "send_failed")
        self.assertIn("redirect refused", str(redir_err.exception).lower())
        self.assertEqual(redirect_target_hits, [])

        with self.assertRaises(handoff_drafts.HandoffError) as err500:
            client.create_issue_note(project_id="group/proj", issue_iid="500", body="hello")
        self.assertEqual(err500.exception.code, "send_failed")
        self.assertNotIn(secret_token, str(err500.exception))
        self.assertIn("[REDACTED]", str(err500.exception))

        # Also verify loopback HTTP ignores HTTP_PROXY / ALL_PROXY via ProxyHandler({}).
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["ALL_PROXY"] = "http://127.0.0.1:1"
        try:
            with self.assertRaises(handoff_drafts.HandoffError) as proxy_err:
                client.create_issue_note(project_id="group/proj", issue_iid="500", body="hello")
            self.assertIn("HTTP 500", str(proxy_err.exception))
            self.assertIn("[REDACTED]", str(proxy_err.exception))
            self.assertNotIn(secret_token, str(proxy_err.exception))
        finally:
            os.environ.pop("HTTP_PROXY", None)
            os.environ.pop("ALL_PROXY", None)

        # 3. _default_secrets_lookup honors LOOME_HOME (reads LOOME_HOME/config/loome.json resolvers).
        custom_loome_home = self.root / "custom-loome-home"
        (custom_loome_home / "config").mkdir(parents=True)
        secrets_file = custom_loome_home / "secrets.env"
        secrets_file.write_text(
            "GITLAB_TOKEN=from-loome-home-token\nGITLAB_URL=https://git.custom.example\n",
            encoding="utf-8",
        )
        os.chmod(secrets_file, 0o600)
        (custom_loome_home / "config" / "loome.json").write_text(
            json.dumps({"secrets": {"resolvers": [{"dotenv": str(secrets_file)}, "env"]}}),
            encoding="utf-8",
        )
        os.environ["LOOME_HOME"] = str(custom_loome_home)
        self.assertEqual(
            gitlab_sender.resolve_rest_config(),
            ("https://git.custom.example/api/v4", "from-loome-home-token"),
        )

    def test_delivery_config_mode_draft_opt_out_on_intake_add_complete_and_backfill(self) -> None:
        """delivery.callbacks.adapters.gitlab.mode='draft' creates draft-only on intake add + complete & blocks auto-flush."""
        http_hits: list[str] = []

        class SpyHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_POST(self):
                http_hits.append(f"POST {self.path}")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id": 1}')

            def do_PUT(self):
                http_hits.append(f"PUT {self.path}")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"iid": 1}')

        server = ThreadingHTTPServer(("127.0.0.1", 0), SpyHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        live_env = {
            "GITLAB_TOKEN": "live-token-opt-out-test",
            "GITLAB_API_URL": f"http://127.0.0.1:{server.server_port}",
        }

        # Configure delivery.callbacks.adapters.gitlab.mode = "draft".
        self.cfg_path.write_text(json.dumps({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "callbacks": {
                    "adapters": {
                        "gitlab": {"mode": "draft"},
                    },
                },
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {
                        "adapters": ["gitlab"],
                        "repos": ["demo-org/prd-docs"],
                    },
                },
            },
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        added = self.ok(
            "work-item", "add",
            "--source", "gitlab",
            "--ref", "demo-org/prd-docs#250",
            "--title", "Opted-out draft-only GitLab issue",
            "--type", "chore",
            "--priority", "P1",
            extra_env=live_env,
        )
        shown = self.ok("work-item", "show", added["id"], extra_env=live_env)
        self.assertEqual(shown["callbacks"][0]["mode"], "draft")

        self.ok("work-item", "decide", added["id"], "--decision", "accept", "--by", "alice", "--priority", "P1", extra_env=live_env)
        done = self.ok("work-item", "complete", added["id"], "--by", "alice", "--result", "Done with opt-out.", extra_env=live_env)
        gl_cb = next(c for c in done["callbacks"] if c.get("adapter") == "gitlab")
        self.assertEqual(gl_cb["status"], "drafted")
        self.assertEqual(gl_cb["mode"], "draft")
        self.assertEqual(http_hits, [])
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        # Also verify a pre-existing deferred pending draft with metadata.mode='auto' is NOT auto-flushed
        # by backfill --apply when delivery.callbacks.adapters.gitlab.mode='draft'!
        db = data_mod.Data(str(self.db_path))
        deferred_rec = db.add("work_item", {
            "title": "Previously deferred auto item",
            "project": "demo",
            "source": "gitlab",
            "ref": "demo-org/prd-docs#251",
            "type": "chore",
            "status": "done",
            "visibility": "shared",
            "result": "Completed before opt-out.",
            "repos": [],
            "links": [],
            "history": [],
        })["record"]
        handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab",
            target_kind="issue",
            target="demo-org/prd-docs#251",
            body="Deferred completion comment",
            trust_zone="internal_git",
            metadata={"mode": "auto", "target_meta": {"project": "demo-org/prd-docs", "iid": 251}},
            work_item_id=deferred_rec["id"],
            callback_id="cb-gitlab-completion",
            event_name="work_item.done",
            channel_origin={"adapter": "gitlab", "conversation_type": "issue", "conversation_id": "demo-org/prd-docs#251"},
            handoff_cfg={"allow_origin_targets": True, "allowed_targets": {"adapters": ["gitlab"], "repos": ["demo-org/prd-docs"]}},
        )

        res = self.ok("callbacks", "backfill", "--apply", extra_env=live_env)
        self.assertEqual(res["delivered_count"], 0)
        self.assertEqual(http_hits, [])
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

    def test_gitlab_handler_normalizes_home_paths_for_g1_scan(self) -> None:
        """[WI-923767c3] Local /Users/... and /home/... paths in summaries/logs normalize to ~ without hiding secrets."""
        payload = {
            "event": "work_item.done",
            "item": {"label": "WI-235", "title": "Fix build", "ref": "demo-org/prd-docs#235"},
            "summary": "Verified in /Users/alice/workspace/repo/src/index.ts",
            "verification": ["Log from /home/bob/project/test.log: PASS"],
            "context": {"evidence": "Checked /Users/alice/.loome/local/run.out"},
            "links": {},
        }
        draft_data = gitlab_handler.prepare_completion(payload)
        self.assertIsNotNone(draft_data)
        body = draft_data["body"]
        self.assertNotIn("/Users/alice", body)
        self.assertNotIn("/home/bob", body)
        self.assertIn("~/workspace/repo/src/index.ts", body)
        scan = handoff_drafts.scan_trust_zone(body, draft_data["trust_zone"])
        self.assertTrue(scan["clean"], scan)

        # Real secrets are NOT redacted by _normalize_home_paths and remain blocked by G1.
        secret_payload = {
            "event": "work_item.done",
            "item": {"label": "WI-236", "title": "Leak test", "ref": "demo-org/prd-docs#236"},
            "summary": "token=ghp_123456789012345678901234567890123456",
            "verification": [],
            "context": {},
            "links": {},
        }
        sec_draft = gitlab_handler.prepare_completion(secret_payload)
        sec_scan = handoff_drafts.scan_trust_zone(sec_draft["body"], sec_draft["trust_zone"])
        self.assertFalse(sec_scan["clean"])


if __name__ == "__main__":
    unittest.main()
