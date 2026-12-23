"""Tests for P0 Track A Part 2: decided_by governance, Stage-1 cross-stage conflict
pre-filter, and post-merge decision promotion (`delivery.py decisions promote`).

Uses isolated temporary HOME, git repos, and SQLite stores only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
STORE_DIR = REPO / "core" / "store"
DECISIONS_DIR = REPO / "core" / "decisions"
DELIVERY_DIR = REPO / "core" / "delivery-workflow"
DATA_CLI = STORE_DIR / "loome_data.py"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"

for p in (STORE_DIR, DECISIONS_DIR, DELIVERY_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import decision_check  # noqa: E402
import decision_promote  # noqa: E402
import ledger as ledger_mod  # noqa: E402
import model as store_model  # noqa: E402
import record as record_mod  # noqa: E402


def _git(repo: Path, *args: str, env: dict) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=env,
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path, env: dict, *, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", branch, env=env)
    _git(path, "config", "user.email", "alice@example.com", env=env)
    _git(path, "config", "user.name", "Alice Example", env=env)
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(path, "add", "README.md", env=env)
    _git(path, "commit", "-q", "-m", "init", env=env)
    return path


class _IsolatedStoreMixin:
    def _setup_env(self):
        self._tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_ctx.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state_root = self.tmp / "state"
        self.state_root.mkdir()
        self.db_path = self.tmp / "loome.db"
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "USER": "testuser",
            "LOOME_STATE_ROOT": str(self.state_root),
            "LOOME_DATA_DB": str(self.db_path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
        }
        self.env.pop("LOOME_PROJECT_CONFIG", None)

    def _teardown_env(self):
        self._tmp_ctx.cleanup()

    def data_cli(self, *args, expect: int = 0, stdin: str | None = None, db: Path | None = None) -> dict:
        cmd = [sys.executable, "-B", str(DATA_CLI), "--db", str(db or self.db_path), *map(str, args)]
        proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, expect, f"data {args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout)

    def delivery_cli(self, *args, expect: int = 0, cwd: Path | None = None) -> dict:
        cmd = [sys.executable, "-B", str(DELIVERY_CLI), "--db", str(self.db_path), *map(str, args)]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=self.env, cwd=cwd or self.tmp)
        self.assertEqual(proc.returncode, expect, f"delivery {args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout)


class DecidedByGovernanceTests(_IsolatedStoreMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env()

    def tearDown(self):
        self._teardown_env()

    def test_model_validates_structured_decided_by_and_keeps_legacy_compatible(self):
        for valid in ("human:alice", "human:alice.smith_1", "agent:pm", "agent:reviewer-2", "legacy:unattributed"):
            out = store_model.validate("decision", {"title": "rule", "status": "decided", "decided_by": valid})
            self.assertEqual(out["decided_by"], valid)
            self.assertTrue(store_model.is_valid_decided_by(valid))
            self.assertIsNone(store_model.check_decided_by(out))

        for bad in ("alice", "user", "human:", "agent:", "human:two words", "bot:helper",
                    "legacy:someone", "", "human:/bad", 123):
            self.assertFalse(store_model.is_valid_decided_by(bad), bad)
            with self.assertRaises(store_model.ModelError) as ctx:
                store_model.validate("decision", {"title": "rule", "status": "decided", "decided_by": bad})
            self.assertEqual(ctx.exception.code, "invalid")

        # Backward compatibility: legacy callers omitting decided_by still validate by default.
        legacy_out = store_model.validate("decision", {"title": "legacy", "status": "decided"})
        self.assertNotIn("decided_by", legacy_out)
        self.assertIsNotNone(store_model.check_decided_by(legacy_out))

        # Strict mode requires decided_by on decided records, allows omission on proposed/rejected.
        with self.assertRaises(store_model.ModelError):
            store_model.validate("decision", {"title": "strict", "status": "decided"}, require_decided_by=True)
        self.assertEqual(
            store_model.validate("decision", {"title": "open", "status": "proposed"}, require_decided_by=True)["status"],
            "proposed",
        )
        # Clearing decided_by with None works when not strict, fails when strict on decided.
        cleared = store_model.validate("decision", {"title": "clear", "status": "proposed", "decided_by": None})
        self.assertNotIn("decided_by", cleared)
        with self.assertRaises(store_model.ModelError):
            store_model.validate(
                "decision", {"title": "strict-clear", "status": "decided", "decided_by": None},
                require_decided_by=True,
            )

        # CLI enforces decided_by format when passed.
        self.data_cli("init")
        err = self.data_cli("add", "decision", "--title", "bad actor", "--status", "decided",
                            "--set", "decided_by=plainname", expect=1)
        self.assertEqual(err["error"]["code"], "invalid")
        ok = self.data_cli("add", "decision", "--title", "good actor", "--status", "decided",
                           "--set", "decided_by=human:alice")["data"]["record"]
        self.assertEqual(ok["data"]["decided_by"], "human:alice")

    def test_record_to_store_enforces_and_defaults_structured_decided_by(self):
        git_repo = _init_git_repo(self.tmp / "git-repo", self.env)
        ts1 = ledger_mod.iso_now()
        text1 = "Always validate attribution on decided records."
        lid = ledger_mod.make_entry_id("s1", "t1", "user_prompt", text1, ts1)
        ledger_mod.append_entry(self.state_root, {
            "id": lid,
            "ts": ts1,
            "event": "user_prompt",
            "host": "test",
            "session_id": "s1",
            "turn_id": "t1",
            "cwd": str(git_repo),
            "repo": "git-repo",
            "repo_kind": "project",
            "text": text1,
        })

        # Default human slug resolves from git user.email prefix.
        self.assertEqual(record_mod.default_human_decided_by(cwd=git_repo), "human:alice")
        self.assertEqual(record_mod.normalize_decided_by(None, cwd=git_repo), "human:alice")
        self.assertEqual(record_mod.normalize_decided_by("user", cwd=git_repo), "human:alice")
        self.assertEqual(record_mod.normalize_decided_by("agent:reviewer", cwd=git_repo), "agent:reviewer")

        with self.assertRaises(record_mod.RecordError):
            record_mod.normalize_decided_by("plainname", cwd=git_repo)

        # Dry-run rejects invalid decided_by before touching store.
        with self.assertRaises(record_mod.RecordError):
            record_mod.record_to_store(
                self.state_root, self.db_path,
                ledger_ids=[lid], decision_type="process", decision_scope="project",
                project="demo", title="Bad attribution", decision="Should fail",
                decided_by="not-structured", dry_run=True,
            )

        # Legacy CLI default "user" normalizes to structured human:<slug>, keeping verbatim quote.
        old_cwd = os.getcwd()
        try:
            os.chdir(git_repo)
            res = record_mod.record_to_store(
                self.state_root, self.db_path,
                ledger_ids=[lid], decision_type="process", decision_scope="project",
                project="demo", title="Structured attribution", decision="Require structured actor.",
                decided_by="user",
            )
        finally:
            os.chdir(old_cwd)
        rec = res["record"]
        self.assertEqual(rec["data"]["decided_by"], "human:alice")
        self.assertEqual(rec["data"]["user_words"], "Always validate attribution on decided records.")

        # Explicit agent:<role> is accepted and stored verbatim.
        ts2 = ledger_mod.iso_now()
        text2 = "Proceed with agent technical choice."
        lid2 = ledger_mod.make_entry_id("s1", "t2", "user_prompt", text2, ts2)
        ledger_mod.append_entry(self.state_root, {
            "id": lid2,
            "ts": ts2,
            "event": "user_prompt",
            "host": "test",
            "session_id": "s1",
            "turn_id": "t2",
            "cwd": str(git_repo),
            "repo": "git-repo",
            "repo_kind": "project",
            "text": text2,
        })
        res2 = record_mod.record_to_store(
            self.state_root, self.db_path,
            ledger_ids=[lid2], decision_type="technical", decision_scope="project",
            project="demo", title="Agent choice", decision="Use SQLite WAL mode.",
            decided_by="agent:pm",
        )
        self.assertEqual(res2["record"]["data"]["decided_by"], "agent:pm")

    def test_backfill_decided_by_non_destructive_and_idempotent_on_db_and_jsonl(self):
        self.data_cli("init")
        d_legacy = self.data_cli("add", "decision", "--title", "Legacy decided",
                                 "--status", "decided", "--project", "p")["data"]["record"]
        d_good = self.data_cli("add", "decision", "--title", "Attributed decided",
                               "--status", "decided", "--project", "p",
                               "--set", "decided_by=human:bob")["data"]["record"]
        d_prop = self.data_cli("add", "decision", "--title", "Proposed open",
                               "--status", "proposed", "--project", "p")["data"]["record"]

        # Export to JSONL first so we test both SQLite and JSONL paths.
        export_path = self.tmp / "records.loome.jsonl"
        self.data_cli("export", "--project", "p", "--stable", "--out", export_path)
        orig_jsonl = export_path.read_bytes()

        # Default is dry_run=True (non-destructive).
        dry = record_mod.backfill_decided_by(self.db_path, project="p")
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["clean"])
        self.assertEqual(dry["updated"], 1)
        self.assertEqual(dry["updated_ids"], [d_legacy["id"]])
        self.assertEqual(dry["attributed"], 1)
        self.assertNotIn("decided_by", self.data_cli("get", d_legacy["alias"])["data"]["data"])

        # Apply on SQLite DB.
        applied = record_mod.backfill_decided_by(self.db_path, project="p", dry_run=False)
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["updated"], 1)
        self.assertEqual(
            self.data_cli("get", d_legacy["alias"])["data"]["data"]["decided_by"],
            "legacy:unattributed",
        )
        self.assertEqual(self.data_cli("get", d_good["alias"])["data"]["data"]["decided_by"], "human:bob")
        self.assertNotIn("decided_by", self.data_cli("get", d_prop["alias"])["data"]["data"])

        # Second run is a clean idempotent no-op.
        again = record_mod.backfill_decided_by(self.db_path, project="p", dry_run=False)
        self.assertTrue(again["clean"])
        self.assertEqual(again["updated"], 0)
        self.assertEqual(again["attributed"], 2)

        # JSONL dry-run does not modify bytes; real run backfills and is idempotent.
        dry_j = record_mod.backfill_decided_by(export_path, project="p", dry_run=True)
        self.assertEqual(dry_j["updated"], 1)
        self.assertEqual(export_path.read_bytes(), orig_jsonl)
        real_j = record_mod.backfill_decided_by(export_path, project="p", dry_run=False)
        self.assertEqual(real_j["updated"], 1)
        self.assertEqual(
            self.data_cli("get", d_legacy["alias"], db=export_path)["data"]["data"]["decided_by"],
            "legacy:unattributed",
        )
        again_j = record_mod.backfill_decided_by(export_path, project="p", dry_run=False)
        self.assertEqual(again_j["updated"], 0)
        self.assertTrue(again_j["clean"])

    def test_preexisting_legacy_decided_by_stays_editable_linkable_migratable_while_new_invalid_rejected(self):
        """Regression for legacy records created before structured `decided_by` enforcement (#36)."""
        import loome_data  # noqa: PLC0415

        self.data_cli("init")
        it = self.data_cli("add", "work_item", "--title", "Legacy it", "--project", "p")["data"]["record"]

        # Seed two pre-existing legacy records bypassing new validate() (as created by older loome).
        adapter = loome_data.load_adapter()
        db = adapter.open_store(self.db_path)
        legacy_ids = []
        try:
            with db.tx():
                for title, actor in (("Legacy alice", "alice"), ("Legacy user", "user")):
                    ident = store_model.new_id("decision")
                    raw_data = {
                        "title": title,
                        "status": "decided",
                        "project": "p",
                        "decided_by": actor,
                    }
                    ver = store_model.make_version(ident, "decision", [], [], raw_data, db.device_id())
                    db.put_version(ver)
                    db.set_head(ident, "decision", store_model.alias_of(ident), ver["hash"])
                    legacy_ids.append(ident)
        finally:
            db.close()

        for ident, orig_actor in zip(legacy_ids, ("alice", "user")):
            # Updating another field succeeds and preserves the unchanged legacy actor.
            upd = self.data_cli(
                "update", ident, "--expect-rev", "1",
                "--data", json.dumps({"user_words": "hello"}),
            )["data"]["record"]
            self.assertEqual(upd["data"]["user_words"], "hello")
            self.assertEqual(upd["data"]["decided_by"], orig_actor)

            # Linking works cleanly.
            self.data_cli("link", ident, "applies_to", it["id"])

            # Explicitly setting an invalid decided_by on update is STILL rejected.
            bad_upd = self.data_cli(
                "update", ident, "--set", "decided_by=bob", expect=1,
            )
            self.assertEqual(bad_upd["error"]["code"], "invalid")
            bad_same = self.data_cli(
                "update", ident, "--set", f"decided_by={orig_actor}", expect=1,
            )
            self.assertEqual(bad_same["error"]["code"], "invalid")

        # Stage migration script (dry-run and real run) succeeds on pre-existing legacy records.
        mig_script = STORE_DIR / "migrate_stage.py"
        dry_mig = subprocess.run(
            [sys.executable, "-B", str(mig_script), "--db", str(self.db_path), "--project", "p", "--dry-run"],
            capture_output=True, text=True, check=True, env=self.env,
        )
        self.assertEqual(json.loads(dry_mig.stdout)["data"]["updated"], 2)
        real_mig = subprocess.run(
            [sys.executable, "-B", str(mig_script), "--db", str(self.db_path), "--project", "p"],
            capture_output=True, text=True, check=True, env=self.env,
        )
        self.assertEqual(json.loads(real_mig.stdout)["data"]["updated"], 2)
        self.assertEqual(self.data_cli("get", legacy_ids[0])["data"]["data"]["stage"], "dev")

        # Updating a legacy record to a valid structured decided_by succeeds.
        fixed = self.data_cli("update", legacy_ids[0], "--set", "decided_by=human:alice")["data"]["record"]
        self.assertEqual(fixed["data"]["decided_by"], "human:alice")

        # New add with non-conforming decided_by is rejected.
        bad_add = self.data_cli(
            "add", "decision", "--title", "New invalid", "--status", "decided",
            "--set", "decided_by=alice", expect=1,
        )
        self.assertEqual(bad_add["error"]["code"], "invalid")


class CrossStagePreFilterTests(_IsolatedStoreMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env()
        self.data_cli("init")

    def tearDown(self):
        self._teardown_env()

    def test_globs_overlap_deterministic_matrix(self):
        # Overlapping cases (zero false drops)
        for g1, g2 in (
            ("src/pages/**", "src/pages/mall/*.ts"),
            ("src/**/*.py", "src/a.py"),
            ("src/**/*.py", "src/x/y/a.py"),
            ("src/**/auth/*.ts", "src/v2/**/*.ts"),
            ("src/*/index.ts", "src/pages/*.ts"),
            ("src/?.py", "src/a.py"),
            ("**", "anything/here.go"),
            ("", "anything/here.go"),
            ("a/b/c.py", "a/b/c.py"),
        ):
            self.assertTrue(decision_check.globs_overlap(g1, g2), f"expected overlap: {g1!r} vs {g2!r}")
            self.assertTrue(decision_check.globs_overlap(g2, g1), f"expected symmetric overlap: {g2!r} vs {g1!r}")

        # Non-overlapping cases
        for g1, g2 in (
            ("src/auth/**", "src/billing/**"),
            ("src/*.py", "src/sub/*.py"),
            ("*.ts", "*.py"),
            ("src/?.py", "src/ab.py"),
            ("a/**/b", "a/xb"),
            ("docs/*.md", "src/**/*.md"),
        ):
            self.assertFalse(decision_check.globs_overlap(g1, g2), f"expected disjoint: {g1!r} vs {g2!r}")
            self.assertFalse(decision_check.globs_overlap(g2, g1), f"expected symmetric disjoint: {g2!r} vs {g1!r}")

    def test_stage1_emits_overlapping_candidates_and_excludes_linked_disjoint_and_inactive(self):
        it = self.data_cli("add", "work_item", "--title", "Feature X", "--set", 'legacy=["IT-X"]')["data"]["record"]

        # Active dev decision in iteration scope (scoped to auth).
        dev_auth = self.data_cli(
            "add", "decision", "--title", "Dev auth token TTL", "--status", "decided",
            "--set", "decided_by=human:alice",
            "--set", 'scopes=["web@feat/auth:src/auth/**"]',
            "--set", "decision=Tokens expire in 15m",
        )["data"]["record"]
        # Active prototype decision in iteration scope (repo-level binding).
        proto_api = self.data_cli(
            "add", "decision", "--title", "Proto API pagination", "--status", "decided",
            "--set", "decided_by=human:alice",
            "--set", 'repos=["api:proto/p1"]',
            "--set", "decision=Use cursor pagination",
        )["data"]["record"]
        self.data_cli("link", dev_auth["id"], "applies_to", it["id"])
        self.data_cli("link", proto_api["id"], "applies_to", it["id"])

        # 1. Active online decision overlapping dev_auth's scope -> MUST be candidate.
        online_auth = self.data_cli(
            "add", "decision", "--title", "Online auth session", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'scopes=["web@main:src/auth/login.ts"]',
            "--set", "decision=Sessions last 24h",
        )["data"]["record"]

        # 2. Active online decision in DISJOINT scope (billing, no repo-wide binding) -> MUST NOT match.
        online_billing = self.data_cli(
            "add", "decision", "--title", "Online billing", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'scopes=["web@main:src/billing/**"]',
        )["data"]["record"]

        # 3. Active sibling dev decision overlapping dev_auth's scope -> MUST be candidate.
        sibling_dev = self.data_cli(
            "add", "decision", "--title", "Sibling dev auth", "--status", "decided",
            "--set", "decided_by=agent:pm",
            "--set", 'scopes=["web@feat/sso:src/auth/sso/*.ts"]',
        )["data"]["record"]

        # 4. Active online decision overlapping proto_api via repo -> MUST be candidate.
        online_api = self.data_cli(
            "add", "decision", "--title", "Online API paging", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'repos=["api:main"]',
        )["data"]["record"]

        # 5. Superseded online decision -> MUST NOT be candidate.
        online_old = self.data_cli(
            "add", "decision", "--title", "Old superseded online auth", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'scopes=["web@main:src/auth/**"]',
        )["data"]["record"]
        online_repl = self.data_cli(
            "add", "decision", "--title", "Replacement unrelated repo", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'repos=["other:main"]',
        )["data"]["record"]
        self.data_cli("link", online_repl["id"], "supersedes", online_old["id"])

        # 6. Proposed online decision -> MUST NOT be candidate.
        self.data_cli(
            "add", "decision", "--title", "Proposed online auth", "--status", "proposed",
            "--set", 'scopes=["web@main:src/auth/**"]',
        )

        # 7. Already-linked online decisions (promotes, revises, conflicts_with) -> MUST NOT be candidates.
        online_promoted = self.data_cli(
            "add", "decision", "--title", "Already promoted", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'scopes=["web@main:src/auth/**"]',
        )["data"]["record"]
        self.data_cli("link", online_promoted["id"], "promotes", dev_auth["id"])

        online_revised = self.data_cli(
            "add", "decision", "--title", "Already revised", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'scopes=["web@main:src/auth/**"]',
        )["data"]["record"]
        self.data_cli("link", dev_auth["id"], "revises", online_revised["id"])

        online_conflict = self.data_cli(
            "add", "decision", "--title", "Already conflicting", "--status", "decided",
            "--set", "decided_by=human:bob",
            "--set", 'scopes=["web@main:src/auth/**"]',
        )["data"]["record"]
        self.data_cli("link", dev_auth["id"], "conflicts_with", online_conflict["id"])

        # Run `delivery.py decisions IT-X` (preserving existing CLI interface!).
        out = self.delivery_cli("decisions", "IT-X")["data"]
        self.assertTrue(out["clean"])  # Stage-1 candidates are not confirmed conflicts.
        self.assertEqual(out["findings"], [])
        self.assertEqual(out["conflicts"], [])

        pairs = {(c["source"]["id"], c["target"]["id"]): c for c in out["cross_stage_candidates"]}
        self.assertEqual(
            set(pairs.keys()),
            {
                (dev_auth["id"], online_auth["id"]),
                (dev_auth["id"], sibling_dev["id"]),
                (proto_api["id"], online_api["id"]),
            },
        )
        # Verify disjoint, superseded, and already-linked targets are absent.
        target_ids = {c["target"]["id"] for c in out["cross_stage_candidates"]}
        for excluded in (online_billing["id"], online_old["id"], online_promoted["id"],
                         online_revised["id"], online_conflict["id"]):
            self.assertNotIn(excluded, target_ids)

        # Verify overlap diagnostics.
        auth_cand = pairs[(dev_auth["id"], online_auth["id"])]
        self.assertEqual(auth_cand["source_stage"], "dev")
        self.assertEqual(auth_cand["target_stage"], "online")
        self.assertEqual(auth_cand["overlapping_scopes"],
                         [["web@feat/auth:src/auth/**", "web@main:src/auth/login.ts"]])
        api_cand = pairs[(proto_api["id"], online_api["id"])]
        self.assertEqual(api_cand["source_stage"], "prototype")
        self.assertEqual(api_cand["target_stage"], "online")
        self.assertEqual(api_cand["overlapping_repos"], ["api"])

        # Two sibling dev decisions BOTH in scope are deduplicated into one pair.
        self.data_cli("link", sibling_dev["id"], "applies_to", it["id"])
        out2 = self.delivery_cli("decisions", "IT-X")["data"]
        sib_pairs = [
            frozenset((c["source"]["id"], c["target"]["id"]))
            for c in out2["cross_stage_candidates"]
            if frozenset((c["source"]["id"], c["target"]["id"])) == frozenset((dev_auth["id"], sibling_dev["id"]))
        ]
        self.assertEqual(len(sib_pairs), 1)


class DecisionPromoteTests(_IsolatedStoreMixin, unittest.TestCase):
    def setUp(self):
        self._setup_env()
        self.data_cli("init")

    def tearDown(self):
        self._teardown_env()

    def test_dry_run_confirm_release_link_checks_sync_and_idempotency(self):
        # Create a real git repo with one merged branch (`feat/merged`) and one unmerged branch (`feat/unmerged`).
        app_repo = _init_git_repo(self.tmp / "app", self.env, branch="main")
        _git(app_repo, "checkout", "-q", "-b", "feat/merged", env=self.env)
        (app_repo / "merged.txt").write_text("merged\n", encoding="utf-8")
        _git(app_repo, "add", "merged.txt", env=self.env)
        _git(app_repo, "commit", "-q", "-m", "feat merged", env=self.env)
        _git(app_repo, "checkout", "-q", "main", env=self.env)
        _git(app_repo, "merge", "-q", "--no-ff", "feat/merged", "-m", "merge feat/merged", env=self.env)

        _git(app_repo, "checkout", "-q", "-b", "feat/unmerged", env=self.env)
        (app_repo / "unmerged.txt").write_text("wip\n", encoding="utf-8")
        _git(app_repo, "add", "unmerged.txt", env=self.env)
        _git(app_repo, "commit", "-q", "-m", "feat unmerged", env=self.env)
        _git(app_repo, "checkout", "-q", "main", env=self.env)

        it = self.data_cli("add", "work_item", "--title", "Release 1.5", "--project", "demo",
                           "--set", 'legacy=["IT-15"]')["data"]["record"]
        rel = self.data_cli("add", "release", "--title", "v1.5.0", "--project", "demo")["data"]["record"]

        # Eligible dev decision (merged branch, rich fields + legacy number which must NOT be cloned).
        dev_dec = self.data_cli(
            "add", "decision", "--title", "Cache TTL policy", "--status", "decided",
            "--project", "demo",
            "--data", json.dumps({
                "type": "technical",
                "scope": "project",
                "decided_by": "human:alice",
                "decision": "Use 5 minute TTL",
                "question": "What TTL for cache?",
                "repos": ["app:feat/merged"],
                "scopes": ["app@feat/merged:src/cache/**", "app:src/shared/*.py"],
                "legacy": ["1.5/D-1"],
                "chosen": "lru-5m",
                "candidates": [
                    {"name": "lru-5m", "comparison": "bounded memory, fast"},
                    {"name": "no-cache", "comparison": "high DB load"},
                ],
            }),
        )["data"]["record"]

        # Eligible prototype decision (no incoming promotes yet, unmerged branch -> ancestry warning).
        proto_dec = self.data_cli(
            "add", "decision", "--title", "Proto unmerged rule", "--status", "decided",
            "--project", "demo",
            "--set", "stage=prototype",
            "--set", "decided_by=human:alice",
            "--set", 'repos=["app:proto/demo"]',
            "--set", "type=product",
            "--set", "scope=project",
            "--set", "decision=Show badge on cards",
        )["data"]["record"]

        # Eligible dev decision on unmerged branch to test not_ancestor warning.
        unmerged_dev = self.data_cli(
            "add", "decision", "--title", "Unmerged branch rule", "--status", "decided",
            "--project", "demo",
            "--set", "decided_by=agent:pm",
            "--set", 'repos=["app:feat/unmerged"]',
            "--set", "decision=Retry 3 times",
        )["data"]["record"]

        # Prototype already promoted to dev -> must be SKIPPED (not promoted again).
        proto_already_dev = self.data_cli(
            "add", "decision", "--title", "Proto promoted to dev", "--status", "decided",
            "--project", "demo",
            "--set", "stage=prototype",
            "--set", "decided_by=human:alice",
        )["data"]["record"]
        self.data_cli("link", dev_dec["id"], "promotes", proto_already_dev["id"])

        # Non-promotable decisions: proposed, online, unstaged.
        proposed_dec = self.data_cli(
            "add", "decision", "--title", "Still open", "--status", "proposed",
            "--project", "demo", "--set", "stage=dev",
        )["data"]["record"]
        online_dec = self.data_cli(
            "add", "decision", "--title", "Already online", "--status", "decided",
            "--project", "demo", "--set", "stage=online", "--set", "decided_by=human:bob",
        )["data"]["record"]
        unstaged_dec = self.data_cli(
            "add", "decision", "--title", "Unstaged legacy", "--status", "decided",
            "--project", "demo",
        )["data"]["record"]

        for d in (dev_dec, proto_dec, unmerged_dev, proto_already_dev, proposed_dec, online_dec, unstaged_dec):
            self.data_cli("link", d["id"], "applies_to", it["id"])

        # Add a check derived from dev_dec so we verify checks.sync() actually runs on --confirm.
        ck = self.delivery_cli(
            "checks", "add",
            "--kind", "rubric",
            "--title", "Cache TTL check",
            "--statement", "passes when TTL is 5m",
            "--derived-from", dev_dec["alias"],
        )["data"]

        # 1. Dry-run preview (default, no --confirm).
        preview_env = self.delivery_cli(
            "decisions", "promote",
            "--work-item", "IT-15",
            "--release", rel["alias"],
            "--target-branch", "main",
            "--repo-root", f"app={app_repo}",
        )
        preview = preview_env["data"]
        self.assertTrue(preview["dry_run"])
        self.assertFalse(preview["confirm"])
        self.assertEqual(preview["target_branch"], "main")
        self.assertEqual(preview["promoted"], [])
        self.assertIsNone(preview["checks_sync"])

        cand_by_src = {c["source"]["id"]: c for c in preview["candidates"]}
        self.assertEqual(set(cand_by_src.keys()), {dev_dec["id"], proto_dec["id"], unmerged_dev["id"]})

        # Verify skipped reasons.
        skipped_by_src = {s["source"]["id"]: s["reason"] for s in preview["skipped"]}
        self.assertEqual(skipped_by_src[proto_already_dev["id"]], "already_promoted")
        self.assertEqual(skipped_by_src[proposed_dec["id"]], "status is proposed")
        self.assertEqual(skipped_by_src[online_dec["id"]], "stage is online")
        self.assertEqual(skipped_by_src[unstaged_dec["id"]], "stage is unstaged")

        # Verify proposed online clone fields & branch remapping.
        dev_prop = cand_by_src[dev_dec["id"]]["proposed"]
        self.assertEqual(dev_prop["stage"], "online")
        self.assertEqual(dev_prop["status"], "decided")
        self.assertEqual(dev_prop["decided_by"], "human:alice")
        self.assertEqual(dev_prop["type"], "technical")
        self.assertEqual(dev_prop["scope"], "project")
        self.assertEqual(dev_prop["decision"], "Use 5 minute TTL")
        self.assertEqual(len(dev_prop["candidates"]), 2)
        self.assertEqual(dev_prop["repos"], ["app:main"])
        self.assertEqual(dev_prop["scopes"], ["app@main:src/cache/**", "app:src/shared/*.py"])
        self.assertNotIn("legacy", dev_prop)

        # Verify git merge ancestry results + warning on unmerged branch.
        self.assertEqual(cand_by_src[dev_dec["id"]]["ancestry"][0]["status"], "ancestor")
        self.assertTrue(cand_by_src[dev_dec["id"]]["ancestry"][0]["merged"])
        self.assertEqual(cand_by_src[unmerged_dev["id"]]["ancestry"][0]["status"], "not_ancestor")
        self.assertFalse(cand_by_src[unmerged_dev["id"]]["ancestry"][0]["merged"])
        self.assertTrue(any("feat/unmerged" in w for w in preview_env["warnings"]))

        # Dry-run wrote ZERO new online decisions.
        online_before = self.data_cli("q", "--kind", "decision", "--stage", "online")["data"]
        self.assertEqual(len(online_before), 1)  # only `online_dec`

        # 2. Confirmed execution (`--confirm`).
        conf_env = self.delivery_cli(
            "decisions", "promote",
            "--work-item", "IT-15",
            "--release", rel["alias"],
            "--target-branch", "main",
            "--repo-root", f"app={app_repo}",
            "--confirm",
        )
        res = conf_env["data"]
        self.assertFalse(res["dry_run"])
        self.assertTrue(res["confirm"])
        self.assertEqual(len(res["promoted"]), 3)
        self.assertIsNotNone(res["checks_sync"])
        self.assertGreaterEqual(res["checks_sync"]["checked"], 1)

        # Verify created online records and links in store.
        promoted_by_src = {p["source"]["id"]: p for p in res["promoted"]}
        online_for_dev_id = promoted_by_src[dev_dec["id"]]["online"]["id"]
        online_full = self.data_cli("get", online_for_dev_id)["data"]
        self.assertEqual(online_full["data"]["stage"], "online")
        self.assertEqual(online_full["data"]["decided_by"], "human:alice")
        self.assertEqual(online_full["data"]["repos"], ["app:main"])
        out_links = {(e["rel"], e["dst"]) for e in online_full["links"]["out"]}
        self.assertIn(("promotes", dev_dec["id"]), out_links)
        self.assertIn(("ships_in", rel["id"]), out_links)

        # Legacy number still uniquely resolves to original dev_dec (not ambiguous!).
        self.assertEqual(self.data_cli("get", "1.5/D-1")["data"]["id"], dev_dec["id"])

        # Source dev_dec now has incoming promotes link and carries promoted_by in queries.
        dev_after = self.data_cli("get", dev_dec["id"])["data"]
        self.assertIn(("promotes", online_for_dev_id),
                      {(e["rel"], e["src"]) for e in dev_after["links"]["in"]})
        dev_q = {r["id"]: r for r in self.data_cli("q", "--kind", "decision", "--stage", "dev")["data"]}
        self.assertIn(online_full["alias"], [p["alias"] for p in dev_q[dev_dec["id"]].get("promoted_by", [])])

        # Stage-1 cross_stage_candidates no longer pairs dev_dec with its promoted online clone!
        chk_after = self.delivery_cli("decisions", "IT-15")["data"]
        for cand in chk_after["cross_stage_candidates"]:
            self.assertNotEqual(
                (cand["source"]["id"], cand["target"]["id"]),
                (dev_dec["id"], online_for_dev_id),
            )

        # 3. Second `--confirm` run is idempotent (skips all already-promoted decisions).
        res2 = self.delivery_cli(
            "decisions", "promote",
            "--work-item", "IT-15",
            "--release", rel["alias"],
            "--target-branch", "main",
            "--confirm",
        )["data"]
        self.assertEqual(res2["candidates"], [])
        self.assertEqual(res2["promoted"], [])
        self.assertEqual(
            {s["source"]["id"] for s in res2["skipped"] if s["reason"] == "already_promoted"},
            {dev_dec["id"], proto_dec["id"], unmerged_dev["id"], proto_already_dev["id"]},
        )
        # Keep flake8/pyflakes quiet on ck.
        self.assertTrue(ck["id"])

    def test_promote_usage_errors_and_global_flag_forms(self):
        it = self.data_cli("add", "work_item", "--title", "It 1")["data"]["record"]
        dec = self.data_cli("add", "decision", "--title", "D1", "--status", "decided",
                            "--set", "stage=dev", "--set", "decided_by=human:alice")["data"]["record"]
        self.data_cli("link", dec["id"], "applies_to", it["id"])

        # Non-online --target-branch rejected with usage error (exit 2).
        bad_branch = self.delivery_cli(
            "decisions", "promote", "--work-item", it["alias"], "--target-branch", "feat/x", expect=2
        )
        self.assertEqual(bad_branch["error"]["code"], "usage")

        # Non-work_item --work-item rejected with usage error (exit 2).
        bad_it = self.delivery_cli(
            "decisions", "promote", "--work-item", dec["alias"], expect=2
        )
        self.assertEqual(bad_it["error"]["code"], "usage")

        # Non-release --release rejected with usage error (exit 2).
        bad_rel = self.delivery_cli(
            "decisions", "promote", "--work-item", it["alias"], "--release", it["alias"], expect=2
        )
        self.assertEqual(bad_rel["error"]["code"], "usage")

        # Malformed --repo-root rejected with usage error (exit 2).
        bad_rr = self.delivery_cli(
            "decisions", "promote", "--work-item", it["alias"], "--repo-root", "missing-equals", expect=2
        )
        self.assertEqual(bad_rr["error"]["code"], "usage")

        # Release tag `v1.2.0` is accepted as an online --target-branch; `--db=...` form works too.
        cmd = [
            sys.executable, "-B", str(DELIVERY_CLI),
            f"--db={self.db_path}",
            "decisions", "promote", "--work-item", it["alias"], "--target-branch", "v1.2.0",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, env=self.env, cwd=self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        parsed = json.loads(proc.stdout)["data"]
        self.assertEqual(parsed["target_branch"], "v1.2.0")
        self.assertEqual(len(parsed["candidates"]), 1)
        self.assertEqual(parsed["work_item"]["alias"], it["alias"])

        # Existing `delivery.py decisions <work_item>` returns `"work_item"` key.
        check_out = self.delivery_cli("decisions", it["alias"])["data"]
        self.assertTrue(check_out["clean"])
        self.assertEqual(check_out["work_item"]["alias"], it["alias"])
        self.assertEqual(len(check_out["decisions"]), 1)
        self.assertIn("cross_stage_candidates", check_out)

    def test_promote_normalizes_legacy_or_missing_decided_by_without_blocking_and_keeps_source_untouched(self):
        """Regression for promoting legacy dev decisions with plain or missing decided_by (#37)."""
        import loome_data  # noqa: PLC0415

        it = self.data_cli("add", "work_item", "--title", "Legacy promote it", "--project", "demo")["data"]["record"]
        # One normal modern dev decision.
        modern = self.data_cli(
            "add", "decision", "--title", "Modern dev rule", "--status", "decided",
            "--project", "demo", "--set", "stage=dev", "--set", "decided_by=human:bob",
            "--set", 'repos=["app:feat/modern"]',
        )["data"]["record"]
        # One dev decision with missing decided_by.
        missing_actor = self.data_cli(
            "add", "decision", "--title", "Missing actor rule", "--status", "decided",
            "--project", "demo", "--set", "stage=dev",
            "--set", 'repos=["app:feat/missing"]',
        )["data"]["record"]

        # Seed one pre-existing legacy dev decision with plain `decided_by: "alice"`.
        adapter = loome_data.load_adapter()
        db = adapter.open_store(self.db_path)
        try:
            with db.tx():
                legacy_id = store_model.new_id("decision")
                raw_data = {
                    "title": "Legacy plain actor rule",
                    "status": "decided",
                    "stage": "dev",
                    "project": "demo",
                    "decided_by": "alice",
                    "repos": ["app:feat/legacy"],
                }
                ver = store_model.make_version(legacy_id, "decision", [], [], raw_data, db.device_id())
                db.put_version(ver)
                db.set_head(legacy_id, "decision", store_model.alias_of(legacy_id), ver["hash"])
        finally:
            db.close()

        for d_id in (modern["id"], missing_actor["id"], legacy_id):
            self.data_cli("link", d_id, "applies_to", it["id"])

        # Dry-run succeeds for ALL 3 decisions, normalizing missing/legacy actors with warnings.
        dry_env = self.delivery_cli("decisions", "promote", "--work-item", it["alias"])
        dry = dry_env["data"]
        self.assertTrue(dry["dry_run"])
        by_src = {c["source"]["id"]: c for c in dry["candidates"]}
        self.assertEqual(set(by_src.keys()), {modern["id"], missing_actor["id"], legacy_id})
        self.assertEqual(by_src[modern["id"]]["proposed"]["decided_by"], "human:bob")
        self.assertEqual(by_src[missing_actor["id"]]["proposed"]["decided_by"], "legacy:unattributed")
        self.assertEqual(by_src[legacy_id]["proposed"]["decided_by"], "legacy:unattributed")
        self.assertTrue(any("alice" in w and "legacy:unattributed" in w for w in dry_env["warnings"]))
        self.assertTrue(any("missing decided_by" in w for w in dry_env["warnings"]))

        # Confirmed promotion creates valid online clones and leaves source legacy record untouched.
        conf_env = self.delivery_cli("decisions", "promote", "--work-item", it["alias"], "--confirm")
        promoted = {p["source"]["id"]: p for p in conf_env["data"]["promoted"]}
        self.assertEqual(len(promoted), 3)
        self.assertEqual(
            self.data_cli("get", promoted[legacy_id]["online"]["id"])["data"]["data"]["decided_by"],
            "legacy:unattributed",
        )
        self.assertEqual(
            self.data_cli("get", promoted[missing_actor["id"]]["online"]["id"])["data"]["data"]["decided_by"],
            "legacy:unattributed",
        )
        # Source records remain untouched!
        self.assertEqual(self.data_cli("get", legacy_id)["data"]["data"]["decided_by"], "alice")
        self.assertNotIn("decided_by", self.data_cli("get", missing_actor["id"])["data"]["data"])


if __name__ == "__main__":
    unittest.main()
