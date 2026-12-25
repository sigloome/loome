"""Integration & security tests for IT-0e205495 (D-99f2f3b0): all-source callbacks, dual modes, archive, and relay.

Covers:
- [IT-0e205495.AC1]: All sources (external trackers, non-owner chat/bot whole-task completion only,
  owner manual & owner bot/chat archive fallback) emit proper completion callbacks & archive entries.
- [IT-0e205495.AC2]: Dual delivery modes (`draft` vs `auto`) configurable globally & per-source/adapter,
  with G1, G2, and G4 invariants strictly preserved in `auto` mode.
- [IT-0e205495.AC3]: Cross-environment callback relay queue (`enqueue` / `list` / `ack`), G4 receipt
  sync into `handoff/sent.jsonl`, and conflict-free union sync across two fake homes via private env repo.
- [IT-0e205495.AC4]: `delivery.py archive list`, `callbacks outbox`, `status --view dashboard`,
  workbench HTTP SPA & mermaid renderer «交付归档» views.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import callbacks as callbacks_mod  # noqa: E402
import config as cfg_mod  # noqa: E402
import dashboard  # noqa: E402
import data as data_mod  # noqa: E402
import landscape  # noqa: E402
import workbench_server  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import relay as callback_relay  # noqa: E402
from test_sync import SyncTestCase  # noqa: E402


def _load_module(rel: str, name: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mermaid_renderer = _load_module("adapters/mermaid/workbench/renderer.py", "loome_test_mermaid_renderer")


class CallbacksArchiveRelayTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="loome-cb-archive-")
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        home_patch = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        self._env_patch = mock.patch.dict(
            os.environ,
            {"HOME": str(self.home), "LOOME_HOME": str(self.home / ".loome")},
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.db_path = self.root / "loome.db"
        self.cfg_path = self.root / "project.json"
        self.workdir = self.root / "requirements"
        self.workdir.mkdir()
        self.write_config({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "roles": {"owner": "alice"},
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {
                        "adapters": ["dingtalk", "gitlab", "tapd", "im"],
                        "groups": ["cid-allowed"],
                        "users": ["u-alice", "u-bob"],
                        "repos": ["group/proj"],
                        "trackers": ["54321"],
                    },
                    "public_oss_blocklist": ["acme-private-repo"],
                },
            },
        })

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_config(self, obj: dict) -> None:
        self.cfg_path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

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


class TestAC1AllSourceCompletionAndArchive(CallbacksArchiveRelayTestBase):
    """[IT-0e205495.AC1] All-source callbacks, whole-task timing for chat/bot, and owner archive."""

    def test_core_modules_remain_tool_agnostic(self) -> None:
        core_files = [
            REPO / "core" / "handoff" / "relay.py",
            REPO / "core" / "delivery-workflow" / "callbacks.py",
            REPO / "core" / "delivery-workflow" / "dashboard.py",
            REPO / "core" / "delivery-workflow" / "landscape.py",
            REPO / "core" / "delivery-workflow" / "workbench_server.py",
            REPO / "core" / "handoff" / "drafts.py",
            REPO / "install" / "loome_install" / "sync.py",
        ]
        forbidden = re.compile(r"\b(dingtalk|gitlab|ext-suite|tapd|dws|glab)\b", re.I)
        for path in core_files:
            hits = forbidden.findall(path.read_text(encoding="utf-8"))
            self.assertEqual(hits, [], f"{path.relative_to(REPO)} must not name specific tools: {hits}")

    def test_non_owner_bot_replies_only_on_whole_task_completion_unless_overridden(self) -> None:
        origin = json.dumps({
            "adapter": "dingtalk",
            "conversation_type": "group",
            "conversation_id": "cid-allowed",
            "actor_slug": "bob",
            "display_name": "Bob",
        })
        item = self.ok(
            "work-item", "add",
            "--source", "bot", "--ref", "msg:bot-1",
            "--title", "Fix login layout", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("work-item", "start", item["id"], "--key", "login-layout", "--by", "alice")
        wi_id = started["work_item"]["id"]

        # Mid-flight milestones (mr_ready, test_deployed) must NOT trigger cb-builtin-origin-notify by default.
        mr_res = self.ok("callbacks", "emit", "--event", "work_item.mr_ready", "--parent", wi_id)
        self.assertEqual([e for e in mr_res["fired"] if e["kind"] == "notify"], [])
        td_res = self.ok("callbacks", "emit", "--event", "work_item.test_deployed", "--parent", wi_id)
        self.assertEqual([e for e in td_res["fired"] if e["kind"] == "notify"], [])
        self.assertEqual(self.ok("handoff", "list"), [])
        self.assertEqual(self.ok("archive", "list"), [])

        # Whole-task completion (`work_item.released`) fires BOTH origin notify AND owner archive.
        rel_ctx = json.dumps({
            "summary": "Aligned login button across breakpoints",
            "verification": ["python3 -m unittest test_login -> 5 passed"],
            "mr_url": "https://git.example.com/group/proj/-/merge_requests/12",
            "branch": "feat/login-layout",
            "sha": "0123456789abcdef0123456789abcdef01234567",
        })
        rel_res = self.ok("callbacks", "emit", "--event", "work_item.released", "--parent", wi_id, "--context", rel_ctx)
        kinds = {e["kind"] for e in rel_res["fired"]}
        self.assertIn("notify", kinds)
        self.assertIn("archive", kinds)
        self.assertEqual(len(self.ok("handoff", "list", "--status", "pending")), 1)

        arch = self.ok("archive", "list")
        self.assertEqual(len(arch), 1)
        self.assertEqual(arch[0]["work_item_id"], item["id"])
        self.assertEqual(arch[0]["event"], "work_item.released")
        self.assertEqual(arch[0]["links"]["mr_urls"], ["https://git.example.com/group/proj/-/merge_requests/12"])
        notify_cb = next(c for c in arch[0]["callbacks"] if c["kind"] == "notify")
        self.assertEqual(notify_cb["status"], "pending")

        # Explicit project override CAN re-enable `work_item.test_deployed` on cb-builtin-origin-notify.
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["delivery"]["callbacks"] = {"origin_notify_events": ["work_item.done", "work_item.test_deployed", "work_item.released"]}
        self.write_config(cfg)
        item2 = self.ok(
            "work-item", "add", "--source", "chat", "--ref", "msg:chat-2",
            "--title", "Mid-flight override test", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", item2["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        st2 = self.ok("work-item", "start", item2["id"], "--key", "override-test", "--by", "alice")
        td2 = self.ok("callbacks", "emit", "--event", "work_item.test_deployed", "--parent", st2["work_item"]["id"])
        self.assertEqual(len([e for e in td2["fired"] if e["kind"] == "notify"]), 1)

    def test_owner_manual_and_owner_bot_items_write_archive_without_external_notify(self) -> None:
        # 1. Owner manual item -> archive only, no handoff drafts or relay items.
        m_item = self.ok(
            "work-item", "add", "--source", "manual", "--ref", "man:1",
            "--title", "Clean up stale feature flags", "--requester", "alice", "--type", "chore",
        )
        self.ok("work-item", "decide", m_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        m_done = self.ok("work-item", "complete", m_item["id"], "--by", "alice", "--result", "Removed 3 old flags")
        self.assertEqual([c for c in m_done["callbacks"] if c["kind"] == "notify"], [])
        arch_cbs = [c for c in m_done["callbacks"] if c["kind"] == "archive"]
        self.assertEqual(len(arch_cbs), 1)

        # 2. Owner's own bot/chat item (channel_origin present, requester == owner) -> archive only!
        owner_origin = json.dumps({
            "adapter": "dingtalk",
            "conversation_type": "direct",
            "conversation_id": "dm-alice",
            "actor_id": "u-alice",
            "actor_slug": "alice",
            "display_name": "Alice",
        })
        b_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "run:owner-1",
            "--title", "Owner bot chore", "--requester", "alice",
            "--type", "chore", "--channel-origin", owner_origin,
        )
        self.ok("work-item", "decide", b_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        b_done = self.ok("work-item", "complete", b_item["id"], "--by", "alice", "--result", "Done via bot")
        self.assertEqual([c for c in b_done["callbacks"] if c["kind"] == "notify"], [])
        self.assertEqual(len([c for c in b_done["callbacks"] if c["kind"] == "archive"]), 1)

        # Verify no drafts/relays created, and archive.jsonl has 0700/0600 permissions.
        self.assertEqual(self.ok("handoff", "list"), [])
        self.assertEqual(self.ok("callbacks", "relay", "list", "--status", "all"), [])
        cdir = callbacks_mod.callbacks_dir(self.state_root)
        afile = callbacks_mod.archive_path(self.state_root)
        self.assertEqual(stat.S_IMODE(cdir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(afile.stat().st_mode), 0o600)

        arch = self.ok("archive", "list")
        self.assertEqual(len(arch), 2)
        self.assertEqual({a["work_item_id"] for a in arch}, {m_item["id"], b_item["id"]})


class TestAC2DualModesAndInvariants(CallbacksArchiveRelayTestBase):
    """[IT-0e205495.AC2] Dual delivery modes (`draft` vs `auto`) with G1/G2/G4 invariants preserved."""

    def test_auto_mode_by_source_enqueues_relay_and_enforces_g1_g2_g4(self) -> None:
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["delivery"]["callbacks"] = {
            "mode": "draft",
            "mode_by_source": {"bot": "auto", "gitlab": "auto"},
        }
        self.write_config(cfg)

        # 1. Clean non-owner bot item in auto mode -> directly enqueues G1/G2-checked relay item.
        origin = json.dumps({
            "adapter": "dingtalk",
            "conversation_type": "group",
            "conversation_id": "cid-allowed",
            "actor_slug": "bob",
            "display_name": "Bob",
        })
        clean_bot = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:auto-1",
            "--title", "Fix pagination", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", clean_bot["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_bot = self.ok("work-item", "complete", clean_bot["id"], "--by", "alice", "--result", "Fixed page offset")
        notify_bot = next(c for c in done_bot["callbacks"] if c["kind"] == "notify")
        self.assertEqual(notify_bot["mode"], "auto")
        self.assertEqual(notify_bot["status"], "queued")
        self.assertTrue(notify_bot["relay_id"].startswith("cr-"))

        pending_relays = self.ok("callbacks", "relay", "list", "--adapter", "dingtalk")
        self.assertEqual(len(pending_relays), 1)
        rel = pending_relays[0]
        self.assertEqual(rel["mode"], "auto")
        self.assertEqual(rel["confirmed_by"], "policy:auto")
        self.assertEqual(rel["status"], "pending")
        self.assertEqual(rel["mentions"], ["Bob"])
        self.assertTrue(rel["payload_sha256"])

        # G4 idempotency: re-emitting `work_item.done` never creates a second relay item.
        re_emit = self.ok("callbacks", "emit", "--event", "work_item.done", "--work-item", clean_bot["id"])
        self.assertEqual(re_emit["fired"], [])
        self.assertEqual(len(self.ok("callbacks", "relay", "list", "--status", "all")), 1)

        # 2. GitLab tracker source respects `mode_by_source: {"gitlab": "auto"}` and
        #    cleanly defers to pending draft (`no_live_client`, D-272ef601) unless opted into relay.
        gl_item = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#44",
            "--title", "Tracker auto mode", "--requester", "bob", "--type", "chore",
        )
        self.ok("work-item", "decide", gl_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_gl = self.ok("work-item", "complete", gl_item["id"], "--by", "alice", "--result", "Closed issue cleanly")
        notify_gl = next(c for c in done_gl["callbacks"] if c["kind"] == "notify")
        self.assertEqual(notify_gl["adapter"], "gitlab")
        self.assertEqual(notify_gl["mode"], "auto")
        self.assertEqual(notify_gl["status"], "drafted")
        self.assertEqual(notify_gl["auto_deliver_deferred"], "no_live_client")

        # When `handoff.relay_adapters` opts `gitlab` into relay, no-live-client auto mode queues to relay.
        cfg_relay_gl = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_relay_gl["delivery"]["handoff"]["relay_adapters"] = ["gitlab"]
        self.write_config(cfg_relay_gl)
        gl_relay_item = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#45",
            "--title", "Tracker auto relay mode", "--requester", "bob", "--type", "chore",
        )
        self.ok("work-item", "decide", gl_relay_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_gl_relay = self.ok(
            "work-item", "complete", gl_relay_item["id"], "--by", "alice", "--result", "Relayed issue update",
        )
        notify_gl_relay = next(c for c in done_gl_relay["callbacks"] if c["kind"] == "notify")
        self.assertEqual(notify_gl_relay["adapter"], "gitlab")
        self.assertEqual(notify_gl_relay["mode"], "auto")
        self.assertEqual(notify_gl_relay["status"], "queued")
        self.assertTrue(notify_gl_relay["relay_id"].startswith("cr-"))
        self.write_config(cfg)

        # 3. TAPD tracker stays in `draft` mode (since mode="draft" and tapd not in mode_by_source).
        tp_item = self.ok(
            "work-item", "add", "--source", "tapd", "--ref", "54321:task:9901",
            "--title", "Tracker draft mode", "--requester", "bob", "--type", "chore",
        )
        self.ok("work-item", "decide", tp_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")
        done_tp = self.ok("work-item", "complete", tp_item["id"], "--by", "alice", "--result", "Finished task")
        notify_tp = next(c for c in done_tp["callbacks"] if c["kind"] == "notify")
        self.assertEqual(notify_tp["adapter"], "tapd")
        self.assertEqual(notify_tp["mode"], "draft")
        self.assertEqual(notify_tp["status"], "drafted")
        self.assertNotIn("auto_deliver_deferred", notify_tp)

        # 4. G1 violation in auto mode MUST block (never enqueue to relay!).
        sec_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:g1-leak",
            "--title", "Secret leak test", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", sec_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        sec_done = self.ok(
            "work-item", "complete", sec_item["id"], "--by", "alice",
            "--result", "Fixed using token ghp_123456789012345678901234567890123456",
        )
        sec_notify = next(c for c in sec_done["callbacks"] if c["kind"] == "notify")
        self.assertEqual(sec_notify["status"], "blocked")
        self.assertEqual(sec_notify["blocked_by"], "g1")
        self.assertEqual(self.ok("callbacks", "relay", "list", "--work-item-id", sec_item["id"], "--status", "all"), [])

        # 5. G2 violation in auto mode (unallowlisted target + allow_origin_targets=False) MUST block!
        cfg["delivery"]["handoff"]["allow_origin_targets"] = False
        self.write_config(cfg)
        stranger_origin = json.dumps({
            "adapter": "dingtalk",
            "conversation_type": "group",
            "conversation_id": "cid-stranger",
            "actor_slug": "bob",
        })
        g2_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:g2-bad",
            "--title", "Unallowlisted target test", "--requester", "bob",
            "--type", "chore", "--channel-origin", stranger_origin,
        )
        self.ok("work-item", "decide", g2_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        g2_done = self.ok("work-item", "complete", g2_item["id"], "--by", "alice", "--result", "Done")
        g2_notify = next(c for c in g2_done["callbacks"] if c["kind"] == "notify")
        self.assertEqual(g2_notify["status"], "blocked")
        self.assertEqual(g2_notify["blocked_by"], "g2")
        self.assertEqual(self.ok("callbacks", "relay", "list", "--work-item-id", g2_item["id"], "--status", "all"), [])

    def test_confirmed_draft_can_route_to_relay_with_g3_check(self) -> None:
        origin = json.dumps({
            "adapter": "dingtalk",
            "conversation_type": "group",
            "conversation_id": "cid-allowed",
            "actor_slug": "bob",
        })
        item = self.ok(
            "work-item", "add", "--source", "chat", "--ref", "chat:draft-relay",
            "--title", "Draft to relay", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        self.ok("work-item", "complete", item["id"], "--by", "alice", "--result", "Fixed draft flow")

        draft = self.ok("handoff", "list", "--status", "pending", "--work-item-id", item["id"])[0]
        # Missing --confirm fails G3 even with --relay.
        rc, err_env, _ = self.run_cli("handoff", "send", draft["id"], "--sha256", draft["payload_sha256"], "--relay")
        self.assertNotEqual(rc, 0)
        self.assertEqual(err_env["error"]["code"], "confirm_required")

        # Valid G3 confirmation with --relay enqueues into relay queue and marks draft `queued`.
        queued = self.ok(
            "handoff", "send", draft["id"],
            "--confirm", "--sha256", draft["payload_sha256"], "--relay", "--by", "alice",
        )
        self.assertTrue(queued["queued"])
        self.assertEqual(self.ok("handoff", "show", draft["id"])["status"], "queued")
        relays = self.ok("callbacks", "relay", "list", "--work-item-id", item["id"])
        self.assertEqual(len(relays), 1)
        self.assertEqual(relays[0]["mode"], "draft")
        self.assertEqual(relays[0]["confirmed_by"], "alice")

    def test_relay_enqueue_cli_enforces_mode_policy_and_g3_confirm(self) -> None:
        # Project default mode is "draft": --mode auto MUST fail closed.
        rc, err_auto, _ = self.run_cli(
            "callbacks", "relay", "enqueue",
            "--adapter", "dingtalk", "--target-kind", "group", "--target", "cid-allowed",
            "--body", "Bypass attempt", "--mode", "auto",
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(err_auto["error"]["code"], "mode_not_allowed")

        # --mode draft MUST fail closed, directing callers to `handoff send --relay`; removed flags are rejected.
        rc, err_unconf, _ = self.run_cli(
            "callbacks", "relay", "enqueue",
            "--adapter", "dingtalk", "--target-kind", "group", "--target", "cid-allowed",
            "--body", "Unconfirmed draft", "--mode", "draft",
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(err_unconf["error"]["code"], "confirm_required")
        self.assertIn("handoff send", err_unconf["error"]["message"])
        self.assertIn("--sha256", err_unconf["error"]["message"])

        rc_dead, err_dead, stderr_dead = self.run_cli(
            "callbacks", "relay", "enqueue",
            "--adapter", "dingtalk", "--target-kind", "group", "--target", "cid-allowed",
            "--body", "Removed flag test", "--confirm",
        )
        self.assertNotEqual(rc_dead, 0)
        self.assertIn("--confirm", f"{err_dead} {stderr_dead}")

        # Spoofed group conversation_id with matching actor_id MUST NOT match stored group origin.
        stored_grp = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group",
            "conversation_id": "cid-allowed", "actor_id": "u-bob", "actor_slug": "bob",
        })
        grp_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:spoof-grp",
            "--title", "Group spoof guard", "--requester", "bob",
            "--type", "chore", "--channel-origin", stored_grp,
        )
        spoof_grp = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group",
            "conversation_id": "cid-evil-group", "actor_id": "u-bob", "actor_slug": "bob",
        })
        spoofed_draft = self.ok(
            "handoff", "draft", "--adapter", "dingtalk", "--target-kind", "group", "--target", "cid-allowed",
            "--body", "Draft check", "--work-item-id", grp_item["id"], "--channel-origin", spoof_grp,
        )
        self.assertIsNone(spoofed_draft.get("channel_origin"))

        # When policy resolves to auto (via mode_by_adapter), --mode auto succeeds.
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["delivery"]["callbacks"] = {"mode_by_adapter": {"dingtalk": "auto"}}
        self.write_config(cfg)
        ok_auto = self.ok(
            "callbacks", "relay", "enqueue",
            "--adapter", "dingtalk", "--target-kind", "group", "--target", "cid-allowed",
            "--body", "Allowed auto relay", "--mode", "auto",
        )
        self.assertEqual(ok_auto["status"], "pending")
        self.assertEqual(ok_auto["mode"], "auto")

        # --mode auto with --trust-zone public_oss MUST fail closed (D-272ef601 invariant).
        rc, err_pub, _ = self.run_cli(
            "callbacks", "relay", "enqueue",
            "--adapter", "dingtalk", "--target-kind", "group", "--target", "cid-allowed",
            "--body", "Public OSS auto relay attempt", "--mode", "auto", "--trust-zone", "public_oss",
        )
        self.assertNotEqual(rc, 0)
        self.assertEqual(err_pub["error"]["code"], "trust_zone_violation")

        # Verified-origin issue relay with allow_origin_targets=True and empty allowed_targets
        # MUST pass G2 when trust_zone != public_oss (requires trust_zone passed to check_allowlist).
        cfg_issue = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_issue["delivery"]["handoff"] = {
            "allow_origin_targets": True,
            "allowed_targets": {},
            "relay_adapters": ["gitlab"],
        }
        cfg_issue["delivery"]["callbacks"] = {"mode_by_adapter": {"gitlab": "auto"}}
        self.write_config(cfg_issue)
        gl_origin_item = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#77",
            "--title", "Verified issue relay", "--requester", "bob", "--type", "chore",
        )
        self.ok("work-item", "decide", gl_origin_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_origin = self.ok("work-item", "complete", gl_origin_item["id"], "--by", "alice", "--result", "Verified issue fix")
        notify_origin = next(c for c in done_origin["callbacks"] if c["kind"] == "notify")
        self.assertEqual(notify_origin["status"], "queued")
        self.assertEqual(notify_origin["target"], "group/proj#77")
        gl_relays = self.ok("callbacks", "relay", "list", "--work-item-id", gl_origin_item["id"])
        self.assertEqual(len(gl_relays), 1)
        self.assertEqual(gl_relays[0]["mode"], "auto")
        self.assertEqual(gl_relays[0]["confirmed_by"], "policy:auto")

        # Direct callback_relay.enqueue also allows verified issue origin when trust_zone != public_oss.
        direct_issue = callback_relay.enqueue(
            self.state_root,
            adapter="gitlab",
            target_kind="issue",
            target="group/proj#79",
            body="Direct verified issue relay",
            trust_zone="internal_git",
            channel_origin={"adapter": "gitlab", "conversation_type": "issue", "conversation_id": "group/proj#79"},
            handoff_cfg={"allow_origin_targets": True, "allowed_targets": {}},
        )
        self.assertEqual(direct_issue["status"], "pending")
        self.assertEqual(direct_issue["target"], "group/proj#79")

    def test_relay_fallback_dry_run_and_cross_host_archive_draft_id_enrichment(self) -> None:
        # relay_fallback=True reports relay preview cleanly on --dry-run when adapter_missing.
        hcfg = {
            "relay_fallback": True,
            "allowed_targets": {"adapters": ["im"], "groups": ["cid-allowed"]},
        }
        dr = handoff_drafts.create_draft(
            self.state_root,
            adapter="im", target_kind="group", target="cid-allowed",
            body="Dry-run relay preview", handoff_cfg=hcfg,
        )
        dry = handoff_drafts.send_draft(
            self.state_root, dr["id"], dry_run=True, handoff_cfg=hcfg,
        )
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["relay"])
        self.assertTrue(dry["preview"]["relay"])

        # Cross-host archive enrichment by draft_id even when local handoff/drafts/<id>.json is absent:
        # create a draft-originated relay & archive entry without writing local drafts/<id>.json.
        rel_item = callback_relay.enqueue(
            self.state_root,
            adapter="im", target_kind="group", target="cid-allowed",
            body="Draft relay on remote host", draft_id="hd-remote-only",
            work_item_id="wi-remote", mode="draft", confirmed_by="alice",
            idempotency_key="remote:draft:1", handoff_cfg=hcfg,
        )
        callbacks_mod._append_archive_entry(self.state_root, {
            "archive_id": "ar-remote1",
            "idempotency_key": "work_item.done:wi-remote:cb-builtin-owner-archive",
            "at": "2026-12-22T08:00:00Z",
            "event": "work_item.done",
            "callback_id": "cb-builtin-owner-archive",
            "work_item_id": "wi-remote",
            "title": "Remote draft item",
            "source": "chat",
            "summary": "Done",
            "callbacks": [{"callback_id": "cb-builtin-origin-notify", "kind": "notify", "adapter": "im", "status": "drafted", "draft_id": "hd-remote-only"}],
        })
        callback_relay.ack_relay(self.state_root, rel_item["relay_id"], status="sent", by="bot-harness", external_ref="msg-99")
        arch = callbacks_mod.list_archive(self.state_root, work_item_id="wi-remote")
        self.assertEqual(len(arch), 1)
        self.assertEqual(arch[0]["callbacks"][0]["status"], "sent")
        self.assertEqual(arch[0]["callbacks"][0]["relay_id"], rel_item["relay_id"])
        self.assertEqual(arch[0]["callbacks"][0]["external_ref"], "msg-99")


class TestAC3CrossEnvRelayAndSync(SyncTestCase):
    """[IT-0e205495.AC3] Cross-env relay queue + two-machine sync via private env repo."""

    def _delivery(self, env: dict, cwd: Path, cfg_path: Path, db_path: Path, *args: str) -> dict:
        script = Path(env["HOME"]) / ".loome" / "core" / "delivery-workflow" / "delivery.py"
        p = subprocess.run(
            [sys.executable, "-B", str(script), "--config", str(cfg_path), "--db", str(db_path), *args],
            cwd=str(cwd), capture_output=True, text=True, env=env,
        )
        self.assertEqual(p.returncode, 0, f"delivery {args} failed: {p.stdout} {p.stderr}")
        out = json.loads(p.stdout)
        self.assertTrue(out.get("ok"), out)
        return out["data"]

    def test_cross_env_relay_sync_ack_and_concurrent_merge(self) -> None:
        self.first_machine()

        # Configure Machine A (local) project config with valid rules + auto mode for bot + allow_origin_targets.
        rules_path = self.target / "project" / "delivery" / "intake-rules.json"
        rules_path.parent.mkdir(parents=True, exist_ok=True)
        rules_path.write_text(json.dumps({
            "schema_version": 1,
            "owner": "alice",
            "default_priority": "P2",
            "rules": [],
        }, indent=2) + "\n", encoding="utf-8")
        proj_cfg_a = self.target / ".loome" / "config" / "project.json"
        cfg_data = json.loads(proj_cfg_a.read_text(encoding="utf-8"))
        cfg_data.setdefault("paths", {})["intake_rules"] = "project/delivery/intake-rules.json"
        cfg_data["delivery"] = {
            **cfg_data.get("delivery", {}),
            "roles": {"owner": "alice"},
            "callbacks": {"mode_by_source": {"bot": "auto"}},
            "handoff": {
                "allow_origin_targets": True,
                "allowed_targets": {"adapters": ["dingtalk"], "groups": ["cid-grp-sync"]},
            },
        }
        proj_cfg_a.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
        self.g(self.target, "add", "project/delivery/intake-rules.json", ".loome/config/project.json")
        self.g(self.target, "commit", "-qm", "enable auto bot callbacks")
        self.g(self.target, "push", "-q")

        db_a = self.home / ".loome" / "local" / "data" / "loome.db"
        origin = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-grp-sync",
            "actor_slug": "bob", "display_name": "Bob",
        })
        item = self._delivery(
            self.env, self.target, proj_cfg_a, db_a,
            "work-item", "add", "--no-sync",
            "--source", "bot", "--ref", "run:sync-1",
            "--title", "Sync relay across machines", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self._delivery(self.env, self.target, proj_cfg_a, db_a,
                       "work-item", "decide", item["id"], "--no-sync", "--decision", "accept", "--by", "alice", "--priority", "P1")
        self._delivery(self.env, self.target, proj_cfg_a, db_a,
                       "work-item", "complete", item["id"], "--no-sync", "--by", "alice", "--result", "Fixed cross-host bug")

        # Sync Machine A -> pushes archive.jsonl & relay_queue.jsonl strictly to env_repo (NOT project repo!).
        p_sync_a = self.ok(self.loome("sync", "--records-only"))
        self.assertTrue((self.env_repo / "callbacks" / "archive.jsonl").is_file())
        self.assertTrue((self.env_repo / "callbacks" / "relay_queue.jsonl").is_file())
        self.assertEqual(stat.S_IMODE((self.env_repo / "callbacks" / "relay_queue.jsonl").stat().st_mode), 0o600)
        self.assertFalse((self.target / "callbacks").exists())
        self.assertFalse((self.target / ".loome" / "callbacks").exists())

        # Machine B (`bot` env) initializes from project_remote + env_remote.
        home_b, env_b = self.home_env("home-bot")
        target_b = home_b / "code" / "project-repo"
        p_init = self.loome(
            "init", "--env", "bot", "--to", str(target_b),
            "--clone", str(self.project_remote), "--person", f"file://{self.env_remote}", "--yes",
            env=env_b,
        )
        self.assertIn(p_init.returncode, (0, 3), p_init.stdout + p_init.stderr)
        self.ok(self.loome("sync", "--records-only", "--pull-only", env=env_b))

        db_b = home_b / ".loome" / "local" / "data" / "loome.db"
        cfg_b = target_b / ".loome" / "config" / "project.json"
        pending_b = self._delivery(self.env | env_b, target_b, cfg_b, db_b,
                                   "callbacks", "relay", "list", "--adapter", "dingtalk")
        self.assertEqual(len(pending_b), 1)
        rid = pending_b[0]["relay_id"]

        # Failed ack records error without writing handoff/sent.jsonl.
        failed_ack = self._delivery(
            self.env | env_b, target_b, cfg_b, db_b,
            "callbacks", "relay", "ack", rid, "--status", "failed", "--by", "bot-harness", "--error", "timeout",
        )
        self.assertEqual(failed_ack["status"], "failed")
        self.assertFalse((home_b / ".loome" / "local" / "handoff" / "sent.jsonl").exists())

        # Successful ack writes G4 receipt to both relay_receipts.jsonl and handoff/sent.jsonl.
        sent_ack = self._delivery(
            self.env | env_b, target_b, cfg_b, db_b,
            "callbacks", "relay", "ack", rid, "--status", "sent", "--by", "bot-harness", "--external-ref", "pqk-42",
        )
        self.assertEqual(sent_ack["status"], "sent")
        self.assertFalse(sent_ack["already_sent"])
        self.assertEqual(sent_ack["gate_evidence"]["reporter_notified"]["status"], "passed")
        self.assertEqual(sent_ack["receipt"]["external_ref"], "pqk-42")

        # Idempotent re-ack does not duplicate receipt.
        re_ack = self._delivery(
            self.env | env_b, target_b, cfg_b, db_b,
            "callbacks", "relay", "ack", rid, "--status", "sent", "--by", "bot-harness", "--external-ref", "pqk-42",
        )
        self.assertTrue(re_ack["already_sent"])

        # Concurrent append on Machine A before pulling Machine B's ack & second item!
        item2 = self._delivery(
            self.env, self.target, proj_cfg_a, db_a,
            "work-item", "add", "--no-sync",
            "--source", "bot", "--ref", "run:sync-2",
            "--title", "Concurrent item", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self._delivery(self.env, self.target, proj_cfg_a, db_a,
                       "work-item", "decide", item2["id"], "--no-sync", "--decision", "accept", "--by", "alice", "--priority", "P1")
        self._delivery(self.env, self.target, proj_cfg_a, db_a,
                       "work-item", "complete", item2["id"], "--no-sync", "--by", "alice", "--result", "Second concurrent fix")

        # Machine B pushes its receipts first; Machine A syncs and merges cleanly!
        self.ok(self.loome("sync", "--records-only", env=env_b))
        self.ok(self.loome("sync", "--records-only"))

        # Machine A now sees rid as `sent`, second item as `pending`, G4 receipt in sent.jsonl, and live archive status!
        pending_a = self._delivery(self.env, self.target, proj_cfg_a, db_a, "callbacks", "relay", "list")
        self.assertEqual(len(pending_a), 1)
        self.assertEqual(pending_a[0]["work_item_id"], item2["id"])
        sent_a = self._delivery(self.env, self.target, proj_cfg_a, db_a, "callbacks", "relay", "list", "--status", "sent")
        self.assertEqual(len(sent_a), 1)
        self.assertEqual(sent_a[0]["relay_id"], rid)

        state_a = self.home / ".loome" / "local"
        self.assertIsNotNone(handoff_drafts.find_sent_receipt(state_a, sent_a[0]["idempotency_key"]))

        arch_a = self._delivery(self.env, self.target, proj_cfg_a, db_a, "archive", "list")
        self.assertEqual(len(arch_a), 2)
        first_arch = next(a for a in arch_a if a["work_item_id"] == item["id"])
        first_notify = next(c for c in first_arch["callbacks"] if c["kind"] == "notify")
        self.assertEqual(first_notify["status"], "sent")
        self.assertEqual(first_notify["external_ref"], "pqk-42")

        # Re-emitting on Machine A must NOT re-enqueue or re-send (G4 preserved across hosts!).
        re_emit_a = self._delivery(
            self.env, self.target, proj_cfg_a, db_a,
            "callbacks", "emit", "--event", "work_item.done", "--work-item", item["id"],
        )
        self.assertEqual(re_emit_a["fired"], [])

        # Polish checks: _merge_callback_conflict returns False when both :2: and :3: are absent;
        # restore._ignore_person_top_level ignores root callbacks/ but keeps nested skills/*/callbacks/.
        if str(REPO / "install") not in sys.path:
            sys.path.insert(0, str(REPO / "install"))
        from loome_install import restore as restore_mod, sync as sync_mod  # noqa: PLC0415

        self.assertFalse(sync_mod._merge_callback_conflict(self.env_repo, "callbacks/archive.jsonl"))
        ignore_fn = restore_mod._ignore_person_top_level(self.env_repo)
        self.assertIn("callbacks", ignore_fn(str(self.env_repo), ["callbacks", "skills"]))
        self.assertNotIn("callbacks", ignore_fn(str(self.env_repo / "skills" / "demo"), ["callbacks", "SKILL.md"]))


class TestAC4CliAndWorkbenchArchive(CallbacksArchiveRelayTestBase):
    """[IT-0e205495.AC4] CLI archive/outbox views and workbench dashboard/HTML/Mermaid rendering."""

    def test_archive_list_outbox_dashboard_spa_and_mermaid(self) -> None:
        origin = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-allowed",
            "actor_slug": "bob", "display_name": "Bob",
        })
        i1 = self.ok("work-item", "add", "--source", "manual", "--ref", "m-1", "--title", "Owner manual task", "--type", "chore")
        self.ok("work-item", "decide", i1["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        self.ok("work-item", "complete", i1["id"], "--by", "alice", "--result", "Manual task completed")

        i2 = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "b-2", "--title", "Bot requester task",
            "--requester", "bob", "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", i2["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        self.ok("work-item", "complete", i2["id"], "--by", "alice", "--result", "Bot task completed")

        # CLI `archive list` filters & `callbacks outbox`
        all_arch = self.ok("archive", "list")
        self.assertEqual(len(all_arch), 2)
        manual_only = self.ok("archive", "list", "--source", "manual", "--limit", "1")
        self.assertEqual(len(manual_only), 1)
        self.assertEqual(manual_only[0]["source"], "manual")
        outbox = self.ok("callbacks", "outbox")
        self.assertGreaterEqual(len(outbox), 3)

        # Landscape + Dashboard + Mermaid + Workbench HTML
        db = data_mod.Data(str(self.db_path))
        snap = landscape.snapshot(self.state_root, db=db, project="demo")
        self.assertEqual(len(snap["archive"]), 2)
        self.assertEqual(len(snap["callbacks_pending"]["drafts"]), 1)

        dash = dashboard.from_snapshot(snap, self.state_root, adapters_root=REPO / "adapters")
        self.assertEqual(dash["fleet"]["counts"]["archive"], 2)
        self.assertEqual(dash["fleet"]["counts"]["pending_callbacks"], 1)
        self.assertEqual(len(dash["archive"]), 2)

        md = mermaid_renderer.render(snap)
        self.assertIn("## 交付归档", md)
        self.assertIn("Owner manual task", md)
        self.assertIn("待处理回调：草稿 1 条", md)

        self.assertIn("交付归档", workbench_server.INDEX_HTML)
        self.assertIn("renderArchive", workbench_server.INDEX_HTML)
        self.assertIn("pendingArch", workbench_server.INDEX_HTML)
        self.assertIn("c.status === 'failed' || c.status === 'blocked'", workbench_server.INDEX_HTML)

    def test_security_review_regressions_modes_delivery_fallback_and_receipt_sync(self) -> None:
        # 1. resolve_callback_mode: unnamed cb never matches unnamed defaults; non-matching `when` never overrides.
        dcfg_unnamed = {
            "callbacks": {
                "mode": "draft",
                "defaults": [
                    {"mode": "auto"},  # missing id
                    {"id": "cb-x", "when": {"source": "bot"}, "mode": "auto"},
                ],
            },
        }
        item_manual = {"id": "IN-man", "source": "manual"}
        self.assertEqual(
            callbacks_mod.resolve_callback_mode({"mode": None}, item_manual, dcfg_unnamed),
            "draft",
        )
        self.assertEqual(
            callbacks_mod.resolve_callback_mode({"id": "cb-x", "mode": None}, item_manual, dcfg_unnamed),
            "draft",
        )
        self.assertEqual(
            callbacks_mod.resolve_callback_mode({"id": "cb-x", "mode": None}, {"id": "IN-bot", "source": "bot"}, dcfg_unnamed),
            "auto",
        )

        # 2. validate_callback: preserves valid `delivery` ("local" | "relay") and rejects invalid values.
        v_rel = callbacks_mod.validate_callback({
            "kind": "notify", "on": ["work_item.done"], "target": "origin", "delivery": "relay",
        })
        self.assertEqual(v_rel["delivery"], "relay")
        with self.assertRaises(callbacks_mod.CallbackError):
            callbacks_mod.validate_callback({
                "kind": "notify", "on": ["work_item.done"], "target": "origin", "delivery": "webhook",
            })

        # 2b. `delivery: "relay"` vs `delivery: "local"` honored on BOTH origin and adapter auto paths.
        cfg_before_2b = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_deliv = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_deliv["delivery"]["callbacks"] = {"mode": "auto"}
        cfg_deliv["delivery"]["handoff"]["relay_fallback"] = True
        self.write_config(cfg_deliv)
        conf_deliv = cfg_mod.Config(
            self.cfg_path, json.loads(self.cfg_path.read_text(encoding="utf-8")), self.root,
        )
        db = data_mod.Data(str(self.db_path))
        import work_items as work_items_mod  # noqa: PLC0415

        origin_raw = {
            "adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-allowed",
            "actor_slug": "bob", "display_name": "Bob",
        }
        sent_calls: list[dict] = []

        def _fake_sender(d, dry_run=False):
            sent_calls.append({"adapter": d["adapter"], "target": d["target"]})
            return {"external_ref": "ok-1"}

        # Origin + delivery="relay" MUST skip local auto_sender and enqueue to relay!
        o_relay = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:deliv-relay",
            "--title", "Origin relay forced", "--requester", "bob",
            "--type", "chore", "--channel-origin", json.dumps(origin_raw),
        )
        o_relay_item, _ = work_items_mod.WorkItems(db, conf_deliv.project, None, delivery_cfg=conf_deliv.delivery).load(o_relay["id"])
        o_relay_item["callbacks"] = [{
            "id": "cb-builtin-origin-notify", "kind": "notify", "on": ["work_item.done"],
            "target": "origin", "mode": "auto", "delivery": "relay",
        }]
        res_o_relay = callbacks_mod.emit_event(
            conf_deliv, db, self.state_root, "work_item.done", work_item=o_relay_item, sender=_fake_sender,
        )
        n_o_relay = next(e for e in res_o_relay["fired"] if e["kind"] == "notify")
        self.assertEqual(n_o_relay["status"], "queued")
        self.assertEqual(sent_calls, [])

        # Origin + delivery="local" with no local sender MUST NOT enqueue to relay (defers to draft)!
        o_local = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:deliv-local",
            "--title", "Origin local forced", "--requester", "bob",
            "--type", "chore", "--channel-origin", json.dumps(origin_raw),
        )
        o_local_item, _ = work_items_mod.WorkItems(db, conf_deliv.project, None, delivery_cfg=conf_deliv.delivery).load(o_local["id"])
        o_local_item["callbacks"] = [{
            "id": "cb-builtin-origin-notify", "kind": "notify", "on": ["work_item.done"],
            "target": "origin", "mode": "auto", "delivery": "local",
        }]
        res_o_local = callbacks_mod.emit_event(
            conf_deliv, db, self.state_root, "work_item.done", work_item=o_local_item,
        )
        n_o_local = next(e for e in res_o_local["fired"] if e["kind"] == "notify")
        self.assertEqual(n_o_local["status"], "drafted")
        self.assertEqual(n_o_local["auto_deliver_deferred"], "no_live_client")
        self.assertEqual(self.ok("callbacks", "relay", "list", "--work-item-id", o_local["id"], "--status", "all"), [])

        # Adapter + delivery="relay" MUST skip local auto_sender and enqueue to relay!
        a_relay = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#91",
            "--title", "Adapter relay forced", "--requester", "bob", "--type", "chore",
        )
        a_relay_item, _ = work_items_mod.WorkItems(db, conf_deliv.project, None, delivery_cfg=conf_deliv.delivery).load(a_relay["id"])
        a_relay_item["callbacks"] = [{
            "id": "cb-gitlab-completion", "kind": "notify", "adapter": "gitlab",
            "target_kind": "issue", "target": "group/proj#91", "on": ["work_item.done"],
            "mode": "auto", "delivery": "relay",
        }]
        res_a_relay = callbacks_mod.emit_event(
            conf_deliv, db, self.state_root, "work_item.done", work_item=a_relay_item, sender=_fake_sender,
        )
        n_a_relay = next(e for e in res_a_relay["fired"] if e["kind"] == "notify")
        self.assertEqual(n_a_relay["status"], "queued")
        self.assertEqual(sent_calls, [])

        # Adapter + delivery="local" with no local sender MUST suppress relay_fallback and defer to draft!
        a_local = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#92",
            "--title", "Adapter local forced", "--requester", "bob", "--type", "chore",
        )
        a_local_item, _ = work_items_mod.WorkItems(db, conf_deliv.project, None, delivery_cfg=conf_deliv.delivery).load(a_local["id"])
        a_local_item["callbacks"] = [{
            "id": "cb-gitlab-completion", "kind": "notify", "adapter": "gitlab",
            "target_kind": "issue", "target": "group/proj#92", "on": ["work_item.done"],
            "mode": "auto", "delivery": "local",
        }]
        res_a_local = callbacks_mod.emit_event(
            conf_deliv, db, self.state_root, "work_item.done", work_item=a_local_item,
        )
        n_a_local = next(e for e in res_a_local["fired"] if e["kind"] == "notify")
        self.assertEqual(n_a_local["status"], "drafted")
        self.assertEqual(n_a_local["auto_deliver_deferred"], "no_live_client")
        self.assertEqual(self.ok("callbacks", "relay", "list", "--work-item-id", a_local["id"], "--status", "all"), [])
        self.write_config(cfg_before_2b)

        # 3. Auto local-send runtime error degrades to draft cleanly without aborting cb-builtin-owner-archive.
        cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg["delivery"]["callbacks"] = {"mode": "auto"}
        self.write_config(cfg)
        origin = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-allowed",
            "actor_slug": "bob", "display_name": "Bob",
        })
        b_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:send-fail",
            "--title", "Degrade local send error", "--requester", "bob",
            "--type", "chore", "--channel-origin", origin,
        )
        self.ok("work-item", "decide", b_item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        conf_obj = cfg_mod.Config(
            self.cfg_path, json.loads(self.cfg_path.read_text(encoding="utf-8")), self.root,
        )
        db = data_mod.Data(str(self.db_path))
        loaded_b, _ = work_items_mod.WorkItems(db, conf_obj.project, None, delivery_cfg=conf_obj.delivery).load(b_item["id"])

        def _boom_sender(_draft, dry_run=False):
            raise RuntimeError("transient socket timeout")

        emit_res = callbacks_mod.emit_event(
            conf_obj, db, self.state_root, "work_item.done",
            work_item=loaded_b, sender=_boom_sender,
        )
        n_fired = next(e for e in emit_res["fired"] if e["kind"] == "notify")
        a_fired = next(e for e in emit_res["fired"] if e["kind"] == "archive")
        self.assertEqual(n_fired["status"], "drafted")
        self.assertEqual(n_fired["auto_deliver_deferred"], "send_failed")
        self.assertEqual(a_fired["status"], "executed")
        self.assertEqual(len(self.ok("archive", "list", "--work-item-id", b_item["id"])), 1)

        # 4. enqueue reuse on already-sent queue row returns already_sent=True, and backfill --apply flushes to relay ("queued").
        cfg_gl = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_gl["delivery"]["handoff"] = {
            "allow_origin_targets": True,
            "allowed_targets": {"adapters": ["gitlab"], "repos": ["group/proj"]},
        }
        cfg_gl["delivery"]["callbacks"] = {"mode": "auto"}
        self.write_config(cfg_gl)
        gl_def = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#88",
            "--title", "Deferred flush to relay", "--requester", "bob", "--type", "chore",
        )
        self.ok("work-item", "decide", gl_def["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        done_def = self.ok("work-item", "complete", gl_def["id"], "--by", "alice", "--result", "Initial defer")
        n_def = next(c for c in done_def["callbacks"] if c["kind"] == "notify")
        self.assertEqual(n_def["status"], "drafted")
        self.assertEqual(n_def["auto_deliver_deferred"], "no_live_client")

        cfg_gl["delivery"]["handoff"]["relay_adapters"] = ["gitlab"]
        self.write_config(cfg_gl)
        flushed = self.ok("callbacks", "backfill", "--apply")
        self.assertEqual(flushed["delivered_count"], 1)
        self.assertEqual(flushed["delivered"][0]["status"], "queued")
        rid_flushed = flushed["delivered"][0]["relay_id"]
        self.assertTrue(rid_flushed.startswith("cr-"))
        rel_flushed = callback_relay.get_relay(self.state_root, rid_flushed)
        self.assertEqual(rel_flushed["mode"], "auto")
        self.assertEqual(rel_flushed["confirmed_by"], "policy:auto")

        # Ack as sent -> reusing idempotency_key in callback_relay.enqueue returns already_sent=True.
        self.ok("callbacks", "relay", "ack", rid_flushed, "--status", "sent", "--by", "gl-relay", "--external-ref", "note-88")
        reused_sent = callback_relay.enqueue(
            self.state_root,
            adapter="gitlab", target_kind="issue", target="group/proj#88",
            body="Duplicate", idempotency_key=rel_flushed["idempotency_key"],
            handoff_cfg=cfg_gl["delivery"]["handoff"],
        )
        self.assertTrue(reused_sent.get("already_sent"))
        self.assertEqual(reused_sent.get("status"), "sent")

        # 5. Cross-host deduped relay_id receipt sync matches via idempotency_key and skips malformed rows;
        #    sync._sync_sent_receipts_to_handoff surfaces errors cleanly.
        sr_cross = self.home / "cross_receipt_sr"
        q_item = callback_relay.enqueue(
            sr_cross,
            adapter="im", target_kind="group", target="cid-x",
            body="Cross host item", idempotency_key="idem:cross-1",
            handoff_cfg={"allowed_targets": {"adapters": ["im"], "groups": ["cid-x"]}},
        )
        # Inject malformed queue row + sent receipt with a different relay_id (deduped peer host) sharing idempotency_key.
        q_path = callback_relay.relay_queue_path(sr_cross)
        with q_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"relay_id": "cr-broken-missing-adapter"}) + "\n")
        r_path = callback_relay.relay_receipts_path(sr_cross)
        with r_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "relay_id": "cr-deduped-other-host",
                "idempotency_key": "idem:cross-1",
                "status": "sent",
                "by": "peer-consumer",
                "external_ref": "ext-cross-1",
                "at": "2026-12-22T12:00:00Z",
            }) + "\n")
        synced_n = callback_relay.sync_sent_receipts_to_handoff(sr_cross)
        self.assertEqual(synced_n, 1)
        self.assertIsNotNone(handoff_drafts.find_sent_receipt(sr_cross, "idem:cross-1"))
        self.assertEqual(q_item["idempotency_key"], "idem:cross-1")

        # Error propagation in sync._sync_sent_receipts_to_handoff when relay module path is a symlink.
        if str(REPO / "install") not in sys.path:
            sys.path.insert(0, str(REPO / "install"))
        from loome_install import common as common_mod, sync as sync_mod  # noqa: PLC0415
        fake_root = self.home / "fake_loome_root"
        (fake_root / "core" / "handoff").mkdir(parents=True)
        (fake_root / "core" / "handoff" / "relay.py").symlink_to("/nonexistent/target.py")
        fake_user = common_mod.Scope("user", self.home / "fake_home", fake_root)
        errs = sync_mod._sync_sent_receipts_to_handoff(fake_user, sr_cross)
        self.assertTrue(any("symlink" in e for e in errs))

        # 6. `create_draft` dedupes `queued` drafts, `reject_draft` forbids `queued`, and `_dispatch_notify` respects `queued`.
        hcfg_q = {"allowed_targets": {"adapters": ["gitlab"], "repos": ["group/proj"]}}
        dq = handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab", target_kind="issue", target="group/proj#93",
            body="Queued draft test", idempotency_key="idem:queued-93", handoff_cfg=hcfg_q,
        )
        handoff_drafts.mark_draft_queued(self.state_root, dq["id"], relay_id="cr-q93", confirmed_by="policy:auto")
        dq_reuse = handoff_drafts.create_draft(
            self.state_root,
            adapter="gitlab", target_kind="issue", target="group/proj#93",
            body="Queued draft retry", idempotency_key="idem:queued-93", handoff_cfg=hcfg_q,
        )
        self.assertTrue(dq_reuse.get("reused"))
        self.assertEqual(dq_reuse["id"], dq["id"])
        self.assertEqual(dq_reuse["status"], "queued")
        with self.assertRaises(handoff_drafts.HandoffError) as rej_ctx:
            handoff_drafts.reject_draft(self.state_root, dq["id"], reason="too late")
        self.assertEqual(rej_ctx.exception.code, "state")

        gl_q_item = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#93",
            "--title", "Already queued notify", "--requester", "bob", "--type", "chore",
        )
        gl_q_loaded, _ = work_items_mod.WorkItems(db, conf_obj.project, None, delivery_cfg=conf_obj.delivery).load(gl_q_item["id"])
        disp_q = callbacks_mod._dispatch_notify(
            self.state_root,
            cb={"id": "cb-gitlab-completion", "kind": "notify", "adapter": "gitlab", "mode": "auto"},
            eff_mode="auto",
            event_name="work_item.done",
            idem="idem:queued-93",
            ts="2026-12-22T12:00:00Z",
            item=gl_q_loaded,
            parent_rec=None,
            adapter_name="gitlab",
            target_kind="issue",
            target_val="group/proj#93",
            title="",
            body="Queued draft test",
            trust_zone="internal_git",
            mentions=[],
            channel_origin=None,
            handoff_cfg=hcfg_q,
            delivery_cfg=conf_obj.delivery,
            sender=_fake_sender,
        )
        self.assertEqual(disp_q["status"], "queued")
        self.assertEqual(disp_q["relay_id"], "cr-q93")
        self.assertEqual(sent_calls, [])

        # 7. `list_archive()` preserves `blocked` status while backing draft stays `pending`, then updates on `sent`.
        sr_arch = self.home / "arch_blocked_sr"
        blk_draft = handoff_drafts.create_draft(
            sr_arch,
            adapter="dingtalk", target_kind="group", target="cid-stranger",
            body="Blocked body", idempotency_key="idem:blk-1",
            handoff_cfg={"allow_origin_targets": False, "allowed_targets": {"adapters": ["dingtalk"], "groups": ["cid-allowed"]}},
        )
        callbacks_mod._append_archive_entry(sr_arch, {
            "archive_id": "ar-blk-1",
            "idempotency_key": "work_item.done:WI-blk:cb-builtin-owner-archive",
            "at": "2026-12-22T12:05:00Z",
            "event": "work_item.done",
            "callback_id": "cb-builtin-owner-archive",
            "work_item_id": "WI-blk",
            "title": "Blocked archive entry",
            "source": "bot",
            "callbacks": [{"callback_id": "cb-builtin-origin-notify", "kind": "notify", "status": "blocked", "draft_id": blk_draft["id"]}],
        })
        arch_blk = callbacks_mod.list_archive(sr_arch)
        self.assertEqual(arch_blk[0]["callbacks"][0]["status"], "blocked")
        handoff_drafts.record_external_receipt(
            sr_arch,
            adapter="dingtalk", target_kind="group", target="cid-stranger",
            idempotency_key="idem:blk-1", draft_id=blk_draft["id"], external_ref="blk-sent-1",
        )
        arch_unblk = callbacks_mod.list_archive(sr_arch)
        self.assertEqual(arch_unblk[0]["callbacks"][0]["status"], "sent")

        # 8. `_resolve_trusted_origin` never matches direct origins with `None == None` when both omit `conversation_id`.
        d_item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "bot:direct-noid",
            "--title", "Direct no conv_id guard", "--requester", "bob", "--type", "chore",
        )
        work_items_mod.update_feedback(
            db, d_item["id"], "Direct no conv_id guard",
            {"channel_origin": {"adapter": "dingtalk", "conversation_type": "direct", "actor_id": "u-stored"}},
        )
        import delivery as delivery_mod  # noqa: PLC0415
        caller_no_conv = json.dumps({"adapter": "dingtalk", "conversation_type": "direct", "actor_id": "u-other"})
        matched_none, _, _ = delivery_mod._resolve_trusted_origin(
            db, conf_obj.project, d_item["id"], caller_no_conv, delivery_cfg=conf_obj.delivery,
        )
        self.assertIsNone(matched_none)
        caller_match_actor = json.dumps({"adapter": "dingtalk", "conversation_type": "direct", "actor_id": "u-stored"})
        matched_actor, _, _ = delivery_mod._resolve_trusted_origin(
            db, conf_obj.project, d_item["id"], caller_match_actor, delivery_cfg=conf_obj.delivery,
        )
        self.assertEqual((matched_actor or {}).get("actor_id"), "u-stored")

        # 9. `backfill_completed` forwards per-callback `delivery` ("local" blocks relay_fallback; "relay" routes to relay).
        cfg_bf = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        cfg_bf["delivery"]["callbacks"] = {"mode": "auto"}
        cfg_bf["delivery"]["handoff"] = {
            "allow_origin_targets": True,
            "allowed_targets": {"adapters": ["gitlab"], "repos": ["group/proj"]},
            "relay_fallback": True,
        }
        self.write_config(cfg_bf)
        conf_bf = cfg_mod.Config(
            self.cfg_path, json.loads(self.cfg_path.read_text(encoding="utf-8")), self.root,
        )
        sr_bf = self.home / "bf_delivery_sr"
        bf_local = self.ok(
            "work-item", "add", "--source", "gitlab", "--ref", "group/proj#94",
            "--title", "Backfill delivery local", "--requester", "bob", "--type", "chore",
        )
        self.ok("work-item", "decide", bf_local["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        self.ok("work-item", "complete", bf_local["id"], "--by", "alice", "--result", "Done")
        work_items_mod.update_feedback(db, bf_local["id"], "Backfill delivery local", {"callbacks": [{
            "id": "cb-gitlab-completion", "kind": "notify", "adapter": "gitlab",
            "target_kind": "issue", "target": "group/proj#94", "on": ["work_item.done"],
            "mode": "auto", "delivery": "local",
        }]})
        bf_local_loaded, _ = work_items_mod.WorkItems(db, conf_bf.project, None, delivery_cfg=conf_bf.delivery).load(bf_local["id"])
        # Create deferred pending draft via emit_event (local suppresses relay_fallback).
        em_loc = callbacks_mod.emit_event(conf_bf, db, sr_bf, "work_item.done", work_item=bf_local_loaded)
        self.assertEqual(next(e for e in em_loc["fired"] if e["kind"] == "notify")["status"], "drafted")
        # Flush with backfill_completed(auto_deliver=True): delivery="local" MUST NOT route to relay!
        res_bf_loc = callbacks_mod.backfill_completed(conf_bf, db, sr_bf, create_drafts=True, auto_deliver=True)
        self.assertEqual([d for d in res_bf_loc["delivered"] if d["id"] == bf_local["id"]], [])
        self.assertEqual(callback_relay.list_relay(sr_bf, status="all", work_item_id=bf_local["id"]), [])
        # Switch callback `delivery` to `"relay"` -> backfill_completed flushes deferred draft to relay!
        work_items_mod.update_feedback(db, bf_local["id"], "Backfill delivery local", {"callbacks": [{
            "id": "cb-gitlab-completion", "kind": "notify", "adapter": "gitlab",
            "target_kind": "issue", "target": "group/proj#94", "on": ["work_item.done"],
            "mode": "auto", "delivery": "relay",
        }]})
        res_bf_rel = callbacks_mod.backfill_completed(conf_bf, db, sr_bf, create_drafts=True, auto_deliver=True)
        bf_rel_delivered = [d for d in res_bf_rel["delivered"] if d["id"] == bf_local["id"]]
        self.assertEqual(len(bf_rel_delivered), 1)
        self.assertEqual(bf_rel_delivered[0]["status"], "queued")
        self.assertTrue(bf_rel_delivered[0]["relay_id"].startswith("cr-"))

        # 10. `loome doctor` accepts `kind="archive"` and validates optional `delivery` ("local" | "relay").
        from loome_install import doctor as doctor_mod  # noqa: PLC0415
        self.assertEqual(
            doctor_mod._validate_callback_spec(
                {"id": "cb-arch", "kind": "archive", "on": ["work_item.done"]},
                "defaults[0]", REPO,
            ),
            [],
        )
        self.assertEqual(
            doctor_mod._validate_callback_spec(
                {"id": "cb-rel", "kind": "notify", "on": ["work_item.done"], "delivery": "relay"},
                "defaults[1]", REPO,
            ),
            [],
        )
        bad_deliv_errs = doctor_mod._validate_callback_spec(
            {"id": "cb-bad", "kind": "notify", "on": ["work_item.done"], "delivery": "webhook"},
            "defaults[2]", REPO,
        )
        self.assertEqual(len(bad_deliv_errs), 1)
        self.assertIn("delivery", bad_deliv_errs[0])

        # End-to-end `doctor_mod.workflow_checks` on a project repo with kind="archive" & invalid delivery.
        doc_proj = self.home / "doctor_proj"
        (doc_proj / ".loome" / "config").mkdir(parents=True)
        doc_cfg = {
            "delivery": {
                "project": "docproj",
                "roles": {"owner": "alice"},
                "callbacks": {
                    "defaults": [
                        {"id": "cb-arch", "kind": "archive", "on": ["work_item.done"]},
                        {"id": "cb-orig", "kind": "notify", "on": ["work_item.done"], "delivery": "relay"},
                    ],
                },
            },
        }
        doc_cfg_path = doc_proj / ".loome" / "config" / "project.json"
        doc_cfg_path.write_text(json.dumps(doc_cfg), encoding="utf-8")
        doc_scope = common_mod.Scope("repo", doc_proj, doc_proj / ".loome")
        probs_ok, _ = doctor_mod.workflow_checks(doc_scope, code_root=REPO)
        self.assertEqual([p for p in probs_ok if "callback" in p], [])
        doc_cfg["delivery"]["callbacks"]["defaults"][1]["delivery"] = "invalid_transport"
        doc_cfg_path.write_text(json.dumps(doc_cfg), encoding="utf-8")
        probs_bad, _ = doctor_mod.workflow_checks(doc_scope, code_root=REPO)
        self.assertTrue(any("callback delivery must be one of: local, relay" in p for p in probs_bad))


if __name__ == "__main__":
    unittest.main()
