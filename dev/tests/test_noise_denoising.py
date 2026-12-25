"""Tests for decision ledger and feedback/telemetry denoising (WI-89f2817d).

Uses isolated temporary directories, fake HOME, and temp git repos only.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
for _p in (
    REPO,
    REPO / "core" / "decisions",
    REPO / "core" / "hooks",
    REPO / "core" / "delivery-workflow",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import capture_ledger  # noqa: E402
import data as data_mod  # noqa: E402
import feedback as feedback_mod  # noqa: E402
import feedback_trigger  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import loome_decisions  # noqa: E402
import session_rules  # noqa: E402
import signals as signals_mod  # noqa: E402
import telemetry_triage  # noqa: E402
import work_items as work_items_mod  # noqa: E402


def _git_init(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=path, check=True)
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


class DecisionLedgerDenoisingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wi89f-ledger-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.proj = _git_init(self.tmp / "proj")
        (self.proj / ".loome" / "config").mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )
        self.wt = self.tmp / "autopilot" / "worktrees" / "proj-WI-12345678"
        _git_init(self.wt)
        (self.wt / ".loome" / "config").mkdir(parents=True)
        (self.wt / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8"
        )

    def test_capture_persists_source_and_filters_machine_and_autopilot_prompts(self) -> None:
        # Real user prompt with explicit source is captured and persists source.
        ok = capture_ledger.handle(
            "prompt",
            {
                "cwd": str(self.proj),
                "session_id": "s1",
                "turn_id": "t1",
                "source": "user",
                "prompt": "Keep the existing API contract unchanged.",
            },
            state_root=self.sr,
        )
        self.assertTrue(ok)

        # Machine sources rejected.
        for src in ("system", "loop_wakeup", "schedule_wakeup", "poll_event", "autopilot", "auto_continue", "subagent"):
            self.assertFalse(
                capture_ledger.handle(
                    "prompt",
                    {"cwd": str(self.proj), "session_id": "s1", "source": src, "prompt": "Proceed automatically."},
                    state_root=self.sr,
                ),
                src,
            )

        # Structural noise prefixes rejected even when source is omitted.
        for text in (
            "<t3_code_instructions>\ninternal\n</t3_code_instructions>",
            'Implement this ready work item up to "branch ready, not pushed".\n\nItem: WI-1',
            "Reproduce this reported bug. Do not fix it.\n\nItem: WI-2",
            "Your previous process stopped unexpectedly. Run `git status`.",
            "Automatic continuation (1/3): this run is not being sent for H4 acceptance yet.",
            '<USER_REQUEST>\nImplement this ready work item up to "branch ready, not pushed".\n</USER_REQUEST>',
        ):
            self.assertFalse(
                capture_ledger.handle(
                    "prompt",
                    {"cwd": str(self.proj), "session_id": "s1", "prompt": text},
                    state_root=self.sr,
                ),
                text[:40],
            )

        # Autopilot worktree excluded even for normal-looking prompts.
        self.assertFalse(
            capture_ledger.handle(
                "prompt",
                {"cwd": str(self.wt), "session_id": "s-wt", "prompt": "Fix the bug in module X."},
                state_root=self.sr,
            )
        )

        entries = ledger_mod.read_entries(self.sr, include_noise=True)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "user")
        self.assertEqual(entries[0]["text"], "Keep the existing API contract unchanged.")

    def test_mark_noise_reviewed_dry_run_and_apply_preserve_real_turns(self) -> None:
        now = ledger_mod.iso_now()
        rows = [
            {"id": "cap-real0001", "event": "user_prompt", "ts": now, "cwd": str(self.proj),
             "repo": "proj", "repo_kind": "project", "source": "user", "text": "Use SQLite WAL mode."},
            {"id": "cap-mach0001", "event": "user_prompt", "ts": now, "cwd": str(self.proj),
             "repo": "proj", "repo_kind": "project", "source": "autopilot", "text": "Run next task."},
            {"id": "cap-wt000001", "event": "user_prompt", "ts": now, "cwd": str(self.wt),
             "repo": "proj-WI-1", "repo_kind": "project", "text": "Do the work item."},
            {"id": "cap-pref0001", "event": "user_prompt", "ts": now, "cwd": str(self.proj),
             "repo": "proj", "repo_kind": "project", "text": "<t3_code_instructions>x</t3_code_instructions>"},
        ]
        for row in rows:
            ledger_mod.append_entry(self.sr, row)

        dry = ledger_mod.mark_noise_reviewed(self.sr, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["matched"], 3)
        self.assertEqual(dry["marked_count"], 0)
        self.assertEqual(dry["reasons"], {"machine_source": 1, "autopilot_worktree": 1, "noise_prefix": 1})
        self.assertEqual(ledger_mod.load_cursor(self.sr)["reviewed_ids"], [])

        applied = ledger_mod.mark_noise_reviewed(self.sr, dry_run=False)
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["marked_count"], 3)
        reviewed = set(ledger_mod.load_cursor(self.sr)["reviewed_ids"])
        self.assertEqual(reviewed, {"cap-mach0001", "cap-wt000001", "cap-pref0001"})

        # Raw ledger stays append-only; real turn remains unreviewed.
        self.assertEqual(len(ledger_mod.read_entries(self.sr, include_noise=True)), 4)
        self.assertEqual([e["id"] for e in ledger_mod.read_entries(self.sr, include_noise=False)], ["cap-real0001"])

        # CLI `loome decisions mark-noise --dry-run` works cleanly.
        self.assertEqual(loome_decisions.main(["mark-noise", "--state-root", str(self.sr), "--dry-run"]), 0)


class FeedbackAndTelemetryDenoisingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wi89f-fb-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.user_root = self.home / ".loome"
        (self.user_root / "local").mkdir(parents=True)
        (self.user_root / "local" / "environment.json").write_text(
            json.dumps({"delivery": {"pipeline": {"sessions": True}}}), encoding="utf-8"
        )
        self.main_repo = _git_init(self.tmp / "main-repo")
        (self.main_repo / ".loome" / "config").mkdir(parents=True)
        (self.main_repo / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo", "pipeline": {"preset": "full@1"}}}),
            encoding="utf-8",
        )
        self.linked_wt = self.tmp / "linked-wt"
        subprocess.run(
            ["git", "-C", str(self.main_repo), "worktree", "add", "-q", "-b", "feat/wt", str(self.linked_wt), "main"],
            check=True,
        )
        self.db_path = self.tmp / "store"
        self.db = data_mod.Data(str(self.db_path))
        self.db.ensure()

    def test_canonical_project_key_and_autopilot_worktree_skip_trigger(self) -> None:
        # Linked worktree resolves to the main repo root.
        self.assertEqual(
            signals_mod.resolve_canonical_repo_root(self.linked_wt),
            self.main_repo.resolve(),
        )
        conf_wt = SimpleNamespace(root=self.linked_wt, project="demo")
        conf_main = SimpleNamespace(root=self.main_repo, project="demo")
        self.assertEqual(feedback_mod._project_key(conf_wt), feedback_mod._project_key(conf_main))

        # Standalone clone under /autopilot/worktrees/ keys by project slug.
        auto_wt = self.tmp / "autopilot" / "worktrees" / "demo-WI-99"
        _git_init(auto_wt)
        self.assertEqual(feedback_mod._project_key(SimpleNamespace(root=auto_wt, project="demo")), "project:demo")

        # feedback_trigger skips autopilot worktrees entirely.
        self.assertIsNone(feedback_trigger.decide(str(auto_wt), core=REPO / "core", user_root=self.user_root))

        # Linked worktree trigger plan keys by the main repository root (no per-worktree trigger-* leak).
        (self.linked_wt / ".loome" / "config").mkdir(parents=True, exist_ok=True)
        (self.linked_wt / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo", "pipeline": {"preset": "full@1"}}}),
            encoding="utf-8",
        )
        plan = feedback_trigger.decide(str(self.linked_wt), core=REPO / "core", user_root=self.user_root)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["project"], str(self.main_repo.resolve()))

    def test_gc_trigger_files_removes_stale_unlocked_only(self) -> None:
        fdir = self.sr / "feedback"
        fdir.mkdir(parents=True, mode=0o700)
        now = time.time()
        old = now - 10 * 86_400

        stale_files = [fdir / "trigger-stale01.lock", fdir / "trigger-stale01.json", fdir / "trigger-stale01.status.json"]
        fresh_files = [fdir / "trigger-fresh01.lock", fdir / "trigger-fresh01.json"]
        locked_files = [fdir / "trigger-lock001.lock", fdir / "trigger-lock001.json"]

        for p in stale_files + locked_files:
            p.write_text("{}\n", encoding="utf-8")
            os.utime(p, (old, old))
        for p in fresh_files:
            p.write_text("{}\n", encoding="utf-8")
            os.utime(p, (now, now))

        fd = os.open(str(locked_files[0]), os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        removed = signals_mod.gc_trigger_files(self.sr, max_age_days=7, now=now)
        self.assertEqual(removed, 3)
        self.assertTrue(all(not p.exists() for p in stale_files))
        self.assertTrue(all(p.exists() for p in fresh_files))
        self.assertTrue(all(p.exists() for p in locked_files))

    def test_tool_error_strips_created_at_timestamp(self) -> None:
        a = signals_mod.validate_event({
            "at": "2026-12-25T00:00:00Z",
            "kind": "tool_error",
            "session": "s1",
            "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "python3 foo.py"},
            "detail": "Bash: Exit code 1 Created At: 2026-12-25T01:02:03Z boom",
        })
        b = signals_mod.validate_event({
            "at": "2026-12-25T00:01:00Z",
            "kind": "tool_error",
            "session": "s2",
            "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "python3 foo.py"},
            "detail": "Bash: Exit code 1 Created At: 2026-12-25T09:08:07.123+08:00 boom",
        })
        self.assertNotIn("Created At", a["detail"])
        self.assertEqual(a["detail"], b["detail"])
        self.assertEqual(a["fingerprint"], b["fingerprint"])

    def test_reconcile_filters_bash_exit1_splits_backlog_and_respects_keep_gate(self) -> None:
        now = dt.datetime(2026, 12, 25, 6, 0, 0, tzinfo=dt.timezone.utc)
        old_ts = (now - dt.timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        new_ts = (now - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Seed a decision without a check (historical backlog).
        self.db.add("decision", data={"title": "Legacy decision", "status": "decided", "project": "demo"})

        # Seed noisy Bash exit_1 events (3 events across 2 sessions -> crosses threshold).
        for i, sess in enumerate(("s1", "s2", "s3")):
            signals_mod.append_event(self.sr, {
                "at": old_ts if i == 0 else new_ts,
                "host": "claude",
                "session": sess,
                "repo": "main-repo",
                "kind": "tool_error",
                "features": {"tool": "Bash", "error_class": "tool_error", "command_head": "grep foo"},
                "detail": "Bash: Exit code 1 no matches",
            }, now_dt=now)

        # Seed a permission signal and archive its telemetry item with reason_code="keep_gate".
        perm_fp = signals_mod.fingerprint("permission", {"tool": "Bash", "mech": "permission", "command_head": "git push"})
        for sess in ("s1", "s2", "s3"):
            signals_mod.append_event(self.sr, {
                "at": new_ts,
                "host": "claude",
                "session": sess,
                "repo": "main-repo",
                "kind": "permission",
                "features": {"tool": "Bash", "mech": "permission", "command_head": "git push"},
                "detail": "permission requested for Bash (git push)",
            }, now_dt=now)

        q = work_items_mod.WorkItems(self.db, "demo", None)
        perm_item = q.add(SimpleNamespace(
            source="telemetry", ref=f"fp:{perm_fp}", title="[permission] git push",
            summary="Signal group", requester="reconcile", assignee=None, type="bug",
            bucket="telemetry", visibility="private", status="intake", repo=["main-repo"],
            priority=None, link=[], received_at=old_ts, due=None, trigger=None,
            derived_from=[], depends_on=[], subject_version=None, by="reconcile",
        ))
        q.archive(perm_item["id"], by="owner", reason="intentional human gate", reason_code="keep_gate",
                  now_dt=now - dt.timedelta(hours=3))

        # WorkItems.add() refuses to reopen an item archived with keep_gate even on newer event.
        re_add = q.add(SimpleNamespace(
            source="telemetry", ref=f"fp:{perm_fp}", title="[permission] git push",
            summary="recurred", requester="reconcile", assignee=None, type="bug",
            bucket="telemetry", visibility="private", status="intake", repo=["main-repo"],
            priority=None, link=[], received_at=new_ts, due=None, trigger=None,
            derived_from=[], depends_on=[], subject_version=None, by="reconcile",
        ))
        self.assertEqual(re_add["status"], "archived")
        self.assertFalse(re_add.get("reopened", False))

        # Seed a stale autopilot worktree entry in last-reconcile.json to verify pruning.
        rec_path = feedback_mod.last_reconcile_path(self.sr)
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        rec_path.write_text(json.dumps({
            "at": old_ts,
            "projects": {
                "/tmp/x/.loome/local/autopilot/worktrees/old-WI-1": {"at": old_ts, "pending_review_count": 99},
                "/tmp/keep-other-project": {"at": old_ts, "pending_review_count": 1},
            },
        }), encoding="utf-8")

        conf = SimpleNamespace(
            root=self.main_repo,
            path=None,
            project="demo",
            workdir=self.sr / "requirements",
            rules_path=None,
            delivery={"project": "demo", "pipeline": {"preset": "full@1"}},
        )
        # Disable live host transcript collection in this unit test; we seed events directly.
        (self.user_root / "local" / "environment.json").write_text(
            json.dumps({"delivery": {"pipeline": {"sessions": False}}}), encoding="utf-8"
        )
        res = feedback_mod.reconcile(
            conf, self.db, self.sr,
            user_root=self.user_root,
            env={"HOME": str(self.home)},
            now_dt=now,
        )

        # Bash exit_1 was NOT promoted to intake.
        self.assertEqual(res["intake"]["created"], [])
        # keep_gate permission signal was NOT reopened and NOT resurfaced in audit/derive actions.
        self.assertEqual(q.load(perm_item["id"])[0]["status"], "archived")
        act_map = {a["action"]: a for a in res["next_actions"]}
        self.assertNotIn("audit_permission_prompts", act_map)
        self.assertNotIn("derive_checks_from_signals", act_map)
        # Historical decisions_without_checks is split into backlog counts, not active pending_review_count.
        self.assertEqual(res["pending_review_count"], 0)
        self.assertEqual(res["backlog_review_count"], 1)
        self.assertEqual(res["backlog_counts"], {"derive_checks_for_decisions": 1})
        self.assertTrue(act_map["derive_checks_for_decisions"]["backlog"])

        # last-reconcile.json pruned stale autopilot worktree key and preserved real project keys.
        saved = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertNotIn("/tmp/x/.loome/local/autopilot/worktrees/old-WI-1", saved["projects"])
        self.assertIn("/tmp/keep-other-project", saved["projects"])
        self.assertIn(str(self.main_repo.resolve()), saved["projects"])

        # session_rules stays quiet when only historical backlog exists.
        old_home, old_sr = os.environ.get("HOME"), os.environ.get("LOOME_STATE_ROOT")
        os.environ["HOME"] = str(self.home)
        os.environ["LOOME_STATE_ROOT"] = str(self.sr)
        try:
            notice, _ = session_rules.feedback_notice(str(self.main_repo), core=REPO / "core")
        finally:
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home
            if old_sr is None:
                os.environ.pop("LOOME_STATE_ROOT", None)
            else:
                os.environ["LOOME_STATE_ROOT"] = old_sr
        self.assertNotIn("Feedback review:", notice or "")

    def test_declining_permission_proposal_archives_with_keep_gate(self) -> None:
        q = work_items_mod.WorkItems(self.db, "demo", None)
        item = q.add(SimpleNamespace(
            source="telemetry", ref="fp:permabc123", title="[permission] Bash: git push",
            summary="Signal group fp:permabc123: 3 events across 2 session(s) (hosts: claude).",
            requester="reconcile", assignee=None, type="bug", bucket="telemetry",
            visibility="private", status="intake", repo=["loome"], priority=None, link=[],
            received_at="2026-12-25T00:00:00Z", due=None, trigger=None,
            derived_from=[], depends_on=[], subject_version=None, by="reconcile",
        ))
        res = telemetry_triage.apply_proposal_answer(
            q,
            {"cluster_key": "permission:bash:loome", "cluster_ref": "telemetry-cluster:aaa",
             "member_ids": [item["id"]]},
            "decline",
            by="owner",
            text="Keep gate",
        )
        self.assertEqual(res["archived_ids"], [item["id"]])
        loaded = q.load(item["id"])[0]
        self.assertEqual(loaded["status"], "archived")
        self.assertEqual(loaded["reason_code"], "keep_gate")


if __name__ == "__main__":
    unittest.main()
