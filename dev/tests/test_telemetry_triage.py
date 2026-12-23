"""Tests for structural telemetry triage, clustering, and low-priority auto-promotion (WI-14019d7b)."""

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
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
DW = ROOT / "core" / "delivery-workflow"
for _p in (str(ROOT), str(DW)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import telemetry_triage  # noqa: E402
import work_items  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402

NOW = dt.datetime(2026, 12, 24, 2, 0, 0, tzinfo=dt.timezone.utc)


def _add_item(
    q: work_items.WorkItems,
    *,
    ref: str,
    title: str,
    summary: str = "",
    source: str = "telemetry",
    bucket: str | None = None,
    repos: list[str] | None = None,
    priority: str | None = None,
    kind: str = "bug",
    received_at: str | None = None,
) -> dict:
    return q.add(SimpleNamespace(
        source=source,
        ref=ref,
        title=title,
        summary=summary,
        bucket=bucket,
        type=kind,
        kind=kind,
        repo=repos or [],
        priority=priority,
        requester="reconcile" if source == "telemetry" else "owner",
        assignee=None,
        link=[],
        received_at=received_at or NOW.isoformat(),
        due=None,
        trigger=None,
        by="test",
        status="intake",
        visibility="private",
        parent=None,
        channel_origin=None,
        callback=[],
        input_id=None,
        subject_version=None,
        derived_from=[],
        depends_on=[],
        blocks_release=[],
        warns_release=[],
        pre_release=[],
        pre_release_mode=None,
    ))


class TelemetryTriageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-tel-triage-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sr = self.tmp / "state"
        self.sr.mkdir(parents=True)
        self.db_path = self.tmp / "store"
        self.db = data_mod.Data(str(self.db_path))
        self.db.ensure()
        self.q = work_items.WorkItems(self.db, "loome", None)

    def test_parse_signal_header_extracts_canonical_fields(self) -> None:
        item = {
            "title": "[tool_error] Bash: Exit code 127 command not found",
            "summary": "Signal group fp:abc123: 7 events across 3 session(s) (hosts: claude, codex). Detail: boom",
        }
        parsed = telemetry_triage.parse_signal_header(item)
        self.assertEqual(parsed["kind"], "tool_error")
        self.assertEqual(parsed["component"], "bash")
        self.assertEqual(parsed["hosts"], ["claude", "codex"])
        self.assertEqual(parsed["event_count"], 7)

    def test_parse_signal_header_handles_hook_and_plain_titles(self) -> None:
        item = {
            "title": "[tool_error] hook signal_hook took 3.0s (exit 0) on PostToolUse Bash",
            "summary": "Signal group fp:def456: 2 events across 1 session(s) (hosts: unknown).",
        }
        parsed = telemetry_triage.parse_signal_header(item)
        self.assertEqual(parsed["kind"], "tool_error")
        self.assertEqual(parsed["component"], "hook")
        self.assertEqual(parsed["hosts"], [])
        self.assertEqual(parsed["event_count"], 2)

        plain = telemetry_triage.parse_signal_header({"title": "plain note", "summary": ""})
        self.assertEqual(plain["kind"], "unknown")
        self.assertEqual(plain["component"], "general")
        self.assertEqual(plain["event_count"], 1)

    def test_auto_archive_fixed_disabled_host_and_stale(self) -> None:
        stale = _add_item(
            self.q,
            ref="fp:stale1",
            title="[tool_error] Bash: old error",
            summary="Signal group fp:stale1: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at="2026-10-01T00:00:00+00:00",
        )
        disabled = _add_item(
            self.q,
            ref="fp:dis1",
            title="[tool_error] Bash: disabled host only",
            summary="Signal group fp:dis1: 3 events across 1 session(s) (hosts: old-host).",
            repos=["loome"],
        )
        mixed = _add_item(
            self.q,
            ref="fp:mix1",
            title="[tool_error] Bash: mixed hosts",
            summary="Signal group fp:mix1: 4 events across 2 session(s) (hosts: old-host, claude).",
            repos=["loome"],
        )
        fixed = _add_item(
            self.q,
            ref="fp:fix1",
            title="[tool_error] Bash: already fixed",
            summary="Signal group fp:fix1: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        self.q.mutate(fixed["id"], lambda it: it.__setitem__("fixed_in", "1.2.3") or {})

        dry = telemetry_triage.triage(
            self.q,
            sr=self.sr,
            config={"disabled_hosts": ["old-host"], "stale_days": 30},
            apply=False,
            now_dt=NOW,
        )
        self.assertTrue(dry["dry_run"])
        archived_ids = {a["id"] for a in dry["archived"]}
        self.assertEqual(archived_ids, {stale["id"], disabled["id"], fixed["id"]})
        self.assertNotIn(mixed["id"], archived_ids)
        # Dry run must not mutate the store.
        self.assertEqual(self.q.load(disabled["id"])[0]["status"], "intake")

        live = telemetry_triage.triage(
            self.q,
            sr=self.sr,
            config={"disabled_hosts": ["old-host"], "stale_days": 30},
            apply=True,
            now_dt=NOW,
        )
        self.assertFalse(live["dry_run"])
        self.assertEqual(self.q.load(stale["id"])[0]["status"], "archived")
        self.assertEqual(self.q.load(disabled["id"])[0]["status"], "archived")
        self.assertEqual(self.q.load(fixed["id"])[0]["status"], "archived")
        # Mixed-host item was clustered and promoted at P3, then archived as clustered.
        self.assertEqual(len(live["promoted"]), 1)
        self.assertEqual(live["promoted"][0]["member_ids"], [mixed["id"]])
        self.assertEqual(live["promoted"][0]["priority"], "P3")

    def test_clusters_similar_loome_signals_at_p3_below_business_work(self) -> None:
        m1 = _add_item(
            self.q,
            ref="fp:h1",
            title="[tool_error] hook signal_hook took 3.0s on PostToolUse",
            summary="Signal group fp:h1: 5 events across 2 session(s) (hosts: claude).",
            repos=["loome"],
        )
        m2 = _add_item(
            self.q,
            ref="fp:h2",
            title="[tool_error] hook commit_gate took 4.0s on PreToolUse",
            summary="Signal group fp:h2: 3 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        biz = _add_item(
            self.q,
            ref="biz-1",
            title="Business P2 improvement",
            source="manual",
            bucket="work",
            kind="improvement",
            repos=["loome"],
            priority="P2",
        )
        self.q.decide(SimpleNamespace(
            id=biz["id"], decision="accept", by="owner", priority="P2", reason="business",
            duplicate_of=None, auto_start=True, due=None, revisit_at=None, trigger=None,
            clear_trigger=False, waiting_on=None, repro=None, fixed_in=None, queue_repro=False,
        ))

        res = telemetry_triage.triage(
            self.q, sr=self.sr, config={"max_active_clusters": 1, "priority": "P3"}, apply=True, now_dt=NOW,
        )
        self.assertEqual(res["counts"]["promoted"], 1)
        promo = res["promoted"][0]
        self.assertEqual(promo["cluster_key"], "tool_error:hook:loome")
        self.assertEqual(promo["item_count"], 2)
        self.assertEqual(promo["total_events"], 8)
        self.assertEqual(promo["priority"], "P3")
        self.assertTrue(promo["auto_start"])

        # Both member telemetry items are archived into the cluster.
        self.assertEqual(self.q.load(m1["id"])[0]["status"], "archived")
        self.assertEqual(self.q.load(m2["id"])[0]["status"], "archived")

        # Business P2 ALWAYS ranks ahead of the P3 telemetry cluster in ready/auto_start order.
        ready_list = self.q.list(None, None, ready=True, auto_start=True)
        self.assertEqual([r["id"] for r in ready_list], [biz["id"], promo["id"]])
        self.assertEqual(self.q.next()["id"], biz["id"])

        # Re-running is idempotent: no duplicate cluster promoted.
        again = telemetry_triage.triage(
            self.q, sr=self.sr, config={"max_active_clusters": 1, "priority": "P3"}, apply=True, now_dt=NOW,
        )
        self.assertEqual(again["counts"]["promoted"], 0)

    def test_max_active_clusters_cap_and_non_auto_repo_deferral(self) -> None:
        _add_item(
            self.q,
            ref="fp:ws1",
            title="[tool_error] Bash: workspace only",
            summary="Signal group fp:ws1: 2 events across 1 session(s) (hosts: claude).",
            repos=["workspace"],
        )
        _add_item(
            self.q,
            ref="fp:l1",
            title="[tool_error] Bash: loome bash error",
            summary="Signal group fp:l1: 6 events across 2 session(s) (hosts: claude).",
            repos=["loome"],
        )
        _add_item(
            self.q,
            ref="fp:l2",
            title="[tool_error] Read: loome read error",
            summary="Signal group fp:l2: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )

        res = telemetry_triage.triage(
            self.q, sr=self.sr, config={"max_active_clusters": 1}, apply=True, now_dt=NOW,
        )
        self.assertEqual(res["counts"]["promoted"], 1)
        self.assertEqual(res["promoted"][0]["cluster_key"], "tool_error:bash:loome")
        reasons = {d["cluster_key"]: d["reason"] for d in res["deferred"]}
        self.assertEqual(reasons["tool_error:read:loome"], "cap_reached")
        self.assertEqual(reasons["tool_error:bash:workspace"], "non_auto_repo")

    def test_proposal_kind_opens_single_deduplicated_hitl_item(self) -> None:
        _add_item(
            self.q,
            ref="fp:p1",
            title="[permission_denial] Bash: denied git push",
            summary="Signal group fp:p1: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        _add_item(
            self.q,
            ref="fp:p2",
            title="[permission_denial] Bash: denied chmod",
            summary="Signal group fp:p2: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )

        opener = lambda **kw: hitl.open_item(self.sr, **kw)  # noqa: E731
        res1 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=NOW, hitl_open=opener,
        )
        self.assertEqual(res1["counts"]["promoted"], 0)
        self.assertEqual(res1["counts"]["proposals"], 1)
        self.assertFalse(res1["proposals"][0]["already_open"])
        self.assertIsNotNone(res1["proposals"][0]["hitl_id"])

        res2 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=NOW, hitl_open=opener,
        )
        self.assertEqual(res2["counts"]["proposals"], 1)
        self.assertTrue(res2["proposals"][0]["already_open"])
        self.assertEqual(len(hitl.list_items(self.sr, status="open")), 1)

    def test_autopilot_config_validates_telemetry_triage(self) -> None:
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True)
        cfg_path = cfg_dir / "autopilot.json"

        defaults = autopilot_config.load(self.sr)
        self.assertEqual(defaults["telemetry_triage"]["priority"], "P3")
        self.assertTrue(defaults["telemetry_triage"]["enabled"])

        cfg_path.write_text(json.dumps({"telemetry_triage": {"priority": "P9"}}), encoding="utf-8")
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.sr)

        cfg_path.write_text(json.dumps({"telemetry_triage": {"stale_days": 0}}), encoding="utf-8")
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.sr)

        cfg_path.write_text(json.dumps({"telemetry_triage": {"disabled_hosts": "old"}}), encoding="utf-8")
        with self.assertRaises(autopilot_config.AutopilotConfigError):
            autopilot_config.load(self.sr)

    def test_autopilot_tick_runs_telemetry_triage_periodically(self) -> None:
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "autopilot.json").write_text(
            json.dumps({
                "enabled": True,
                "admission": {"enabled": False},
                "ready_reconcile": {"enabled": False},
                "branch_sync": {"enabled": False},
                "worktree_gc": {"enabled": False},
                "telemetry_triage": {"enabled": True, "interval_s": 3600},
            }),
            encoding="utf-8",
        )
        calls: list[dict] = []

        def fake_triage(**kw):
            calls.append(kw)
            return {
                "priority": "P3",
                "counts": {"scanned": 1, "archived": 0, "clusters": 1, "promoted": 1, "proposals": 0, "deferred": 0},
                "promoted": [{"cluster_ref": "telemetry-cluster:abc"}],
                "proposals": [],
            }

        fake_reader = SimpleNamespace(read=lambda: {}, boot_time=lambda: "boot-1")
        fake_launcher = lambda _args, _name: os.getpid()  # noqa: E731

        out1 = autopilot.tick(
            self.sr, now=NOW, reader=fake_reader, launcher=fake_launcher, sched_cfg={},
            intake_telemetry_triage=fake_triage,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(out1["telemetry_triage"]["priority"], "P3")
        self.assertEqual(out1["telemetry_triage"]["promoted"], ["telemetry-cluster:abc"])

        # Within interval_s, not run again.
        out2 = autopilot.tick(
            self.sr, now=NOW + dt.timedelta(seconds=60), reader=fake_reader, launcher=fake_launcher,
            sched_cfg={}, intake_telemetry_triage=fake_triage,
        )
        self.assertEqual(len(calls), 1)
        self.assertIsNone(out2["telemetry_triage"])

        # After interval_s, runs again.
        autopilot.tick(
            self.sr, now=NOW + dt.timedelta(seconds=3601), reader=fake_reader, launcher=fake_launcher,
            sched_cfg={}, intake_telemetry_triage=fake_triage,
        )
        self.assertEqual(len(calls), 2)

    def test_cli_triage_telemetry_dry_run_and_apply(self) -> None:
        _add_item(
            self.q,
            ref="fp:cli1",
            title="[tool_error] Bash: cli test",
            summary="Signal group fp:cli1: 3 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        proj_cfg = self.tmp / "project.json"
        proj_cfg.write_text(json.dumps({"delivery": {"project": "loome"}}), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.tmp), "LOOME_STATE_ROOT": str(self.sr)}

        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(DW / "delivery.py"), "--db", str(self.db_path),
                 "--config", str(proj_cfg), "work-item", *args],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            return json.loads(proc.stdout)

        dry = run_cli("triage-telemetry", "--dry-run", "--no-sync")
        self.assertTrue(dry["data"]["dry_run"])
        self.assertEqual(dry["data"]["counts"]["promoted"], 1)

        applied = run_cli("triage-telemetry", "--priority", "P3", "--no-sync")
        self.assertFalse(applied["data"]["dry_run"])
        self.assertEqual(applied["data"]["counts"]["promoted"], 1)


if __name__ == "__main__":
    unittest.main()
