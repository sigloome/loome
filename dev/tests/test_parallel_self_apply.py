"""Tests for two-stage parallel self-apply, multi-slot autopilot, and disjoint-file review reuse.

Tagged [WI-7c878b9a.AC3] (decision D-66b2d77d). Uses fake HOME, temp git repos, and stub reviewers.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import apply_review  # noqa: E402
import autopilot  # noqa: E402
import landscape  # noqa: E402
import quota_runs  # noqa: E402
import self_apply  # noqa: E402
from core.workflow import autopilot_config  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from review_stub import CONFIG, ReviewStub  # noqa: E402

GIB = 1024 ** 3
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.test",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.test",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    ).stdout.strip()


class _StubReader:
    def __init__(self, pressure: str = "normal") -> None:
        self.pressure, self.boot = pressure, "boot-1"

    def read(self) -> dict:
        return {
            "disk_free": 500 * GIB,
            "disk_total": 1000 * GIB,
            "compressed": 0,
            "ram": 32 * GIB,
            "swap_used": 0,
            "pressure": self.pressure,
        }

    def boot_time(self) -> str:
        return self.boot


class TestAutopilotConfigParallelSelfApply(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sr = Path(tmp.name) / "state"
        (self.sr / "config").mkdir(parents=True)

    def test_defaults_and_validation(self) -> None:
        """[WI-7c878b9a.AC3] autopilot_config provides defaults and validates self_apply & batched_full_suite."""
        cfg = autopilot_config.load(self.sr)
        self.assertEqual(cfg["self_apply"], {"max_parallel": 3, "use_pueue": False, "qos": False})
        self.assertEqual(cfg["batched_full_suite"], {"enabled": True, "interval_s": 300})

        p = autopilot_config.config_path(self.sr)
        for bad in (
            {"self_apply": {"max_parallel": 0}},
            {"self_apply": {"max_parallel": 9}},
            {"self_apply": {"max_parallel": True}},
            {"self_apply": {"use_pueue": "yes"}},
            {"self_apply": {"qos": 1}},
            {"batched_full_suite": {"enabled": "no"}},
            {"batched_full_suite": {"interval_s": -1}},
            {"batched_full_suite": {"interval_s": True}},
        ):
            p.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(autopilot_config.AutopilotConfigError):
                autopilot_config.load(self.sr)

        p.write_text(json.dumps({
            "self_apply": {"max_parallel": 4, "use_pueue": True, "qos": True},
            "batched_full_suite": {"enabled": False, "interval_s": 600},
        }), encoding="utf-8")
        custom = autopilot_config.load(self.sr)
        self.assertEqual(custom["self_apply"], {"max_parallel": 4, "use_pueue": True, "qos": True})
        self.assertEqual(custom["batched_full_suite"], {"enabled": False, "interval_s": 600})


class TestTwoStageSelfApply(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "TMPDIR": str(self.tmp),
                "LOOME_STATE_ROOT": str(self.tmp / "state"),
                **GIT_ENV,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.stub = ReviewStub(self.tmp)
        self.cfg = copy.deepcopy(CONFIG)
        for p in (
            mock.patch.object(apply_review, "ADAPTERS", self.stub.adapters),
            mock.patch.object(quota_runs, "load_config", lambda *a, **k: self.cfg),
            mock.patch.object(tempfile, "tempdir", None),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.repo = self._make_loome()
        self.lock_path = self.tmp / "state" / "autopilot" / "self-apply.lock"

    def _make_loome(self) -> Path:
        repo = self.tmp / "loome"
        check_script = (
            "#!/bin/sh\n"
            "WT=\"$(cd \"$(dirname \"$0\")/..\" && pwd)\"\n"
            "[ -f \"$WT/FAIL\" ] && { echo broken; exit 1; }\n"
            "echo 'dev/check.sh: PASS (changed suite, 1 tests, 0 skipped)'\n"
        )
        for rel, text in (
            ("install/loome.py", "# stub\n"),
            ("core/router.md", "# router\n"),
            ("a.txt", "x\n"),
            ("core/skills/reviewing-changes/SKILL.md", "MAIN RULES\n"),
            ("dev/check.sh", check_script),
        ):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text, encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env={**os.environ, **GIT_ENV})
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        _git(repo, "remote", "add", "origin", str(origin))
        _git(repo, "push", "-q", "origin", "main")
        return repo

    def _branch(self, name: str, files: tuple[tuple[str, str], ...]) -> None:
        _git(self.repo, "checkout", "-q", "-b", name)
        for rel, text in files:
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text, encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", f"work on {name}")
        _git(self.repo, "checkout", "-q", "main")

    def _advance_and_push_main(self, files: tuple[tuple[str, str], ...]) -> str:
        for rel, text in files:
            (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / rel).write_text(text, encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-q", "-m", "other branch landed")
        _git(self.repo, "push", "-q", "origin", "main")
        return _git(self.repo, "rev-parse", "main")

    def _default_run(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess:
        if argv[0] == sys.executable:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return self_apply._run(argv, timeout)

    def test_stage_a_runs_concurrently_and_stage_b_serializes_with_disjoint_rebase(self) -> None:
        """[WI-7c878b9a.AC3] Two apply() calls run Stage A concurrently without deadlock and merge disjointly."""
        self._branch("autopilot/b1", (("b1.txt", "one\n"),))
        self._branch("autopilot/b2", (("b2.txt", "two\n"),))
        barrier = threading.Barrier(2, timeout=10)
        results: dict[str, dict] = {}
        errors: list[BaseException] = []
        review_calls: list[tuple[str, str]] = []
        review_lock = threading.Lock()

        def fake_review(repo, base, sha):
            with review_lock:
                review_calls.append((base, sha))
            return {"ok": True, "review": f"reviews/{sha[:8]}.json"}

        def run_for(branch_name: str):
            entered_once = False

            def runner(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
                nonlocal entered_once
                if argv[0] == "sh" and not entered_once:
                    entered_once = True
                    barrier.wait()  # Both Stage A checks must be able to run simultaneously!
                return self._default_run(argv, timeout)

            try:
                results[branch_name] = self_apply.apply(
                    self.repo,
                    branch_name,
                    run=runner,
                    home=self.home,
                    merge_lock_path=self.lock_path,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        with mock.patch.object(self_apply, "review_gate", side_effect=fake_review):
            t1 = threading.Thread(target=run_for, args=("autopilot/b1",))
            t2 = threading.Thread(target=run_for, args=("autopilot/b2",))
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertTrue(results["autopilot/b1"]["ok"], results["autopilot/b1"])
        self.assertTrue(results["autopilot/b2"]["ok"], results["autopilot/b2"])
        # Exactly 2 reviews (1 per branch — the second branch reused its review after disjoint rebase!)
        self.assertEqual(len(review_calls), 2)
        reused_flags = [
            bool(results["autopilot/b1"].get("review_reused_after_disjoint_rebase")),
            bool(results["autopilot/b2"].get("review_reused_after_disjoint_rebase")),
        ]
        self.assertEqual(sorted(reused_flags), [False, True])
        self.assertTrue((self.repo / "b1.txt").is_file())
        self.assertTrue((self.repo / "b2.txt").is_file())

    def test_disjoint_rebase_reuses_review_when_main_moves_during_review(self) -> None:
        """[WI-7c878b9a.AC3] Disjoint main advance during review triggers fast-rebase + check.sh without re-review."""
        self._branch("autopilot/b", (("b.txt", "b\n"),))
        base = _git(self.repo, "rev-parse", "main")
        review_calls: list[tuple[str, str]] = []
        check_calls: list[list[str]] = []

        def fake_review(repo, r_base, r_sha):
            review_calls.append((r_base, r_sha))
            # Another parallel branch lands disjoint file while review runs
            self._advance_and_push_main((("other.txt", "other\n"),))
            return {"ok": True, "review": "reviews/b.json"}

        def runner(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
            if argv[0] == "sh":
                check_calls.append(list(argv))
            return self._default_run(argv, timeout)

        with mock.patch.object(self_apply, "review_gate", side_effect=fake_review):
            out = self_apply.apply(
                self.repo,
                "autopilot/b",
                run=runner,
                home=self.home,
                merge_lock_path=self.lock_path,
            )

        self.assertTrue(out["ok"], out)
        self.assertEqual(len(review_calls), 1)
        self.assertEqual(len(check_calls), 2)
        self.assertTrue(out.get("review_reused_after_disjoint_rebase"))
        self.assertEqual(out.get("reviewed_base"), base)
        self.assertNotEqual(out.get("merged_base"), base)
        self.assertTrue((self.repo / "b.txt").is_file())
        self.assertTrue((self.repo / "other.txt").is_file())

    def test_overlapping_main_move_refuses_review_reuse(self) -> None:
        """[WI-7c878b9a.AC3] Overlapping file change on main refuses review reuse with main_moved."""
        self._branch("autopilot/b", (("shared.txt", "branch\n"),))
        review_calls: list[tuple[str, str]] = []

        def fake_review(repo, r_base, r_sha):
            review_calls.append((r_base, r_sha))
            self._advance_and_push_main((("shared.txt", "main\n"),))
            return {"ok": True, "review": "reviews/b.json"}

        with mock.patch.object(self_apply, "review_gate", side_effect=fake_review):
            out = self_apply.apply(
                self.repo,
                "autopilot/b",
                run=self._default_run,
                home=self.home,
                merge_lock_path=self.lock_path,
            )

        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "main_moved")
        self.assertEqual(len(review_calls), 1)
        self.assertEqual((self.repo / "shared.txt").read_text(encoding="utf-8"), "main\n")

    def test_overlapping_main_move_during_check_skips_review(self) -> None:
        """[WI-7c878b9a.AC3] Overlapping file change before review_gate fails early with main_moved."""
        self._branch("autopilot/b", (("shared.txt", "branch\n"),))
        review_calls: list[tuple[str, str]] = []
        moved_once = False

        def runner(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
            nonlocal moved_once
            proc = self._default_run(argv, timeout)
            if argv[0] == "sh" and not moved_once:
                moved_once = True
                self._advance_and_push_main((("shared.txt", "main\n"),))
            return proc

        with mock.patch.object(self_apply, "review_gate", side_effect=lambda *a: review_calls.append(a) or {"ok": True, "review": "x"}):
            out = self_apply.apply(
                self.repo,
                "autopilot/b",
                run=runner,
                home=self.home,
                merge_lock_path=self.lock_path,
            )

        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "main_moved")
        self.assertEqual(review_calls, [])

    def test_disjoint_rebase_check_failed_blocks_merge(self) -> None:
        """[WI-7c878b9a.AC3] If post-rebase check.sh fails on cur_main, merge is refused with check_failed."""
        self._branch("autopilot/b", (("b.txt", "b\n"),))

        def fake_review(repo, r_base, r_sha):
            # Land a disjoint file `FAIL` that causes check.sh to fail after rebase onto cur_main
            self._advance_and_push_main((("FAIL", "boom\n"),))
            return {"ok": True, "review": "reviews/b.json"}

        with mock.patch.object(self_apply, "review_gate", side_effect=fake_review):
            out = self_apply.apply(
                self.repo,
                "autopilot/b",
                run=self._default_run,
                home=self.home,
                merge_lock_path=self.lock_path,
            )

        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "check_failed")
        self.assertFalse((self.repo / "b.txt").exists())

    def test_disjoint_review_reuse_refused_when_review_rules_changed(self) -> None:
        """[WI-7c878b9a.AC3] Intervening change to AGENTS.md or reviewing-changes skill refuses review reuse."""
        for rule_path in ("AGENTS.md", "core/skills/reviewing-changes/SKILL.md"):
            with self.subTest(rule_path=rule_path):
                bname = f"autopilot/rule-{rule_path.replace('/', '-')}"
                self._branch(bname, ((f"file-{rule_path.replace('/', '-')}.txt", "x\n"),))

                def fake_review(repo, r_base, r_sha, _rp=rule_path):
                    self._advance_and_push_main(((_rp, "UPDATED RULES\n"),))
                    return {"ok": True, "review": "reviews/r.json"}

                with mock.patch.object(self_apply, "review_gate", side_effect=fake_review):
                    out = self_apply.apply(
                        self.repo,
                        bname,
                        run=self._default_run,
                        home=self.home,
                        merge_lock_path=self.lock_path,
                    )
                self.assertFalse(out["ok"])
                self.assertEqual(out["code"], "main_moved")

    def test_attach_post_merge_sha_uses_merge_target_path_not_peer_sha(self) -> None:
        """[WI-7c878b9a.AC3] Peer merge during Slot A Stage A never misattributes peer's SHA to Slot A."""
        base_head = _git(self.repo, "rev-parse", "main")
        peer_sha = self._advance_and_push_main((("peer.txt", "peer\n"),))
        mt_path = self.tmp / "slot-a.merge-target"

        # Slot A crashed before Stage B merge -> no merge_target_path file -> must NOT attach peer_sha!
        res_no_file = autopilot._attach_post_merge_sha(
            {"ok": False, "code": "apply_error", "detail": "crashed"},
            str(self.repo),
            base_head,
            merge_target_path=mt_path,
        )
        self.assertNotIn("sha", res_no_file)

        # Slot A wrote merge_target_path with peer_sha (which IS an ancestor of main) -> attaches peer_sha
        mt_path.write_text(peer_sha + "\n", encoding="utf-8")
        res_with_file = autopilot._attach_post_merge_sha(
            {"ok": False, "code": "push_failed", "detail": "net"},
            str(self.repo),
            base_head,
            merge_target_path=mt_path,
        )
        self.assertEqual(res_with_file.get("sha"), peer_sha)


class TestMultiSlotAutopilot(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        (self.sr / "config").mkdir(parents=True)
        (self.sr / "config" / "autopilot.json").write_text(
            json.dumps({"enabled": True, "self_apply": {"max_parallel": 2, "use_pueue": False, "qos": False}}),
            encoding="utf-8",
        )
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "LOOME_STATE_ROOT": str(self.sr), **GIT_ENV})
        env.start()
        self.addCleanup(env.stop)
        self.reader = _StubReader()
        self.repo = self._init_loome_repo()

    def _init_loome_repo(self) -> Path:
        repo = self.tmp / "loome"
        (repo / "install").mkdir(parents=True)
        (repo / "core").mkdir(parents=True)
        (repo / "install" / "loome.py").write_text("# stub\n", encoding="utf-8")
        (repo / "core" / "router.md").write_text("# router\n", encoding="utf-8")
        (repo / "dev").mkdir(parents=True)
        (repo / "dev" / "loome-project.json").write_text(
            json.dumps({"delivery": {"repositories": {"loome": {"auto_accept": True}}}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env={**os.environ, **GIT_ENV})
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init")
        return repo

    def _add_ready_run(self, run_id: str, branch: str, file_name: str) -> None:
        wt = self.sr / "autopilot" / "worktrees" / run_id
        wt.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "-q", "--local", "--no-hardlinks", str(self.repo), str(wt)],
            check=True,
            env={**os.environ, **GIT_ENV},
        )
        _git(wt, "checkout", "-q", "-b", branch)
        base_sha = _git(wt, "rev-parse", "HEAD")
        _git(wt, "remote", "remove", "origin")
        (wt / file_name).write_text(f"{run_id}\n", encoding="utf-8")
        _git(wt, "add", file_name)
        _git(wt, "commit", "-q", "-m", f"commit {run_id}")
        wt_tmp = wt / ".loome-tmp"
        wt_tmp.mkdir(parents=True, exist_ok=True)
        (wt_tmp / "result.json").write_text(
            json.dumps({"outcome": "done", "summary": f"did {run_id}", "evidence": ["ok"], "left": []}),
            encoding="utf-8",
        )
        store = RunStore(default_db_path(self.sr))
        store.create_run(
            run_id=run_id,
            kind="background",
            status="ready",
            work_item_ref=f"WI-{run_id}",
            worktree=str(wt),
            branch=branch,
            start_args={
                "autopilot": {
                    "item": {"id": f"WI-{run_id}", "title": f"Task {run_id}"},
                    "repo": str(self.repo),
                    "base": base_sha,
                    "branch": branch,
                    "outcome_file": str(wt_tmp / "result.json"),
                }
            },
        )

    def _tick(self, *, reader: _StubReader | None = None) -> dict:
        return autopilot.tick(
            self.sr,
            now=dt.datetime(2026, 12, 25, 9, 0, 0, tzinfo=dt.timezone.utc),
            reader=reader or self.reader,
            hitl_ctx={},
            launcher=lambda _a, _n: 4242,
            self_apply=self_apply.for_tick,
        )

    def test_multi_slot_launches_up_to_max_parallel_and_reaps_independently(self) -> None:
        """[WI-7c878b9a.AC3] Launches max_parallel=2 slots, defers 3rd, reaps finished slot while other runs."""
        self._add_ready_run("r1", "autopilot/r1", "f1.txt")
        self._add_ready_run("r2", "autopilot/r2", "f2.txt")
        self._add_ready_run("r3", "autopilot/r3", "f3.txt")

        rel1 = self.tmp / "rel1"
        rel2 = self.tmp / "rel2"
        rel3 = self.tmp / "rel3"
        releases = {"r1": rel1, "r2": rel2, "r3": rel3}
        spawned: list[dict] = []
        procs: dict[str, subprocess.Popen] = {}
        real_popen = subprocess.Popen

        def fake_spawn(argv, **kwargs):
            if "--self-apply-worker" not in argv:
                return real_popen(argv, **kwargs)
            spec_path = Path(argv[argv.index("--self-apply-worker") + 1])
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
            rid = spec["run_id"]
            spawned.append({"run_id": rid, "argv": list(argv), "env": dict(kwargs.get("env") or {}), "spec": spec})
            code = (
                "import pathlib, time\n"
                f"rel = pathlib.Path({str(releases[rid])!r})\n"
                "while not rel.exists():\n"
                "    time.sleep(0.05)\n"
            )
            p = real_popen([sys.executable, "-c", code], start_new_session=True)
            procs[rid] = p
            return p

        self.addCleanup(lambda: [p.kill() for p in procs.values() if p.poll() is None])

        with (
            mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": ""}),
            mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn),
        ):
            out1 = self._tick()
            self.assertEqual([s["run_id"] for s in spawned], ["r1", "r2"])
            self.assertEqual(len(out1["active_self_applies"]), 2)
            self.assertEqual(out1["active_maintenance"]["run_id"], "r1")
            self.assertTrue(any(s.get("run_id") == "r3" and s.get("reason") == "self_apply_busy" for s in out1["skipped"]))
            # Default qos=False -> no taskpolicy wrapper; use_pueue=False in spec; dynamic LOOME_TEST_JOBS
            self.assertNotIn("taskpolicy", spawned[0]["argv"][0])
            self.assertFalse(spawned[0]["spec"]["use_pueue"])
            self.assertFalse(spawned[0]["spec"]["qos"])
            expected_jobs = str(max(2, min(8, (os.cpu_count() or 4) // 2)))
            self.assertEqual(spawned[0]["env"]["LOOME_TEST_JOBS"], expected_jobs)

            st = autopilot.status(self.sr, reader=self.reader)
            self.assertEqual(len(st["active_self_applies"]), 2)
            self.assertIn("r1", st["text"])
            self.assertIn("r2", st["text"])
            snap = landscape.snapshot(self.sr, reader=self.reader)
            self.assertEqual(len(snap["active_self_applies"]), 2)

            # Finish r1 while r2 is STILL running!
            Path(spawned[0]["spec"]["result_path"]).write_text(
                json.dumps({"ok": True, "sha": "1" * 40, "review": "rev/r1.json"}),
                encoding="utf-8",
            )
            rel1.write_text("go", encoding="utf-8")
            procs["r1"].wait(timeout=5)

            out2 = self._tick()
            self.assertEqual(out2["applied"], [{"run_id": "r1", "sha": "1" * 40}])
            # Slot freed by r1 immediately launches r3 while r2 is still active!
            self.assertEqual([s["run_id"] for s in spawned], ["r1", "r2", "r3"])
            self.assertEqual({m["run_id"] for m in out2["active_self_applies"]}, {"r2", "r3"})

            # Cleanly exit r2 & r3
            for rid, rel in (("r2", rel2), ("r3", rel3)):
                spec = next(s["spec"] for s in spawned if s["run_id"] == rid)
                Path(spec["result_path"]).write_text(
                    json.dumps({"ok": True, "sha": "2" * 40, "review": f"rev/{rid}.json"}),
                    encoding="utf-8",
                )
                rel.write_text("go", encoding="utf-8")
                procs[rid].wait(timeout=5)
            out3 = self._tick()
            self.assertEqual(out3["active_self_applies"], [])
            self.assertIsNone(out3["active_maintenance"])

    def test_duplicate_branch_and_admission_pause_defer_launch(self) -> None:
        """[WI-7c878b9a.AC3] Duplicate branch is deferred and admission pause defers new self-apply."""
        self._add_ready_run("r2", "autopilot/dup", "f2.txt")
        # Simulate another live slot already running for the same branch `autopilot/dup`
        rel1 = self.tmp / "rel_dup"
        real_popen = subprocess.Popen
        holder = real_popen(
            [sys.executable, "-c", f"import pathlib, time\nwhile not pathlib.Path({str(rel1)!r}).exists(): time.sleep(0.05)"],
            start_new_session=True,
        )
        self.addCleanup(lambda: holder.kill() if holder.poll() is None else None)
        slot_dir = autopilot.active_self_apply_dir(self.sr)
        slot_dir.mkdir(parents=True, exist_ok=True)
        slot_path = autopilot.active_self_apply_slot_path(self.sr, "r1")
        slot_path.write_text(json.dumps({
            "kind": "self-apply",
            "run_id": "r1",
            "repo": str(self.repo),
            "branch": "autopilot/dup",
            "pid": holder.pid,
            "pgid": holder.pid,
            "pid_started_at": autopilot.liveness.process_started_at(holder.pid),
            "boot_time": self.reader.boot_time(),
            "started_at": "2026-12-25T09:00:00Z",
            "log_path": "",
            "result_path": str(self.sr / "autopilot" / "maintenance" / "self-apply-r1.result.json"),
            "spec_path": str(self.sr / "autopilot" / "maintenance" / "self-apply-r1.spec.json"),
            "state_path": str(slot_path),
        }), encoding="utf-8")

        procs: list[subprocess.Popen] = []

        def fake_spawn(argv, **kwargs):
            if "--self-apply-worker" not in argv:
                return real_popen(argv, **kwargs)
            p = real_popen(
                [sys.executable, "-c", f"import pathlib, time\nwhile not pathlib.Path({str(rel1)!r}).exists(): time.sleep(0.05)"],
                start_new_session=True,
            )
            procs.append(p)
            return p

        self.addCleanup(lambda: [p.kill() for p in procs if p.poll() is None])

        with (
            mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": ""}),
            mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn),
        ):
            out = self._tick()
            self.assertEqual(len(procs), 0)
            self.assertTrue(any(s.get("run_id") == "r2" and s.get("reason") == "self_apply_busy" for s in out["skipped"]))
            rel1.write_text("go", encoding="utf-8")
            holder.wait(timeout=5)
            slot_path.unlink(missing_ok=True)

        # Now test admission pause
        self._add_ready_run("r4", "autopilot/r4", "f4.txt")
        with (
            mock.patch.dict(os.environ, {"LOOME_TEST_JOBS": ""}),
            mock.patch.object(autopilot.subprocess, "Popen", side_effect=fake_spawn),
        ):
            out_paused = self._tick(reader=_StubReader(pressure="critical"))
            self.assertEqual(len(procs), 0)  # no new spawn
            self.assertTrue(any(s.get("run_id") == "r4" and s.get("reason") == "admission_paused" for s in out_paused["skipped"]))

    def test_active_runs_for_repo_counts_single_repo_and_self_apply_waiting(self) -> None:
        """[WI-7c878b9a.AC1][WI-7c878b9a.AC3] _active_runs_for_repo counts ap['repo'] and self_apply_waiting."""
        store = RunStore(default_db_path(self.sr))
        store.create_run(
            run_id="run-bg",
            kind="background",
            status="running",
            work_item_ref="WI-bg",
            start_args={"autopilot": {"repo": str(self.repo)}},
        )
        store.create_run(
            run_id="run-wait",
            kind="background",
            status="ready",
            work_item_ref="WI-wait",
            start_args={"autopilot": {"repo": str(self.repo), "phase": "self_apply_waiting"}},
        )
        # Note: store.create_run with status="ready" above
        count = autopilot._active_runs_for_repo(
            self.sr,
            store,
            "loome",
            self.repo,
            dt.datetime(2026, 12, 25, 9, 0, 0, tzinfo=dt.timezone.utc),
        )
        self.assertEqual(count, 2)

    def test_poll_one_self_apply_merge_target_attribution_before_clear(self) -> None:
        """_poll_one_self_apply reads merge_target_path before _clear_active_self_apply deletes it."""
        pre_head = _git(self.repo, "rev-parse", "main")
        (self.repo / "peer.txt").write_text("peer\n", encoding="utf-8")
        _git(self.repo, "add", "peer.txt")
        _git(self.repo, "commit", "-m", "peer commit on main")
        merged_sha = _git(self.repo, "rev-parse", "main")

        _git(self.repo, "checkout", "-q", "-b", "unmerged-slot", pre_head)
        (self.repo / "unmerged.txt").write_text("unmerged\n", encoding="utf-8")
        _git(self.repo, "add", "unmerged.txt")
        _git(self.repo, "commit", "-m", "unmerged commit")
        unmerged_sha = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "-q", "main")

        maint_dir = autopilot.ap_dir(self.sr) / "maintenance"
        maint_dir.mkdir(parents=True, exist_ok=True)
        slot_dir = autopilot.active_self_apply_dir(self.sr)
        slot_dir.mkdir(parents=True, exist_ok=True)

        def _make_raw(slot_id: str, branch: str, target_sha: str) -> tuple[dict, Path]:
            p = subprocess.Popen([sys.executable, "-c", "pass"])
            p.wait(timeout=5)
            mt_path = maint_dir / f"self-apply-{slot_id}.merge_target"
            mt_path.write_text(target_sha + "\n", encoding="utf-8")
            ph_path = maint_dir / f"self-apply-{slot_id}.pre_head"
            ph_path.write_text(pre_head + "\n", encoding="utf-8")
            slot_path = autopilot.active_self_apply_slot_path(self.sr, slot_id)
            raw = {
                "kind": "self-apply",
                "run_id": slot_id,
                "repo": str(self.repo),
                "branch": branch,
                "pid": p.pid,
                "pgid": p.pid,
                "pid_started_at": autopilot.liveness.process_started_at(p.pid),
                "boot_time": self.reader.boot_time(),
                "started_at": "2026-12-25T09:00:00Z",
                "log_path": "",
                "result_path": str(maint_dir / f"self-apply-{slot_id}.result.json"),
                "pre_head_path": str(ph_path),
                "merge_target_path": str(mt_path),
                "state_path": str(slot_path),
            }
            slot_path.write_text(json.dumps(raw), encoding="utf-8")
            return raw, mt_path

        # (a) Post-merge attribution when target_sha is an ancestor of main
        raw_a, mt_a = _make_raw("slot-a", "main", merged_sha)
        view_a, done_a = autopilot._poll_one_self_apply(self.sr, raw_a, reader=self.reader)
        self.assertIsNone(view_a)
        self.assertIsNotNone(done_a)
        self.assertFalse(done_a["result"]["ok"])
        self.assertEqual(done_a["result"].get("sha"), merged_sha)
        self.assertFalse(mt_a.exists())

        # (b) Pre-merge non-attribution when a peer merged a different commit on main
        raw_b, mt_b = _make_raw("slot-b", "unmerged-slot", unmerged_sha)
        view_b, done_b = autopilot._poll_one_self_apply(self.sr, raw_b, reader=self.reader)
        self.assertIsNone(view_b)
        self.assertIsNotNone(done_b)
        self.assertFalse(done_b["result"]["ok"])
        self.assertNotIn("sha", done_b["result"])
        self.assertFalse(mt_b.exists())


if __name__ == "__main__":
    unittest.main()
