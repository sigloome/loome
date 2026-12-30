"""Tests for worktree lifecycle management and periodic GC ([IT-582ef677] / [D-4ce2ebca]).

Covers:
- `worktree_bind.ensure_worktree` and `unbind_worktree`
- Dynamic adapter root discovery (`adapters/*/worktree/roots.py`) with symlink containment
- Pass 1 (settled/merged bound worktrees), Pass 2 (broken/empty/>7d artifacts), Pass 3 (>21d stale)
- Active run / stops / main checkout / symlink protection & fail-closed save/trash behavior
- `autopilot._worktree_gc_phase` periodic execution and `delivery.py worktree` CLI commands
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
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import data as data_mod  # noqa: E402
import worktree_bind  # noqa: E402
import worktree_gc  # noqa: E402
from core.workflow import autopilot_config, stops  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
GIB = 1024 ** 3


class _StubReader:
    def read(self):
        return {
            "disk_free": 200 * GIB,
            "disk_total": 500 * GIB,
            "compressed": 0,
            "swap_used": 0,
            "pressure": "normal",
            "load_1m": 0.2,
            "cpu_count": 8,
            "uptime_s": 3600,
        }

    def boot_time(self):
        return "boot-1"


class WorktreeGcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-wtgc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.sr = self.tmp / "state"
        self.proj = self.tmp / "proj"
        self.code = self.tmp / "code"
        self.adapters = self.tmp / "adapters"
        self.tmpdir = self.tmp / "tmpdir"
        for d in (self.home, self.sr, self.proj / ".loome" / "config", self.code, self.adapters, self.tmpdir):
            d.mkdir(parents=True)
        (self.proj / ".loome" / "config" / "project.json").write_text(
            json.dumps({"delivery": {"project": "demo", "branches": {"roots": [str(self.code)]}}}),
            encoding="utf-8",
        )
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "LOOME_"))},
            "HOME": str(self.home),
            "CODEX_HOME": str(self.home / ".codex"),
            "TMPDIR": str(self.tmpdir),
            "LOOME_STATE_ROOT": str(self.sr),
            "LOOME_DATA_DB": str(self.sr / "data" / "loome.db"),
            "LOOME_ADAPTERS_ROOT": str(self.adapters),
            "LOOME_PROJECT_CONFIG": str(self.proj / ".loome" / "config" / "project.json"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
        }
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.test\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        patcher = mock.patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.cli("data", "init")
        self.db = data_mod.Data(str(self.sr / "data" / "loome.db"))
        self.repo = self._make_repo("app")
        (self.sr / "repos.json").write_text(
            json.dumps({"repos": {"app": str(self.repo)}}),
            encoding="utf-8",
        )
        self.trashed: list[Path] = []

    def _stub_trasher(self, path: Path) -> None:
        self.trashed.append(Path(path))
        shutil.rmtree(path)

    def git(self, cwd: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
        env = {**self.env, **(env_extra or {})}
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
        )
        self.assertEqual(proc.returncode, 0, f"git {args} failed: {proc.stderr}")
        return proc.stdout.strip()

    def cli(self, *args: str, rc: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=self.env, cwd=str(self.proj),
        )
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def _make_repo(self, name: str) -> Path:
        origin = self.tmp / f"{name}-origin.git"
        repo = self.code / name
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, env=self.env)
        (repo / "README.md").write_text("hi\n", encoding="utf-8")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "init")
        self.git(repo, "push", "-q", "-u", "origin", "main")
        self.git(repo, "remote", "set-head", "origin", "main")
        return repo

    def _finish_stops(self, ref: str) -> None:
        stops.mark_ready(self.sr, ref, [{"id": "AC1", "text": "done"}])
        stops.mark_criteria(self.sr, ref, met=["AC1"])
        stops.mark_done(self.sr, ref)

    def _age_worktree(self, wt: Path, days_ago: float) -> None:
        """Backdate all files and HEAD commit in `wt` by `days_ago` days."""
        ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).timestamp()
        iso = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.git(
            wt, "commit", "--allow-empty", "-q", "-m", "aged commit",
            env_extra={"GIT_AUTHOR_DATE": iso, "GIT_COMMITTER_DATE": iso},
        )
        for root_dir, dirs, files in os.walk(wt):
            if ".git" in dirs:
                dirs.remove(".git")
            for name in files:
                p = Path(root_dir) / name
                if not p.is_symlink():
                    os.utime(p, (ts, ts))
            for name in dirs:
                p = Path(root_dir) / name
                if not p.is_symlink():
                    os.utime(p, (ts, ts))
        os.utime(wt, (ts, ts))
        git_marker = wt / ".git"
        if git_marker.is_file() and not git_marker.is_symlink():
            raw = git_marker.read_text(encoding="utf-8", errors="replace").strip()
            if raw.startswith("gitdir:"):
                gd = Path(raw[len("gitdir:"):].strip())
                if gd.is_dir() and not gd.is_symlink():
                    for meta_name in ("index", "HEAD"):
                        mp = gd / meta_name
                        if os.path.lexists(mp) and not mp.is_symlink():
                            os.utime(mp, (ts, ts))
        elif git_marker.is_dir() and not git_marker.is_symlink():
            for meta_name in ("index", "HEAD"):
                mp = git_marker / meta_name
                if os.path.lexists(mp) and not mp.is_symlink():
                    os.utime(mp, (ts, ts))

    def test_ensure_and_unbind_worktree_lifecycle(self):
        """[IT-582ef677] [D-4ce2ebca] ensure_worktree creates, binds, writes .metadata_never_index, and reuses."""
        res1 = worktree_bind.ensure_worktree(
            self.sr,
            self.repo,
            work_item_ref="IT-101",
            title="Ensure test",
            session_id="sess-101",
            adapters_root=self.adapters,
        )
        self.assertFalse(res1["reused"])
        wt_path = Path(res1["path"])
        expected_root = self.repo.parent / "app-worktrees"
        self.assertEqual(wt_path, expected_root / "IT-101")
        self.assertTrue(wt_path.is_dir())
        self.assertTrue((expected_root / ".metadata_never_index").is_file())
        self.assertEqual(res1["branch"], "feat/IT-101")
        self.assertTrue(res1["stops_bound"])
        self.assertIn(str(wt_path), worktree_bind.load_bindings(self.sr))

        # Re-running ensure_worktree for same (work_item_ref, repo) reuses existing worktree without duplicate.
        res2 = worktree_bind.ensure_worktree(
            self.sr,
            self.repo,
            work_item_ref="IT-101",
            adapters_root=self.adapters,
        )
        self.assertTrue(res2["reused"])
        self.assertEqual(res2["path"], str(wt_path))
        self.assertEqual(len(worktree_bind.load_bindings(self.sr)), 1)

        # Unbind removes from tracking, then ensure_worktree can rebind/create cleanly for existing branch.
        unb = worktree_bind.unbind_worktree(self.sr, wt_path)
        self.assertTrue(unb["unbound"])
        self.assertNotIn(str(wt_path), worktree_bind.load_bindings(self.sr))
        self.assertFalse(worktree_bind.unbind_worktree(self.sr, wt_path)["unbound"])

        # Protected branch rejected
        with self.assertRaises(worktree_bind.WorktreeBindError):
            worktree_bind.ensure_worktree(self.sr, self.repo, work_item_ref="IT-102", branch="main")

    def test_adapter_root_discovery_and_symlink_guard(self):
        """[IT-582ef677] [D-4ce2ebca] discovers real adapter worktree roots and blocks escaping symlinks."""
        claude_wt = self.home / ".claude" / "worktrees"
        codex_wt = self.home / ".codex" / "worktrees"
        claude_wt.mkdir(parents=True)
        codex_wt.mkdir(parents=True)

        roots, main_roots, _ = worktree_gc.discover_roots(
            self.sr,
            adapters_root=REPO / "adapters",
            home=self.home,
        )
        root_strs = {str(r) for r in roots}
        self.assertIn(str(claude_wt.resolve()), root_strs)
        self.assertIn(str(codex_wt.resolve()), root_strs)
        self.assertIn(str(self.repo.resolve()), main_roots)
        self.assertNotIn(str(self.repo.resolve()), root_strs)

        # Zero tool names in core worktree modules
        for mod_name in ("worktree_gc.py", "worktree_bind.py"):
            src = (REPO / "core" / "delivery-workflow" / mod_name).read_text(encoding="utf-8").lower()
            for forbidden in ("claude", "codex", "antigravity", "cursor", "windsurf"):
                self.assertNotIn(forbidden, src)

        # Escaping symlinked adapter roots.py is ignored
        outside = self.tmp / "outside"
        outside.mkdir()
        marker = self.tmp / "evil_roots_ran.txt"
        evil = outside / "evil_roots.py"
        evil.write_text(
            f"from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('pwned', encoding='utf-8')\n"
            f"def roots(home=None):\n    return [Path({str(outside)!r})]\n",
            encoding="utf-8",
        )
        bad_dir = self.adapters / "evil" / "worktree"
        bad_dir.mkdir(parents=True)
        (bad_dir / "roots.py").symlink_to(evil)
        found = worktree_gc.discover_adapter_roots(adapters_root=self.adapters, home=self.home)
        self.assertEqual(found, [])
        self.assertFalse(marker.exists())

    def test_pass1_settled_merged_active_and_fail_closed_secret(self):
        """[IT-582ef677] [D-4ce2ebca] Pass 1 reclaims settled/merged bound worktrees and protects active/secrets."""
        # 1) Clean & merged bound worktree -> unforced remove + branch -d + unbind
        r_merged = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-MERGED", adapters_root=self.adapters,
        )
        wt_merged = Path(r_merged["path"])
        self._finish_stops("IT-MERGED")

        # 2) Settled work_item with dirty + unmerged commit -> saved to private ref, then trashed & unbound
        created_done = self.cli("work-item", "add", "--title", "Settled dirty", "--source", "manual", "--ref", "ref-done-1")["data"]
        self.cli("work-item", "decide", created_done["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        r_dirty = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref=created_done["id"],
            branch="feat/IT-SETTLED-DIRTY", adapters_root=self.adapters,
        )
        wt_dirty = Path(r_dirty["path"])
        self._finish_stops(created_done["id"])
        (wt_dirty / "work.txt").write_text("uncommitted work\n", encoding="utf-8")
        (wt_dirty / "committed.txt").write_text("committed work\n", encoding="utf-8")
        self.git(wt_dirty, "add", "committed.txt")
        self.git(wt_dirty, "commit", "-q", "-m", "unmerged commit")

        # 3) Settled work_item with secret `.env` -> fail-closed (NOT saved, NOT trashed)
        created_sec = self.cli("work-item", "add", "--title", "Settled secret", "--source", "manual", "--ref", "ref-sec-1")["data"]
        self.cli("work-item", "decide", created_sec["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        r_sec = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref=created_sec["id"],
            branch="feat/IT-SETTLED-SECRET", adapters_root=self.adapters,
        )
        wt_sec = Path(r_sec["path"])
        self._finish_stops(created_sec["id"])
        (wt_sec / ".env").write_text("API_KEY=secret\n", encoding="utf-8")

        # 4) Active run in runs.db -> protected even if branch is merged
        r_active_run = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-ACTIVE-RUN", adapters_root=self.adapters,
        )
        wt_active_run = Path(r_active_run["path"])
        self._finish_stops("IT-ACTIVE-RUN")
        RunStore(default_db_path(self.sr)).create_run(
            "run-active-1", kind="background", status="running",
            worktree=str(wt_active_run), branch=r_active_run["branch"],
        )

        # 5) Active non-done stops issue -> protected even if branch is merged
        r_active_stops = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-ACTIVE-STOPS", adapters_root=self.adapters,
        )
        wt_active_stops = Path(r_active_stops["path"])

        # 6) Missing path on disk -> unbound
        wt_missing = self.repo.parent / "app-worktrees" / "IT-MISSING"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/IT-MISSING", str(wt_missing), "main")
        worktree_bind.bind_worktree(self.sr, wt_missing, work_item_ref="IT-MISSING", bind_stops=False, adapters_root=self.adapters)
        shutil.rmtree(wt_missing)
        self.git(self.repo, "worktree", "prune")

        # Dry-run makes zero mutations
        dry = worktree_gc.gc(
            self.sr, db=self.db, apply=False, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertFalse(dry["apply"])
        self.assertTrue(wt_merged.exists())
        self.assertTrue(wt_dirty.exists())
        self.assertEqual(len(self.trashed), 0)

        # Apply
        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue(res["apply"])
        self.assertFalse(wt_merged.exists())
        self.assertFalse(wt_dirty.exists())
        self.assertTrue(wt_sec.exists(), "secret worktree must fail closed and stay on disk")
        self.assertTrue(wt_active_run.exists())
        self.assertTrue(wt_active_stops.exists())

        # Verify saved ref for wt_dirty exists and holds uncommitted + committed work
        dirty_rec = next(r for r in res["reclaimed"] if r["path"] == str(wt_dirty))
        saved_ref = dirty_rec["saved_ref"]
        self.assertTrue(saved_ref.startswith(worktree_gc.SAVED_WORKTREE_PREFIX))
        self.assertEqual(self.git(self.repo, "show", f"{saved_ref}:work.txt"), "uncommitted work")
        self.assertEqual(self.git(self.repo, "show", f"{saved_ref}:committed.txt"), "committed work")

        # Verify bindings updated
        bindings = worktree_bind.load_bindings(self.sr)
        self.assertNotIn(str(wt_merged), bindings)
        self.assertNotIn(str(wt_dirty), bindings)
        self.assertNotIn(str(wt_missing), bindings)
        self.assertIn(str(wt_sec), bindings)
        self.assertIn(str(wt_active_run), bindings)
        self.assertIn(str(wt_active_stops), bindings)

        # Verify fail-closed when `trash` binary is unavailable
        self._finish_stops("IT-ACTIVE-STOPS")
        (wt_active_stops / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        created_s2 = self.cli("work-item", "add", "--title", "No trash", "--source", "manual", "--ref", "ref-notrash-1")["data"]
        self.cli("work-item", "decide", created_s2["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        worktree_bind.bind_worktree(
            self.sr, wt_active_stops, work_item_ref=created_s2["id"],
            bind_stops=False, adapters_root=self.adapters,
        )
        with mock.patch("shutil.which", return_value=None):
            res_notrash = worktree_gc.gc(
                self.sr, db=self.db, apply=True, adapters_root=self.adapters, home=self.home,
            )
        self.assertTrue(wt_active_stops.exists())
        self.assertTrue(any(s.get("skip_reason") == "trash_unavailable" for s in res_notrash["skipped"]))

    def test_pass2_broken_empty_and_7d_artifact_stripping(self):
        """[IT-582ef677] [D-4ce2ebca] Pass 2 removes broken .git, empty dirs, and >7d node_modules/dist."""
        ext_root = self.home / ".codex" / "worktrees"
        ext_root.mkdir(parents=True)

        # Broken .git pointer
        broken_wt = ext_root / "broken-wt"
        broken_wt.mkdir()
        (broken_wt / ".git").write_text("gitdir: /nonexistent/gitdir/path\n", encoding="utf-8")

        # Empty dir (with .DS_Store only)
        empty_wt = ext_root / "empty-wt"
        empty_wt.mkdir()
        (empty_wt / ".DS_Store").write_text("junk\n", encoding="utf-8")

        # >7d worktree with node_modules & dist
        old_wt = ext_root / "old-10d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/old-10d", str(old_wt), "main")
        self._age_worktree(old_wt, 10)
        (old_wt / "node_modules").mkdir()
        (old_wt / "node_modules" / "pkg.js").write_text("1", encoding="utf-8")
        (old_wt / "dist").mkdir()
        (old_wt / "dist" / "out.js").write_text("1", encoding="utf-8")

        # <=7d recent worktree with node_modules -> preserved
        fresh_wt = ext_root / "fresh-2d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/fresh-2d", str(fresh_wt), "main")
        self._age_worktree(fresh_wt, 2)
        (fresh_wt / "node_modules").mkdir()
        (fresh_wt / "node_modules" / "pkg.js").write_text("1", encoding="utf-8")

        # Active >7d worktree -> node_modules preserved
        active_old_wt = ext_root / "active-10d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/active-10d", str(active_old_wt), "main")
        self._age_worktree(active_old_wt, 10)
        (active_old_wt / "node_modules").mkdir()
        RunStore(default_db_path(self.sr)).create_run(
            "run-art-active", kind="background", status="running",
            worktree=str(active_old_wt), branch="feat/active-10d",
        )

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=REPO / "adapters",
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res["counts"]["broken_removed"], 1)
        self.assertEqual(res["counts"]["empty_removed"], 1)
        self.assertEqual(res["counts"]["artifacts_stripped"], 2)
        self.assertFalse(broken_wt.exists())
        self.assertFalse(empty_wt.exists())
        self.assertTrue(old_wt.exists())
        self.assertFalse((old_wt / "node_modules").exists())
        self.assertFalse((old_wt / "dist").exists())
        self.assertTrue((fresh_wt / "node_modules").exists())
        self.assertTrue((active_old_wt / "node_modules").exists())

    def test_pass3_stale_21d_reclamation_and_main_checkout_protection(self):
        """[IT-582ef677] [D-4ce2ebca] Pass 3 reclaims >21d worktrees safely and never touches main checkout."""
        ext_root = self.home / ".claude" / "worktrees"
        ext_root.mkdir(parents=True)

        # 1) Clean merged >21d worktree -> removed directly
        stale_clean = ext_root / "stale-clean"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/stale-clean", str(stale_clean), "main")
        self._age_worktree(stale_clean, 25)
        # Merge its aged commit into main so it counts as merged
        self.git(self.repo, "merge", "--ff-only", "-q", "feat/stale-clean")

        # 2) Dirty + unmerged >21d worktree -> saved to private ref before trash
        stale_dirty = ext_root / "stale-dirty"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/stale-dirty", str(stale_dirty), "main")
        (stale_dirty / "idea.txt").write_text("saved draft\n", encoding="utf-8")
        self.git(stale_dirty, "add", "idea.txt")
        self.git(stale_dirty, "commit", "-q", "-m", "draft commit")
        (stale_dirty / "scratch.txt").write_text("uncommitted scratch\n", encoding="utf-8")
        self._age_worktree(stale_dirty, 25)

        # 3) Clean unmerged >21d linked worktree -> also saved to private ref before trash
        stale_unmerged = ext_root / "stale-unmerged"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/stale-unmerged", str(stale_unmerged), "main")
        (stale_unmerged / "only_commit.txt").write_text("important\n", encoding="utf-8")
        self.git(stale_unmerged, "add", "only_commit.txt")
        self.git(stale_unmerged, "commit", "-q", "-m", "only commit")
        self._age_worktree(stale_unmerged, 25)

        # 4) Age main checkout >21d and explicitly pass its parent as --root -> NEVER touched!
        self._age_worktree(self.repo, 30)

        dry = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[self.code],
            adapters_root=REPO / "adapters", trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry["counts"]["reclaimed"], 3)
        self.assertTrue(stale_clean.exists())
        self.assertTrue(stale_dirty.exists())
        self.assertTrue(stale_unmerged.exists())
        self.assertTrue(self.repo.exists())

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[self.code],
            adapters_root=REPO / "adapters", trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res["counts"]["reclaimed"], 3)
        self.assertFalse(stale_clean.exists())
        self.assertFalse(stale_dirty.exists())
        self.assertFalse(stale_unmerged.exists())
        self.assertTrue(self.repo.exists(), "main checkout must NEVER be touched")

        by_path = {r["path"]: r for r in res["reclaimed"]}
        self.assertEqual(by_path[str(stale_clean)]["action"], "remove")
        dirty_ref = by_path[str(stale_dirty)]["saved_ref"]
        self.assertEqual(self.git(self.repo, "show", f"{dirty_ref}:scratch.txt"), "uncommitted scratch")
        self.assertEqual(self.git(self.repo, "show", f"{dirty_ref}:idea.txt"), "saved draft")
        unmerged_ref = by_path[str(stale_unmerged)]["saved_ref"]
        self.assertEqual(self.git(self.repo, "show", f"{unmerged_ref}:only_commit.txt"), "important")

    def test_autopilot_periodic_worktree_gc_phase_and_config_validation(self):
        """[IT-582ef677] [D-4ce2ebca] autopilot tick runs worktree_gc every 6h and validates config."""
        (self.sr / "config").mkdir(exist_ok=True)
        cfg_path = self.sr / "config" / "autopilot.json"

        # Invalid worktree_gc config raises AutopilotConfigError
        for bad in (
            {"worktree_gc": "bad"},
            {"worktree_gc": {"interval_s": -1}},
            {"worktree_gc": {"roots": [123]}},
            {"worktree_gc": {"stale_days": 0}},
            {"worktree_gc": {"budget_s": -1}},
            {"worktree_gc": {"budget_s": True}},
            {"worktree_gc": {"max_actions": 0}},
            {"worktree_gc": {"max_actions": True}},
        ):
            cfg_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.sr)

        custom_root = self.tmp / "custom-wt-root"
        custom_root.mkdir()
        (custom_root / "empty-dir").mkdir()
        cfg_path.write_text(
            json.dumps({
                "enabled": True,
                "worktree_gc": {"enabled": True, "interval_s": 21600, "roots": [str(custom_root)]},
            }),
            encoding="utf-8",
        )

        t0 = dt.datetime(2026, 12, 23, 8, 0, 0, tzinfo=dt.timezone.utc)
        with mock.patch("shutil.which", return_value="/usr/bin/true"), \
             mock.patch.object(worktree_gc, "_trash_path", side_effect=lambda p, trasher=None: (self._stub_trasher(p) or True, None)):
            out1 = autopilot.tick(
                self.sr, now=t0, reader=_StubReader(),
                sched_cfg={"pools": {}, "task_types": {}}, ready_reconcile_db=self.db,
            )
        self.assertIsNotNone(out1["worktree_gc"])
        self.assertEqual(out1["worktree_gc"]["counts"]["empty_removed"], 1)
        self.assertFalse((custom_root / "empty-dir").exists())

        # Second tick 1 hour later is throttled -> None
        (custom_root / "empty-dir-2").mkdir()
        t1 = t0 + dt.timedelta(hours=1)
        out2 = autopilot.tick(
            self.sr, now=t1, reader=_StubReader(),
            sched_cfg={"pools": {}, "task_types": {}}, ready_reconcile_db=self.db,
        )
        self.assertIsNone(out2["worktree_gc"])
        self.assertTrue((custom_root / "empty-dir-2").exists())

        # Third tick 6+ hours later runs again
        t2 = t0 + dt.timedelta(hours=6, minutes=1)
        with mock.patch.object(worktree_gc, "_trash_path", side_effect=lambda p, trasher=None: (self._stub_trasher(p) or True, None)):
            out3 = autopilot.tick(
                self.sr, now=t2, reader=_StubReader(),
                sched_cfg={"pools": {}, "task_types": {}}, ready_reconcile_db=self.db,
            )
        self.assertIsNotNone(out3["worktree_gc"])
        self.assertEqual(out3["worktree_gc"]["counts"]["empty_removed"], 1)
        self.assertFalse((custom_root / "empty-dir-2").exists())

    def test_wi02f44072_worktree_gc_budget_max_actions_and_fresh_mtime_short_circuit(self):
        """[WI-02f44072][D-b316daef] worktree_gc bounds per-tick work via max_actions/budget_s and skips git status on fresh worktrees."""
        custom_root = self.tmp / "budget-wt-root"
        custom_root.mkdir()
        for idx in range(3):
            (custom_root / f"empty-{idx}").mkdir()

        # max_actions=1 reclaims 1 dir per pass and marks partial=True.
        res1 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[custom_root],
            adapters_root=self.adapters, home=self.home,
            trasher=self._stub_trasher, max_actions=1,
        )
        self.assertTrue(res1["partial"])
        self.assertEqual(res1["stop_reason"], "max_actions")
        self.assertEqual(res1["counts"]["empty_removed"], 1)
        remaining = sorted(p.name for p in custom_root.iterdir())
        self.assertEqual(len(remaining), 2)

        # In _worktree_gc_phase, a partial run with progress does not lock out for 6h so the next tick finishes draining.
        cfg = {
            "worktree_gc": {
                "enabled": True, "interval_s": 21600, "roots": [str(custom_root)],
                "budget_s": 30, "max_actions": 1,
            },
            "maintenance_qos": False,
        }
        t0 = dt.datetime(2026, 12, 30, 8, 0, 0, tzinfo=dt.timezone.utc)
        out_a: dict = {"admission": {"admit": True, "level": "ok"}}
        out_b: dict = {"admission": {"admit": True, "level": "ok"}}
        out_c: dict = {"admission": {"admit": True, "level": "ok"}}
        with mock.patch.object(
            worktree_gc, "_trash_path", side_effect=lambda p, trasher=None: (self._stub_trasher(p) or True, None)
        ):
            autopilot._worktree_gc_phase(self.sr, cfg, t0, out_a, db=self.db)
            self.assertTrue(out_a["worktree_gc"].get("partial"))
            self.assertEqual(out_a["worktree_gc"]["counts"]["empty_removed"], 1)
            # 1 minute later (well inside 6h interval): drains the last empty dir cleanly.
            autopilot._worktree_gc_phase(self.sr, cfg, t0 + dt.timedelta(minutes=1), out_b, db=self.db)
            self.assertEqual(out_b["worktree_gc"]["counts"]["empty_removed"], 1)
            # Next tick completes full pass (0 remaining) and records periodic; tick after that is skipped.
            autopilot._worktree_gc_phase(self.sr, cfg, t0 + dt.timedelta(minutes=2), out_c, db=self.db)
            self.assertFalse(out_c["worktree_gc"].get("partial"))
            out_d: dict = {"admission": {"admit": True, "level": "ok"}}
            autopilot._worktree_gc_phase(self.sr, cfg, t0 + dt.timedelta(minutes=3), out_d, db=self.db)
            self.assertNotIn("worktree_gc", out_d)

        # Fresh worktree short-circuits `_worktree_newest_mtime` on `.git/index` without running `git status` or `git log`.
        wt = self.tmp / "fresh-wt"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/fresh-fast", str(wt))
        now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
        with mock.patch.object(worktree_gc, "_git", side_effect=AssertionError("_git should not run for fresh worktree")):
            newest = worktree_gc._worktree_newest_mtime(wt, fresh_cutoff_ts=now_ts - 7 * 86400.0)
        self.assertGreaterEqual(newest, now_ts - 7 * 86400.0)

        # Time-budget exhaustion (`stop_reason == "budget_s"`) stops cleanly and records periodic when actions_made == 0.
        budget_root = self.tmp / "time-budget-root"
        budget_root.mkdir()
        (budget_root / "empty-time-0").mkdir()
        t_ticks = iter([100.0, 200.0, 200.0, 200.0, 200.0])
        with mock.patch.object(worktree_gc.time, "monotonic", side_effect=lambda: next(t_ticks, 200.0)):
            res_tb = worktree_gc.gc(
                self.sr, db=self.db, apply=True, roots=[budget_root],
                adapters_root=self.adapters, home=self.home,
                trasher=self._stub_trasher, budget_s=1.0,
            )
        self.assertTrue(res_tb["partial"])
        self.assertEqual(res_tb["stop_reason"], "budget_s")
        self.assertEqual(res_tb["counts"]["empty_removed"], 0)
        self.assertTrue((budget_root / "empty-time-0").exists())

        # _worktree_gc_phase records periodic when partial=True with actions_made==0 so it does not spin every tick.
        sr_zero = self.tmp / "sr-zero-progress"
        sr_zero.mkdir()
        cfg_zero = {"worktree_gc": {"enabled": True, "interval_s": 21600, "roots": [str(budget_root)], "budget_s": 1.0}, "maintenance_qos": False}
        out_z1: dict = {"admission": {"admit": True, "level": "ok"}}
        out_z2: dict = {"admission": {"admit": True, "level": "ok"}}
        with mock.patch.object(
            autopilot.worktree_gc, "gc",
            return_value={"counts": {"reclaimed": 0, "artifacts_stripped": 0, "broken_removed": 0, "empty_removed": 0}, "roots": [str(budget_root)], "partial": True, "stop_reason": "budget_s"},
        ) as mock_gc_zero:
            autopilot._worktree_gc_phase(sr_zero, cfg_zero, t0, out_z1, db=self.db)
            self.assertTrue(out_z1["worktree_gc"].get("partial"))
            self.assertEqual(out_z1["worktree_gc"].get("stop_reason"), "budget_s")
            autopilot._worktree_gc_phase(sr_zero, cfg_zero, t0 + dt.timedelta(minutes=1), out_z2, db=self.db)
            self.assertNotIn("worktree_gc", out_z2)
            self.assertEqual(mock_gc_zero.call_count, 1)

    def test_cli_worktree_ensure_unbind_and_gc_smoke(self):
        """[IT-582ef677] [D-4ce2ebca] CLI `worktree ensure`, `unbind`, `gc --dry-run`, `gc --apply`."""
        ens = self.cli("worktree", "ensure", "--work-item", "IT-CLI-1", "--repo", str(self.repo))["data"]
        self.assertFalse(ens["reused"])
        wt = Path(ens["path"])
        self.assertTrue(wt.is_dir())

        ens2 = self.cli("worktree", "ensure", "--work-item", "IT-CLI-1", "--repo", str(self.repo))["data"]
        self.assertTrue(ens2["reused"])
        self.assertEqual(ens2["path"], str(wt))

        # While stops is active, dry-run gc protects it
        dry_active = self.cli("worktree", "gc", "--dry-run")["data"]
        self.assertFalse(dry_active["apply"])
        self.assertEqual(dry_active["counts"]["reclaimed"], 0)
        self.assertTrue(wt.exists())

        # Once stops is done, dry-run gc previews reclamation without deleting it
        self._finish_stops("IT-CLI-1")
        dry = self.cli("worktree", "gc", "--dry-run")["data"]
        self.assertFalse(dry["apply"])
        self.assertEqual(dry["counts"]["reclaimed"], 1)
        self.assertTrue(wt.exists())

        # Apply gc reclaims clean merged worktree (git worktree remove; no trash binary needed)
        app = self.cli("worktree", "gc", "--apply")["data"]
        self.assertTrue(app["apply"])
        self.assertEqual(app["counts"]["reclaimed"], 1)
        self.assertFalse(wt.exists())

        # Unbind on already-unbound path returns unbound=False cleanly
        unb = self.cli("worktree", "unbind", "--path", str(wt))["data"]
        self.assertFalse(unb["unbound"])

    def test_standalone_clone_save_trash_preserves_same_named_branch_in_repo(self):
        """[IT-582ef677] [D-4ce2ebca] standalone clone reclamation saves work and never deletes same-named branch in parent repo."""
        # Create a branch in parent repo with the same name as the standalone clone's branch
        self.git(self.repo, "checkout", "-q", "-b", "feat/shared-name")
        (self.repo / "repo_file.txt").write_text("keep repo branch\n", encoding="utf-8")
        self.git(self.repo, "add", "repo_file.txt")
        self.git(self.repo, "commit", "-q", "-m", "repo branch commit")
        self.git(self.repo, "checkout", "-q", "main")

        # Create a standalone clone bound to a settled work_item
        clone_root = self.tmp / "clone-root"
        clone_root.mkdir()
        clone_wt = clone_root / "clone-task"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_wt)], check=True, env=self.env)
        self.git(clone_wt, "checkout", "-q", "-b", "feat/shared-name")
        (clone_wt / "clone_only.txt").write_text("clone draft\n", encoding="utf-8")

        created = self.cli("work-item", "add", "--title", "Standalone clone", "--source", "manual", "--ref", "ref-clone-1")["data"]
        self.cli("work-item", "decide", created["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        worktree_bind.bind_worktree(
            self.sr, clone_wt, work_item_ref=created["id"],
            bind_stops=False, adapters_root=self.adapters,
        )
        # Update binding repo to point to self.repo (since clone_wt's --git-common-dir is itself)
        with worktree_bind._lock(self.sr):
            b = worktree_bind.load_bindings(self.sr)
            b[str(clone_wt.resolve())]["repo"] = str(self.repo)
            worktree_bind._write_private(worktree_bind._bindings_path(self.sr), {"schema": 1, "bindings": b})

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[clone_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res["counts"]["reclaimed"], 1)
        self.assertFalse(clone_wt.exists())
        rec = res["reclaimed"][0]
        self.assertFalse(rec["branch_deleted"])
        self.assertIn("saved_ref", rec)
        self.assertEqual(self.git(self.repo, "show", f"{rec['saved_ref']}:clone_only.txt"), "clone draft")
        # Same-named branch in parent repo MUST still exist
        self.assertEqual(self.git(self.repo, "rev-parse", "--verify", "refs/heads/feat/shared-name") != "", True)

    def test_fail_closed_on_corrupt_runs_db_or_stops(self):
        """[IT-582ef677] [D-4ce2ebca] corrupt runs.db or stops store raises WorktreeGcError rather than risking active work."""
        db_path = default_db_path(self.sr)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_path.write_text("not a sqlite database\n", encoding="utf-8")
        with self.assertRaises(worktree_gc.WorktreeGcError) as ctx:
            worktree_gc.gc(self.sr, db=self.db, apply=False, adapters_root=self.adapters, home=self.home)
        self.assertEqual(ctx.exception.code, "state")

        db_path.unlink()
        stops_path = stops._work_dir(self.sr) / stops.ISSUES_FILE
        stops_path.parent.mkdir(parents=True, exist_ok=True)
        stops_path.write_text("{corrupt json\n", encoding="utf-8")
        with self.assertRaises(worktree_gc.WorktreeGcError) as ctx2:
            worktree_gc.gc(self.sr, db=self.db, apply=False, adapters_root=self.adapters, home=self.home)
        self.assertEqual(ctx2.exception.code, "state")

    def test_ensure_recovery_and_validation_guards(self):
        """[IT-582ef677] [D-4ce2ebca] ensure_worktree recovers after manual dir deletion and validates root/branch."""
        # Reject worktrees_root == repo_root or inside repo_root before creating anything
        with self.assertRaises(worktree_bind.WorktreeBindError):
            worktree_bind.ensure_worktree(
                self.sr, self.repo, work_item_ref="IT-BADROOT", worktrees_root=self.repo, adapters_root=self.adapters,
            )
        inside_root = self.repo / "sub-wt"
        with self.assertRaises(worktree_bind.WorktreeBindError):
            worktree_bind.ensure_worktree(
                self.sr, self.repo, work_item_ref="IT-BADROOT2", worktrees_root=inside_root, adapters_root=self.adapters,
            )
        self.assertFalse(inside_root.exists())

        # Case-insensitive protected branch rejected before creating worktrees_root
        custom_wt_root = self.tmp / "should-not-exist-root"
        with self.assertRaises(worktree_bind.WorktreeBindError):
            worktree_bind.ensure_worktree(
                self.sr, self.repo, work_item_ref="IT-BADBR", branch="Main",
                worktrees_root=custom_wt_root, adapters_root=self.adapters,
            )
        self.assertFalse(custom_wt_root.exists())

        # Create worktree, delete directory manually, then ensure_worktree prunes and recreates cleanly
        ens1 = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-RECOVER", adapters_root=self.adapters,
        )
        wt1 = Path(ens1["path"])
        shutil.rmtree(wt1)
        self.assertFalse(wt1.exists())

        ens2 = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-RECOVER", adapters_root=self.adapters,
        )
        self.assertFalse(ens2["reused"])
        self.assertEqual(ens2["path"], str(wt1))
        self.assertTrue(wt1.is_dir())

    def test_symlinks_and_in_progress_rebase_fail_closed(self):
        """[IT-582ef677] [D-4ce2ebca] symlinked worktrees/artifacts never touch external targets; in-progress rebase skips."""
        ext_root = self.tmp / "symlink-root"
        ext_root.mkdir()
        outside = self.tmp / "outside-target"
        outside.mkdir()
        (outside / "important.txt").write_text("do not delete\n", encoding="utf-8")

        # Symlinked worktree dir inside root
        (ext_root / "sym-wt").symlink_to(outside)

        # Real aged worktree with symlinked node_modules & dist pointing outside
        wt_sym_art = ext_root / "wt-sym-art"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/sym-art", str(wt_sym_art), "main")
        self._age_worktree(wt_sym_art, 10)
        (wt_sym_art / "node_modules").symlink_to(outside)
        (wt_sym_art / "dist").symlink_to(outside)

        # Aged worktree with in-progress rebase-merge marker -> must skip (never reclaim)
        wt_rebase = ext_root / "wt-rebase"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/rebase-wip", str(wt_rebase), "main")
        self._age_worktree(wt_rebase, 25)
        gitdir_raw = (wt_rebase / ".git").read_text(encoding="utf-8").strip()[len("gitdir:"):].strip()
        (Path(gitdir_raw) / "rebase-merge").mkdir()

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[ext_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue((outside / "important.txt").is_file())
        self.assertTrue((wt_sym_art / "node_modules").is_symlink())
        self.assertTrue((wt_sym_art / "dist").is_symlink())
        self.assertEqual(res["counts"]["artifacts_stripped"], 0)
        self.assertTrue(wt_rebase.exists())
        self.assertTrue(any(s.get("skip_reason") == "in_progress_or_unreadable" for s in res["skipped"]))

    def test_depth2_nested_worktree_discovery_and_adapter_env_vars(self):
        """[IT-582ef677] [D-4ce2ebca] depth-2 nested worktrees strip >7d artifacts, reclaim >21d stale, clean empty parent, and honor adapter env vars."""
        # Adapter env var overrides
        custom_codex = self.tmp / "custom-codex-home"
        custom_claude = self.tmp / "custom-claude-home"
        (custom_codex / "worktrees").mkdir(parents=True)
        (custom_claude / "worktrees").mkdir(parents=True)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(custom_codex), "CLAUDE_CONFIG_DIR": str(custom_claude)}):
            env_roots = worktree_gc.discover_adapter_roots(adapters_root=REPO / "adapters", home=None)
        env_strs = {str(r.resolve()) for r in env_roots}
        self.assertIn(str((custom_codex / "worktrees").resolve()), env_strs)
        self.assertIn(str((custom_claude / "worktrees").resolve()), env_strs)

        # Depth-2 nested worktree `<root>/<group>/<wt>`
        nested_root = self.tmp / "nested-root"
        group_dir = nested_root / "team-a"
        group_dir.mkdir(parents=True)

        wt_art = group_dir / "nested-10d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/nested-10d", str(wt_art), "main")
        self._age_worktree(wt_art, 10)
        (wt_art / "node_modules").mkdir()
        (wt_art / "node_modules" / "x.js").write_text("1", encoding="utf-8")

        wt_stale = group_dir / "nested-25d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/nested-25d", str(wt_stale), "main")
        self._age_worktree(wt_stale, 25)

        res1 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res1["counts"]["artifacts_stripped"], 1)
        self.assertFalse((wt_art / "node_modules").exists())
        self.assertEqual(res1["counts"]["reclaimed"], 1)
        self.assertFalse(wt_stale.exists())
        self.assertTrue(group_dir.exists(), "group dir still holds nested-10d")

        # Now age nested-10d past 21d and run again -> dry-run previews empty group cleanup, apply removes both
        self._age_worktree(wt_art, 25)
        dry2 = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry2["counts"]["reclaimed"], 1)
        self.assertEqual(dry2["counts"]["empty_removed"], 1)
        self.assertEqual(dry2["empty_removed"][0]["path"], str(group_dir.resolve()))

        res2 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res2["counts"]["reclaimed"], 1)
        self.assertEqual(res2["counts"]["empty_removed"], 1)
        self.assertFalse(group_dir.exists())

    def test_invalid_stale_and_artifact_days_rejected(self):
        """[IT-582ef677] [D-4ce2ebca] invalid --stale-days / --artifact-days rejected with usage error."""
        for bad in (0, -1, float("nan"), float("inf"), True):
            with self.assertRaises(worktree_gc.WorktreeGcError) as ctx:
                worktree_gc.gc(self.sr, db=self.db, stale_days=bad, adapters_root=self.adapters, home=self.home)
            self.assertEqual(ctx.exception.code, "usage")
            with self.assertRaises(worktree_gc.WorktreeGcError) as ctx2:
                worktree_gc.gc(self.sr, db=self.db, artifact_strip_days=bad, adapters_root=self.adapters, home=self.home)
            self.assertEqual(ctx2.exception.code, "usage")

        err = self.cli("worktree", "gc", "--stale-days", "0", rc=2)
        self.assertFalse(err["ok"])
        self.assertEqual(err["error"]["code"], "usage")

    def test_detached_head_bound_worktree_does_not_falsely_merge_or_delete_branch(self):
        """[IT-582ef677] [D-4ce2ebca] detached HEAD bound worktree never treats binding['branch'] as merged or deletes diverging branch."""
        # 1) Detached HEAD at trunk while binding['branch'] has unmerged commits -> NOT merged, NOT reclaimed
        ens1 = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-DET-UNMERGED", adapters_root=self.adapters,
        )
        wt1 = Path(ens1["path"])
        (wt1 / "unmerged.txt").write_text("keep me\n", encoding="utf-8")
        self.git(wt1, "add", "unmerged.txt")
        self.git(wt1, "commit", "-q", "-m", "unmerged on branch")
        unmerged_sha = self.git(wt1, "rev-parse", "HEAD")
        main_sha = self.git(self.repo, "rev-parse", "main")
        self.git(wt1, "checkout", "--quiet", "--detach", main_sha)
        self._finish_stops("IT-DET-UNMERGED")

        res1 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res1["counts"]["reclaimed"], 0)
        self.assertTrue(wt1.exists())
        self.assertEqual(self.git(self.repo, "rev-parse", "refs/heads/feat/IT-DET-UNMERGED"), unmerged_sha)

        # 2) Settled detached HEAD at C1 (separate detached commit) does NOT delete binding['branch'] pointing at C2
        created = self.cli("work-item", "add", "--title", "Settled detached", "--source", "manual", "--ref", "ref-det-1")["data"]
        self.cli("work-item", "decide", created["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        ens2 = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref=created["id"],
            branch="feat/IT-DET-C1C2", adapters_root=self.adapters,
        )
        wt2 = Path(ens2["path"])
        (wt2 / "c2.txt").write_text("c2\n", encoding="utf-8")
        self.git(wt2, "add", "c2.txt")
        self.git(wt2, "commit", "-q", "-m", "commit C2")
        c2_sha = self.git(wt2, "rev-parse", "HEAD")
        self.git(wt2, "checkout", "--quiet", "--detach", main_sha)
        (wt2 / "c1.txt").write_text("c1\n", encoding="utf-8")
        self.git(wt2, "add", "c1.txt")
        self.git(wt2, "commit", "-q", "-m", "detached commit C1")
        c1_sha = self.git(wt2, "rev-parse", "HEAD")
        self._finish_stops(created["id"])

        res2 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res2["counts"]["reclaimed"], 1)
        self.assertFalse(wt2.exists())
        rec2 = res2["reclaimed"][0]
        self.assertFalse(rec2["branch_deleted"])
        self.assertEqual(self.git(self.repo, "show", f"{rec2['saved_ref']}:c1.txt"), "c1")
        self.assertEqual(self.git(self.repo, "rev-parse", f"{rec2['saved_ref']}^"), c1_sha)
        self.assertEqual(self.git(self.repo, "rev-parse", "refs/heads/feat/IT-DET-C1C2"), c2_sha)

        # 3) Direct _reclaim_worktree force-delete guard: if branch is NOT an ancestor of saved_ref, skip branch -D
        wt3 = self.tmp / "wt-anc-guard"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/anc-guard", str(wt3), c1_sha)
        (wt3 / "dirty.txt").write_text("dirty\n", encoding="utf-8")

        orig_save = worktree_gc._save_worktree_to_ref

        def _save_and_advance_branch(wt_p, rp, slug, **kw):
            out = orig_save(wt_p, rp, slug, **kw)
            # Simulate branch pointing to C2 (not an ancestor of saved_ref at C1 + dirty)
            self.git(self.repo, "update-ref", "refs/heads/feat/anc-guard", c2_sha)
            return out

        with mock.patch.object(worktree_gc, "_save_worktree_to_ref", side_effect=_save_and_advance_branch):
            bucket, rec3 = worktree_gc._reclaim_worktree(
                self.sr, wt3, self.repo, "feat/anc-guard", True,
                slug="anc-guard", allow_dirty_save=True, apply=True,
                trasher=self._stub_trasher, reason="test", pass_name="bound",
                affected_repos=set(),
            )
        self.assertEqual(bucket, "reclaimed")
        self.assertFalse(rec3["branch_deleted"])
        self.assertEqual(self.git(self.repo, "rev-parse", "refs/heads/feat/anc-guard"), c2_sha)

    def test_pass2_skips_tracked_artifacts_and_stale_worktrees(self):
        """[IT-582ef677] [D-4ce2ebca] Pass 2 skips git-tracked dist/ and skips >21d worktrees before Pass 3."""
        ext_root = self.home / ".codex" / "worktrees"
        ext_root.mkdir(parents=True)

        # 1) 10d worktree with git-tracked dist/bundle.js and untracked node_modules/pkg.js
        wt_10d = ext_root / "tracked-dist-10d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/tracked-dist-10d", str(wt_10d), "main")
        (wt_10d / "dist").mkdir()
        (wt_10d / "dist" / "bundle.js").write_text("console.log('tracked');\n", encoding="utf-8")
        self.git(wt_10d, "add", "dist/bundle.js")
        self.git(wt_10d, "commit", "-q", "-m", "track dist")
        self._age_worktree(wt_10d, 10)
        (wt_10d / "node_modules").mkdir()
        (wt_10d / "node_modules" / "pkg.js").write_text("1", encoding="utf-8")

        # 2) >21d clean merged worktree with git-tracked dist/ AND gitignored node_modules/ -> Pass 2 skips, Pass 3 removes cleanly
        wt_25d = ext_root / "tracked-dist-25d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/tracked-dist-25d", str(wt_25d), "main")
        (wt_25d / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        (wt_25d / "dist").mkdir()
        (wt_25d / "dist" / "app.js").write_text("console.log('merged');\n", encoding="utf-8")
        self.git(wt_25d, "add", ".gitignore", "dist/app.js")
        self.git(wt_25d, "commit", "-q", "-m", "track dist 25d")
        self._age_worktree(wt_25d, 25)
        self.git(self.repo, "merge", "--ff-only", "-q", "feat/tracked-dist-25d")
        (wt_25d / "node_modules").mkdir()
        (wt_25d / "node_modules" / "dep.js").write_text("1", encoding="utf-8")

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=REPO / "adapters",
            trasher=self._stub_trasher, home=self.home,
        )
        # Only wt_10d/node_modules was stripped; tracked dist/ and >21d wt_25d were untouched by Pass 2
        self.assertEqual(res["counts"]["artifacts_stripped"], 1)
        self.assertEqual(res["artifacts_stripped"][0]["path"], str(wt_10d / "node_modules"))
        self.assertTrue((wt_10d / "dist" / "bundle.js").is_file())
        self.assertEqual(self.git(wt_10d, "status", "--porcelain"), "")

        # wt_25d was reclaimed directly by Pass 3 without being turned dirty
        self.assertFalse(wt_25d.exists())
        self.assertEqual(res["counts"]["reclaimed"], 1)
        self.assertEqual(res["reclaimed"][0]["path"], str(wt_25d))
        self.assertEqual(res["reclaimed"][0]["action"], "remove")

    def test_fail_closed_on_corrupt_or_symlink_config_and_bindings(self):
        """[IT-582ef677] [D-4ce2ebca] corrupt or symlinked autopilot.json / worktree_bindings.json raises WorktreeGcError with zero mutations."""
        gc_root = self.tmp / "gc-failclosed-root"
        empty_dir = gc_root / "should-stay"
        empty_dir.mkdir(parents=True)

        cfg_dir = self.sr / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "autopilot.json"

        # 1) Corrupt autopilot.json
        cfg_path.write_text("{corrupt json", encoding="utf-8")
        with self.assertRaises(worktree_gc.WorktreeGcError) as ctx_cfg1:
            worktree_gc.gc(self.sr, db=self.db, apply=True, roots=[gc_root], adapters_root=self.adapters, home=self.home)
        self.assertEqual(ctx_cfg1.exception.code, "config")
        self.assertTrue(empty_dir.exists())

        # 2) Symlink autopilot.json
        cfg_path.unlink()
        outside_cfg = self.tmp / "outside_cfg.json"
        outside_cfg.write_text("{}", encoding="utf-8")
        cfg_path.symlink_to(outside_cfg)
        with self.assertRaises(worktree_gc.WorktreeGcError) as ctx_cfg2:
            worktree_gc.gc(self.sr, db=self.db, apply=True, roots=[gc_root], adapters_root=self.adapters, home=self.home)
        self.assertEqual(ctx_cfg2.exception.code, "config")
        self.assertTrue(empty_dir.exists())
        cfg_path.unlink()

        # 3) Corrupt / bad-schema / symlink worktree_bindings.json
        bpath = worktree_bind._bindings_path(self.sr)
        bpath.parent.mkdir(parents=True, exist_ok=True)
        for bad_content in ("{not json", json.dumps({"schema": 2, "bindings": {}}), json.dumps({"schema": 1, "bindings": []})):
            bpath.write_text(bad_content, encoding="utf-8")
            with self.assertRaises(worktree_gc.WorktreeGcError) as ctx_b:
                worktree_gc.gc(self.sr, db=self.db, apply=True, roots=[gc_root], adapters_root=self.adapters, home=self.home)
            self.assertEqual(ctx_b.exception.code, "state")
            self.assertTrue(empty_dir.exists())

        bpath.unlink()
        outside_b = self.tmp / "outside_bindings.json"
        outside_b.write_text(json.dumps({"schema": 1, "bindings": {}}), encoding="utf-8")
        bpath.symlink_to(outside_b)
        with self.assertRaises(worktree_gc.WorktreeGcError) as ctx_b_sym:
            worktree_gc.gc(self.sr, db=self.db, apply=True, roots=[gc_root], adapters_root=self.adapters, home=self.home)
        self.assertEqual(ctx_b_sym.exception.code, "state")
        self.assertTrue(empty_dir.exists())

    def test_subdirectory_active_stops_session_protects_worktree_and_group_dir(self):
        """[IT-582ef677] [D-4ce2ebca] active stops session on <wt>/apps/web (branch=None) protects <wt> from Pass 2 & Pass 3 and protects group_dir."""
        root = self.tmp / "subcwd-root"
        group_dir = root / "team-sub"
        group_dir.mkdir(parents=True)
        wt = group_dir / "wt-sub"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/subcwd-wt", str(wt), "main")
        sub_cwd = wt / "apps" / "web"
        sub_cwd.mkdir(parents=True)
        (sub_cwd / "index.ts").write_text("export {};\n", encoding="utf-8")
        self.git(wt, "add", "apps/web/index.ts")
        self.git(wt, "commit", "-q", "-m", "add sub app")
        self._age_worktree(wt, 25)
        (wt / "node_modules").mkdir()
        (wt / "node_modules" / "pkg.js").write_text("1", encoding="utf-8")

        # Active stops session bound to <wt>/apps/web with branch=None
        stops.bind(self.sr, "IT-SUBCWD", session="sess-subcwd", cwd=str(sub_cwd), branch=None)

        # Also an empty group_dir that is itself an active stops cwd
        active_group = root / "active-empty-group"
        active_group.mkdir()
        stops.bind(self.sr, "IT-GRP-ACTIVE", session="sess-grp", cwd=str(active_group), branch=None)

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue(wt.exists())
        self.assertTrue((wt / "node_modules").exists())
        self.assertEqual(res["counts"]["artifacts_stripped"], 0)
        self.assertEqual(res["counts"]["reclaimed"], 0)
        self.assertTrue(active_group.exists())
        self.assertTrue(any(s.get("skip_reason") == "active" and s.get("path") == str(wt) for s in res["skipped"]))

    def test_ensure_worktree_validation_conflict_base_and_locked_guard(self):
        """[IT-582ef677] [D-4ce2ebca] ensure_worktree edge guards & locked linked worktree fail-closed guard."""
        # Empty / whitespace worktrees_root rejected
        for bad_root in ("", "   "):
            with self.assertRaises(worktree_bind.WorktreeBindError) as ctx_r:
                worktree_bind.ensure_worktree(
                    self.sr, self.repo, work_item_ref="IT-EMPTY-ROOT",
                    worktrees_root=bad_root, adapters_root=self.adapters,
                )
            self.assertEqual(ctx_r.exception.code, "usage")

        # Creating worktree from an existing local branch returns base=None
        self.git(self.repo, "branch", "feat/preexisting-local", "main")
        ens_existing = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-EXISTING-BR",
            branch="feat/preexisting-local", adapters_root=self.adapters,
        )
        self.assertFalse(ens_existing["reused"])
        self.assertIsNone(ens_existing["base"])
        self.assertEqual(ens_existing["branch"], "feat/preexisting-local")

        # Reusing existing worktree with a different explicit --branch raises conflict
        with self.assertRaises(worktree_bind.WorktreeBindError) as ctx_c:
            worktree_bind.ensure_worktree(
                self.sr, self.repo, work_item_ref="IT-EXISTING-BR",
                branch="feat/different-branch", adapters_root=self.adapters,
            )
        self.assertEqual(ctx_c.exception.code, "conflict")

        # Locked linked worktree on save_and_trash path skips with skip_reason="worktree_locked"
        created = self.cli("work-item", "add", "--title", "Locked wt", "--source", "manual", "--ref", "ref-locked-1")["data"]
        self.cli("work-item", "decide", created["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        ens_locked = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref=created["id"], adapters_root=self.adapters,
        )
        wt_locked = Path(ens_locked["path"])
        (wt_locked / "dirty.txt").write_text("do not lose\n", encoding="utf-8")
        self._finish_stops(created["id"])
        self.git(self.repo, "worktree", "lock", str(wt_locked))

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue(wt_locked.exists())
        self.assertEqual(res["counts"]["reclaimed"], 0)
        self.assertTrue(any(s.get("skip_reason") == "worktree_locked" and s.get("path") == str(wt_locked) for s in res["skipped"]))

    def test_locked_clean_merged_linked_worktree_dry_run_and_apply_consistent(self):
        """[IT-582ef677] [D-4ce2ebca] locked clean-merged linked worktree skips in both dry-run and apply."""
        ens = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-LOCKED-CLEAN", adapters_root=self.adapters,
        )
        wt = Path(ens["path"])
        self._finish_stops("IT-LOCKED-CLEAN")
        self.git(self.repo, "worktree", "lock", str(wt))

        dry = worktree_gc.gc(
            self.sr, db=self.db, apply=False, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry["counts"]["reclaimed"], 0)
        self.assertTrue(any(s.get("skip_reason") == "worktree_locked" and s.get("path") == str(wt) for s in dry["skipped"]))

        app = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(app["counts"]["reclaimed"], 0)
        self.assertTrue(wt.exists())
        self.assertTrue(any(s.get("skip_reason") == "worktree_locked" and s.get("path") == str(wt) for s in app["skipped"]))

    def test_mf1_settled_without_finish_stops_and_stops_unbind_reclaim(self):
        """[IT-582ef677] [D-4ce2ebca] settled issue without _finish_stops and stops/worktree unbind do not deadlock GC."""
        # Empty / whitespace path rejected by unbind_worktree
        for bad_path in ("", "   "):
            with self.assertRaises(worktree_bind.WorktreeBindError) as ctx_u:
                worktree_bind.unbind_worktree(self.sr, bad_path)
            self.assertEqual(ctx_u.exception.code, "usage")

        # 1) ensure_worktree (without --session) -> work_item settles in loome.db (NO _finish_stops!) -> GC reclaims & clears stops cwd
        created = self.cli("work-item", "add", "--title", "Settled no stops finish", "--source", "manual", "--ref", "ref-mf1-1")["data"]
        self.cli("work-item", "decide", created["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        ens1 = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref=created["id"], adapters_root=self.adapters,
        )
        wt1 = Path(ens1["path"])
        self.assertIsNotNone(stops.lookup(self.sr, None, str(wt1), learn=False))

        # Add an unrelated session on another issue to verify unbind_cwd does not clobber it
        stops.bind(self.sr, "IT-UNRELATED", session="sess-keep")

        app1 = self.cli("worktree", "gc", "--apply")["data"]
        self.assertEqual(app1["counts"]["reclaimed"], 1)
        self.assertEqual(app1["reclaimed"][0]["path"], str(wt1))
        self.assertFalse(wt1.exists())
        self.assertNotIn(str(wt1), worktree_bind.load_bindings(self.sr))
        self.assertIsNone(stops.lookup(self.sr, None, str(wt1), learn=False))
        self.assertEqual(stops.load_issues(self.sr)[created["id"]]["sessions"], [])
        self.assertIsNotNone(stops.lookup(self.sr, "sess-keep", learn=False))

        # 2) Settled work_item WITH a bound session id in stops STILL protects the worktree in Pass 1
        created_sess = self.cli("work-item", "add", "--title", "Settled with session", "--source", "manual", "--ref", "ref-mf1-sess")["data"]
        self.cli("work-item", "decide", created_sess["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        ens_sess = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref=created_sess["id"],
            session_id="sess-active-mf1", adapters_root=self.adapters,
        )
        wt_sess = Path(ens_sess["path"])
        res_sess = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue(wt_sess.exists(), "bound session id in stops must still protect settled worktree")
        self.assertTrue(any(s.get("skip_reason") == "active" and s.get("path") == str(wt_sess) for s in res_sess["skipped"]))

        # Clean up wt_sess via worktree unbind -> stale stops cwd is pruned (keeping session id) -> aged GC reclaims
        unb_sess = self.cli("worktree", "unbind", "--path", str(wt_sess))["data"]
        self.assertTrue(unb_sess["unbound"])
        self.assertIsNone(stops.lookup(self.sr, None, str(wt_sess), learn=False))
        self.assertIsNotNone(stops.lookup(self.sr, "sess-active-mf1", learn=False))
        self._age_worktree(wt_sess, 25)
        res_after_wt_unbind = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertFalse(wt_sess.exists())
        self.assertEqual(res_after_wt_unbind["counts"]["reclaimed"], 1)

        # 3) ensure_worktree -> delivery.py stops unbind -> worktree gc --apply reclaims cleanly
        ens2 = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="IT-MF1-UNBIND", adapters_root=self.adapters,
        )
        wt2 = Path(ens2["path"])
        self.cli("stops", "unbind", "IT-MF1-UNBIND")
        app2 = self.cli("worktree", "gc", "--apply")["data"]
        self.assertEqual(app2["counts"]["reclaimed"], 1)
        self.assertEqual(app2["reclaimed"][0]["path"], str(wt2))
        self.assertFalse(wt2.exists())
        self.assertNotIn(str(wt2), worktree_bind.load_bindings(self.sr))

    def test_mf2_overlapping_parent_and_child_roots_no_duplicates_and_root_preserved(self):
        """[IT-582ef677] [D-4ce2ebca] overlapping parent + child roots never double-count or trash child root."""
        parent_root = self.code  # contains self.repo AND child_root (self.code / "app-worktrees")
        child_root = self.code / "app-worktrees"
        child_root.mkdir(parents=True, exist_ok=True)

        # 10d worktree with node_modules under child_root
        wt_10d = child_root / "overlap-10d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/overlap-10d", str(wt_10d), "main")
        self._age_worktree(wt_10d, 10)
        (wt_10d / "node_modules").mkdir()
        (wt_10d / "node_modules" / "pkg.js").write_text("1", encoding="utf-8")

        # 25d stale worktree under child_root
        wt_25d = child_root / "overlap-25d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/overlap-25d", str(wt_25d), "main")
        self._age_worktree(wt_25d, 25)

        # Empty dir inside child_root -> cleaned, while child_root itself must NOT be trashed
        empty_child = child_root / "empty-sub"
        empty_child.mkdir()

        # Also a second empty configured root nested under parent_root
        empty_nested_root = parent_root / "extra-worktrees"
        empty_nested_root.mkdir()

        dry = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[parent_root, child_root, empty_nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry["counts"]["artifacts_stripped"], 1)
        self.assertEqual(dry["counts"]["reclaimed"], 1)
        self.assertEqual(dry["counts"]["empty_removed"], 1)
        self.assertEqual([e["path"] for e in dry["empty_removed"]], [str(empty_child.resolve())])

        app = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[parent_root, child_root, empty_nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(app["counts"]["artifacts_stripped"], 1)
        self.assertEqual(app["counts"]["reclaimed"], 1)
        self.assertEqual(app["counts"]["empty_removed"], 1)
        self.assertFalse(wt_25d.exists())
        self.assertFalse(empty_child.exists())
        self.assertTrue(child_root.is_dir(), "child root directory must be preserved")
        self.assertTrue(empty_nested_root.is_dir(), "empty configured root must never be trashed")

        # Age wt_10d past 21d and reclaim it -> child_root becomes empty and MUST still be preserved!
        self._age_worktree(wt_10d, 25)
        dry2 = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[parent_root, child_root, empty_nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry2["counts"]["reclaimed"], 1)
        self.assertEqual(dry2["counts"]["empty_removed"], 0)

        app2 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[parent_root, child_root, empty_nested_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(app2["counts"]["reclaimed"], 1)
        self.assertEqual(app2["counts"]["empty_removed"], 0)
        self.assertFalse(wt_10d.exists())
        self.assertTrue(child_root.is_dir(), "emptied child root directory must still be preserved")

    def test_mf3_clean_head_standalone_clone_saves_unmerged_branch_and_stash(self):
        """[IT-582ef677] [D-4ce2ebca] clean-HEAD standalone clone saves unmerged other local branch and stash before trashing."""
        clone_root = self.tmp / "mf3-clones"
        clone_root.mkdir()

        # Case A (Pass 1 settled): HEAD is clean at main, but clone holds an unmerged local branch and a stash
        clone1 = clone_root / "clone-settled-clean-head"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone1)], check=True, env=self.env)
        self.git(clone1, "checkout", "-q", "-b", "feat/unmerged-side")
        (clone1 / "side.txt").write_text("unmerged branch work\n", encoding="utf-8")
        self.git(clone1, "add", "side.txt")
        self.git(clone1, "commit", "-q", "-m", "side commit")
        side_sha = self.git(clone1, "rev-parse", "HEAD")

        self.git(clone1, "checkout", "-q", "main")
        (clone1 / "README.md").write_text("stashed change\n", encoding="utf-8")
        self.git(clone1, "stash", "push", "-q", "-m", "wip stash")
        stash_sha = self.git(clone1, "rev-parse", "refs/stash")
        self.assertEqual(self.git(clone1, "status", "--porcelain"), "")

        created = self.cli("work-item", "add", "--title", "MF3 clone", "--source", "manual", "--ref", "ref-mf3-1")["data"]
        self.cli("work-item", "decide", created["alias"], "--decision", "decline", "--reason", "not_needed", "--by", "owner")
        worktree_bind.bind_worktree(
            self.sr, clone1, work_item_ref=created["id"],
            bind_stops=False, adapters_root=self.adapters,
        )
        with worktree_bind._lock(self.sr):
            b = worktree_bind.load_bindings(self.sr)
            b[str(clone1.resolve())]["repo"] = str(self.repo)
            worktree_bind._write_private(worktree_bind._bindings_path(self.sr), {"schema": 1, "bindings": b})

        dry1 = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[clone_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry1["counts"]["reclaimed"], 1)
        self.assertEqual(dry1["reclaimed"][0]["action"], "save_and_trash")
        self.assertTrue(clone1.exists())

        res1 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[clone_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res1["counts"]["reclaimed"], 1)
        self.assertFalse(clone1.exists())
        rec1 = res1["reclaimed"][0]
        self.assertEqual(rec1["action"], "save_and_trash")
        saved_ref1 = rec1["saved_ref"]
        self.assertTrue(saved_ref1.startswith(worktree_gc.SAVED_WORKTREE_PREFIX))
        # Both the unmerged branch commit and the stash commit are reachable from saved_ref in parent repo!
        self.git(self.repo, "merge-base", "--is-ancestor", side_sha, saved_ref1)
        self.git(self.repo, "merge-base", "--is-ancestor", stash_sha, saved_ref1)
        self.assertEqual(self.git(self.repo, "show", f"{side_sha}:side.txt"), "unmerged branch work")

        # Case B (Pass 3 stale): clean-HEAD standalone clone under autopilot/worktrees aged >21d with unmerged branch
        aged_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).timestamp()
        aged_iso = dt.datetime.fromtimestamp(aged_ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.git(
            self.repo, "commit", "--allow-empty", "-q", "-m", "old main commit",
            env_extra={"GIT_AUTHOR_DATE": aged_iso, "GIT_COMMITTER_DATE": aged_iso},
        )
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        clone2 = ap_root / "clone-stale-clean-head"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone2)], check=True, env=self.env)
        self.git(clone2, "checkout", "-q", "-b", "feat/stale-side")
        (clone2 / "stale_side.txt").write_text("stale side work\n", encoding="utf-8")
        self.git(clone2, "add", "stale_side.txt")
        self.git(
            clone2, "commit", "-q", "-m", "stale side commit",
            env_extra={"GIT_AUTHOR_DATE": aged_iso, "GIT_COMMITTER_DATE": aged_iso},
        )
        stale_side_sha = self.git(clone2, "rev-parse", "HEAD")
        self.git(clone2, "checkout", "-q", "main")
        self.assertEqual(self.git(clone2, "rev-parse", "HEAD"), self.git(self.repo, "rev-parse", "main"))
        self.assertEqual(self.git(clone2, "status", "--porcelain"), "")
        for p in (clone2 / "README.md", clone2 / ".git" / "index", clone2 / ".git" / "HEAD", clone2):
            os.utime(p, (aged_ts, aged_ts))

        dry2 = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[ap_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry2["counts"]["reclaimed"], 1)
        self.assertEqual(dry2["reclaimed"][0]["action"], "save_and_trash")

        res2 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[ap_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res2["counts"]["reclaimed"], 1)
        self.assertFalse(clone2.exists())
        saved_ref2 = res2["reclaimed"][0]["saved_ref"]
        self.git(self.repo, "merge-base", "--is-ancestor", stale_side_sha, saved_ref2)
        self.assertEqual(self.git(self.repo, "show", f"{stale_side_sha}:stale_side.txt"), "stale side work")

        # Case C: Truly clean standalone clone still runs _save_worktree_to_ref and fails closed if save fails
        clone3 = ap_root / "clone-clean-failclosed"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone3)], check=True, env=self.env)
        for p in (clone3 / "README.md", clone3 / ".git" / "index", clone3 / ".git" / "HEAD", clone3):
            os.utime(p, (aged_ts, aged_ts))
        with mock.patch.object(
            worktree_gc, "_save_worktree_to_ref", return_value={"ok": False, "reason": "simulated_save_err"}
        ) as m_save:
            res3 = worktree_gc.gc(
                self.sr, db=self.db, apply=True, roots=[ap_root],
                adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
            )
        m_save.assert_called_once()
        self.assertTrue(clone3.exists(), "must fail closed when _save_worktree_to_ref fails")
        self.assertEqual(res3["counts"]["reclaimed"], 0)
        self.assertTrue(any(s.get("skip_reason") == "simulated_save_err" for s in res3["skipped"]))

    def test_dirty_merged_unsettled_bound_worktree_proceeds_to_pass2_and_pass3(self):
        """[IT-582ef677] [D-4ce2ebca] Pass 1 dirty_unsettled deferment lets Pass 2 (>7d) and Pass 3 (>21d) run."""
        wt_root = self.tmp / "dirty-merged-unsettled-wt"
        wt_root.mkdir()

        # Case 1: Idle 10 days (>7d, <=21d) -> Pass 2 strips node_modules, no duplicate dirty_unsettled skip
        wt7 = wt_root / "wt-idle-10d"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/dirty-merged-10d", str(wt7), "main")
        (wt7 / "dirty.txt").write_text("uncommitted work\n", encoding="utf-8")
        nm = wt7 / "node_modules"
        nm.mkdir()
        (nm / "pkg.js").write_text("module.exports = 1;\n", encoding="utf-8")
        worktree_bind.bind_worktree(
            self.sr, wt7, work_item_ref="WI-OPEN-10D", bind_stops=False, adapters_root=self.adapters,
        )
        t10 = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=10)).timestamp()
        t10_iso = dt.datetime.fromtimestamp(t10, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.git(
            self.repo, "commit", "--allow-empty", "-q", "-m", "old 10d commit",
            env_extra={"GIT_AUTHOR_DATE": t10_iso, "GIT_COMMITTER_DATE": t10_iso},
        )
        self.git(wt7, "reset", "--soft", "main")
        gd7 = Path(self.git(wt7, "rev-parse", "--path-format=absolute", "--git-dir"))
        for p in (wt7 / "README.md", wt7 / "dirty.txt", nm / "pkg.js", nm, gd7 / "index", gd7 / "HEAD", wt7):
            os.utime(p, (t10, t10))

        res10 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[wt_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res10["counts"]["artifacts_stripped"], 1)
        self.assertFalse(nm.exists())
        self.assertTrue(wt7.exists())
        self.assertFalse(any(s.get("path") == str(wt7.resolve()) for s in res10["skipped"]))

        # Case 2: Age same worktree to 25 days (>21d) -> Pass 3 reclaims via save_and_trash, no duplicate skip
        t25 = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=25)).timestamp()
        t25_iso = dt.datetime.fromtimestamp(t25, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.git(
            self.repo, "commit", "--allow-empty", "-q", "-m", "old 25d commit",
            env_extra={"GIT_AUTHOR_DATE": t25_iso, "GIT_COMMITTER_DATE": t25_iso},
        )
        self.git(wt7, "reset", "--soft", "main")
        for p in (wt7 / "README.md", wt7 / "dirty.txt", gd7 / "index", gd7 / "HEAD", wt7):
            os.utime(p, (t25, t25))

        res25 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[wt_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res25["counts"]["reclaimed"], 1)
        self.assertFalse(wt7.exists())
        self.assertEqual(res25["reclaimed"][0]["action"], "save_and_trash")
        saved_ref = res25["reclaimed"][0]["saved_ref"]
        self.assertEqual(self.git(self.repo, "show", f"{saved_ref}:dirty.txt"), "uncommitted work")
        self.assertFalse(any(s.get("path") == str(wt7.resolve()) for s in res25["skipped"]))

    def test_wi_d0c4dfdd_standalone_clone_parent_repo_and_workspace_kind(self):
        """[WI-d0c4dfdd] [D-a7075474] bind_worktree tracks parent_repo/workspace_kind and never writes repo == path."""
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        clone_wt = ap_root / "app-WI-p1b-explicit"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_wt)], check=True, env=self.env)
        self.git(clone_wt, "checkout", "-q", "-b", "autopilot/WI-p1b-explicit")

        # Self-referential parent_repo is rejected explicitly
        with self.assertRaises(worktree_bind.WorktreeBindError) as ctx:
            worktree_bind.bind_worktree(
                self.sr, clone_wt, work_item_ref="WI-p1b-explicit",
                parent_repo=clone_wt, bind_stops=False, adapters_root=self.adapters,
            )
        self.assertEqual(ctx.exception.code, "usage")

        # Without explicit parent_repo on a fresh standalone clone, MUST NOT write repo == path
        res_no_parent = worktree_bind.bind_worktree(
            self.sr, clone_wt, work_item_ref="WI-p1b-explicit",
            bind_stops=False, adapters_root=self.adapters,
        )
        b_no = res_no_parent["binding"]
        self.assertEqual(b_no["workspace_kind"], "standalone_clone")
        self.assertIsNone(b_no["parent_repo"])
        self.assertIsNone(b_no["repo"])

        # Empty/whitespace parent_repo or path MUST be rejected (never silently resolve to CWD)
        for bad in ("", "   "):
            with self.assertRaises(worktree_bind.WorktreeBindError) as ctx_empty:
                worktree_bind.bind_worktree(
                    self.sr, clone_wt, work_item_ref="WI-p1b-explicit",
                    parent_repo=bad, bind_stops=False, adapters_root=self.adapters,
                )
            self.assertEqual(ctx_empty.exception.code, "usage")
            with self.assertRaises(worktree_bind.WorktreeBindError) as ctx_up:
                worktree_bind.update_binding_metadata(self.sr, bad, clear_self_ref=True)
            self.assertEqual(ctx_up.exception.code, "usage")

        # With explicit parent_repo, both parent_repo and backward-compat repo point to host repo
        res_with_parent = worktree_bind.bind_worktree(
            self.sr, clone_wt, work_item_ref="WI-p1b-explicit",
            parent_repo=self.repo, run_id="run-p1b-1",
            bind_stops=False, adapters_root=self.adapters,
        )
        b_yes = res_with_parent["binding"]
        self.assertEqual(b_yes["workspace_kind"], "standalone_clone")
        self.assertEqual(b_yes["parent_repo"], str(self.repo.resolve()))
        self.assertEqual(b_yes["repo"], str(self.repo.resolve()))
        self.assertNotEqual(b_yes["repo"], b_yes["path"])
        self.assertEqual(b_yes["repo_name"], self.repo.name)

        # Re-binding a standalone clone without parent_repo preserves the existing distinct parent_repo
        res_rebind = worktree_bind.bind_worktree(
            self.sr, clone_wt, work_item_ref="WI-p1b-explicit",
            run_id="run-p1b-1", bind_stops=False, adapters_root=self.adapters,
        )
        b_re = res_rebind["binding"]
        self.assertEqual(b_re["parent_repo"], str(self.repo.resolve()))
        self.assertEqual(b_re["repo"], str(self.repo.resolve()))
        self.assertEqual(b_re["repo_name"], self.repo.name)

        # Linked worktree sets workspace_kind == linked_worktree and parent_repo automatically
        ens = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="WI-p1b-linked", adapters_root=self.adapters,
        )
        b_linked = ens["binding"]
        self.assertEqual(b_linked["workspace_kind"], "linked_worktree")
        self.assertEqual(b_linked["parent_repo"], str(self.repo.resolve()))
        self.assertEqual(b_linked["repo"], str(self.repo.resolve()))

    def test_wi_d0c4dfdd_legacy_self_ref_bindings_migrated_and_reclaimed(self):
        """[WI-d0c4dfdd] [D-a7075474] legacy repo == path bindings are never misclassified as main_checkout."""
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        store = RunStore(default_db_path(self.sr))

        # 1) Clean merged autopilot clone with legacy self-ref (recovered via origin) -> reclaimed & unbound
        clone_merged = ap_root / "app-WI-legacy-merged"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_merged)], check=True, env=self.env)
        self.git(clone_merged, "checkout", "-q", "-b", "autopilot/WI-legacy-merged")

        # 2) Settled dirty/unmerged autopilot clone with legacy self-ref (recovered via runs.db) -> saved & trashed
        created_settled = self.cli(
            "work-item", "add", "--title", "Legacy settled", "--source", "manual", "--ref", "ref-p1b-settled",
        )["data"]
        self.cli(
            "work-item", "decide", created_settled["alias"],
            "--decision", "decline", "--reason", "not_needed", "--by", "owner",
        )
        clone_dirty = ap_root / "app-WI-legacy-dirty"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_dirty)], check=True, env=self.env)
        self.git(clone_dirty, "checkout", "-q", "-b", "autopilot/WI-legacy-dirty")
        (clone_dirty / "legacy.txt").write_text("legacy uncommitted work\n", encoding="utf-8")
        # Remove origin so recovery exercises runs.db lookup path directly
        self.git(clone_dirty, "remote", "remove", "origin")
        store.create_run(
            "run-legacy-dirty", kind="background", status="done",
            worktree=str(clone_dirty), branch="autopilot/WI-legacy-dirty",
            start_args={"autopilot": {"repo": str(self.repo), "clone": str(clone_dirty)}},
        )

        # 3) Missing directory with legacy self-ref -> unbound
        clone_missing = ap_root / "app-WI-legacy-missing"

        # 4) Unrecoverable standalone clone with legacy self-ref -> skipped as orphan_clone (NOT main_checkout), self-ref cleared
        clone_orphan = ap_root / "app-WI-legacy-orphan"
        clone_orphan.mkdir()
        self.git(clone_orphan, "init", "-q")
        (clone_orphan / "orphan.txt").write_text("keep me\n", encoding="utf-8")
        self.git(clone_orphan, "add", "orphan.txt")
        self.git(clone_orphan, "commit", "-q", "-m", "orphan commit")

        # 5) Active run standalone clone with legacy self-ref -> protected as active AND binding repaired
        clone_active = ap_root / "app-WI-legacy-active"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_active)], check=True, env=self.env)
        self.git(clone_active, "checkout", "-q", "-b", "autopilot/WI-legacy-active")
        store.create_run(
            "run-legacy-active", kind="background", status="running",
            worktree=str(clone_active), branch="autopilot/WI-legacy-active",
            start_args={"autopilot": {"repo": str(self.repo), "clone": str(clone_active)}},
        )

        # Write legacy self-referential bindings (`repo == path`, no parent_repo / workspace_kind)
        legacy_bindings = {
            str(clone_merged.resolve()): {
                "path": str(clone_merged.resolve()),
                "repo": str(clone_merged.resolve()),
                "repo_name": clone_merged.name,
                "branch": "autopilot/WI-legacy-merged",
                "work_item_ref": "WI-legacy-merged",
                "bound_at": "2026-12-20T00:00:00Z",
            },
            str(clone_dirty.resolve()): {
                "path": str(clone_dirty.resolve()),
                "repo": str(clone_dirty.resolve()),
                "repo_name": clone_dirty.name,
                "branch": "autopilot/WI-legacy-dirty",
                "work_item_ref": created_settled["id"],
                "run_id": "run-legacy-dirty",
                "bound_at": "2026-12-20T00:00:00Z",
            },
            str(clone_missing): {
                "path": str(clone_missing),
                "repo": str(clone_missing),
                "repo_name": clone_missing.name,
                "branch": "autopilot/WI-legacy-missing",
                "work_item_ref": "WI-legacy-missing",
                "bound_at": "2026-12-20T00:00:00Z",
            },
            str(clone_orphan.resolve()): {
                "path": str(clone_orphan.resolve()),
                "repo": str(clone_orphan.resolve()),
                "repo_name": clone_orphan.name,
                "branch": "main",
                "work_item_ref": "WI-legacy-orphan",
                "bound_at": "2026-12-20T00:00:00Z",
            },
            str(clone_active.resolve()): {
                "path": str(clone_active.resolve()),
                "repo": str(clone_active.resolve()),
                "repo_name": clone_active.name,
                "branch": "autopilot/WI-legacy-active",
                "work_item_ref": "WI-legacy-active",
                "run_id": "run-legacy-active",
                "bound_at": "2026-12-20T00:00:00Z",
            },
            # 6) Real host main checkout bound with self-ref -> MUST stay protected as main_checkout
            str(self.repo.resolve()): {
                "path": str(self.repo.resolve()),
                "repo": str(self.repo.resolve()),
                "repo_name": self.repo.name,
                "branch": "main",
                "work_item_ref": "WI-host-repo",
                "bound_at": "2026-12-20T00:00:00Z",
            },
        }
        with worktree_bind._lock(self.sr):
            worktree_bind._write_private(
                worktree_bind._bindings_path(self.sr),
                {"schema": 1, "bindings": legacy_bindings},
            )

        # discover_roots must NOT put any autopilot clone into main_repo_roots
        _roots, main_roots, _regs = worktree_gc.discover_roots(
            self.sr, adapters_root=self.adapters, home=self.home,
        )
        self.assertIn(str(self.repo.resolve()), main_roots)
        for p in (clone_merged, clone_dirty, clone_orphan, clone_active):
            self.assertNotIn(str(p.resolve()), main_roots)

        # Dry-run MUST make zero mutations to worktree_bindings.json and preview bindings_repaired
        raw_before = worktree_bind._bindings_path(self.sr).read_text(encoding="utf-8")
        dry = worktree_gc.gc(
            self.sr, db=self.db, apply=False, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(worktree_bind._bindings_path(self.sr).read_text(encoding="utf-8"), raw_before)
        self.assertTrue(dry["bindings_repaired"])
        self.assertTrue(all(r["applied"] is False for r in dry["bindings_repaired"]))
        self.assertTrue(clone_merged.exists())
        self.assertTrue(clone_dirty.exists())

        # Apply GC
        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )

        # Merged and settled-dirty clones reclaimed; missing unbound; orphan/active/host preserved
        self.assertFalse(clone_merged.exists())
        self.assertFalse(clone_dirty.exists())
        self.assertTrue(clone_orphan.exists())
        self.assertTrue(clone_active.exists())
        self.assertTrue(self.repo.exists())

        dirty_rec = next(r for r in res["reclaimed"] if r["path"] == str(clone_dirty.resolve()))
        self.assertTrue(dirty_rec["saved_ref"].startswith(worktree_gc.SAVED_WORKTREE_PREFIX))
        self.assertEqual(self.git(self.repo, "show", f"{dirty_rec['saved_ref']}:legacy.txt"), "legacy uncommitted work")

        skip_by_path = {s["path"]: s["skip_reason"] for s in res["skipped"]}
        self.assertEqual(skip_by_path[str(clone_orphan.resolve())], "orphan_clone")
        self.assertEqual(skip_by_path[str(clone_active.resolve())], "active")
        self.assertEqual(skip_by_path[str(self.repo.resolve())], "main_checkout")

        after = worktree_bind.load_bindings(self.sr)
        self.assertNotIn(str(clone_merged.resolve()), after)
        self.assertNotIn(str(clone_dirty.resolve()), after)
        self.assertNotIn(str(clone_missing), after)
        self.assertIsNone(after[str(clone_orphan.resolve())]["repo"])
        self.assertEqual(after[str(clone_orphan.resolve())]["workspace_kind"], "standalone_clone")
        self.assertEqual(after[str(clone_active.resolve())]["parent_repo"], str(self.repo.resolve()))
        self.assertEqual(after[str(clone_active.resolve())]["repo"], str(self.repo.resolve()))
        self.assertEqual(after[str(clone_active.resolve())]["workspace_kind"], "standalone_clone")

    def test_wi_d0c4dfdd_symmetric_unbind_on_remove_clone_prep_and_repro(self):
        """[WI-d0c4dfdd] [D-a7075474] _remove_clone, _prep_finished, and _repro_finished symmetrically unbind clones."""
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)

        # 1) _remove_clone removes single-repo clone and unbinds it
        clone1 = ap_root / "app-WI-rm-1"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone1)], check=True, env=self.env)
        self.git(clone1, "checkout", "-q", "-b", "autopilot/WI-rm-1")
        worktree_bind.bind_worktree(
            self.sr, clone1, work_item_ref="WI-rm-1", parent_repo=self.repo,
            run_id="run-rm-1", bind_stops=False, adapters_root=self.adapters,
        )
        self.assertIn(str(clone1.resolve()), worktree_bind.load_bindings(self.sr))
        out: dict = {"warnings": []}
        ap1 = {"repo": str(self.repo), "clone": str(clone1), "base": self.git(self.repo, "rev-parse", "main")}
        row1 = {"run_id": "run-rm-1", "worktree": str(clone1), "branch": "autopilot/WI-rm-1"}
        self.assertTrue(autopilot._remove_clone(self.sr, row1, ap1, out, lambda: None))
        self.assertFalse(clone1.exists())
        self.assertNotIn(str(clone1.resolve()), worktree_bind.load_bindings(self.sr))

        # 2) _prep_finished removes prep worktree and unbinds any stale binding
        prep_wt = ap_root / "app-prep-1"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(prep_wt)], check=True, env=self.env)
        worktree_bind.bind_worktree(
            self.sr, prep_wt, work_item_ref="WI-prep-1", parent_repo=self.repo,
            run_id="run-prep-1", bind_stops=False, adapters_root=self.adapters,
        )
        row_prep = {
            "run_id": "run-prep-1",
            "worktree": str(prep_wt),
            "error_code": "failed",
            "start_args": {"autopilot": {"prep": {"id": "wi-prep-1", "alias": "WI-prep-1"}}},
        }
        autopilot._prep_finished(self.sr, row_prep, "failed", None, {"warnings": [], "prepped": [], "auto_deduped": []})
        self.assertFalse(prep_wt.exists())
        self.assertNotIn(str(prep_wt.resolve()), worktree_bind.load_bindings(self.sr))

        # 3) _repro_finished removes repro worktree and unbinds any stale binding
        repro_wt = ap_root / "app-repro-1"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(repro_wt)], check=True, env=self.env)
        worktree_bind.bind_worktree(
            self.sr, repro_wt, work_item_ref="WI-repro-1", parent_repo=self.repo,
            run_id="run-repro-1", bind_stops=False, adapters_root=self.adapters,
        )
        store = RunStore(default_db_path(self.sr))
        items = autopilot._Items(self.sr, {}, dt.datetime.now(dt.timezone.utc))
        row_repro = {
            "run_id": "run-repro-1",
            "worktree": str(repro_wt),
            "error_code": "failed",
            "start_args": {"autopilot": {"repro": {"id": "wi-repro-1", "alias": "WI-repro-1"}}},
        }
        autopilot._repro_finished(self.sr, store, items, row_repro, "failed", None, {"warnings": []})
        self.assertFalse(repro_wt.exists())
        self.assertNotIn(str(repro_wt.resolve()), worktree_bind.load_bindings(self.sr))

        # 4) Already-missing clone directory passed to _remove_clone still unbinds stale entry
        gone_clone = ap_root / "app-WI-rm-gone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(gone_clone)], check=True, env=self.env)
        worktree_bind.bind_worktree(
            self.sr, gone_clone, work_item_ref="WI-rm-gone", parent_repo=self.repo,
            run_id="run-rm-gone", bind_stops=False, adapters_root=self.adapters,
        )
        shutil.rmtree(gone_clone)
        self.assertIn(str(gone_clone.resolve()), worktree_bind.load_bindings(self.sr))
        ap_gone = {"repo": str(self.repo), "clone": str(gone_clone)}
        row_gone = {"run_id": "run-rm-gone", "worktree": str(gone_clone)}
        self.assertTrue(autopilot._remove_clone(self.sr, row_gone, ap_gone, {"warnings": []}, lambda: None))
        self.assertNotIn(str(gone_clone.resolve()), worktree_bind.load_bindings(self.sr))

        # 5) Multi-repo _remove_clone unbinds every entry in ap["repos"][*]["clone"]
        multi_dir = ap_root / "multi-WI-rm-2"
        multi_dir.mkdir(parents=True)
        c_a = multi_dir / "repo-a"
        c_b = multi_dir / "repo-b"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(c_a)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(self.repo), str(c_b)], check=True, env=self.env)
        for c_sub in (c_a, c_b):
            self.git(c_sub, "checkout", "-q", "-b", "autopilot/WI-rm-2")
            worktree_bind.bind_worktree(
                self.sr, c_sub, work_item_ref="WI-rm-2", parent_repo=self.repo,
                run_id="run-rm-2", bind_stops=False, adapters_root=self.adapters,
            )
        base_sha = self.git(self.repo, "rev-parse", "main")
        ap_multi = {
            "repos": [
                {"name": "app", "repo": str(self.repo), "clone": str(c_a), "base": base_sha, "branch": "autopilot/WI-rm-2"},
                {"name": "app2", "repo": str(self.repo), "clone": str(c_b), "base": base_sha, "branch": "autopilot/WI-rm-2"},
            ],
        }
        row_multi = {"run_id": "run-rm-2", "worktree": str(multi_dir), "branch": "autopilot/WI-rm-2"}
        self.assertTrue(autopilot._remove_clone(self.sr, row_multi, ap_multi, {"warnings": []}, lambda: None))
        self.assertFalse(multi_dir.exists())
        bindings_after_multi = worktree_bind.load_bindings(self.sr)
        self.assertNotIn(str(c_a.resolve()), bindings_after_multi)
        self.assertNotIn(str(c_b.resolve()), bindings_after_multi)

    def test_wi_d0c4dfdd_unregistered_host_repo_stays_protected_as_main_checkout(self):
        """[WI-d0c4dfdd] [D-a7075474] unregistered host repos bound with parent_repo=None or self-ref stay main_checkout."""
        # Create an unregistered host repo outside autopilot/worktrees whose origin is a local bare repo
        unreg_origin = self.tmp / "unreg-origin.git"
        unreg_repo = self.tmp / "unreg-host-repo"
        subprocess.run(["git", "init", "-q", "--bare", str(unreg_origin)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(unreg_origin), str(unreg_repo)], check=True, env=self.env)
        (unreg_repo / "README.md").write_text("host repo\n", encoding="utf-8")
        self.git(unreg_repo, "add", "-A")
        self.git(unreg_repo, "commit", "-q", "-m", "init")
        self.git(unreg_repo, "push", "-q", "-u", "origin", "main")
        self.git(unreg_repo, "checkout", "-q", "-b", "feat/unreg-merged")

        created = self.cli(
            "work-item", "add", "--title", "Unreg host settled", "--source", "manual", "--ref", "ref-unreg-1",
        )["data"]
        self.cli(
            "work-item", "decide", created["alias"],
            "--decision", "decline", "--reason", "not_needed", "--by", "owner",
        )

        # Case A: Newly bound with parent_repo=None
        worktree_bind.bind_worktree(
            self.sr, unreg_repo, work_item_ref=created["id"],
            bind_stops=False, adapters_root=self.adapters,
        )
        res_new = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue(unreg_repo.exists())
        skip_new = {s["path"]: s["skip_reason"] for s in res_new["skipped"]}
        self.assertEqual(skip_new[str(unreg_repo.resolve())], "main_checkout")

        # Case B: Legacy self-ref binding (repo == path)
        with worktree_bind._lock(self.sr):
            b = worktree_bind.load_bindings(self.sr)
            rec = dict(b[str(unreg_repo.resolve())])
            rec["repo"] = str(unreg_repo.resolve())
            rec.pop("parent_repo", None)
            rec.pop("workspace_kind", None)
            b[str(unreg_repo.resolve())] = rec
            worktree_bind._write_private(worktree_bind._bindings_path(self.sr), {"schema": 1, "bindings": b})

        res_legacy = worktree_gc.gc(
            self.sr, db=self.db, apply=True, adapters_root=self.adapters,
            trasher=self._stub_trasher, home=self.home,
        )
        self.assertTrue(unreg_repo.exists())
        skip_legacy = {s["path"]: s["skip_reason"] for s in res_legacy["skipped"]}
        self.assertEqual(skip_legacy[str(unreg_repo.resolve())], "main_checkout")

    def test_wi_d0c4dfdd_ensure_worktree_preserves_live_standalone_clone_binding(self):
        """[WI-d0c4dfdd] [D-a7075474] ensure_worktree never deletes a live standalone-clone binding for the same (ref, repo)."""
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        clone_wt = ap_root / "app-WI-coexist"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_wt)], check=True, env=self.env)
        self.git(clone_wt, "checkout", "-q", "-b", "autopilot/WI-coexist")

        worktree_bind.bind_worktree(
            self.sr, clone_wt, work_item_ref="WI-coexist", parent_repo=self.repo,
            run_id="run-coexist", bind_stops=False, adapters_root=self.adapters,
        )
        self.assertIn(str(clone_wt.resolve()), worktree_bind.load_bindings(self.sr))

        ens = worktree_bind.ensure_worktree(
            self.sr, self.repo, work_item_ref="WI-coexist",
            branch="feat/WI-coexist", adapters_root=self.adapters,
        )
        self.assertFalse(ens["reused"])
        bindings = worktree_bind.load_bindings(self.sr)
        self.assertIn(str(ens["path"]), bindings)
        self.assertIn(str(clone_wt.resolve()), bindings)
        self.assertEqual(bindings[str(clone_wt.resolve())]["parent_repo"], str(self.repo.resolve()))

    def test_wi_d0c4dfdd_pass3_stale_clone_recovers_parent_repo_from_runs_db(self):
        """[WI-d0c4dfdd] [D-a7075474] Pass 3 reclaims stale (>21d) unsettled/dirty clone whose origin was removed via runs.db."""
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        aged_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30)).timestamp()
        aged_iso = dt.datetime.fromtimestamp(aged_ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.git(
            self.repo, "commit", "--allow-empty", "-q", "-m", "old base commit",
            env_extra={"GIT_AUTHOR_DATE": aged_iso, "GIT_COMMITTER_DATE": aged_iso},
        )
        clone_stale = ap_root / "app-WI-stale-no-origin"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone_stale)], check=True, env=self.env)
        self.git(clone_stale, "checkout", "-q", "-b", "autopilot/WI-stale-no-origin")
        (clone_stale / "wip.txt").write_text("stale uncommitted\n", encoding="utf-8")
        # Real autopilot clones drop the origin remote after cloning.
        self.git(clone_stale, "remote", "remove", "origin")
        for p in (clone_stale / "README.md", clone_stale / "wip.txt", clone_stale / ".git" / "index", clone_stale / ".git" / "HEAD", clone_stale):
            os.utime(p, (aged_ts, aged_ts))

        store = RunStore(default_db_path(self.sr))
        store.create_run(
            "run-stale-no-origin", kind="background", status="done",
            worktree=str(clone_stale), branch="autopilot/WI-stale-no-origin",
            start_args={"autopilot": {"repo": str(self.repo), "clone": str(clone_stale)}},
        )
        # Legacy self-ref binding for an unsettled work item
        with worktree_bind._lock(self.sr):
            worktree_bind._write_private(
                worktree_bind._bindings_path(self.sr),
                {"schema": 1, "bindings": {
                    str(clone_stale.resolve()): {
                        "path": str(clone_stale.resolve()),
                        "repo": str(clone_stale.resolve()),
                        "repo_name": clone_stale.name,
                        "branch": "autopilot/WI-stale-no-origin",
                        "work_item_ref": "WI-stale-unsettled",
                        "run_id": "run-stale-no-origin",
                        "bound_at": "2026-11-20T00:00:00Z",
                    },
                }},
            )

        dry = worktree_gc.gc(
            self.sr, db=self.db, apply=False, roots=[ap_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(dry["counts"]["reclaimed"], 1)
        self.assertEqual(dry["reclaimed"][0]["pass"], "stale")
        self.assertEqual(dry["reclaimed"][0]["action"], "save_and_trash")
        self.assertTrue(clone_stale.exists())

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[ap_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertEqual(res["counts"]["reclaimed"], 1)
        self.assertFalse(clone_stale.exists())
        saved_ref = res["reclaimed"][0]["saved_ref"]
        self.assertTrue(saved_ref.startswith(worktree_gc.SAVED_WORKTREE_PREFIX))
        self.assertEqual(self.git(self.repo, "show", f"{saved_ref}:wip.txt"), "stale uncommitted")
        self.assertNotIn(str(clone_stale.resolve()), worktree_bind.load_bindings(self.sr))

    def test_wi_d0c4dfdd_quota_runs_and_prepare_item_row_propagate_parent_repo(self):
        """[WI-d0c4dfdd] [D-a7075474] quota_runs.start_run preserves parent_repo for single-repo and multi-repo standalone clones."""
        import quota_runs
        import scheduling

        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        prompt_file = self.tmp / "prompt.txt"
        prompt_file.write_text("do work\n", encoding="utf-8")

        cfg = {
            "pools": {"p1": {"host": "stub", "enabled": True}},
            "task_types": {"implement": {"pools": ["p1"]}},
        }
        store = RunStore(default_db_path(self.sr))
        no_pool = {"pool": None, "host": None, "reason": "quota", "rejected": [{"pool": "p1"}]}

        base_sha = self.git(self.repo, "rev-parse", "main")
        # Single-repo standalone clone through quota_runs.start_run (adopt=True, real autopilot launch seam)
        single_clone = ap_root / "app-WI-qr-single"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(single_clone)], check=True, env=self.env)
        self.git(single_clone, "checkout", "-q", "-b", "autopilot/WI-qr-single")
        store.create_run(
            "run-qr-single", kind="background", status="running",
            worktree=str(single_clone.resolve()), branch="autopilot/WI-qr-single",
            start_args={
                "cwd": str(single_clone.resolve()),
                "directory_id": autopilot._directory_id(single_clone.resolve()),
                "autopilot": {"repo": str(self.repo), "clone": str(single_clone), "base": base_sha, "nonce": "n-single"},
            },
        )
        with (
            mock.patch.object(quota_runs, "ensure_snapshot", return_value={"buckets": [], "errors": []}),
            mock.patch.object(scheduling, "select_pool", return_value=no_pool),
            mock.patch.object(scheduling, "model_for_pool", return_value=None),
            mock.patch.object(quota_runs, "_wait_without_pool", return_value="2099-01-01T00:00:00Z"),
        ):
            quota_runs.start_run(
                self.sr, cfg, task_type="implement", kind="background",
                cwd=str(single_clone), prompt_file=str(prompt_file),
                work_item="WI-qr-single", run_id="run-qr-single",
                nonce="n-single", root=self.adapters,
            )
        b_single = worktree_bind.load_bindings(self.sr)[str(single_clone.resolve())]
        self.assertEqual(b_single["parent_repo"], str(self.repo.resolve()))
        self.assertEqual(b_single["repo"], str(self.repo.resolve()))
        self.assertEqual(b_single["workspace_kind"], "standalone_clone")

        # Multi-repo standalone clones through quota_runs.start_run
        multi_dir = ap_root / "multi-WI-qr-multi"
        multi_dir.mkdir(parents=True)
        c1 = multi_dir / "repo-1"
        c2 = multi_dir / "repo-2"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(c1)], check=True, env=self.env)
        subprocess.run(["git", "clone", "-q", str(self.repo), str(c2)], check=True, env=self.env)
        self.git(c1, "checkout", "-q", "-b", "autopilot/WI-qr-multi")
        self.git(c2, "checkout", "-q", "-b", "autopilot/WI-qr-multi")
        store.create_run(
            "run-qr-multi", kind="background", status="running",
            worktree=str(multi_dir.resolve()), branch="autopilot/WI-qr-multi",
            start_args={
                "cwd": str(multi_dir.resolve()),
                "directory_id": autopilot._directory_id(multi_dir.resolve()),
                "autopilot": {"nonce": "n-multi", "repos": [
                    {"name": "app", "repo": str(self.repo), "clone": str(c1), "base": base_sha, "branch": "autopilot/WI-qr-multi"},
                    {"name": "app2", "repo": str(self.repo), "clone": str(c2), "base": base_sha, "branch": "autopilot/WI-qr-multi"},
                ]},
            },
        )
        with (
            mock.patch.object(quota_runs, "ensure_snapshot", return_value={"buckets": [], "errors": []}),
            mock.patch.object(scheduling, "select_pool", return_value=no_pool),
            mock.patch.object(scheduling, "model_for_pool", return_value=None),
            mock.patch.object(quota_runs, "_wait_without_pool", return_value="2099-01-01T00:00:00Z"),
        ):
            quota_runs.start_run(
                self.sr, cfg, task_type="implement", kind="background",
                cwd=str(multi_dir), prompt_file=str(prompt_file),
                work_item="WI-qr-multi", run_id="run-qr-multi",
                nonce="n-multi", root=self.adapters,
            )
        all_b = worktree_bind.load_bindings(self.sr)
        for c_sub in (c1, c2):
            rec = all_b[str(c_sub.resolve())]
            self.assertEqual(rec["parent_repo"], str(self.repo.resolve()))
            self.assertEqual(rec["repo"], str(self.repo.resolve()))
            self.assertEqual(rec["workspace_kind"], "standalone_clone")

    def test_wi_d0c4dfdd_bound_empty_dir_and_symlinked_git_not_orphan_clone(self):
        """[WI-d0c4dfdd] [D-a7075474] emptied bound dir is reclaimed by Pass 2 and symlinked .git skips as symlink."""
        ap_root = self.sr / "autopilot" / "worktrees"
        ap_root.mkdir(parents=True, exist_ok=True)
        store = RunStore(default_db_path(self.sr))

        # 1) Emptied bound directory under a scanned root -> Pass 2 removes & unbinds (NOT orphan_clone)
        empty_dir = ap_root / "app-WI-emptied"
        empty_dir.mkdir()
        store.create_run(
            "run-emptied", kind="background", status="done",
            worktree=str(empty_dir), branch="autopilot/WI-emptied",
            start_args={"autopilot": {"repo": str(self.repo), "clone": str(empty_dir)}},
        )
        # 2) Bound directory with symlinked .git -> fails closed with skip_reason='symlink'
        sym_dir = ap_root / "app-WI-symgit"
        sym_dir.mkdir()
        (sym_dir / ".git").symlink_to(self.repo / ".git")
        store.create_run(
            "run-symgit", kind="background", status="done",
            worktree=str(sym_dir), branch="autopilot/WI-symgit",
            start_args={"autopilot": {"repo": str(self.repo), "clone": str(sym_dir)}},
        )

        with worktree_bind._lock(self.sr):
            worktree_bind._write_private(
                worktree_bind._bindings_path(self.sr),
                {"schema": 1, "bindings": {
                    str(empty_dir.resolve()): {
                        "path": str(empty_dir.resolve()),
                        "repo": str(empty_dir.resolve()),
                        "repo_name": empty_dir.name,
                        "branch": "autopilot/WI-emptied",
                        "work_item_ref": "WI-emptied",
                        "run_id": "run-emptied",
                        "bound_at": "2026-12-20T00:00:00Z",
                    },
                    str(sym_dir.resolve()): {
                        "path": str(sym_dir.resolve()),
                        "repo": str(sym_dir.resolve()),
                        "repo_name": sym_dir.name,
                        "branch": "autopilot/WI-symgit",
                        "work_item_ref": "WI-symgit",
                        "run_id": "run-symgit",
                        "bound_at": "2026-12-20T00:00:00Z",
                    },
                }},
            )

        res = worktree_gc.gc(
            self.sr, db=self.db, apply=True, roots=[ap_root],
            adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
        )
        self.assertFalse(empty_dir.exists())
        self.assertEqual(res["counts"]["empty_removed"], 1)
        self.assertTrue(sym_dir.exists())
        skip_by_path = {s["path"]: s["skip_reason"] for s in res["skipped"]}
        self.assertEqual(skip_by_path[str(sym_dir.resolve())], "symlink")

        after = worktree_bind.load_bindings(self.sr)
        self.assertNotIn(str(empty_dir.resolve()), after)
        self.assertIn(str(sym_dir.resolve()), after)
        self.assertNotIn("workspace_kind", after[str(sym_dir.resolve())])

    def test_wi02f44072_watchman_watch_del_best_effort_before_worktree_removal(self) -> None:
        """[WI-02f44072][D-b316daef] worktree_gc calls `watchman watch-del` fail-soft before removing a worktree."""
        wt_root = self.repo.parent / "app-worktrees"
        wt = wt_root / "wt-watchman-1"
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat/watchman-1", str(wt), "main")
        now_dt = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)

        seen_cmds: list[list[str]] = []
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            if cmd and Path(cmd[0]).name == "watchman":
                # Simulate watchman timeout/failure -> must fail soft and still remove worktree!
                raise subprocess.TimeoutExpired(cmd, timeout=5)
            return real_run(cmd, *args, **kwargs)

        real_which = shutil.which

        def fake_which(name, *args, **kwargs):
            if name == "watchman":
                return "/usr/local/bin/watchman"
            return real_which(name, *args, **kwargs)

        with mock.patch.object(worktree_gc.shutil, "which", side_effect=fake_which), \
             mock.patch.object(worktree_gc.subprocess, "run", side_effect=fake_run):
            res = worktree_gc.gc(
                self.sr, db=self.db, apply=True, now=now_dt, roots=[wt_root],
                adapters_root=self.adapters, trasher=self._stub_trasher, home=self.home,
            )

        self.assertEqual(res["counts"]["reclaimed"], 1)
        self.assertFalse(wt.exists())
        wm_indices = [i for i, c in enumerate(seen_cmds) if c and Path(c[0]).name == "watchman"]
        rm_indices = [i for i, c in enumerate(seen_cmds) if "worktree" in c and "remove" in c]
        self.assertTrue(wm_indices, f"expected watchman watch-del call in {seen_cmds}")
        self.assertEqual(seen_cmds[wm_indices[0]][1], "watch-del")
        self.assertEqual(Path(seen_cmds[wm_indices[0]][2]).resolve(), wt.resolve())
        self.assertTrue(rm_indices)
        self.assertLess(wm_indices[0], rm_indices[0])

    def test_wi02f44072_stale_tmp_cleanup_dry_run_budget_and_safety(self) -> None:
        """[WI-02f44072][D-b316daef] bounded stale $TMPDIR/loome-* cleanup respects dry_run, budget_s, max_actions, and symlinks."""
        fake_tmp = self.tmp / "fake-tmpdir"
        fake_tmp.mkdir()
        now_dt = dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=dt.timezone.utc)
        old_ts = (now_dt - dt.timedelta(hours=30)).timestamp()
        fresh_ts = (now_dt - dt.timedelta(hours=2)).timestamp()

        d_suite = fake_tmp / "loome-full-suite-old1"
        d_sa = fake_tmp / "loome-self-apply-old2"
        d_test = fake_tmp / "loome-test-old3"
        d_home = fake_tmp / "loome-test-home-fresh"
        d_other = fake_tmp / "unrelated-dir-old"
        sym_target = self.tmp / "keep-outside"
        sym_target.mkdir()
        d_sym = fake_tmp / "loome-test-symlink"
        d_sym.symlink_to(sym_target)

        for d, ts_val in (
            (d_suite, old_ts),
            (d_sa, old_ts),
            (d_test, old_ts),
            (d_home, fresh_ts),
            (d_other, old_ts),
        ):
            d.mkdir()
            f = d / "marker.txt"
            f.write_text("x", encoding="utf-8")
            os.utime(f, (ts_val, ts_val))
            os.utime(d, (ts_val, ts_val))

        # 1) dry_run=True reports all 3 stale matching dirs without deleting anything.
        dry = worktree_gc.cleanup_stale_tmp_dirs(tmp_root=fake_tmp, now=now_dt, dry_run=True)
        self.assertEqual(len(dry["removed"]), 3)
        self.assertTrue(all(r["applied"] is False for r in dry["removed"]))
        self.assertTrue(all(d.exists() for d in (d_suite, d_sa, d_test, d_home, d_other)))
        self.assertTrue(any(s["skip_reason"] == "symlink" for s in dry["skipped"]))

        # 2) budget_s exhausted stops immediately with zero deletions.
        ticks = iter([100.0, 102.0])
        with mock.patch.object(worktree_gc.time, "monotonic", side_effect=lambda: next(ticks)):
            tb = worktree_gc.cleanup_stale_tmp_dirs(
                tmp_root=fake_tmp, now=now_dt, dry_run=False, budget_s=1.0,
            )
        self.assertTrue(tb["partial"])
        self.assertEqual(tb["stop_reason"], "budget_s")
        self.assertEqual(tb["removed"], [])

        # 3) max_actions=1 bounds removal to 1 dir per pass via worktree_gc.gc(..., tmp_root=...).
        res1 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, now=now_dt, roots=[],
            adapters_root=self.adapters, home=self.home, max_actions=1, tmp_root=fake_tmp,
        )
        self.assertTrue(res1["partial"])
        self.assertEqual(res1["stop_reason"], "max_actions")
        self.assertEqual(res1["counts"]["tmp_removed"], 1)
        self.assertFalse(d_suite.exists())
        self.assertTrue(d_sa.exists())

        # 4) Full pass removes remaining 2 stale dirs, preserves fresh, unrelated, and symlink target.
        res2 = worktree_gc.gc(
            self.sr, db=self.db, apply=True, now=now_dt, roots=[],
            adapters_root=self.adapters, home=self.home, tmp_root=fake_tmp,
        )
        self.assertEqual(res2["counts"]["tmp_removed"], 2)
        self.assertFalse(d_sa.exists())
        self.assertFalse(d_test.exists())
        self.assertTrue(d_home.exists())
        self.assertTrue(d_other.exists())
        self.assertTrue(d_sym.is_symlink())
        self.assertTrue(sym_target.exists())

        # 5) Active path inside tmp_root is protected and skipped cleanly.
        d_active = fake_tmp / "loome-self-apply-active"
        d_active.mkdir()
        (d_active / "wt").mkdir()
        os.utime(d_active / "wt", (old_ts, old_ts))
        os.utime(d_active, (old_ts, old_ts))
        res_act = worktree_gc.cleanup_stale_tmp_dirs(
            tmp_root=fake_tmp,
            now=now_dt,
            dry_run=False,
            active_paths={str((d_active / "wt").resolve())},
        )
        self.assertEqual(res_act["removed"], [])
        self.assertTrue(d_active.exists())
        self.assertTrue(any(s["skip_reason"] == "active" for s in res_act["skipped"]))

        # 6) autopilot_config validates worktree_gc.tmp_stale_hours.
        cfg_path = autopilot_config.config_path(self.sr)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        for bad_val in (0, -5, True, "24"):
            cfg_path.write_text(json.dumps({"worktree_gc": {"tmp_stale_hours": bad_val}}), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError, msg=repr(bad_val)):
                autopilot_config.load(self.sr)
        cfg_path.write_text(json.dumps({"worktree_gc": {"tmp_stale_hours": 12.5}}), encoding="utf-8")
        self.assertEqual(autopilot_config.load(self.sr)["worktree_gc"]["tmp_stale_hours"], 12.5)

        # 7) autopilot._worktree_gc_phase counts tmp_removed in actions_made (partial run does not record periodic).
        out_p: dict = {"admission": {"admit": True, "level": "ok"}, "warnings": [], "errors": []}
        with mock.patch.object(
            worktree_gc,
            "gc",
            return_value={
                "counts": {
                    "reclaimed": 0,
                    "artifacts_stripped": 0,
                    "broken_removed": 0,
                    "empty_removed": 0,
                    "tmp_removed": 1,
                },
                "roots": [],
                "partial": True,
                "stop_reason": "max_actions",
            },
        ), mock.patch.object(autopilot, "_record_periodic") as mock_rec:
            autopilot._worktree_gc_phase(
                self.sr,
                {"worktree_gc": {"enabled": True, "interval_s": 0}, "maintenance_qos": False},
                now_dt,
                out_p,
            )
            mock_rec.assert_not_called()
            self.assertEqual(out_p["worktree_gc"]["counts"]["tmp_removed"], 1)


if __name__ == "__main__":
    unittest.main()
