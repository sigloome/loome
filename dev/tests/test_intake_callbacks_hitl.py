"""Sociable integration and security tests for IN-e7bed4ee (AC1-AC7).

Tests cover:
- [IN-e7bed4ee.AC1] Tier-1 private input ledger (append, redact, query, promote, prune, symlink refusal)
- [IN-e7bed4ee.AC2] Intake work/telemetry buckets, views, legacy migration, N:1 reports, privacy isolation
- [IN-e7bed4ee.AC3] Per-kind signal thresholds, hygiene config validation, transcript repo extraction fix
- [IN-e7bed4ee.AC4] Archive, stale telemetry hygiene, work safety gate, reconcile & recurrence reopen
- [IN-e7bed4ee.AC5] Declarative callbacks (notify/loop/unblock), multi-reporter coalescing, outbox idempotency
- [IN-e7bed4ee.AC6] Channel-agnostic HITL routing, identity aliases, quiet hours/cooldown, G1-G4 handoff gates
- [IN-e7bed4ee.AC7] DingTalk handoff sender adapter (dry-run, sanitize, confirm, timeout/error/JSON failure)
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
WORKFLOW_DIR = REPO / "core" / "delivery-workflow"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(WORKFLOW_DIR))

import callbacks as callbacks_mod  # noqa: E402
import config as cfg_mod  # noqa: E402
import data as data_mod  # noqa: E402
import feedback as feedback_mod  # noqa: E402
import inputs as inputs_mod  # noqa: E402
import work_items as work_items_mod  # noqa: E402
import pipeline as pipeline_mod  # noqa: E402
import signals as signals_mod  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402
from core.handoff import routing as handoff_routing  # noqa: E402


def _load_module(rel: str, name: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ag_transcripts = _load_module("adapters/antigravity/transcripts/transcripts.py", "loome_ag_transcripts_test")
dt_sender = _load_module("adapters/dingtalk/handoff/sender.py", "loome_dt_handoff_sender_test")


class DeliveryWorktreeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_root = self.root / "state"
        self.state_root.mkdir(parents=True)
        self.db_path = self.root / "loome.db"
        self.cfg_path = self.root / "project.json"
        self.workdir = self.root / "requirements"
        self.workdir.mkdir()
        self.write_config({
            "paths": {"requirements": str(self.workdir)},
            "delivery": {
                "project": "demo",
                "roles": {
                    "owner": "alice",
                    "default_reviewer": "bob",
                    "reviewers": {"web": "carol"},
                    "oncall": "dave",
                },
                "hitl": {
                    "default_adapter": "im",
                    "quiet_hours": {"start": "21:00", "end": "09:00", "tz_offset_minutes": 480},
                    "cooldown_minutes": 60,
                },
                "handoff": {
                    "allow_origin_targets": True,
                    "allowed_targets": {
                        "adapters": ["im", "dingtalk"],
                        "groups": ["cid-allowed-group"],
                        "users": ["u-alice", "u-bob"],
                    },
                    "public_oss_blocklist": ["secret-internal-corp", "acme-private-repo"],
                },
                "pipeline": {
                    "preset": "standard@1",
                    "stages": {
                        "intake": {"mode": "suggest"},
                    },
                    "thresholds_by_kind": {
                        "tool_error": {"group_count": 8, "group_sessions": 4},
                    },
                    "hygiene": {
                        "stale_telemetry_days": 30,
                        "stale_work_days": 60,
                        "needs_info_grace_days": 14,
                    },
                },
            },
        })

    def tearDown(self):
        self.tmp.cleanup()

    def write_config(self, obj: dict):
        self.cfg_path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")

    def run_cli(self, *args: str, extra_env: dict | None = None):
        env = {
            **os.environ,
            "LOOME_STATE_ROOT": str(self.state_root),
            "LOOME_PROJECT_CONFIG": str(self.cfg_path),
        }
        if extra_env:
            env.update(extra_env)
        cmd = [sys.executable, "-B", str(DELIVERY), "--config", str(self.cfg_path), "--db", str(self.db_path), *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return proc.returncode, payload, proc.stderr

    def ok(self, *args: str, extra_env: dict | None = None):
        rc, payload, stderr = self.run_cli(*args, extra_env=extra_env)
        self.assertEqual(rc, 0, f"CLI failed ({rc}): {payload} stderr={stderr}")
        self.assertTrue(payload.get("ok"), f"Envelope not ok: {payload}")
        return payload["data"]


class TestAC1InputLedger(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC1] Tier-1 private input ledger."""

    def test_ac1_append_redact_query_promote_and_prune(self):
        """[IN-e7bed4ee.AC1] Full CLI lifecycle: add -> redact -> q -> promote -> attach -> prune."""
        origin = json.dumps({
            "adapter": "im",
            "conversation_type": "group",
            "conversation_id": "cid-100",
            "reply_to_message_id": "msg-1",
            "actor_id": "u-1",
            "actor_slug": "xiongzhaoyang",
            "display_name": "熊朝洋",
        })
        added = self.ok(
            "inputs", "add",
            "--adapter", "im",
            "--source", "bot",
            "--ref", "run:101",
            "--summary", "Token ghp_123456789012345678901234567890123456 email foo@bar.com path /Users/secret/app",
            "--channel-origin", origin,
            "--repo", "app",
            "--received-at", "2026-11-30T10:00:00Z",
        )
        self.assertTrue(added["input_id"].startswith("inp-"))
        self.assertNotIn("ghp_123456", added["summary"])
        self.assertNotIn("foo@bar.com", added["summary"])
        self.assertNotIn("/Users/secret", added["summary"])

        # Permissions: 0700 dir, 0600 file.
        idir = self.state_root / "inputs"
        mfile = idir / "2026-11.jsonl"
        self.assertEqual(stat.S_IMODE(idir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(mfile.stat().st_mode), 0o600)

        # Query filters.
        queried = self.ok("inputs", "q", "--adapter", "im", "--actor", "xiongzhaoyang", "--conversation-id", "cid-100")
        self.assertEqual(len(queried), 1)
        self.assertEqual(queried[0]["input_id"], added["input_id"])

        # Promote to new work item.
        promo = self.ok("inputs", "promote", added["input_id"], "--title", "Study time display bug", "--type", "bug", "--by", "alice")
        self.assertEqual(promo["action"], "promoted")
        wi_alias = promo["work_item"]["alias"]
        self.assertEqual(promo["input"]["disposition"], f"promoted_to:{wi_alias}")

        shown = self.ok("work-item", "show", wi_alias)
        self.assertEqual(shown["channel_origin"]["conversation_id"], "cid-100")
        self.assertIn(added["input_id"], shown["input_ids"])

        # Second input attached as N:1 report onto the same work item.
        origin2 = json.dumps({
            "adapter": "im",
            "conversation_type": "group",
            "conversation_id": "cid-100",
            "actor_slug": "lisi",
            "display_name": "李四",
        })
        added2 = self.ok(
            "inputs", "add",
            "--adapter", "im",
            "--source", "chat",
            "--ref", "msg:202",
            "--summary", "Same study time issue on another class",
            "--channel-origin", origin2,
            "--received-at", "2026-11-30T11:00:00Z",
        )
        att = self.ok("inputs", "promote", added2["input_id"], "--to", wi_alias, "--by", "alice")
        self.assertEqual(att["action"], "attached")
        self.assertEqual(att["input"]["disposition"], f"attached_to:{wi_alias}")
        shown2 = self.ok("work-item", "show", wi_alias)
        self.assertEqual(len(shown2["reports"]), 1)
        self.assertEqual(shown2["reports"][0]["input_id"], added2["input_id"])

        # Old input pruned after 90d while recent stays.
        inputs_mod.append_input(
            self.state_root,
            {"adapter": "im", "source": "bot", "summary": "Old entry", "at": "2025-01-01T00:00:00Z"},
            retention_days=0,
        )
        pruned = inputs_mod.prune_inputs(
            self.state_root, retention_days=90, now_dt=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc),
        )
        self.assertGreaterEqual(pruned["removed_inputs"], 1)
        remaining = inputs_mod.load_inputs(self.state_root)
        self.assertEqual(len(remaining), 2)

    def test_ac1_symlink_refusal_and_invalid_input(self):
        """[IN-e7bed4ee.AC1] Rejects symlinked inputs dir and malformed adapter/summary."""
        target = self.root / "evil"
        target.mkdir()
        (self.state_root / "inputs").symlink_to(target)
        with self.assertRaises(inputs_mod.InputLedgerError):
            inputs_mod.append_input(self.state_root, {"adapter": "im", "summary": "hello"})

        (self.state_root / "inputs").unlink()
        rc, payload, _ = self.run_cli("inputs", "add", "--adapter", "../bad", "--summary", "hi")
        self.assertEqual(rc, 2)
        self.assertEqual(payload["error"]["code"], "usage")


class TestAC2BucketsViewsReportsAndPrivacy(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC2] Work vs telemetry buckets, curated views, N:1 reports, privacy isolation."""

    def test_ac2_buckets_views_legacy_migration_and_privacy(self):
        """[IN-e7bed4ee.AC2] Default list isolates telemetry; views filter accurately; shared work_item stays private-clean."""
        # Create work items across states + telemetry items.
        w_new = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "r-work-1", "--title", "Fix login",
            "--requester", "xiongzhaoyang", "--type", "chore", "--repo", "app",
            "--channel-origin", json.dumps({"adapter": "im", "conversation_type": "group", "conversation_id": "cid-1", "actor_slug": "xiongzhaoyang"}),
        )
        w_ready = self.ok("work-item", "add", "--source", "manual", "--ref", "r-work-2", "--title", "Ready chore", "--type", "chore")
        self.ok("work-item", "decide", w_ready["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")

        w_wait = self.ok("work-item", "add", "--source", "manual", "--ref", "r-work-3", "--title", "Waiting item")
        self.ok("work-item", "decide", w_wait["id"], "--decision", "needs_info", "--by", "alice",
                "--waiting-on", "bob", "--revisit-at", "2099-01-01T10:00:00+08:00")

        w_snooze = self.ok("work-item", "add", "--source", "manual", "--ref", "r-work-4", "--title", "Snoozed item")
        self.ok("work-item", "decide", w_snooze["id"], "--decision", "defer", "--by", "alice",
                "--reason", "later", "--revisit-at", "2099-01-01T10:00:00+08:00")

        w_overdue = self.ok("work-item", "add", "--source", "manual", "--ref", "r-work-5", "--title", "Overdue deferred")
        self.ok("work-item", "decide", w_overdue["id"], "--decision", "defer", "--by", "alice",
                "--reason", "revisit soon", "--revisit-at", "2020-01-01T10:00:00+08:00")

        tel = self.ok("work-item", "add", "--source", "telemetry", "--ref", "fp:abc123", "--title", "[tool_error] noise")
        self.assertEqual(tel["bucket"], "telemetry")

        # Legacy record inserted directly without `bucket` field.
        db = data_mod.Data(str(self.db_path))
        legacy_tel = db.add("work_item", {
            "title": "Legacy telemetry", "project": "demo", "source": "telemetry", "ref": "fp:legacy1",
            "status": "intake", "visibility": "private", "history": [], "repos": [], "links": [],
        })["record"]
        legacy_work = db.add("work_item", {
            "title": "Legacy manual", "project": "demo", "source": "manual", "ref": "legacy-m1",
            "status": "intake", "visibility": "private", "history": [], "repos": [], "links": [],
        })["record"]

        # Default list returns ONLY work items (no telemetry!).
        default_ids = {i["id"] for i in self.ok("work-item", "list")}
        self.assertIn(w_new["id"], default_ids)
        self.assertIn(legacy_work["id"], default_ids)
        self.assertNotIn(tel["id"], default_ids)
        self.assertNotIn(legacy_tel["id"], default_ids)

        # Telemetry view returns telemetry items.
        tel_ids = {i["id"] for i in self.ok("work-item", "list", "--view", "telemetry")}
        self.assertEqual(tel_ids, {tel["id"], legacy_tel["id"]})

        # All bucket includes both.
        all_ids = {i["id"] for i in self.ok("work-item", "list", "--bucket", "all")}
        self.assertTrue({w_new["id"], tel["id"], legacy_tel["id"]}.issubset(all_ids))

        # Curated views: triage includes intake + overdue deferred, excludes non-overdue waiting/snoozed.
        triage_ids = {i["id"] for i in self.ok("work-item", "list", "--view", "triage")}
        self.assertIn(w_new["id"], triage_ids)
        self.assertIn(w_overdue["id"], triage_ids)
        self.assertNotIn(w_snooze["id"], triage_ids)
        self.assertNotIn(w_wait["id"], triage_ids)
        self.assertNotIn(w_ready["id"], triage_ids)

        self.assertEqual([i["id"] for i in self.ok("work-item", "list", "--view", "ready")], [w_ready["id"]])
        self.assertEqual([i["id"] for i in self.ok("work-item", "list", "--view", "waiting")], [w_wait["id"]])
        self.assertEqual([i["id"] for i in self.ok("work-item", "list", "--view", "snoozed")], [w_snooze["id"]])

        # N:1 attach-report idempotency + duplicate merge copies channel_origin onto private feedback sidecar.
        r1 = self.ok(
            "work-item", "attach-report", w_new["id"], "--source", "chat", "--ref", "msg:9",
            "--requester", "zhangsan",
            "--channel-origin", json.dumps({"adapter": "im", "conversation_type": "direct", "conversation_id": "dm-zs", "actor_slug": "zhangsan"}),
        )
        self.assertFalse(r1["duplicate_report"])
        self.assertEqual(r1["report_count"], 1)
        r2 = self.ok("work-item", "attach-report", w_new["id"], "--source", "chat", "--ref", "msg:9", "--requester", "zhangsan")
        self.assertTrue(r2["duplicate_report"])
        self.assertEqual(r2["report_count"], 1)

        dup = self.ok(
            "work-item", "add", "--source", "chat", "--ref", "msg:dup", "--title", "Dup login bug",
            "--requester", "wangwu",
            "--channel-origin", json.dumps({"adapter": "im", "conversation_type": "group", "conversation_id": "cid-2", "actor_slug": "wangwu"}),
        )
        self.ok("work-item", "decide", dup["id"], "--decision", "duplicate", "--duplicate-of", w_new["id"],
                "--by", "alice", "--reason", "same root cause")
        kept = self.ok("work-item", "show", w_new["id"])
        self.assertEqual(len(kept["reports"]), 2)
        self.assertEqual(kept["reports"][1]["requester"], "wangwu")

        # Privacy boundary: promoted shared work_item record must NEVER hold PRIVATE_ONLY_FIELDS.
        self.ok("work-item", "decide", w_new["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("work-item", "start", w_new["id"], "--key", "fix-login", "--by", "alice")
        wi_rec = db.get(started["work_item"]["id"])
        self.assertEqual(wi_rec["data"]["visibility"], "shared")
        for forbidden in ("channel_origin", "reports", "prep", "callbacks", "rule_match", "repro_attempt"):
            self.assertNotIn(forbidden, wi_rec["data"])
        # Private feedback sidecar keeps provenance linked via `sources`.
        fb = work_items_mod.load_feedback_for(db, wi_rec["id"])
        self.assertIsNotNone(fb)
        self.assertEqual(fb["data"]["channel_origin"]["conversation_id"], "cid-1")
        self.assertEqual(len(fb["data"]["reports"]), 2)


class TestAC3ThresholdsAndTranscripts(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC3] Per-kind thresholds, hygiene validation, transcript repo extraction."""

    def test_ac3_thresholds_by_kind_and_pipeline_validation(self):
        """[IN-e7bed4ee.AC3] Higher tool_error threshold suppresses noise while permission still crosses."""
        now_dt = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)
        evs = []
        # 4 tool_error events across 2 sessions -> crosses default (3,2) but NOT override (8,4).
        for idx in range(4):
            evs.append({
                "at": "2026-12-01T10:00:00Z", "host": "test", "session": f"s-{idx % 2}",
                "repo": "app", "kind": "tool_error", "features": {"tool": "bash", "error_class": "exit"},
                "detail": "transient command error",
            })
        # 3 permission events across 2 sessions -> still crosses default (3,2).
        for idx in range(3):
            evs.append({
                "at": "2026-12-01T10:00:00Z", "host": "test", "session": f"p-{idx % 2}",
                "repo": "app", "kind": "permission", "features": {"tool": "shell", "code": "deny"},
                "detail": "permission prompt",
            })

        evs = [signals_mod.validate_event(e) for e in evs]
        default_groups = signals_mod.group_events(evs, now_dt=now_dt)
        self.assertEqual(len(default_groups["crossing"]), 2)

        scoped_groups = signals_mod.group_events(
            evs,
            thresholds_by_kind={"tool_error": {"group_count": 8, "group_sessions": 4}},
            now_dt=now_dt,
        )
        self.assertEqual([g["kind"] for g in scoped_groups["crossing"]], ["permission"])

        # Pipeline validation catches bad thresholds_by_kind and bad hygiene.
        bad = pipeline_mod.resolve({
            "preset": "standard@1",
            "thresholds_by_kind": {"unknown_kind": {"group_count": 5}, "tool_error": {"group_count": 0}},
            "hygiene": {"stale_telemetry_days": False, "extra_key": 1},
        })
        self.assertGreaterEqual(len(bad["errors"]), 3)

    def test_ac3_antigravity_transcript_rejects_malformed_workspace(self):
        """[IN-e7bed4ee.AC3] Malformed metadata tags do not pollute transcript workspace/repos."""
        bad_file = self.root / "bad_transcript.jsonl"
        bad_file.write_text(json.dumps({"content": "Active Workspaces:\n- ADDITIONAL_METADATA>\n"}) + "\n", encoding="utf-8")
        info = ag_transcripts.describe(bad_file)
        self.assertIsNone(info["cwd"])

        good_file = self.root / "good_transcript.jsonl"
        good_file.write_text(json.dumps({"content": "Active Workspaces:\n- /Users/dev/code/my-app\n"}) + "\n", encoding="utf-8")
        info2 = ag_transcripts.describe(good_file)
        self.assertEqual(info2["cwd"], "/Users/dev/code/my-app")


class TestAC4ArchiveHygieneAndReopen(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC4] Archive, stale telemetry auto-archive, work protection, recurrence reopen."""

    def test_ac4_archive_stale_reconcile_and_reopen(self):
        """[IN-e7bed4ee.AC4] Stale telemetry auto-archives; work items never auto-archive; newer recurrence reopens."""
        old_ts = "2026-09-01T10:00:00Z"
        fresh_ts = "2026-11-28T10:00:00Z"
        now_dt = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)

        db = data_mod.Data(str(self.db_path))
        db.ensure()
        q = work_items_mod.WorkItems(db, "demo", None)

        # Insert old telemetry intake, fresh telemetry intake, old ready telemetry, and old work intake.
        def _raw_wi(source, ref, title, status, ts, bucket=None):
            d = {
                "title": title, "project": "demo", "source": source, "ref": ref,
                "status": status, "visibility": "private", "received_at": ts, "created_at": ts, "updated_at": ts,
                "history": [{"at": ts, "by": "test", "state": status}],
                "repos": [], "links": [],
            }
            if bucket:
                d["bucket"] = bucket
            return db.add("work_item", d)["record"]

        old_tel = _raw_wi("telemetry", "fp:oldtel1", "[tool_error] old", "intake", old_ts, bucket="telemetry")
        fresh_tel = _raw_wi("telemetry", "fp:freshtel1", "[tool_error] fresh", "intake", fresh_ts, bucket="telemetry")
        acc_tel = _raw_wi("telemetry", "fp:acctel1", "[tool_error] accepted", "ready", old_ts, bucket="telemetry")
        old_work = _raw_wi("manual", "work-old-1", "Old human request", "intake", old_ts, bucket="work")

        # Work archive-stale without --include-work and --confirm MUST fail.
        rc, payload, _ = self.run_cli("work-item", "archive-stale", "--bucket", "work", "--days", "30")
        self.assertEqual(rc, 1)
        self.assertEqual(payload["error"]["code"], "confirm_required")

        # Dry-run previews without mutating.
        dry = q.archive_stale(bucket="telemetry", days=30, dry_run=True, now_dt=now_dt)
        self.assertEqual(dry["count"], 1)
        self.assertEqual(dry["archived"][0]["id"], old_tel["id"])
        self.assertEqual(q.load(old_tel["id"])[0]["status"], "intake")

        # Reconcile auto-archives old telemetry, keeps fresh & ready telemetry, and ONLY surfaces stale work!
        conf = cfg_mod.load(str(self.cfg_path))
        empty_user = self.root / "empty-user"
        empty_user.mkdir()
        rec = feedback_mod.reconcile(conf, db, self.state_root, user_root=empty_user, now_dt=now_dt)
        self.assertEqual([a["id"] for a in rec["intake"]["archived"]], [old_tel["id"]])
        self.assertEqual(q.load(old_tel["id"])[0]["status"], "archived")
        self.assertEqual(q.load(fresh_tel["id"])[0]["status"], "intake")
        self.assertEqual(q.load(acc_tel["id"])[0]["status"], "ready")
        self.assertEqual(q.load(old_work["id"])[0]["status"], "intake")  # NEVER auto-archived!

        stale_ids = [s["id"] for s in rec["intake"]["stale_work_candidates"]]
        self.assertEqual(stale_ids, [old_work["id"]])
        self.assertTrue(any(a["action"] == "review_stale_intake" for a in rec["next_actions"]))

        # Older recurrence does NOT reopen archived telemetry.
        old_again = q.add(feedback_mod._add_intake_args(
            "telemetry", "fp:oldtel1", "[tool_error] old", "old event", received_at="2026-10-01T00:00:00Z",
        ))
        self.assertEqual(old_again["status"], "archived")
        self.assertFalse(old_again.get("reopened", False))

        # Strictly newer recurrence DOES reopen archived telemetry.
        new_again = q.add(feedback_mod._add_intake_args(
            "telemetry", "fp:oldtel1", "[tool_error] old", "new recurrence", received_at="2026-12-05T00:00:00Z",
        ))
        self.assertEqual(new_again["status"], "intake")
        self.assertTrue(new_again.get("reopened"))


class TestAC5CallbacksAndLoops(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC5] Post-lifecycle callbacks, multi-reporter coalescing, internal loops, idempotency."""

    def test_ac5_iteration_notify_coalescing_idempotency_and_loops(self):
        """[IN-e7bed4ee.AC5] Group intake + N:1 reporters -> gate advance -> coalesced HandoffDrafts + internal loops."""
        # 1. Primary intake from group cid-grp-1 by reporter A, plus N:1 report from reporter B in same group
        #    and reporter C in DM dm-c.
        origin_a = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-grp-1",
            "actor_slug": "xiongzhaoyang", "display_name": "熊朝洋",
        })
        origin_b = json.dumps({
            "adapter": "dingtalk", "conversation_type": "group", "conversation_id": "cid-grp-1",
            "actor_slug": "lisi", "display_name": "李四",
        })
        origin_c = json.dumps({
            "adapter": "dingtalk", "conversation_type": "direct", "conversation_id": "dm-c",
            "actor_slug": "wangwu", "display_name": "王五",
        })
        item = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "run:8697", "--title", "Parent study time wrong",
            "--requester", "xiongzhaoyang", "--type", "chore", "--repo", "wx-parent",
            "--channel-origin", origin_a,
        )
        self.ok("work-item", "attach-report", item["id"], "--source", "chat", "--ref", "msg:b", "--channel-origin", origin_b)
        self.ok("work-item", "attach-report", item["id"], "--source", "chat", "--ref", "msg:c", "--channel-origin", origin_c)
        self.ok("work-item", "decide", item["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        started = self.ok("work-item", "start", item["id"], "--key", "wx-parent-fix", "--by", "alice")
        wi_id = started["work_item"]["id"]

        # Link a dev decided decision to the work item to verify promote_decisions_preview loop.
        db = data_mod.Data(str(self.db_path))
        dec = db.add("decision", {
            "title": "Use local date for study stats", "status": "decided", "stage": "dev", "type": "technical",
            "question": "tz?", "decision": "local", "decided_by": "human:alice", "user_words": "ok",
        })["record"]
        db.link(dec["id"], "applies_to", wi_id)

        # Emit work_item.test_deployed -> whole-task-completion-only default must NOT fire origin notify mid-flight.
        mid_emitted = self.ok("callbacks", "emit", "--event", "work_item.test_deployed", "--parent", wi_id)
        self.assertEqual([f for f in mid_emitted["fired"] if f["kind"] == "notify"], [])

        # Emit work_item.released -> should create 1 coalesced group draft (A+B) + 1 DM draft (C).
        emitted = self.ok("callbacks", "emit", "--event", "work_item.released", "--parent", wi_id)
        notify_entries = [f for f in emitted["fired"] if f["kind"] == "notify"]
        self.assertEqual(len(notify_entries), 2)

        drafts = self.ok("handoff", "list", "--status", "pending", "--work-item-id", item["id"])
        self.assertEqual(len(drafts), 2)
        grp_draft = next(d for d in drafts if d["target"] == "cid-grp-1")
        self.assertEqual(set(grp_draft["mention"]), {"熊朝洋", "李四"})
        dm_draft = next(d for d in drafts if d["target"] == "dm-c")
        self.assertEqual(dm_draft["mention"], ["王五"])

        # Re-emitting same event is strictly idempotent (zero new drafts or outbox entries).
        emitted2 = self.ok("callbacks", "emit", "--event", "work_item.released", "--parent", wi_id)
        self.assertEqual(emitted2["fired"], [])
        self.assertEqual(len(self.ok("handoff", "list", "--work-item-id", item["id"])), 2)

        # Emit work_item.merged -> internal loop surfaces promote_decision_candidates & checks_sync_recommended.
        merged_ev = self.ok("callbacks", "emit", "--event", "work_item.merged", "--parent", wi_id)
        loop_entries = [f for f in merged_ev["fired"] if f["kind"] == "loop"]
        self.assertEqual(len(loop_entries), 1)
        self.assertEqual(loop_entries[0]["result"]["promote_decision_candidates"][0]["id"], dec["id"])
        self.assertTrue(loop_entries[0]["result"]["checks_sync_recommended"])

        # A distinct second work item (child under parent) MUST NOT collide on idempotency key with the first.
        part2 = self.ok(
            "work-item", "add", "--source", "bot", "--ref", "run:8698", "--title", "Parent study time part 2",
            "--type", "task", "--parent", wi_id, "--repo", "wx-parent",
            "--channel-origin", origin_a,
        )
        self.ok("work-item", "attach-report", part2["id"], "--source", "chat", "--ref", "msg:b2", "--channel-origin", origin_b)
        self.ok("work-item", "attach-report", part2["id"], "--source", "chat", "--ref", "msg:c2", "--channel-origin", origin_c)
        emitted_p2 = self.ok("callbacks", "emit", "--event", "work_item.released", "--parent", part2["id"])
        notify_p2 = [f for f in emitted_p2["fired"] if f["kind"] == "notify"]
        self.assertEqual(len(notify_p2), 2)
        self.assertEqual(len(self.ok("handoff", "list", "--work-item-id", item["id"])), 2)
        self.assertEqual(len(self.ok("handoff", "list", "--work-item-id", part2["id"])), 2)

    def test_ac5_complete_unblocks_dependent_intake(self):
        """[IN-e7bed4ee.AC5] Completing item A triggers unblock callback surfacing ready dependent B."""
        a = self.ok("work-item", "add", "--source", "manual", "--ref", "dep-a", "--title", "Prereq A", "--type", "chore")
        self.ok("work-item", "decide", a["id"], "--decision", "accept", "--by", "alice", "--priority", "P1")
        b = self.ok("work-item", "add", "--source", "manual", "--ref", "dep-b", "--title", "Followup B",
                    "--type", "chore", "--depends-on", a["id"])
        self.ok("work-item", "decide", b["id"], "--decision", "accept", "--by", "alice", "--priority", "P2")

        # Before A completes, B is not ready.
        self.assertEqual([i["id"] for i in self.ok("work-item", "list", "--ready")], [a["id"]])

        done_res = self.ok("work-item", "complete", a["id"], "--by", "alice", "--result", "done in commit 123")
        unblock_cbs = [c for c in done_res.get("callbacks", []) if c["kind"] == "unblock"]
        self.assertEqual(len(unblock_cbs), 1)
        self.assertEqual([u["id"] for u in unblock_cbs[0]["unblocked"]], [b["id"]])


class TestAC6HitlRoutingAndHandoffGates(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC6] HITL routing, identity aliases, quiet hours/cooldown, G1-G4 handoff gates."""

    def test_ac6_hitl_routing_aliases_fallback_quiet_hours_and_trust_zone(self):
        """[IN-e7bed4ee.AC6] Resolves aliases, enforces local-only trust zones, quiet hours, cooldowns."""
        (self.state_root / "identities.json").write_text(json.dumps({
            "alice": {"display_name": "Alice", "channels": {"im": {"actor_id": "u-alice", "conversation_id": "dm-alice"}}},
            "xiongzhaoyang": {"aliases": ["zhaoyangxiong"], "display_name": "熊朝洋"},
        }), encoding="utf-8")

        conf = cfg_mod.load(str(self.cfg_path))
        identities = handoff_routing.load_identities(self.state_root)
        self.assertEqual(handoff_routing.canonical_user("zhaoyangxiong", identities), "xiongzhaoyang")

        # Clarification with origin -> routes to origin_channel, normalizes alias.
        wi_with_origin = {
            "_id": "wi-1", "requester": "zhaoyangxiong", "priority": "P2", "repos": ["web"],
            "channel_origin": {"adapter": "im", "conversation_type": "group", "conversation_id": "cid-grp"},
        }
        day_dt = dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        night_dt = dt.datetime(2026, 12, 1, 22, 30, tzinfo=dt.timezone(dt.timedelta(hours=8)))

        r_day = handoff_routing.resolve_hitl_route(
            conf.delivery, "clarification", work_item=wi_with_origin, identities=identities, now_dt=day_dt,
        )
        self.assertEqual(r_day["recipients"], ["xiongzhaoyang"])
        self.assertEqual(r_day["primary_surface"], "origin_channel")
        self.assertEqual(r_day["delivery_mode"], "ready")
        self.assertTrue(r_day["requires_confirm"])

        # Quiet hours defer P2 to digest, but P0 goes immediate!
        r_night_p2 = handoff_routing.resolve_hitl_route(
            conf.delivery, "clarification", work_item=wi_with_origin, identities=identities, now_dt=night_dt,
        )
        self.assertEqual(r_night_p2["deferred_reason"], "quiet_hours")
        self.assertEqual(r_night_p2["delivery_mode"], "digest")

        r_night_p0 = handoff_routing.resolve_hitl_route(
            conf.delivery, "clarification", work_item=wi_with_origin, priority="P0", identities=identities, now_dt=night_dt,
        )
        self.assertEqual(r_night_p0["urgency"], "immediate")
        self.assertIsNone(r_night_p0["deferred_reason"])
        self.assertEqual(r_night_p0["delivery_mode"], "ready")

        # Cooldown suppresses repeated pings within 60 minutes.
        cd_key = "wi-1:clarification:xiongzhaoyang"
        r_cool = handoff_routing.resolve_hitl_route(
            conf.delivery, "clarification", work_item=wi_with_origin, identities=identities,
            now_dt=day_dt, cooldown_state={cd_key: "2026-12-01T05:30:00Z"},
        )
        self.assertEqual(r_cool["deferred_reason"], "cooldown")

        # Missing channel_origin falls back to owner_dm.
        r_fb = handoff_routing.resolve_hitl_route(
            conf.delivery, "clarification", work_item={"_id": "wi-2", "requester": "zhaoyangxiong"},
            identities=identities, now_dt=day_dt,
        )
        self.assertEqual(r_fb["primary_surface"], "owner_dm")
        self.assertTrue(r_fb["fallback_applied"])

        # Code review picks repo-specific reviewer (carol for web).
        r_rev = handoff_routing.resolve_hitl_route(
            conf.delivery, "code_review", work_item=wi_with_origin, identities=identities, now_dt=day_dt,
        )
        self.assertEqual(r_rev["recipients"], ["carol"])
        self.assertEqual(r_rev["primary_surface"], "git_review")

        # Hard trust-zone invariant: even misconfigured outbound_confirm / permission_admin NEVER routes to group.
        misconf = {
            **conf.delivery,
            "hitl": {
                **conf.delivery["hitl"],
                "routes": {"outbound_confirm": {"surface": "origin_channel", "role": "reporter"}},
            },
        }
        r_sec = handoff_routing.resolve_hitl_route(
            misconf, "outbound_confirm", work_item=wi_with_origin, identities=identities,
            interactive_active=True, now_dt=day_dt,
        )
        self.assertEqual(r_sec["primary_surface"], "local_interactive")
        self.assertEqual(r_sec["recipients"], ["alice"])
        self.assertTrue(r_sec["trust_zone_enforced"])

    def test_ac6_handoff_g1_g2_g3_g4_gates_and_negatives(self):
        """[IN-e7bed4ee.AC6] G1 secrets/OSS leak, G2 allowlist, G3 confirm/sha256/reject, G4 idempotency."""
        conf = cfg_mod.load(str(self.cfg_path))
        hcfg = conf.delivery["handoff"]
        sent_calls = []

        def fake_sender(draft, dry_run=False):
            sent_calls.append((draft["id"], dry_run))
            return {"ok": True, "external_ref": f"ext-{len(sent_calls)}"}

        # G1: secret blocked in internal_im.
        d_sec = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc.def", handoff_cfg=hcfg,
        )
        self.assertFalse(d_sec["g1_scan"]["clean"])
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, d_sec["id"], confirm=True, sha256=d_sec["payload_sha256"],
                sender=fake_sender, handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "trust_zone_violation")

        # G1: internal repo/corp name blocked in public_oss.
        d_oss = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Issue reproduced in acme-private-repo", trust_zone="public_oss", handoff_cfg=hcfg,
        )
        self.assertFalse(d_oss["g1_scan"]["clean"])

        # G2: unallowlisted target blocked.
        d_bad_t = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-stranger",
            body="Clean message", handoff_cfg=hcfg,
        )
        self.assertFalse(d_bad_t["g2_allowlist"]["allowed"])
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, d_bad_t["id"], confirm=True, sha256=d_bad_t["payload_sha256"],
                sender=fake_sender, handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "target_not_allowed")

        # G3 + G4 happy & negative paths.
        d_ok = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Fix deployed to test env.", idempotency_key="ev:1", handoff_cfg=hcfg,
        )
        orig_sha = d_ok["payload_sha256"]

        # Missing --confirm fails.
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(self.state_root, d_ok["id"], confirm=False, sha256=orig_sha,
                                      sender=fake_sender, handoff_cfg=hcfg)
        self.assertEqual(ctx.exception.code, "confirm_required")

        # Edit changes payload_sha256 -> old hash fails!
        edited = handoff_drafts.edit_draft(self.state_root, d_ok["id"], body="Fix deployed and verified.", handoff_cfg=hcfg)
        self.assertNotEqual(edited["payload_sha256"], orig_sha)
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(self.state_root, d_ok["id"], confirm=True, sha256=orig_sha,
                                      sender=fake_sender, handoff_cfg=hcfg)
        self.assertEqual(ctx.exception.code, "sha256_mismatch")

        # Exact hash + confirm succeeds, writes 0600 receipt, produces reporter_notified evidence.
        res = handoff_drafts.send_draft(
            self.state_root, d_ok["id"], confirm=True, sha256=edited["payload_sha256"],
            sender=fake_sender, handoff_cfg=hcfg,
        )
        self.assertTrue(res["sent"])
        self.assertEqual(res["gate_evidence"]["reporter_notified"]["status"], "passed")
        self.assertEqual(len(sent_calls), 1)
        self.assertEqual(stat.S_IMODE(handoff_drafts.sent_log_path(self.state_root).stat().st_mode), 0o600)

        # Duplicate send refuses and never calls sender again!
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, d_ok["id"], confirm=True, sha256=edited["payload_sha256"],
                sender=fake_sender, handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "already_sent")
        self.assertEqual(len(sent_calls), 1)

        # Rejection creates 30-day suppression window.
        d_rej = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Optional update", idempotency_key="ev:rej", handoff_cfg=hcfg,
        )
        handoff_drafts.reject_draft(self.state_root, d_rej["id"], reason="not needed")
        d_again = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Optional update", idempotency_key="ev:rej", handoff_cfg=hcfg,
        )
        self.assertTrue(d_again.get("suppressed"))

        # Must-Fix #2: persisted repos stay enforced across edit/send, and mention is scanned by G1.
        d_repo = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Reproduced in internal-only-repo", trust_zone="public_oss",
            repos=["internal-only-repo"], handoff_cfg=hcfg,
        )
        self.assertFalse(d_repo["g1_scan"]["clean"])
        d_repo_ed = handoff_drafts.edit_draft(
            self.state_root, d_repo["id"], body="Still mentions internal-only-repo", handoff_cfg=hcfg,
        )
        self.assertFalse(d_repo_ed["g1_scan"]["clean"])
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, d_repo_ed["id"], confirm=True, sha256=d_repo_ed["payload_sha256"],
                sender=fake_sender, handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "trust_zone_violation")

        d_mention_leak = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Clean body", mention=["leak@example.com"], handoff_cfg=hcfg,
        )
        self.assertFalse(d_mention_leak["g1_scan"]["clean"])

        # Must-Fix #3: empty adapters list fails closed; forged CLI --channel-origin cannot bypass G2.
        empty_adapt_res = handoff_drafts.check_allowlist(
            "im", "group", "cid-allowed-group", {"allowed_targets": {"adapters": [], "groups": ["cid-allowed-group"]}},
        )
        self.assertFalse(empty_adapt_res["allowed"])

        forged = self.ok(
            "handoff", "draft",
            "--adapter", "im", "--target-kind", "group", "--target", "cid-forged",
            "--body", "Bypass attempt",
            "--channel-origin", json.dumps({"adapter": "im", "conversation_type": "group", "conversation_id": "cid-forged"}),
        )
        self.assertFalse(forged["g2_allowlist"]["allowed"])

        # Must-Fix #4: End-to-end HITL route (owner_dm -> actor_id u-alice) -> create_draft -> send_draft passes G2.
        (self.state_root / "identities.json").write_text(json.dumps({
            "alice": {"display_name": "Alice", "channels": {"im": {"actor_id": "u-alice", "conversation_id": "dm-alice"}}},
        }), encoding="utf-8")
        ids = handoff_routing.load_identities(self.state_root)
        day_dt = dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))
        route = handoff_routing.resolve_hitl_route(
            conf.delivery, "triage_decision", identities=ids, interactive_active=False, now_dt=day_dt,
        )
        self.assertEqual(route["target_address"]["target"], "u-alice")
        d_dm = handoff_drafts.create_draft(
            self.state_root,
            adapter=route["target_address"]["adapter"],
            target_kind=route["target_address"]["kind"],
            target=route["target_address"]["target"],
            body="Need triage decision",
            handoff_cfg=hcfg,
        )
        self.assertTrue(d_dm["g2_allowlist"]["allowed"])
        dm_sent = handoff_drafts.send_draft(
            self.state_root, d_dm["id"], confirm=True, sha256=d_dm["payload_sha256"],
            sender=fake_sender, handoff_cfg=hcfg,
        )
        self.assertTrue(dm_sent["sent"])

        # Must-Fix #6: Crash-recovery receipt check catches draft:<id> even when idempotency_key=None.
        d_crash = handoff_drafts.create_draft(
            self.state_root, adapter="im", target_kind="group", target="cid-allowed-group",
            body="Crash test", idempotency_key=None, handoff_cfg=hcfg,
        )
        with handoff_drafts.sent_log_path(self.state_root).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"receipt_id": "hr-prior", "idempotency_key": f"draft:{d_crash['id']}"}) + "\n")
        before_calls = len(sent_calls)
        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, d_crash["id"], confirm=True, sha256=d_crash["payload_sha256"],
                sender=fake_sender, handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "already_sent")
        self.assertEqual(len(sent_calls), before_calls)


class TestAC7DingTalkHandoffAdapter(DeliveryWorktreeTestBase):
    """[IN-e7bed4ee.AC7] DingTalk handoff sender adapter."""

    def test_ac7_dingtalk_sender_dry_run_confirm_and_failures(self):
        """[IN-e7bed4ee.AC7] Mentions, sanitize, dry-run, confirm, and failure/timeout never write receipt."""
        conf = cfg_mod.load(str(self.cfg_path))
        hcfg = conf.delivery["handoff"]
        draft = handoff_drafts.create_draft(
            self.state_root,
            adapter="dingtalk",
            target_kind="group",
            target="cid-allowed-group",
            body="Fix merged for IN-8697bc1f",
            mention=["熊朝洋"],
            idempotency_key="dt:1",
            handoff_cfg=hcfg,
        )

        captured_cmds = []

        def ok_runner(cmd, **kwargs):
            captured_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True, "processQueryKey": "pqk-99"}), stderr="")

        # Dry-run passes --dry-run and formats @mention without writing sent.jsonl.
        dry = handoff_drafts.send_draft(
            self.state_root, draft["id"], dry_run=True,
            sender=lambda d, dry_run=False: dt_sender.send(d, dry_run=dry_run, run_cmd=ok_runner),
            handoff_cfg=hcfg,
        )
        self.assertTrue(dry["dry_run"])
        self.assertIn("--dry-run", captured_cmds[-1])
        self.assertEqual(captured_cmds[-1][1:5], ["chat", "+messages-send", "--as=user", "--group=cid-allowed-group"])
        self.assertTrue(captured_cmds[-1][5].startswith("--text="))
        self.assertTrue(dry["preview"]["content"].startswith("@熊朝洋\n"))
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        # Timeout failure raises send_timeout and writes NO receipt.
        def timeout_runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, timeout=5)

        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
                sender=lambda d, dry_run=False: dt_sender.send(d, dry_run=dry_run, run_cmd=timeout_runner),
                handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "send_timeout")
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        # JSON error response raises send_failed and writes NO receipt.
        def err_json_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"errcode": 40001, "errmsg": "bad token"}), stderr="")

        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            handoff_drafts.send_draft(
                self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
                sender=lambda d, dry_run=False: dt_sender.send(d, dry_run=dry_run, run_cmd=err_json_runner),
                handoff_cfg=hcfg,
            )
        self.assertEqual(ctx.exception.code, "send_failed")
        self.assertFalse(handoff_drafts.sent_log_path(self.state_root).exists())

        # Confirmed real send succeeds and records receipt with external_ref.
        sent = handoff_drafts.send_draft(
            self.state_root, draft["id"], confirm=True, sha256=draft["payload_sha256"],
            sender=lambda d, dry_run=False: dt_sender.send(d, dry_run=dry_run, run_cmd=ok_runner),
            handoff_cfg=hcfg,
        )
        self.assertTrue(sent["sent"])
        self.assertIn("--yes", captured_cmds[-1])
        self.assertEqual(sent["receipt"]["external_ref"], "pqk-99")

        # Must-Fix #1 & #7: >250-char line + indentation + leading "- " bullet preserved & =-joined; flag-like target rejected.
        long_line = "- " + ("detail " * 40).strip()  # >270 chars, starts with "- "
        body_long = f"{long_line}\n    indented second line"
        d_long = handoff_drafts.create_draft(
            self.state_root, adapter="dingtalk", target_kind="group", target="cid-allowed-group",
            body=body_long, idempotency_key="dt:long", handoff_cfg=hcfg,
        )
        dry_long = handoff_drafts.send_draft(
            self.state_root, d_long["id"], dry_run=True,
            sender=lambda d, dry_run=False: dt_sender.send(d, dry_run=dry_run, run_cmd=ok_runner),
            handoff_cfg=hcfg,
        )
        self.assertGreater(len(dry_long["preview"]["content"]), 260)
        self.assertIn("\n    indented second line", dry_long["preview"]["content"])
        self.assertTrue(any(tok.startswith("--text=- ") for tok in captured_cmds[-1]))

        with self.assertRaises(handoff_drafts.HandoffError) as ctx:
            dt_sender.build_command({"target_kind": "group", "target": "--evil"}, "hello")
        self.assertEqual(ctx.exception.code, "usage")

class DingTalkSendCommandTests(unittest.TestCase):
    """The user-identity send uses the unified `dws chat +messages-send` with an id target."""

    def test_dm_and_group_use_messages_send_with_id_targets(self):
        dm = dt_sender.build_command({"target_kind": "dm", "target": "0332"}, "hi", dws_bin="dws",
                                     send_mode="cli")
        self.assertEqual(dm, ["dws", "chat", "+messages-send", "--as=user", "--user=0332", "--text=hi", dm[6], "--yes"])
        grp = dt_sender.build_command({"target_kind": "group", "target": "cid"}, "hi", dry_run=True,
                                      dws_bin="dws", send_mode="cli")
        self.assertEqual(grp, ["dws", "chat", "+messages-send", "--as=user", "--group=cid", "--text=hi", grp[6], "--dry-run"])

class DingTalkDmResolveRetryTests(unittest.TestCase):
    """A DM whose userId lookup misses is retried; other failures are not."""

    def _run(self, outcomes):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            rc, out = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
            return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="")
        return calls, runner

    def test_validation_miss_is_retried_then_sent(self):
        miss = json.dumps({"error": {"category": "validation", "code": 3}})
        calls, runner = self._run([(3, miss), (0, json.dumps({"ok": True}))])
        dt_sender.send({"target_kind": "dm", "target": "0332", "body": "hi"}, run_cmd=runner, send_mode="cli", sleep=lambda s: None)
        self.assertEqual(len(calls), 2)
        key = [tok for tok in calls[0] if tok.startswith("--idempotency-key=")]
        self.assertEqual(len(key), 1)
        self.assertEqual(calls[0], calls[1])  # the retry repeats the same key

    def test_non_json_exit_3_is_not_retried(self):
        calls, runner = self._run([(3, "plain failure")])
        with self.assertRaises(dt_sender.HandoffError):
            dt_sender.send({"target_kind": "dm", "target": "0332", "body": "hi"}, run_cmd=runner, send_mode="cli",
                           sleep=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_retries_stop_after_the_limit(self):
        miss = json.dumps({"error": {"category": "validation", "code": 3}})
        calls, runner = self._run([(3, miss)])
        with self.assertRaises(dt_sender.HandoffError):
            dt_sender.send({"target_kind": "dm", "target": "0332", "body": "hi"}, run_cmd=runner, send_mode="cli", sleep=lambda s: None)
        self.assertEqual(len(calls), dt_sender.RESOLVE_ATTEMPTS)

    def test_other_failures_and_groups_are_not_retried(self):
        calls, runner = self._run([(1, json.dumps({"error": {"category": "auth"}}))])
        with self.assertRaises(dt_sender.HandoffError):
            dt_sender.send({"target_kind": "dm", "target": "0332", "body": "hi"}, run_cmd=runner, send_mode="cli", sleep=lambda s: None)
        self.assertEqual(len(calls), 1)
        miss = json.dumps({"error": {"category": "validation", "code": 3}})
        calls, runner = self._run([(3, miss)])
        with self.assertRaises(dt_sender.HandoffError):
            dt_sender.send({"target_kind": "group", "target": "cid", "body": "hi"}, run_cmd=runner, send_mode="cli", sleep=lambda s: None)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
