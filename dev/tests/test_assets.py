"""Tests for sidecar asset registry, stock scan, private read telemetry,
Git anchor drift detection, and AssetHealth state machine (WI-2421abd4 / RFC A9).

Every test runs in isolated temporary directories with fake HOME, LOOME_STATE_ROOT,
and a temporary git repository.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = REPO_ROOT / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"

if str(DELIVERY_DIR) not in sys.path:
    sys.path.insert(0, str(DELIVERY_DIR))

import assets as assets_mod  # noqa: E402


class AssetsTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "LOOME_STATE_ROOT": str(self.state_root),
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        self.env.pop("LOOME_DATA_DB", None)
        self.env.pop("LOOME_PROJECT_CONFIG", None)
        self._init_git_repo()

    def tearDown(self):
        self._td.cleanup()

    def _git(self, *args: str, date: str | None = None) -> str:
        env = dict(self.env)
        if date:
            env["GIT_AUTHOR_DATE"] = date
            env["GIT_COMMITTER_DATE"] = date
        proc = subprocess.run(
            ["git", "-C", str(self.project), *args],
            capture_output=True, text=True, env=env, check=True,
        )
        return proc.stdout.strip()

    def _init_git_repo(self):
        self._git("init", "-b", "main")
        (self.project / "docs").mkdir()
        (self.project / "src").mkdir()
        (self.project / ".loome").mkdir()
        (self.project / "docs" / "guide.md").write_text("# Setup Guide\n\nOriginal body.\n", encoding="utf-8")
        (self.project / "AGENTS.md").write_text("# Repo Rules\n", encoding="utf-8")
        (self.project / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.project / ".loome" / "records.loome.jsonl").write_text(
            self._build_store_export([
                ("chk-0001", "CK-0001", "active", ["CHK-001"], "lint check"),
                ("chk-0002", "CK-0002", "retired", ["CHK-002"], "old lint check"),
                ("chk-0003", "CK-0003", "draft", ["CHK-003"], "draft check"),
                ("chk-0004", "CK-0004", "active", ["CHK-004"], "superseded check"),
            ], link_events=[
                {
                    "type": "link_event",
                    "event_id": "lnk-sup-1",
                    "src": "chk-0001",
                    "rel": "supersedes",
                    "dst": "chk-0004",
                    "op": "add",
                    "removes": [],
                },
            ]),
            encoding="utf-8",
        )
        self._git("add", ".")
        self._git("commit", "-m", "initial commit", date="2025-01-01T00:00:00Z")
        self.initial_sha = self._git("rev-parse", "HEAD")

    @staticmethod
    def _build_store_export(
        checks: list[tuple[str, str, str, list[str], str]],
        link_events: list[dict] | None = None,
    ) -> str:
        lines: list[dict] = [{"type": "meta", "schema": 1}]
        for rec_id, alias, status, legacy, title in checks:
            vhash = f"sha256:{hashlib.sha256(f'{rec_id}:{status}:{title}'.encode()).hexdigest()}"
            lines.append({
                "type": "version",
                "id": rec_id,
                "kind": "check",
                "hash": vhash,
                "rev": 1,
                "data": {"status": status, "legacy": legacy, "title": title},
            })
            lines.append({
                "type": "head",
                "id": rec_id,
                "kind": "check",
                "alias": alias,
                "head": vhash,
            })
        for ev in (link_events or ()):
            lines.append(ev)
        lines.append({
            "type": "end",
            "counts": {
                "version": len(checks),
                "head": len(checks),
                "conflict": 0,
                "link_event": len(link_events or ()),
            },
        })
        return "".join(json.dumps(item) + "\n" for item in lines)

    def cli(self, *args: str, expect: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY_CLI), "assets", *args, "--project-root", str(self.project)],
            capture_output=True, text=True, env=self.env, cwd=self.tmp,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: stdout={proc.stdout!r}\nstderr={proc.stderr!r}")
        return json.loads(proc.stdout)

    def test_zero_invasion_stock_scan_and_idempotency(self):
        guide = self.project / "docs" / "guide.md"
        rules = self.project / "AGENTS.md"
        before_guide = guide.read_text(encoding="utf-8")
        before_rules = rules.read_text(encoding="utf-8")

        # Dry-run scan discovers without writing registry
        dry = self.cli("scan", "--telemetry-enabled-at", "2026-12-20T00:00:00Z")
        self.assertTrue(dry["ok"])
        self.assertFalse(dry["data"]["registered"])
        self.assertEqual(dry["data"]["discovered_count"], 3)
        self.assertEqual(dry["data"]["added_count"], 0)
        self.assertFalse(assets_mod.registry_path(self.project).exists())

        # Register stock assets
        reg = self.cli("scan", "--register-stock", "--telemetry-enabled-at", "2026-12-20T00:00:00Z")
        self.assertTrue(reg["ok"])
        self.assertTrue(reg["data"]["registered"])
        self.assertEqual(reg["data"]["added_count"], 3)
        self.assertEqual(reg["data"]["skipped_count"], 0)
        self.assertTrue(assets_mod.registry_path(self.project).is_file())

        # Files are completely untouched (zero-invasion)
        self.assertEqual(guide.read_text(encoding="utf-8"), before_guide)
        self.assertEqual(rules.read_text(encoding="utf-8"), before_rules)

        by_path = {item["path_or_ref"]: item for item in reg["data"]["added"]}
        self.assertEqual(by_path["docs/guide.md"]["origin"], "stock")
        self.assertEqual(by_path["docs/guide.md"]["baseline_commit"], self.initial_sha)
        self.assertEqual(by_path["docs/guide.md"]["verified_commit"], self.initial_sha)
        self.assertEqual(by_path["docs/guide.md"]["status"], "active")
        # Cold-start watermark uses max(baseline_at, telemetry_enabled_at)
        self.assertEqual(by_path["docs/guide.md"]["baseline_at"], "2025-01-01T00:00:00Z")
        self.assertEqual(by_path["docs/guide.md"]["cold_start_watermark"], "2026-12-20T00:00:00Z")
        self.assertIn("CHK-001", by_path)
        self.assertEqual(by_path["CHK-001"]["asset_type"], "check")

        # Re-scanning is idempotent
        again = self.cli("scan", "--register-stock")
        self.assertEqual(again["data"]["added_count"], 0)
        self.assertEqual(again["data"]["skipped_count"], 3)

    def test_cold_start_watermark_prevents_false_eviction(self):
        assets_mod.scan_stock(
            self.project,
            state_root=self.state_root,
            register=True,
            telemetry_enabled_at="2026-12-20T00:00:00Z",
        )
        # Add a newer stock doc committed after telemetry_enabled_at
        new_doc = self.project / "docs" / "new.md"
        new_doc.write_text("# New Doc\n", encoding="utf-8")
        self._git("add", "docs/new.md")
        self._git("commit", "-m", "add new doc", date="2026-12-22T00:00:00Z")
        assets_mod.scan_stock(self.project, state_root=self.state_root, register=True)

        summary = assets_mod.health_summary(
            self.project,
            self.state_root,
            now_dt=dt.datetime(2026, 12, 24, 0, 0, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(summary["telemetry_enabled_at"], "2026-12-20T00:00:00Z")
        by_path = {i["path_or_ref"]: i for i in summary["stock"]["items"]}
        self.assertEqual(by_path["docs/guide.md"]["clock_start_at"], "2026-12-20T00:00:00Z")
        self.assertEqual(by_path["docs/guide.md"]["unused_days"], 4)
        self.assertEqual(by_path["docs/new.md"]["clock_start_at"], "2026-12-22T00:00:00Z")
        self.assertEqual(by_path["docs/new.md"]["unused_days"], 2)

    def test_private_telemetry_allowlist_dedup_and_symlink_rejection(self):
        self.cli("scan", "--register-stock", "--telemetry-enabled-at", "2026-12-20T00:00:00Z")

        # Unregistered source file is ignored
        unreg = self.cli(
            "record-read",
            "--host", "codex",
            "--session", "s1",
            "--tool-call-id", "c0",
            "--path", "src/app.py",
            "--access-kind", "shell",
        )
        self.assertFalse(unreg["data"]["recorded"])
        self.assertEqual(unreg["data"]["reason"], "unregistered")

        # First read recorded with exact dedup_key = sha1(host, session_id, tool_call_id, canonical_rel_path)
        expected_key = hashlib.sha1(b"codex\x00s1\x00c1\x00docs/guide.md").hexdigest()
        first = self.cli(
            "record-read",
            "--host", "codex",
            "--session", "s1",
            "--tool-call-id", "c1",
            "--path", "./docs/guide.md",
            "--access-kind", "direct",
            "--at", "2026-12-21T12:00:00Z",
        )
        self.assertTrue(first["data"]["recorded"])
        self.assertFalse(first["data"]["deduplicated"])
        self.assertEqual(first["data"]["dedup_key"], expected_key)

        # Duplicate from transcript backfill (same key, different access_kind) is deduplicated
        dup = self.cli(
            "record-read",
            "--host", "codex",
            "--session", "s1",
            "--tool-call-id", "c1",
            "--path", "docs/guide.md",
            "--access-kind", "shell",
            "--at", "2026-12-21T12:00:05Z",
        )
        self.assertFalse(dup["data"]["recorded"])
        self.assertTrue(dup["data"]["deduplicated"])
        self.assertEqual(dup["data"]["dedup_key"], expected_key)

        # Different host is recorded independently
        second_host = self.cli(
            "record-read",
            "--host", "claude-code",
            "--session", "s2",
            "--tool-call-id", "c1",
            "--path", "docs/guide.md",
            "--access-kind", "direct",
            "--at", "2026-12-22T09:00:00Z",
        )
        self.assertTrue(second_host["data"]["recorded"])

        # PV-1 permissions check: 0700 dir, 0600 file
        tpath = assets_mod.telemetry_path(self.state_root)
        self.assertTrue(tpath.is_file())
        self.assertEqual(stat.S_IMODE(tpath.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(tpath.stat().st_mode), 0o600)

        # Health summary aggregates counts & hosts across stock bucket
        health = self.cli("health")["data"]
        guide_health = next(i for i in health["stock"]["items"] if i["path_or_ref"] == "docs/guide.md")
        self.assertEqual(guide_health["read_count"], 2)
        self.assertEqual(guide_health["hosts"], {"codex": 1, "claude-code": 1})
        self.assertEqual(guide_health["last_hit_at"], "2026-12-22T09:00:00Z")

        # Symlink rejection (PV-1 / O_NOFOLLOW)
        evil_target = self.tmp / "evil.jsonl"
        evil_target.write_text("", encoding="utf-8")
        tpath.unlink()
        tpath.symlink_to(evil_target)
        res = self.cli(
            "record-read",
            "--host", "codex",
            "--session", "s3",
            "--tool-call-id", "c9",
            "--path", "docs/guide.md",
            expect=1,
        )
        self.assertEqual(res["error"]["code"], "security")

    def test_git_anchor_drift_and_refresh(self):
        reg = self.cli(
            "register",
            "--path", "docs/guide.md",
            "--type", "doc",
            "--origin", "incremental",
            "--status", "active",
            "--anchor", "src/app.py",
        )
        self.assertTrue(reg["data"]["created"])
        aid = reg["data"]["record"]["asset_id"]
        self.assertEqual(reg["data"]["record"]["verified_commit"], self.initial_sha)

        # No drift before changing anchored file
        clean = self.cli("drift")["data"]
        self.assertEqual(clean["checked_count"], 1)
        self.assertEqual(clean["drifted_count"], 0)
        self.assertFalse(clean["results"][0]["drifted"])

        # Modify anchored file and commit
        (self.project / "src" / "app.py").write_text("VALUE = 2\nEXTRA = True\n", encoding="utf-8")
        self._git("add", "src/app.py")
        self._git("commit", "-m", "update app", date="2026-12-23T00:00:00Z")
        new_sha = self._git("rev-parse", "HEAD")

        # Drift detected, dry-run leaves status active
        dry = self.cli("drift")["data"]
        self.assertEqual(dry["drifted_count"], 1)
        self.assertTrue(dry["results"][0]["drifted"])
        self.assertEqual(dry["results"][0]["changed_files"], ["src/app.py"])
        self.assertIn("src/app.py", dry["results"][0]["stat"])
        self.assertEqual(dry["results"][0]["status"], "active")

        # --mark-suspect transitions active -> suspect
        marked = self.cli("drift", "--mark-suspect")["data"]
        self.assertEqual(marked["marked_suspect_count"], 1)
        self.assertEqual(marked["results"][0]["status"], "suspect")

        # Refreshing verified_commit to HEAD transitions suspect -> active and clears drift
        self.cli("transition", aid, "--to", "active", "--refresh-verified", "--reason", "updated guide")
        after = self.cli("drift")["data"]
        self.assertEqual(after["drifted_count"], 0)
        self.assertEqual(after["results"][0]["verified_commit"], new_sha)

    def test_asset_health_state_machine_and_confirm_gate(self):
        reg = self.cli(
            "register",
            "--path", "AGENTS.md",
            "--type", "rule",
            "--origin", "incremental",
            "--origin-signal-fingerprint", "sig-abc123",
        )
        aid = reg["data"]["record"]["asset_id"]
        self.assertEqual(reg["data"]["record"]["status"], "draft")

        # Invalid jump draft -> retired refused
        self.cli("transition", aid, "--to", "retired", "--confirm", expect=3)

        # draft -> active
        self.cli("transition", aid, "--to", "active")

        # Invalid jump active -> retired refused
        self.cli("transition", aid, "--to", "retired", "--confirm", expect=3)

        # active -> probation -> active
        self.cli("transition", aid, "--to", "probation", "--reason", "high override rate")
        self.cli("transition", aid, "--to", "active", "--reason", "rewritten rule")

        # active -> shadow_demoted
        self.cli("transition", aid, "--to", "shadow_demoted", "--reason", "unused 30d")

        # shadow_demoted -> retired requires --confirm
        no_confirm = self.cli("transition", aid, "--to", "retired", expect=2)
        self.assertEqual(no_confirm["error"]["code"], "usage")

        # shadow_demoted -> retired with --confirm succeeds
        retired = self.cli("transition", aid, "--to", "retired", "--confirm", "--reason", "no rebound")
        self.assertEqual(retired["data"]["record"]["status"], "retired")

        # retired is terminal
        self.cli("transition", aid, "--to", "active", expect=3)

    def test_backfilled_record_read_does_not_rewind_telemetry_enabled_at(self):
        assets_mod.register_asset(
            self.project,
            path_or_ref="docs/guide.md",
            asset_type="doc",
            origin="stock",
            baseline_at="2025-01-01T00:00:00Z",
        )
        now = dt.datetime(2026, 12, 24, 12, 0, 0, tzinfo=dt.timezone.utc)
        res = assets_mod.record_read(
            self.state_root,
            self.project,
            host="codex",
            session_id="s-backfill",
            tool_call_id="c-1",
            path_or_ref="docs/guide.md",
            at="2020-01-01T00:00:00Z",
            now_dt=now,
        )
        self.assertTrue(res["recorded"])
        self.assertEqual(
            assets_mod.get_telemetry_enabled_at(self.state_root),
            "2026-12-24T12:00:00Z",
        )

    def test_default_rule_files_are_tool_neutral(self):
        self.assertNotIn("CLAUDE.md", assets_mod.DEFAULT_RULE_FILES)
        (self.project / "CLAUDE.md").write_text("# Host-specific rules\n", encoding="utf-8")
        dry = self.cli("scan")["data"]
        paths = {c["path_or_ref"] for c in dry["candidates"]}
        self.assertNotIn("CLAUDE.md", paths)
        self.assertIn("AGENTS.md", paths)

    def test_store_export_checks_exclude_retired_draft_and_superseded(self):
        (self.project / ".loome" / "records.loome.jsonl").write_text(
            self._build_store_export([
                ("chk-0001", "CK-0001", "active", ["1.2.0/CHK-001"], "live check"),
                ("chk-0002", "CK-0002", "retired", ["CHK-002"], "retired check"),
                ("chk-0003", "CK-0003", "draft", ["CHK-003"], "draft check"),
                ("chk-0004", "CK-0004", "active", ["CHK-004"], "superseded check"),
                ("chk-0005", "CK-0005", "active", ["CHK-005"], "unsuperseded check"),
                ("ck-0006-uuid", "CK-0006", "active", [], "no legacy check"),
            ], link_events=[
                {
                    "type": "link_event",
                    "event_id": "lnk-add-sup-4",
                    "src": "chk-0001",
                    "rel": "supersedes",
                    "dst": "chk-0004",
                    "op": "add",
                    "removes": [],
                },
                {
                    "type": "link_event",
                    "event_id": "lnk-add-sup-5",
                    "src": "chk-0001",
                    "rel": "supersedes",
                    "dst": "chk-0005",
                    "op": "add",
                    "removes": [],
                },
                {
                    "type": "link_event",
                    "event_id": "lnk-rm-sup-5",
                    "src": "chk-0001",
                    "rel": "supersedes",
                    "dst": "chk-0005",
                    "op": "remove",
                    "removes": ["lnk-add-sup-5"],
                },
            ]),
            encoding="utf-8",
        )
        dry = self.cli("scan")["data"]
        check_refs = sorted(c["path_or_ref"] for c in dry["candidates"] if c["asset_type"] == "check")
        self.assertEqual(check_refs, ["CHK-001", "CHK-005", "CK-0006"])

    def test_stock_scan_rejects_symlinked_ancestor(self):
        outside = self.tmp / "outside"
        (outside / "nested").mkdir(parents=True)
        (outside / "nested" / "secret.md").write_text("# Secret\n", encoding="utf-8")
        (outside / "rule.md").write_text("# Out-of-repo rule\n", encoding="utf-8")
        (self.project / "ext").symlink_to(outside)

        dry = self.cli("scan", "--doc-dir", "ext/nested", "--rule-file", "ext/rule.md")["data"]
        paths = {c["path_or_ref"] for c in dry["candidates"]}
        self.assertNotIn("ext/nested/secret.md", paths)
        self.assertNotIn("ext/rule.md", paths)
        self.assertEqual(paths, {"CHK-001"})

    def test_drift_rejects_invalid_and_flag_like_head_refs(self):
        self.cli(
            "register",
            "--path", "docs/guide.md",
            "--type", "doc",
            "--origin", "incremental",
            "--status", "active",
            "--anchor", "src/app.py",
        )
        # Flag-like --head rejected (no git option injection)
        flag_res = self.cli("drift", "--head=--output=/tmp/evil", expect=2)
        self.assertEqual(flag_res["error"]["code"], "usage")

        # Empty/whitespace --head rejected
        ws_res = self.cli("drift", "--head=HEAD main", expect=2)
        self.assertEqual(ws_res["error"]["code"], "usage")

        # Unresolvable --head fails instead of returning ok=True / drifted_count=0
        bad_res = self.cli("drift", "--head", "refs/heads/does-not-exist", expect=1)
        self.assertEqual(bad_res["error"]["code"], "invalid")

    def test_load_registry_fails_closed_on_malformed_lines(self):
        self.cli("scan", "--register-stock")
        reg_file = assets_mod.registry_path(self.project)
        original = reg_file.read_text(encoding="utf-8")
        corrupted = original + "<<<<<<< HEAD\n{not json\n"
        reg_file.write_text(corrupted, encoding="utf-8")

        # Mutating CLI command fails closed and preserves file contents
        res = self.cli(
            "register",
            "--path", "docs/extra.md",
            "--type", "doc",
            expect=1,
        )
        self.assertEqual(res["error"]["code"], "invalid")
        self.assertEqual(reg_file.read_text(encoding="utf-8"), corrupted)

        # Invalid schema entry also fails closed
        bad_schema = original + json.dumps({"asset_type": "bogus", "path_or_ref": "x.md"}) + "\n"
        reg_file.write_text(bad_schema, encoding="utf-8")
        res2 = self.cli("list", expect=1)
        self.assertEqual(res2["error"]["code"], "invalid")
        self.assertEqual(reg_file.read_text(encoding="utf-8"), bad_schema)

    def test_cli_assets_list_and_filters(self):
        self.cli("scan", "--register-stock")
        self.cli(
            "register",
            "--path", "docs/draft.md",
            "--type", "doc",
            "--origin", "incremental",
        )
        self.cli(
            "register",
            "--path", "docs/suspect.md",
            "--type", "doc",
            "--origin", "incremental",
            "--status", "suspect",
        )

        all_res = self.cli("list")["data"]
        self.assertEqual(all_res["count"], 5)

        by_type = self.cli("list", "--type", "doc")["data"]
        self.assertEqual({i["path_or_ref"] for i in by_type["items"]}, {"docs/guide.md", "docs/draft.md", "docs/suspect.md"})

        by_origin = self.cli("list", "--origin", "stock")["data"]
        self.assertEqual({i["path_or_ref"] for i in by_origin["items"]}, {"docs/guide.md", "AGENTS.md", "CHK-001"})

        by_status = self.cli("list", "--status", "draft")["data"]
        self.assertEqual({i["path_or_ref"] for i in by_status["items"]}, {"docs/draft.md"})

        combined = self.cli("list", "--type", "doc", "--origin", "incremental", "--status", "suspect")["data"]
        self.assertEqual({i["path_or_ref"] for i in combined["items"]}, {"docs/suspect.md"})

    def test_all_allowed_transitions_and_confirm_gates(self):
        # Cover every one of the 10 valid transitions in ALLOWED_TRANSITIONS.
        seen_edges: set[tuple[str, str]] = set()

        def step(aid: str, src: str, dst: str, *, confirm: bool = False):
            args = ["transition", aid, "--to", dst]
            if confirm:
                args.append("--confirm")
            res = self.cli(*args)
            self.assertEqual(res["data"]["previous_status"], src)
            self.assertEqual(res["data"]["record"]["status"], dst)
            seen_edges.add((src, dst))

        # Path 1: draft -> active -> suspect -> active -> probation -> retired (with --confirm gate)
        a1 = self.cli("register", "--path", "docs/p1.md", "--type", "doc")["data"]["record"]["asset_id"]
        step(a1, "draft", "active")
        step(a1, "active", "suspect")
        step(a1, "suspect", "active")
        step(a1, "active", "probation")
        self.assertEqual(self.cli("transition", a1, "--to", "retired", expect=2)["error"]["code"], "usage")
        step(a1, "probation", "retired", confirm=True)

        # Path 2: draft -> active -> suspect -> retired (with --confirm gate)
        a2 = self.cli("register", "--path", "docs/p2.md", "--type", "doc")["data"]["record"]["asset_id"]
        step(a2, "draft", "active")
        step(a2, "active", "suspect")
        self.assertEqual(self.cli("transition", a2, "--to", "retired", expect=2)["error"]["code"], "usage")
        step(a2, "suspect", "retired", confirm=True)

        # Path 3: draft -> active -> probation -> active -> shadow_demoted -> active -> shadow_demoted -> retired
        a3 = self.cli("register", "--path", "docs/p3.md", "--type", "doc")["data"]["record"]["asset_id"]
        step(a3, "draft", "active")
        step(a3, "active", "probation")
        step(a3, "probation", "active")
        step(a3, "active", "shadow_demoted")
        step(a3, "shadow_demoted", "active")
        step(a3, "active", "shadow_demoted")
        self.assertEqual(self.cli("transition", a3, "--to", "retired", expect=2)["error"]["code"], "usage")
        step(a3, "shadow_demoted", "retired", confirm=True)

        expected_edges = {
            (src, dst)
            for src, dsts in assets_mod.ALLOWED_TRANSITIONS.items()
            for dst in dsts
        }
        self.assertEqual(seen_edges, expected_edges)

    def test_checks_from_provider_handles_superseded_by_and_dict_links(self):
        rows = [
            {"id": "ck-1", "alias": "CK-1", "number": "CHK-1", "data": {"status": "active"}},
            {"id": "ck-2", "alias": "CK-2", "number": "CHK-2", "data": {"status": "draft"}},
            {"id": "ck-3", "alias": "CK-3", "number": "CHK-3", "data": {"status": "retired"}},
            {"id": "ck-4", "alias": "CK-4", "number": "CHK-4", "data": {"status": "active"}, "superseded_by": ["ck-1"]},
            {
                "id": "ck-5", "alias": "CK-5", "number": "CHK-5",
                "data": {"status": "active"},
                "links": {"in": [{"rel": "supersedes", "other": "ck-1"}], "out": []},
            },
            {
                "id": "ck-6", "alias": "CK-6", "number": "CHK-6",
                "data": {"status": "active"},
                "links": [{"rel": "supersedes", "direction": "in"}],
            },
        ]
        self.assertEqual(assets_mod._checks_from_provider(lambda: rows), ["CHK-1"])

    def test_cli_scan_store_fallback_and_project_scoping(self):
        # Remove local export file so delivery.py falls back to the SQLite store.
        rec_file = self.project / ".loome" / "records.loome.jsonl"
        rec_file.unlink()
        cfg_file = self.project / ".loome" / "config" / "project.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(json.dumps({"delivery": {"project": "demo"}}), encoding="utf-8")

        data_cli = REPO_ROOT / "core" / "store" / "loome_data.py"
        db_path = self.tmp / "store.db"

        def store(*args: str, stdin: str | None = None) -> dict:
            proc = subprocess.run(
                [sys.executable, "-B", str(data_cli), "--db", str(db_path), *args],
                input=stdin, capture_output=True, text=True, env=self.env, cwd=self.project,
            )
            self.assertEqual(proc.returncode, 0, f"{args}: stdout={proc.stdout!r}\nstderr={proc.stderr!r}")
            return json.loads(proc.stdout.strip().splitlines()[-1])

        def add_check(project: str, status: str, legacy: str | None, statement: str) -> dict:
            payload = {
                "title": statement,
                "kind": "test",
                "level": "must-fix",
                "when": ["D"],
                "scope": ["repo:*.py"],
                "statement": statement,
                "derived_from": ["D-1"],
                "status": status,
                "projects": [project],
            }
            if legacy is not None:
                payload["legacy"] = [legacy]
            res = store("add", "check", "--data", "-", stdin=json.dumps(payload))
            return res["data"]["record"]

        store("init")
        rec_active = add_check("demo", "active", "CHK-DEMO-1", "live demo check")
        rec_alias_only = add_check("demo", "active", None, "alias only demo check")
        add_check("demo", "draft", "CHK-DEMO-2", "draft demo check")
        add_check("demo", "retired", "CHK-DEMO-3", "retired demo check")
        rec_superseded = add_check("demo", "active", "CHK-DEMO-4", "superseded demo check")
        store("link", rec_active["id"], "supersedes", rec_superseded["id"])
        add_check("other", "active", "CHK-OTHER-1", "other project check")

        # Run WITHOUT --project-root so store-fallback path in delivery.py is exercised.
        proc = subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY_CLI),
                "--db", str(db_path),
                "--config", str(cfg_file),
                "assets", "scan",
            ],
            capture_output=True, text=True, env=self.env, cwd=self.project,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}")
        res = json.loads(proc.stdout)
        self.assertTrue(res["ok"])
        check_refs = sorted(
            c["path_or_ref"] for c in res["data"]["candidates"] if c["asset_type"] == "check"
        )
        expected_refs = sorted(["CHK-DEMO-1", rec_alias_only["alias"]])
        self.assertEqual(check_refs, expected_refs)

        # Also works when --project-root is explicitly passed (central-repo workspace mode).
        proc_with_root = subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY_CLI),
                "--db", str(db_path),
                "--config", str(cfg_file),
                "assets", "scan",
                "--project-root", str(self.project),
            ],
            capture_output=True, text=True, env=self.env, cwd=self.tmp,
        )
        self.assertEqual(proc_with_root.returncode, 0, f"stdout={proc_with_root.stdout!r}\nstderr={proc_with_root.stderr!r}")
        res_with_root = json.loads(proc_with_root.stdout)
        self.assertTrue(res_with_root["ok"])
        root_check_refs = sorted(
            c["path_or_ref"] for c in res_with_root["data"]["candidates"] if c["asset_type"] == "check"
        )
        self.assertEqual(root_check_refs, expected_refs)

        # Uninitialized store returns ok=True with no check candidates.
        missing_db = self.tmp / "uninitialized.db"
        proc_uninit = subprocess.run(
            [
                sys.executable, "-B", str(DELIVERY_CLI),
                "--db", str(missing_db),
                "--config", str(cfg_file),
                "assets", "scan",
            ],
            capture_output=True, text=True, env=self.env, cwd=self.project,
        )
        self.assertEqual(proc_uninit.returncode, 0, f"stdout={proc_uninit.stdout!r}\nstderr={proc_uninit.stderr!r}")
        res_uninit = json.loads(proc_uninit.stdout)
        self.assertTrue(res_uninit["ok"])
        uninit_checks = [
            c["path_or_ref"] for c in res_uninit["data"]["candidates"] if c["asset_type"] == "check"
        ]
        self.assertEqual(uninit_checks, [])

    def test_stock_scan_deduplicates_overlapping_doc_and_rule_prefers_rule(self):
        (self.project / "docs" / "rules.md").write_text("# Doc Rule\n", encoding="utf-8")

        dry = self.cli("scan", "--doc-dir", "docs", "--rule-file", "docs/rules.md")["data"]
        matches = [c for c in dry["candidates"] if c["path_or_ref"] == "docs/rules.md"]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["asset_type"], "rule")
        self.assertEqual(dry["discovered_count"], len(dry["candidates"]))

        reg = self.cli("scan", "--doc-dir", "docs", "--rule-file", "docs/rules.md", "--register-stock")["data"]
        self.assertEqual(reg["skipped_count"], 0)
        self.assertEqual(reg["added_count"], reg["discovered_count"])
        added_matches = [c for c in reg["added"] if c["path_or_ref"] == "docs/rules.md"]
        self.assertEqual(len(added_matches), 1)
        self.assertEqual(added_matches[0]["asset_type"], "rule")


if __name__ == "__main__":
    unittest.main()
