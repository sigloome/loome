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
import config as config_mod  # noqa: E402
import data as data_mod  # noqa: E402
import delivery  # noqa: E402
import feedback as feedback_mod  # noqa: E402
import signals  # noqa: E402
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



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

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

        single_tok = telemetry_triage.parse_signal_header({"title": "[tool_error] Bash", "summary": ""})
        self.assertEqual(single_tok["kind"], "tool_error")
        self.assertEqual(single_tok["component"], "bash")

    def test_effective_config_single_source_of_truth_and_isolation(self) -> None:
        self.assertEqual(
            set(telemetry_triage.DEFAULT_CONFIG["proposal_kinds"]),
            {"permission", "nudge", "decision_conflict"},
        )
        for kind in telemetry_triage.DEFAULT_CONFIG["proposal_kinds"]:
            self.assertIn(kind, signals.KINDS)

        eff = telemetry_triage.effective_config({"enabled": False, "slots": {"max": 2}})
        # Must NOT misread top-level autopilot `enabled` as `telemetry_triage.enabled`.
        self.assertTrue(eff["enabled"])
        eff["disabled_hosts"].append("mutated-host")
        self.assertEqual(autopilot_config.DEFAULTS["telemetry_triage"]["disabled_hosts"], [])
        self.assertEqual(telemetry_triage.DEFAULT_CONFIG["disabled_hosts"], [])

        # Idempotency: passing effective_config() output back into effective_config() must preserve all fields.
        custom = {
            "enabled": False,
            "interval_s": 1200,
            "priority": "P2",
            "stale_days": 14,
            "disabled_hosts": ["codex"],
            "auto_promote_repos": ["loome", "other"],
            "proposal_kinds": ["permission"],
            "min_cluster_items": 2,
            "max_active_clusters": 3,
        }
        once = telemetry_triage.effective_config(custom)
        twice = telemetry_triage.effective_config(once)
        self.assertEqual(once, custom)
        self.assertEqual(twice, custom)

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
        stale_entry = [a for a in live["archived"] if a["id"] == stale["id"]][0]
        self.assertEqual(stale_entry["ref"], "fp:stale1")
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
        p1 = _add_item(
            self.q,
            ref="fp:p1",
            title="[permission] Bash: denied git push",
            summary="Signal group fp:p1: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        p2 = _add_item(
            self.q,
            ref="fp:p2",
            title="[permission] Bash: denied chmod",
            summary="Signal group fp:p2: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        _add_item(
            self.q,
            ref="fp:n1",
            title="[nudge] Bash: rule reminder",
            summary="Signal group fp:n1: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )

        opener = lambda **kw: _open_legacy_hitl(self.sr, now=NOW, **kw)  # noqa: E731
        res1 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=NOW, hitl_open=opener,
        )
        self.assertEqual(res1["counts"]["promoted"], 0)
        self.assertEqual(res1["counts"]["proposals"], 2)
        for p in res1["proposals"]:
            self.assertFalse(p["already_open"])
            self.assertFalse(p["suppressed"])
            self.assertIsNotNone(p["hitl_id"])

        open_hitl = hitl.list_items(self.sr, status="open")
        self.assertEqual(len(open_hitl), 2)
        for hitem in open_hitl:
            self.assertFalse(hitl.is_notice(hitem))
            self.assertEqual(hitem["choices"], ["accept", "decline"])

        # Re-running while open deduplicates.
        res2 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=NOW, hitl_open=opener,
        )
        self.assertTrue(all(p["already_open"] for p in res2["proposals"]))
        self.assertEqual(len(hitl.list_items(self.sr, status="open")), 2)

        # Closing a proposal suppresses re-opening when no newer signal arrived.
        perm_hitl = [h for h in open_hitl if (h.get("origin") or {}).get("cluster_key") == "permission:bash:loome"][0]
        hitl.answer(self.sr, perm_hitl["id"], "decline", by="owner")
        closed_perm = hitl.get(self.sr, perm_hitl["id"])
        closed_perm_dt = dt.datetime.fromisoformat(str(closed_perm["updated_at"]).replace("Z", "+00:00"))
        pre_close_perm_ts = (closed_perm_dt - dt.timedelta(seconds=5)).isoformat()
        for item_id in (p1["id"], p2["id"]):
            self.q.mutate(item_id, lambda row, ts=pre_close_perm_ts: row.__setitem__("updated_at", ts) or {})
        res3 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=closed_perm_dt, hitl_open=opener,
        )
        perm_prop3 = [p for p in res3["proposals"] if p["cluster_key"] == "permission:bash:loome"][0]
        self.assertFalse(perm_prop3["already_open"])
        self.assertTrue(perm_prop3["suppressed"])
        self.assertIsNone(perm_prop3["hitl_id"])

        # A newer signal arriving AFTER the closed proposal's updated_at re-opens a fresh proposal.
        future_ts = (closed_perm_dt + dt.timedelta(seconds=60)).isoformat()
        self.q.mutate(p1["id"], lambda it: it.__setitem__("updated_at", future_ts) or {})
        res4 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=closed_perm_dt + dt.timedelta(seconds=65), hitl_open=opener,
        )
        perm_prop4 = [p for p in res4["proposals"] if p["cluster_key"] == "permission:bash:loome"][0]
        self.assertFalse(perm_prop4["suppressed"])
        self.assertIsNotNone(perm_prop4["hitl_id"])

    def test_proposal_suppressed_while_cluster_active_owner_held_and_pre_close(self) -> None:
        _add_item(
            self.q,
            ref="fp:p_active1",
            title="[permission] Bash: denied git push",
            summary="Signal group fp:p_active1: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=NOW.isoformat(),
        )
        opener = lambda **kw: _open_legacy_hitl(self.sr, now=NOW, **kw)  # noqa: E731
        res1 = telemetry_triage.triage(self.q, sr=self.sr, apply=True, now_dt=NOW, hitl_open=opener)
        self.assertEqual(res1["counts"]["proposals"], 1)
        h_id = res1["proposals"][0]["hitl_id"]
        hitl.answer(self.sr, h_id, "accept", by="owner")
        applied = telemetry_triage.apply_proposal_answer(
            self.q, hitl.get(self.sr, h_id)["origin"], "accept", by="owner", now_dt=NOW,
        )
        cluster_id = applied["promoted_id"]
        self.assertEqual(self.q.load(cluster_id)[0]["status"], "ready")

        # 1. Signal arriving while cluster is active (`ready`) must be suppressed.
        t_while_active = NOW + dt.timedelta(seconds=30)
        p2 = _add_item(
            self.q,
            ref="fp:p_active2",
            title="[permission] Bash: denied git push again",
            summary="Signal group fp:p_active2: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=t_while_active.isoformat(),
        )
        res_active = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=t_while_active, hitl_open=opener,
        )
        self.assertTrue(res_active["proposals"][0]["suppressed"])
        self.assertIsNone(res_active["proposals"][0]["hitl_id"])

        # 2. Signal while cluster is owner-held (`needs_info`) must also be suppressed.
        self.q.mutate(cluster_id, lambda it: it.__setitem__("status", "needs_info") or {})
        res_held = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=t_while_active, hitl_open=opener,
        )
        self.assertTrue(res_held["proposals"][0]["suppressed"])
        self.assertIsNone(res_held["proposals"][0]["hitl_id"])

        # 3. After cluster closes, pre-close signal (even though > proposal.created_at) stays suppressed.
        self.q.mutate(cluster_id, lambda it: it.__setitem__("status", "ready") or {})
        self.q.start(SimpleNamespace(id=cluster_id, by="autopilot", force=False), self.tmp, self.tmp)
        self.q.complete(SimpleNamespace(id=cluster_id, by="autopilot", result="fixed"))
        closed_dt = telemetry_triage._closed_cluster_dt(self.q.load(cluster_id)[0])
        self.assertIsNotNone(closed_dt)
        pre_close_ts = (closed_dt - dt.timedelta(seconds=5)).isoformat()
        self.q.mutate(p2["id"], lambda it: it.__setitem__("updated_at", pre_close_ts) or {})
        res_pre = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=closed_dt, hitl_open=opener,
        )
        self.assertTrue(res_pre["proposals"][0]["suppressed"])
        self.assertIsNone(res_pre["proposals"][0]["hitl_id"])

        # 4. Signal arriving strictly AFTER cluster closed opens a fresh wave proposal.
        post_close_ts = (closed_dt + dt.timedelta(seconds=5)).isoformat()
        self.q.mutate(p2["id"], lambda it: it.__setitem__("updated_at", post_close_ts) or {})
        res_post = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=closed_dt + dt.timedelta(seconds=10), hitl_open=opener,
        )
        self.assertFalse(res_post["proposals"][0]["suppressed"])
        self.assertIsNotNone(res_post["proposals"][0]["hitl_id"])

    def test_proposal_state_propagates_hitl_security_errors(self) -> None:
        items_file = hitl.items_path(self.sr)
        items_file.parent.mkdir(parents=True, exist_ok=True)
        real_file = self.tmp / "outside.jsonl"
        real_file.write_text("", encoding="utf-8")
        items_file.symlink_to(real_file)
        with self.assertRaises(hitl.HitlError):
            telemetry_triage.triage(self.q, sr=self.sr, apply=False, now_dt=NOW)

    def test_decision_branches_owner_held_and_wave_repromotion(self) -> None:
        # 1. invalid priority raises WorkItemError
        with self.assertRaises(work_items.WorkItemError):
            telemetry_triage.triage(self.q, sr=self.sr, config={"priority": "P9"}, apply=False, now_dt=NOW)

        # 2. unscoped + below_threshold
        _add_item(
            self.q,
            ref="fp:unscoped1",
            title="[tool_error] Bash: no repo",
            summary="Signal group fp:unscoped1: 1 events across 1 session(s) (hosts: claude).",
            repos=[],
        )
        below1 = _add_item(
            self.q,
            ref="fp:below1",
            title="[tool_error] Edit: single item",
            summary="Signal group fp:below1: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        res_branch = telemetry_triage.triage(
            self.q, sr=self.sr, config={"min_cluster_items": 2}, apply=False, now_dt=NOW,
        )
        branch_reasons = {d["cluster_key"]: d["reason"] for d in res_branch["deferred"]}
        self.assertEqual(branch_reasons["tool_error:bash:unscoped"], "unscoped")
        self.assertEqual(branch_reasons["tool_error:edit:loome"], "below_threshold")
        self.q.archive(below1["id"], by="test", reason="cleanup before owner_held check")

        # 3. active cluster present -> cluster_active; owner-held deferred/needs_info -> owner_held (never overwritten!)
        _add_item(
            self.q,
            ref="fp:bash1",
            title="[tool_error] Bash: wave 1",
            summary="Signal group fp:bash1: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        wave1 = telemetry_triage.triage(self.q, sr=self.sr, apply=True, now_dt=NOW)
        self.assertEqual(wave1["counts"]["promoted"], 1)
        w1_id = wave1["promoted"][0]["id"]
        w1_ref = wave1["promoted"][0]["cluster_ref"]

        # Add another Bash signal while wave 1 is still ready -> cluster_active.
        bash2 = _add_item(
            self.q,
            ref="fp:bash2",
            title="[tool_error] Bash: while active",
            summary="Signal group fp:bash2: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        while_active = telemetry_triage.triage(self.q, sr=self.sr, apply=True, now_dt=NOW)
        self.assertEqual(while_active["counts"]["promoted"], 0)
        self.assertEqual(while_active["deferred"][0]["reason"], "cluster_active")
        self.assertEqual(self.q.load(bash2["id"])[0]["status"], "intake")

        # Owner defers wave 1 -> owner_held; triage must NOT overwrite owner decision or archive bash2!
        self.q.decide(SimpleNamespace(
            id=w1_id, decision="defer", by="owner", priority=None, reason="hold for later",
            duplicate_of=None, auto_start=False, due=None, revisit_at=None, trigger=None,
            clear_trigger=False, waiting_on=None, repro=None, fixed_in=None, queue_repro=False,
        ))
        while_deferred = telemetry_triage.triage(self.q, sr=self.sr, apply=True, now_dt=NOW)
        self.assertEqual(while_deferred["counts"]["promoted"], 0)
        self.assertEqual(while_deferred["deferred"][0]["reason"], "owner_held")
        self.assertEqual(self.q.load(w1_id)[0]["status"], "deferred")
        self.assertEqual(self.q.load(bash2["id"])[0]["status"], "intake")

        # Owner declines wave 1 (closed) -> pre-decline bash2 is suppressed and does NOT override decline!
        self.q.decide(SimpleNamespace(
            id=w1_id, decision="decline", by="owner", priority=None, reason="superseded",
            duplicate_of=None, auto_start=False, due=None, revisit_at=None, trigger=None,
            clear_trigger=False, waiting_on=None, repro=None, fixed_in=None, queue_repro=False,
        ))
        closed_w1_dt = telemetry_triage._closed_cluster_dt(self.q.load(w1_id)[0])
        self.assertIsNotNone(closed_w1_dt)
        pre_decline_ts = (closed_w1_dt - dt.timedelta(seconds=5)).isoformat()
        self.q.mutate(bash2["id"], lambda it: it.__setitem__("updated_at", pre_decline_ts) or {})
        suppressed_pre = telemetry_triage.triage(self.q, sr=self.sr, apply=True, now_dt=closed_w1_dt)
        self.assertEqual(suppressed_pre["counts"]["promoted"], 0)
        self.assertEqual(suppressed_pre["deferred"][0]["reason"], "suppressed_after_close")
        self.assertEqual(self.q.load(bash2["id"])[0]["status"], "intake")

        # When a genuinely newer signal arrives strictly after wave 1's close timestamp, :w2 is minted!
        bash3 = _add_item(
            self.q,
            ref="fp:bash3",
            title="[tool_error] Bash: post-decline recurrence",
            summary="Signal group fp:bash3: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        newer_ts = (closed_w1_dt + dt.timedelta(seconds=60)).isoformat()
        self.q.mutate(bash3["id"], lambda it: it.__setitem__("updated_at", newer_ts) or {})
        wave2 = telemetry_triage.triage(
            self.q, sr=self.sr, apply=True, now_dt=closed_w1_dt + dt.timedelta(seconds=65),
        )
        self.assertEqual(wave2["counts"]["promoted"], 1)
        w2_promo = wave2["promoted"][0]
        self.assertEqual(w2_promo["cluster_ref"], f"{w1_ref}:w2")
        self.assertNotEqual(w2_promo["id"], w1_id)
        self.assertEqual(self.q.load(w2_promo["id"])[0]["status"], "ready")
        self.assertEqual(self.q.load(bash2["id"])[0]["status"], "archived")
        self.assertEqual(self.q.load(bash3["id"])[0]["status"], "archived")

        # Completing wave 2 as `done` also suppresses pre-fix signals until a newer signal arrives.
        pre_fix = _add_item(
            self.q,
            ref="fp:bash_prefx",
            title="[tool_error] Bash: pre-fix signal",
            summary="Signal group fp:bash_prefx: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        self.q.start(SimpleNamespace(id=w2_promo["id"], by="autopilot", force=False), self.tmp, self.tmp)
        self.q.complete(SimpleNamespace(id=w2_promo["id"], by="autopilot", result="fixed"))
        closed_w2_dt = telemetry_triage._closed_cluster_dt(self.q.load(w2_promo["id"])[0])
        self.assertIsNotNone(closed_w2_dt)
        pre_fix_ts = (closed_w2_dt - dt.timedelta(seconds=5)).isoformat()
        self.q.mutate(pre_fix["id"], lambda it: it.__setitem__("updated_at", pre_fix_ts) or {})
        after_done = telemetry_triage.triage(self.q, sr=self.sr, apply=True, now_dt=closed_w2_dt)
        self.assertEqual(after_done["counts"]["promoted"], 0)
        self.assertEqual(after_done["deferred"][0]["reason"], "suppressed_after_close")
        self.assertEqual(self.q.load(pre_fix["id"])[0]["status"], "intake")

    def test_autopilot_config_validates_telemetry_triage(self) -> None:
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True)
        cfg_path = cfg_dir / "autopilot.json"

        defaults = autopilot_config.load(self.sr)
        self.assertEqual(defaults["telemetry_triage"]["priority"], "P3")
        self.assertTrue(defaults["telemetry_triage"]["enabled"])

        bad_cases = [
            {"enabled": "yes"},
            {"interval_s": -1},
            {"interval_s": True},
            {"priority": "P9"},
            {"stale_days": 0},
            {"stale_days": False},
            {"min_cluster_items": 0},
            {"max_active_clusters": -1},
            {"disabled_hosts": "old"},
            {"disabled_hosts": [""]},
            {"auto_promote_repos": [123]},
            {"proposal_kinds": "permission"},
        ]
        for bad in bad_cases:
            cfg_path.write_text(json.dumps({"telemetry_triage": bad}), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError, msg=f"expected error for {bad}"):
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

    def test_sociable_chain_autopilot_tick_delivery_hooks_and_recurrence(self) -> None:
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
        proj_cfg = self.tmp / "project.json"
        proj_cfg.write_text(json.dumps({"delivery": {"project": "loome"}}), encoding="utf-8")

        sig1 = _add_item(
            self.q,
            ref="fp:chain1",
            title="[tool_error] Bash: chain test",
            summary="Signal group fp:chain1: 4 events across 2 session(s) (hosts: claude).",
            repos=["loome"],
        )
        _add_item(
            self.q,
            ref="fp:chain_perm",
            title="[permission] Bash: prompt on rm",
            summary="Signal group fp:chain_perm: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )

        hooks = delivery.autopilot_hooks(SimpleNamespace(db=str(self.db_path), config=str(proj_cfg)))
        fake_reader = SimpleNamespace(read=lambda: {}, boot_time=lambda: "boot-1")
        fake_launcher = lambda _args, _name: os.getpid()  # noqa: E731

        tick1 = autopilot.tick(
            self.sr, now=NOW, reader=fake_reader, launcher=fake_launcher, sched_cfg={},
            intake_telemetry_triage=hooks["intake_telemetry_triage"],
        )
        self.assertEqual(len(tick1["telemetry_triage"]["promoted"]), 1)
        w1_ref = tick1["telemetry_triage"]["promoted"][0]
        self.assertEqual(tick1["telemetry_triage"]["proposals"], ["permission:bash:loome"])
        self.assertEqual(self.q.load(sig1["id"])[0]["status"], "archived")
        self.assertEqual(len(hitl.list_items(self.sr, status="open")), 1)

        # Complete wave 1 cluster as `done`, add a recurrence signal, and advance past interval_s.
        w1_item = [it for it in self.q.all() if it.get("ref") == w1_ref][0]
        self.q.start(SimpleNamespace(id=w1_item["_id"], by="autopilot", force=False), self.tmp, self.tmp)
        self.q.complete(SimpleNamespace(id=w1_item["_id"], by="autopilot", result="fixed"))
        sig2 = _add_item(
            self.q,
            ref="fp:chain2",
            title="[tool_error] Bash: recurrence",
            summary="Signal group fp:chain2: 3 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=(dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5)).isoformat(),
        )

        tick2 = autopilot.tick(
            self.sr, now=NOW + dt.timedelta(seconds=3601), reader=fake_reader, launcher=fake_launcher,
            sched_cfg={}, intake_telemetry_triage=hooks["intake_telemetry_triage"],
        )
        self.assertEqual(tick2["telemetry_triage"]["promoted"], [f"{w1_ref}:w2"])
        self.assertEqual(self.q.load(sig2["id"])[0]["status"], "archived")
        self.assertEqual(len(hitl.list_items(self.sr, status="open")), 1)

    def test_cli_triage_telemetry_dry_run_apply_and_fail_closed(self) -> None:
        fresh_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        sig = _add_item(
            self.q,
            ref="fp:cli1",
            title="[tool_error] Bash: cli test",
            summary="Signal group fp:cli1: 3 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=fresh_iso,
        )
        proj_cfg = self.tmp / "project.json"
        proj_cfg.write_text(json.dumps({"delivery": {"project": "loome"}}), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.tmp), "LOOME_STATE_ROOT": str(self.sr)}

        def run_cli(*args: str, expect_ok: bool = True) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(DW / "delivery.py"), "--db", str(self.db_path),
                 "--config", str(proj_cfg), "work-item", *args],
                capture_output=True, text=True, env=env, timeout=30,
            )
            if expect_ok:
                self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            else:
                self.assertNotEqual(proc.returncode, 0, f"expected non-zero exit: stdout={proc.stdout}")
            return json.loads(proc.stdout)

        # --stale-days 0 fails closed with usage error.
        bad_days = run_cli("triage-telemetry", "--stale-days", "0", "--no-sync", expect_ok=False)
        self.assertFalse(bad_days["ok"])
        self.assertEqual(bad_days["error"]["code"], "usage")

        # Malformed autopilot.json fails closed without mutating the queue.
        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True)
        ap_cfg = cfg_dir / "autopilot.json"
        ap_cfg.write_text("{bad json", encoding="utf-8")
        bad_cfg = run_cli("triage-telemetry", "--no-sync", expect_ok=False)
        self.assertFalse(bad_cfg["ok"])
        self.assertEqual(self.q.load(sig["id"])[0]["status"], "intake")

        # Symlinked autopilot.json fails closed without mutating the queue.
        ap_cfg.unlink()
        outside = self.tmp / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        ap_cfg.symlink_to(outside)
        sym_cfg = run_cli("triage-telemetry", "--no-sync", expect_ok=False)
        self.assertFalse(sym_cfg["ok"])
        self.assertEqual(self.q.load(sig["id"])[0]["status"], "intake")
        ap_cfg.unlink()

        dry = run_cli("triage-telemetry", "--dry-run", "--no-sync")
        self.assertTrue(dry["data"]["dry_run"])
        self.assertEqual(dry["data"]["counts"]["promoted"], 1)

        applied = run_cli("triage-telemetry", "--priority", "P3", "--no-sync")
        self.assertFalse(applied["data"]["dry_run"])
        self.assertEqual(applied["data"]["counts"]["promoted"], 1)

        # CLI --priority P2 and --stale-days overrides must take effect (not be wiped by effective_config).
        _add_item(
            self.q,
            ref="fp:cli_p2",
            title="[tool_error] Edit: cli p2 test",
            summary="Signal group fp:cli_p2: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=fresh_iso,
        )
        stale_10 = _add_item(
            self.q,
            ref="fp:cli_stale10",
            title="[tool_error] Read: old 10d",
            summary="Signal group fp:cli_stale10: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=(dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).isoformat(),
        )
        # Raise max_active_clusters via autopilot.json so the second cluster can also promote.
        ap_cfg.write_text(json.dumps({
            "telemetry_triage": {"priority": "P1", "stale_days": 20, "max_active_clusters": 5}
        }), encoding="utf-8")
        p2_res = run_cli("triage-telemetry", "--priority", "P2", "--stale-days", "5", "--no-sync")
        self.assertEqual(p2_res["data"]["priority"], "P2")
        self.assertEqual(p2_res["data"]["counts"]["promoted"], 1)
        self.assertEqual(self.q.load(p2_res["data"]["promoted"][0]["id"])[0]["priority"], "P2")
        self.assertEqual(self.q.load(stale_10["id"])[0]["status"], "archived")

        # Custom autopilot.json telemetry_triage priority ("P1") applies when CLI --priority is omitted.
        _add_item(
            self.q,
            ref="fp:cli_p1",
            title="[tool_error] Write: cli p1 test",
            summary="Signal group fp:cli_p1: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=fresh_iso,
        )
        p1_res = run_cli("triage-telemetry", "--no-sync")
        self.assertEqual(p1_res["data"]["priority"], "P1")
        self.assertEqual(p1_res["data"]["counts"]["promoted"], 1)
        self.assertEqual(self.q.load(p1_res["data"]["promoted"][0]["id"])[0]["priority"], "P1")

    def test_cli_proposal_notify_and_hitl_answer_accept_and_decline(self) -> None:
        fresh_iso = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).isoformat().replace("+00:00", "Z")
        perm_sig = _add_item(
            self.q,
            ref="fp:cli_perm1",
            title="[permission] Bash: allow test cmd",
            summary="Signal group fp:cli_perm1: 2 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=fresh_iso,
        )
        nudge_sig = _add_item(
            self.q,
            ref="fp:cli_nudge1",
            title="[nudge] Edit: rule reminder",
            summary="Signal group fp:cli_nudge1: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=fresh_iso,
        )
        proj_cfg = self.tmp / "project.json"
        proj_cfg.write_text(json.dumps({"delivery": {"project": "loome"}}), encoding="utf-8")
        env = {**os.environ, "HOME": str(self.tmp), "LOOME_STATE_ROOT": str(self.sr)}

        def run_delivery(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(DW / "delivery.py"), "--db", str(self.db_path),
                 "--config", str(proj_cfg), *args],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"stderr={proc.stderr}\nstdout={proc.stdout}")
            return json.loads(proc.stdout)

        triaged = run_delivery("work-item", "triage-telemetry", "--no-sync")
        self.assertEqual(triaged["data"]["counts"]["proposals"], 2)

        open_items = hitl.list_items(self.sr, status="open")
        self.assertEqual(len(open_items), 2)
        for hitem in open_items:
            self.assertTrue(hitem.get("queued"), f"expected proposal HITL item {hitem['id']} to be queued via notify")

        perm_h = [h for h in open_items if (h.get("origin") or {}).get("cluster_key") == "permission:bash:loome"][0]
        nudge_h = [h for h in open_items if (h.get("origin") or {}).get("cluster_key") == "nudge:edit:loome"][0]
        # [WI-70ad9db8] Telemetry proposals carry strongly typed structured payload.
        perm_payload = perm_h.get("payload") or {}
        self.assertEqual(perm_payload.get("kind"), "telemetry_proposal")
        self.assertEqual(perm_payload.get("cluster_key"), "permission:bash:loome")
        self.assertEqual(perm_payload.get("target_repo"), "loome")
        self.assertEqual(perm_payload.get("signal_count"), 1)
        self.assertGreaterEqual(perm_payload.get("total_events", 0), 1)
        self.assertEqual(len(perm_payload.get("members") or []), 1)
        self.assertEqual(perm_payload["members"][0]["id"], perm_sig["id"])
        self.assertIn("accept", perm_payload.get("choice_effects") or {})
        self.assertIn("decline", perm_payload.get("choice_effects") or {})

        # Accept permission proposal -> promotes work item at P3, archives signal, drops wake file.
        accepted = run_delivery("hitl", "answer", perm_h["id"], "accept", "--by", "owner")
        tc_acc = accepted["data"]["telemetry_cluster"]
        self.assertEqual(tc_acc["action"], "accept")
        promoted_id = tc_acc["promoted_id"]
        self.assertIsNotNone(promoted_id)
        self.assertTrue(tc_acc["auto_start"])
        self.assertIn(perm_sig["id"], tc_acc["archived_ids"])
        self.assertEqual(self.q.load(promoted_id)[0]["status"], "ready")
        self.assertEqual(self.q.load(promoted_id)[0]["priority"], "P3")
        self.assertEqual(self.q.load(perm_sig["id"])[0]["status"], "archived")
        self.assertTrue((self.sr / "autopilot" / "wake" / f"intake-{promoted_id}").is_file())

        # Decline nudge proposal -> archives signal with clear reason so it does not stay in intake.
        declined = run_delivery("hitl", "answer", nudge_h["id"], "decline", "--by", "owner")
        tc_dec = declined["data"]["telemetry_cluster"]
        self.assertEqual(tc_dec["action"], "decline")
        self.assertIn(nudge_sig["id"], tc_dec["archived_ids"])
        nudge_loaded = self.q.load(nudge_sig["id"])[0]
        self.assertEqual(nudge_loaded["status"], "archived")
        self.assertIn("Declined telemetry proposal", nudge_loaded.get("archived_reason") or "")

        # Re-answering closed accept after cluster completion must be an idempotent no-op (no :w2 minted).
        self.q.start(SimpleNamespace(id=promoted_id, by="autopilot", force=False), self.tmp, self.tmp)
        self.q.complete(SimpleNamespace(id=promoted_id, by="autopilot", result="done"))
        wake_file = self.sr / "autopilot" / "wake" / f"intake-{promoted_id}"
        wake_file.unlink()
        re_acc = run_delivery("hitl", "answer", perm_h["id"], "accept", "--by", "owner")
        self.assertIsNone(re_acc["data"]["telemetry_cluster"])
        self.assertFalse(wake_file.exists())
        base_perm_cref = telemetry_triage.cluster_ref("permission:bash:loome")
        self.assertEqual(
            [it for it in self.q.all() if str(it.get("ref") or "").startswith(base_perm_cref)],
            [self.q.load(promoted_id)[0]],
        )

        # Re-answering closed decline after a new signal arrives must NOT archive the new signal.
        new_nudge = _add_item(
            self.q,
            ref="fp:cli_nudge2",
            title="[nudge] Edit: new rule reminder",
            summary="Signal group fp:cli_nudge2: 1 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
            received_at=fresh_iso,
        )
        re_dec = run_delivery("hitl", "answer", nudge_h["id"], "decline", "--by", "owner")
        self.assertIsNone(re_dec["data"]["telemetry_cluster"])
        self.assertEqual(self.q.load(new_nudge["id"])[0]["status"], "intake")

        # Re-answering with a different --priority or --reason must fail with usage error.
        def run_delivery_err(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(DW / "delivery.py"), "--db", str(self.db_path),
                 "--config", str(proj_cfg), *args],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertNotEqual(proc.returncode, 0)
            return json.loads(proc.stdout)

        diff_prio = run_delivery_err("hitl", "answer", perm_h["id"], "accept", "--by", "owner", "--priority", "P2")
        self.assertEqual(diff_prio["error"]["code"], "usage")
        diff_reason = run_delivery_err("hitl", "answer", nudge_h["id"], "decline", "--by", "owner", "--reason", "other")
        self.assertEqual(diff_reason["error"]["code"], "usage")

        # Malformed origin on an open proposal fails BEFORE closing the HITL item.
        bad_h = _open_legacy_hitl(
            self.sr,
            hitl_type="triage_decision",
            title="Bad proposal",
            body="missing cluster_key",
            choices=["accept", "decline"],
            origin={"kind": "record", "record_kind": "telemetry_cluster", "ref": "telemetry-cluster:x"},
            now=NOW,
        )
        bad_ans = run_delivery_err("hitl", "answer", bad_h["id"], "accept", "--by", "owner")
        self.assertEqual(bad_ans["error"]["code"], "usage")
        self.assertEqual(hitl.get(self.sr, bad_h["id"])["status"], "open")

    def test_delivery_hook_missing_project_config_returns_cleanly(self) -> None:
        missing_cfg = self.tmp / "nonexistent-project.json"
        hooks = delivery.autopilot_hooks(SimpleNamespace(db=str(self.db_path), config=str(missing_cfg)))
        out = hooks["intake_telemetry_triage"](sr=self.sr, now_dt=NOW)
        self.assertEqual(out["counts"]["promoted"], 0)
        self.assertEqual(out["counts"]["scanned"], 0)

    def test_completed_promoted_cluster_not_flagged_by_feedback_reconcile(self) -> None:
        _add_item(
            self.q,
            ref="fp:reg_cluster1",
            title="[tool_error] Bash: reconcile regression check",
            summary="Signal group fp:reg_cluster1: 3 events across 1 session(s) (hosts: claude).",
            repos=["loome"],
        )
        res = telemetry_triage.triage(
            self.q,
            sr=self.sr,
            config={"auto_promote_repos": ["loome"], "min_cluster_items": 1, "max_active_clusters": 2},
            apply=True,
            now_dt=NOW,
        )
        self.assertEqual(len(res["promoted"]), 1)
        promoted_id = res["promoted"][0]["id"]
        cluster_item = self.q.load(promoted_id)[0]
        self.assertEqual(cluster_item["source"], "other")
        self.assertEqual(cluster_item["bucket"], "work")
        self.assertTrue(cluster_item["ref"].startswith("telemetry-cluster:"))

        # Complete the promoted cluster without setting fixed_in (as autopilot does).
        self.q.start(SimpleNamespace(id=promoted_id, by="autopilot", force=False), self.tmp, self.tmp)
        self.q.complete(SimpleNamespace(id=promoted_id, by="autopilot", result="fixed"))
        self.assertIsNone(self.q.load(promoted_id)[0].get("fixed_in"))

        # Also add an unaccepted telemetry-cluster work item in intake to verify it is not counted as triage_telemetry_intake.
        self.q.add(SimpleNamespace(
            source="other",
            ref="telemetry-cluster:tool_error:bash:loome:w2",
            title="[telemetry-cluster] tool_error:bash:loome",
            summary="Pending cluster item",
            bucket="work",
            type="improvement",
            kind="improvement",
            repo=["loome"],
            priority="P3",
            requester="autopilot:telemetry",
            assignee=None,
            link=[],
            received_at=None,
            due=None,
            trigger=None,
            by="autopilot:telemetry",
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

        proj_cfg = self.tmp / "project.json"
        proj_cfg.write_text(json.dumps({
            "delivery": {
                "project": "loome",
                "pipeline": {"preset": "full@1"},
            },
        }), encoding="utf-8")
        conf = config_mod.load(explicit=str(proj_cfg), cwd=self.tmp)
        rec = feedback_mod.reconcile(
            conf,
            self.db,
            self.sr,
            user_root=self.tmp / "user",
            loome_root=ROOT,
            now_dt=NOW,
        )
        self.assertEqual(rec["stalled"]["merged_without_fixed_in"], [])
        actions = [a["action"] for a in rec["next_actions"]]
        self.assertNotIn("record_fixed_in", actions)
        self.assertNotIn("triage_telemetry_intake", actions)


if __name__ == "__main__":
    unittest.main()
