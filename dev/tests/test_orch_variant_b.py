"""Tests for Orchestration Variant B (4 primitives absorbed into loome core).

Covers:
1. Tri-state liveness (`live | exited | unverifiable`) and safety invariants
2. Custody separation (`stop` / `abandon` / `release`) + idempotency
3. Keyed per-run wake/inbox + `callback_token` + `run send` follow-up continuation on settled runs
4. Executable intra-run Task DAG (`deps`), phase checkpoints, and observed git handoff verification
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import quota_runs  # noqa: E402
import run_outcome  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.runner.port import RunnerResult  # noqa: E402
from core.workflow import liveness, wake  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402
from dev.tests.test_autopilot_tick import DELIVERY, Base  # noqa: E402

NOW = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)
STARTED = {"cwd": "/tmp", "prompt_file": "p", "task_type": "implement"}


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class _CliBase(Base):
    def setUp(self):
        super().setUp()
        self.sched_cfg = {
            "balancing": {"enabled": False},
            "auto_continue": {"enabled": True, "max_attempts": 3, "jitter_min": [0, 0]},
            "stale_after_min": 30,
            "pools": {"stub": {"host": "stub", "enabled": True, "models": {"implement": "m1", "chore": "m1"}}},
            "task_types": {"implement": ["stub"], "chore": ["stub"]},
            "kind_task_type": {"feature": "implement", "chore": "chore"},
        }
        user_dir = self.home / ".loome" / "user"
        user_dir.mkdir(parents=True, exist_ok=True)
        (user_dir / "scheduling.json").write_text(json.dumps(self.sched_cfg), encoding="utf-8")

    def cli(self, *args: str) -> tuple[int, dict]:
        env = {
            **os.environ,
            "LOOME_STATE_ROOT": str(self.sr),
            "HOME": str(self.home),
            "LOOME_ADAPTERS_ROOT": str(REPO / "adapters"),
        }
        proc = subprocess.run(
            [sys.executable, "-B", str(DELIVERY), *args],
            capture_output=True, text=True, env=env, cwd=str(self.tmp),
        )
        self.assertTrue(proc.stdout, f"no stdout (exit {proc.returncode}): {proc.stderr[-1500:]}")
        return proc.returncode, json.loads(proc.stdout)

    def make_branch_wt(self, name: str = "r1") -> tuple[Path, Path, str]:
        repo = self.make_repo(name=f"repo-{name}")
        branch = f"autopilot/{name}"
        wt = self.make_worktree(repo, branch=branch)
        base = _git(wt, "rev-parse", "HEAD").stdout.strip()
        return repo, wt, base


class TriStateLivenessTests(_CliBase):
    def test_check_process_states(self):
        self.assertEqual(liveness.check_process(None, "T1"), "exited")
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.assertEqual(liveness.check_process(dead.pid, "T1"), "exited")

        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        with mock.patch.object(liveness, "process_started_at", return_value="T1"):
            self.assertEqual(liveness.check_process(proc.pid, "T1", recorded_boot="b1", current_boot="b1"), "live")
            self.assertEqual(liveness.check_process(proc.pid, "T1", recorded_boot="b1", current_boot="b2"), "exited")
            self.assertEqual(liveness.check_process(proc.pid, "T_OTHER"), "exited")
            self.assertEqual(liveness.check_process(proc.pid, None), "live")
        with mock.patch.object(liveness, "process_started_at", return_value=None):
            self.assertEqual(liveness.check_process(proc.pid, "T1"), "unverifiable")
            # Backward-compatible same_process still returns True when unreadable.
            self.assertTrue(liveness.same_process(proc.pid, "T1"))

    def test_unverifiable_blocks_autonomous_retry_and_cleanup(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        repo, wt, base = self.make_branch_wt("unv")
        self.mk(
            "r-unv", "running", pid=proc.pid, pid_started_at="T1", boot_time="boot-1",
            worktree=str(wt), branch="autopilot/unv", host="stub", session_id="s1",
            start_args={"cwd": str(wt), "prompt_file": "p", "autopilot": {"repo": str(repo), "base": base}},
        )
        with mock.patch.object(liveness, "process_started_at", return_value=None):
            out = self.tick()
            self.assertEqual(out["interrupted"], [])
            self.assertEqual(self.launched, [])
            self.assertEqual(self.row("r-unv")["status"], "running")
            self.assertTrue(any("unverifiable" in w for w in out["warnings"]))

            self.store().transition("r-unv", ["running"], "manual", error_code="runner")
            with self.assertRaisesRegex(autopilot.AutopilotError, "unverifiable"):
                autopilot.retry(self.sr, "r-unv")

            # Unverifiable process also blocks _cleanup deletion.
            clone_wt = self.sr / "autopilot" / "worktrees" / "clone-unv"
            clone_wt.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(wt, clone_wt)
            item = _open_legacy_hitl(
                self.sr, hitl_type="permission_admin", title="q",
                choices=["save and remove", "keep folder"],
                origin={"kind": "run", "mode": "question", "run_id": "r-unv"}, gate="H6",
            )
            hitl.close_item(self.sr, item["id"], reason="answered", answer="save and remove", by="owner")
            self.store().set_fields(
                "r-unv", worktree=str(clone_wt),
                start_args={
                    "cwd": str(clone_wt),
                    "autopilot": {"repo": str(repo), "base": base, "items": [item["id"]], "processed": "manual"},
                },
            )
            out2 = self.tick()
            self.assertTrue(clone_wt.exists())
            self.assertEqual(out2["cleaned"], [])


class CustodySeparationTests(_CliBase):
    def test_abandon_fences_without_killing_and_refuses_finished(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        with mock.patch.object(liveness, "process_started_at", return_value="T1"):
            self.mk(
                "r-ab", "running", pid=proc.pid, pid_started_at="T1", boot_time="boot-1",
                start_args={"cwd": str(self.tmp), "autopilot": {"nonce": "n1"}},
            )
            code, out = self.cli("run", "abandon", "r-ab", "--reason", "superseded by manual fix")
            self.assertEqual(code, 0, out)
            data = out["data"]
            self.assertEqual((data["abandoned"], data["status"], data["custody"]), (True, "manual", "abandoned"))
            self.assertEqual(data["reason"], "superseded by manual fix")
            self.assertTrue(data["abandoned_at"])
            # Process is NOT killed.
            self.assertIsNone(proc.poll())
            row = self.row("r-ab")
            self.assertEqual(row["status"], "manual")
            self.assertEqual(row["start_args"]["autopilot"]["custody"], "abandoned")
            # Assignment is fenced: old launcher cannot write end state.
            self.assertFalse(self.store().transition("r-ab", ["running"], "ready", nonce="n1"))

        # Refuses finished runs.
        self.mk("r-done", "done")
        code, err = self.cli("run", "abandon", "r-done")
        self.assertNotEqual(code, 0)
        self.assertFalse(err["ok"])

    def test_release_checks_liveness_saves_unsaved_work_and_is_idempotent(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        repo, wt, base = self.make_branch_wt("rel")
        clone_wt = self.sr / "autopilot" / "worktrees" / "rel-clone"
        base = autopilot._clone_run_dir(repo, clone_wt, "autopilot/rel")
        (clone_wt / "unsaved.txt").write_text("important work\n", encoding="utf-8")

        self.mk(
            "r-rel", "manual", pid=proc.pid, pid_started_at="T1", boot_time=liveness.boot_time(),
            worktree=str(clone_wt), branch="autopilot/rel",
            start_args={
                "cwd": str(clone_wt),
                "autopilot": {"repo": str(repo), "clone": str(clone_wt), "base": base, "custody": "abandoned"},
            },
        )
        # Live process -> refused with live_or_unverifiable.
        with mock.patch.object(liveness, "process_started_at", return_value="T1"):
            with self.assertRaises(quota_runs.QuotaRunsError) as ctx:
                quota_runs.release_run(self.sr, "r-rel")
            self.assertIn("live_or_unverifiable", str(ctx.exception))
            self.assertTrue(clone_wt.exists())

        # Unverifiable process -> also refused with live_or_unverifiable.
        with mock.patch.object(liveness, "process_started_at", return_value=None):
            with self.assertRaises(quota_runs.QuotaRunsError) as ctx:
                quota_runs.release_run(self.sr, "r-rel")
            self.assertIn("live_or_unverifiable", str(ctx.exception))

        # Exited process -> saves snapshot ref, removes clone, marks custody='released'.
        proc.kill()
        proc.wait()
        code, out = self.cli("run", "release", "r-rel")
        self.assertEqual(code, 0, out)
        data = out["data"]
        self.assertEqual((data["released"], data["already_released"], data["custody"]), (True, False, "released"))
        self.assertEqual(data["save"]["state"], "saved")
        self.assertFalse(clone_wt.exists())
        saved_ref = data["save"]["ref"]
        self.assertTrue(_git(repo, "rev-parse", "--verify", saved_ref).stdout.strip())

        # Idempotent second release.
        code2, out2 = self.cli("run", "release", "r-rel")
        self.assertEqual(code2, 0, out2)
        self.assertTrue(out2["data"]["already_released"])
        self.assertEqual(out2["data"]["custody"], "released")

        # Abandon after release is refused.
        code3, err3 = self.cli("run", "abandon", "r-rel")
        self.assertNotEqual(code3, 0)
        self.assertFalse(err3["ok"])

    def test_stop_records_custody_stopped_or_stop_unknown(self):
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        self.mk("r-su", "running", pid=proc.pid, pid_started_at="T1")
        with mock.patch.object(liveness, "process_started_at", return_value=None):
            res = autopilot.stop(self.sr, "r-su", grace=0)
        self.assertFalse(res["stopped"])
        self.assertEqual(res["custody"], "stop_unknown")
        self.assertEqual(self.row("r-su")["status"], "running")
        self.assertEqual(self.row("r-su")["start_args"]["autopilot"]["custody"], "stop_unknown")

        with mock.patch.object(liveness, "process_started_at", return_value="T1"):
            res2 = autopilot.stop(self.sr, "r-su", grace=5)
        self.assertTrue(res2["stopped"])
        self.assertEqual(res2["custody"], "stopped")
        self.assertIsNotNone(proc.wait(timeout=10))
        self.assertEqual(self.row("r-su")["start_args"]["autopilot"]["custody"], "stopped")

    def _spawn_detached_pair(self, linger_seconds: float) -> tuple[int, int]:
        """Spawn a detached (double-forked) launcher + agent process pair to avoid test-parent zombies."""
        info_file = self.tmp / f"pair-{os.urandom(4).hex()}.json"
        script = self.tmp / f"pair-{os.urandom(4).hex()}.py"
        script.write_text(
            f"""import json, os, subprocess, sys, time
if os.fork() > 0:
    os._exit(0)
os.setsid()
if os.fork() > 0:
    os._exit(0)
agent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
with open({str(info_file)!r}, "w") as fh:
    json.dump({{"launcher_pid": os.getpid(), "agent_pid": agent.pid}}, fh)
agent.wait()
time.sleep({linger_seconds!r})
""",
            encoding="utf-8",
        )
        subprocess.run([sys.executable, str(script)], check=True)
        import time
        deadline = time.monotonic() + 5.0
        while not info_file.exists() or info_file.stat().st_size == 0:
            if time.monotonic() > deadline:
                self.fail("detached launcher/agent pair did not write pid file")
            time.sleep(0.02)
        data = json.loads(info_file.read_text(encoding="utf-8"))
        l_pid, a_pid = int(data["launcher_pid"]), int(data["agent_pid"])

        def _cleanup_pids():
            import signal
            for p in (a_pid, l_pid):
                try:
                    os.kill(p, signal.SIGKILL)
                except OSError:
                    pass

        self.addCleanup(_cleanup_pids)
        return l_pid, a_pid

    def test_stop_then_immediate_release_cleans_up_launcher_without_race(self):
        """[D-1f62f793] Immediate `run release` after `run stop` succeeds without launcher.pid race."""
        for idx, linger_s in enumerate((0.25, 30.0), 1):
            rid = f"r-race-{idx}"
            repo, wt, base = self.make_branch_wt(f"race{idx}")
            clone_wt = self.sr / "autopilot" / "worktrees" / f"race-clone-{idx}"
            base = autopilot._clone_run_dir(repo, clone_wt, f"autopilot/race{idx}")
            l_pid, a_pid = self._spawn_detached_pair(linger_s)
            l_started = liveness.process_started_at(l_pid)
            a_started = liveness.process_started_at(a_pid)
            self.assertTrue(l_started and a_started)
            self.mk(
                rid, "running", pid=a_pid, pid_started_at=a_started, boot_time=liveness.boot_time(),
                worktree=str(clone_wt), branch=f"autopilot/race{idx}",
                start_args={
                    "cwd": str(clone_wt),
                    "autopilot": {
                        "nonce": f"n-race-{idx}",
                        "repo": str(repo),
                        "clone": str(clone_wt),
                        "base": base,
                        "launcher": {"pid": l_pid, "started_at": l_started},
                    },
                },
            )
            c_stop, out_stop = self.cli("run", "stop", rid)
            self.assertEqual(c_stop, 0, out_stop)
            self.assertTrue(out_stop["data"]["stopped"], out_stop)
            self.assertEqual(out_stop["data"]["custody"], "stopped")

            # Immediate release with zero sleep must succeed deterministically (no live_or_unverifiable).
            c_rel, out_rel = self.cli("run", "release", rid)
            self.assertEqual(c_rel, 0, out_rel)
            self.assertTrue(out_rel["data"]["released"], out_rel)
            self.assertEqual(out_rel["data"]["custody"], "released")
            self.assertFalse(clone_wt.exists())
            self.assertEqual(liveness.check_process(l_pid, l_started), "exited")
            self.assertEqual(liveness.check_process(a_pid, a_started), "exited")


class KeyedWakeAndFollowUpTests(_CliBase):
    def test_keyed_wake_and_hitl_callback_token(self):
        repo, wt, _base = self.make_branch_wt("wake1")
        self.mk(
            "r-w1", "waiting", wait_reason="human", host="stub", session_id="sess-w1",
            worktree=str(wt), branch="autopilot/wake1",
            start_args={"cwd": str(wt), "task_type": "implement", "prompt_file": str(self.tmp / "p.md")},
        )
        item = _open_legacy_hitl(
            self.sr, hitl_type="clarification", title="Pick option", choices=["A", "B"],
            origin={"kind": "run", "mode": "question", "run_id": "r-w1"},
            callback_token="tok-r-w1",
        )
        self.assertEqual(item["callback_token"], "tok-r-w1")
        ans = hitl.answer(self.sr, item["id"], "A", text="Use A", by="owner")
        self.assertEqual(ans["dispatch"]["callback_token"], "tok-r-w1")
        pending = wake.pending_runs(self.sr)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["run_id"], "r-w1")
        self.assertIn("tok-r-w1", pending[0]["tokens"])

        out = self.tick()
        self.assertEqual(out["answered"], [{"run_id": "r-w1", "items": [item["id"]]}])
        self.assertEqual(wake.pending_runs(self.sr), [])
        self.assertEqual(self.launched[0][0][:4], ["run", "resume", "--run-id", "r-w1"])

    def test_run_send_follow_up_on_done_and_ready_runs(self):
        repo, wt, base = self.make_branch_wt("fu1")
        prompt = self.tmp / "p.md"
        prompt.write_text("initial task", encoding="utf-8")
        info = wt.stat()
        self.mk(
            "r-done-fu", "done", task_type="implement", host="stub", pool="stub", model="m1", session_id="sess-done-1",
            worktree=str(wt), branch="autopilot/fu1",
            start_args={
                "cwd": str(wt), "directory_id": [info.st_dev, info.st_ino],
                "prompt_file": str(prompt), "task_type": "implement",
                "autopilot": {"base": base},
            },
        )
        code, out = self.cli("run", "send", "r-done-fu", "--text", "please add edge-case tests")
        self.assertEqual(code, 0, out)
        data = out["data"]
        self.assertEqual((data["status"], data["from"], data["mode"]), ("queued", "done", "follow_up"))
        self.assertEqual(data["session_id"], "sess-done-1")
        self.assertTrue(any(e["run_id"] == "r-done-fu" for e in wake.pending_runs(self.sr)))

        tick_out = self.tick()
        self.assertEqual(len(self.launched), 1)
        args, _name = self.launched[0]
        self.assertEqual(args[:4], ["run", "resume", "--run-id", "r-done-fu"])
        self.assertIn("--reason", args)
        self.assertEqual(args[args.index("--reason") + 1], "follow_up")
        self.assertEqual(tick_out["started"][0]["reason"], "follow_up")
        self.assertIn("please add edge-case tests", Path(args[args.index("--prompt-file") + 1]).read_text())

        # Verify resume_run passes resume_session_id='sess-done-1' to the runner.
        captured_reqs = []

        class _StubRunner:
            assigns_session_id = False

            def build_argv(self, req):
                captured_reqs.append(req)
                return ["stub"]

            def parse_output(self, out_txt, rc):
                return RunnerResult(status="done", session_id="sess-done-1", text="ok")

        nonce = self.row("r-done-fu")["start_args"]["autopilot"]["nonce"]
        prompt_arg = args[args.index("--prompt-file") + 1]
        with mock.patch("quota_runs.discover_runners", return_value={"stub": _StubRunner()}), \
             mock.patch("quota_runs._execute", side_effect=lambda runner, req, on_pid: (
                 captured_reqs.append(req), RunnerResult(status="done", session_id="sess-done-1", text="done2")
             )[1]):
            res = quota_runs.resume_run(
                self.sr, self.sched_cfg, "r-done-fu", prompt_arg, nonce=nonce, reason="follow_up", now=NOW,
            )
        self.assertTrue(res["resumed"]["started"])
        self.assertEqual(res["resumed"]["resume_session_id"], "sess-done-1")
        self.assertEqual(captured_reqs[0].resume_session_id, "sess-done-1")
        self.assertEqual(captured_reqs[0].cwd.resolve(), wt.resolve())

        # Also verify follow-up on a 'ready' run transitions via tick with reason='follow_up'.
        repo_r, wt_r, base_r = self.make_branch_wt("fur")
        info_r = wt_r.stat()
        self.mk(
            "r-ready-fu", "ready", task_type="implement", host="stub", pool="stub", model="m1", session_id="sess-ready-1",
            worktree=str(wt_r), branch="autopilot/fur",
            start_args={
                "cwd": str(wt_r), "directory_id": [info_r.st_dev, info_r.st_ino],
                "prompt_file": str(prompt), "task_type": "implement",
                "autopilot": {"base": base_r},
            },
        )
        code_r, out_r = self.cli("run", "send", "r-ready-fu", "--text", "polish error message")
        self.assertEqual(code_r, 0, out_r)
        self.assertEqual(out_r["data"]["mode"], "follow_up")
        self.launched.clear()
        tick_r = self.tick()
        self.assertEqual(tick_r["started"][0]["run_id"], "r-ready-fu")
        self.assertEqual(tick_r["started"][0]["reason"], "follow_up")

        # Live or unverifiable process on a done/ready run refuses follow-up.
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        self.store().set_fields("r-done-fu", status="done", pid=proc.pid, pid_started_at="T1")
        with mock.patch.object(liveness, "process_started_at", return_value=None):
            with self.assertRaisesRegex(autopilot.AutopilotError, "live or unverifiable"):
                autopilot.send(self.sr, "r-done-fu", "nope")


class DagCheckpointsAndObservedGitTests(_CliBase):
    def test_dag_t1_to_t2_and_dep_blocked(self):
        repo1, wt1, _b1 = self.make_branch_wt("dag1")
        repo2, wt2, _b2 = self.make_branch_wt("dag2")
        p1 = self.tmp / "p1.md"
        p2 = self.tmp / "p2.md"
        p1.write_text("task 1", encoding="utf-8")
        p2.write_text("task 2", encoding="utf-8")

        c1, o1 = self.cli("run", "create", "--cwd", str(wt1), "--prompt-file", str(p1), "--task-type", "implement")
        self.assertEqual(c1, 0, o1)
        t1_id = o1["data"]["run"]["run_id"]

        c2, o2 = self.cli(
            "run", "start", "--cwd", str(wt2), "--prompt-file", str(p2),
            "--task-type", "implement", "--deps", t1_id, "--parent-run", t1_id,
        )
        self.assertEqual(c2, 0, o2)
        self.assertEqual(o2["data"]["queue_reason"], "deps_pending")
        t2_id = o2["data"]["run"]["run_id"]
        self.assertEqual(o2["data"]["run"]["deps"], [t1_id])
        self.assertEqual(o2["data"]["run"]["parent_run_id"], t1_id)

        store = self.store()
        self.assertEqual([r["run_id"] for r in store.ready_runs()], [t1_id])
        self.assertFalse(store.deps_satisfied(t2_id))
        self.assertEqual([r["run_id"] for r in store.dag_children(t1_id)], [t2_id])

        # Tick 1 launches T1 only; T2 waits on T1.
        self.config(enabled=True, slots={"background": 2})
        tick1 = self.tick()
        self.assertEqual([s["run_id"] for s in tick1["started"]], [t1_id])
        self.assertTrue(any(s.get("run_id") == t2_id and s.get("reason") == "deps_pending" for s in tick1["skipped"]))
        self.assertEqual(self.row(t2_id)["status"], "queued")

        # If T1 fails/goes manual, T2 becomes dep_blocked and never launches.
        self.store().transition(t1_id, ["running"], "manual", error_code="runner")
        tick2 = self.tick()
        self.assertEqual(tick2["started"], [])
        self.assertEqual(self.row(t2_id)["status"], "queued")
        self.assertEqual(self.row(t2_id)["error_code"], "dep_blocked")
        self.assertTrue(any(s.get("run_id") == t2_id and s.get("reason") == "dep_blocked" for s in tick2["skipped"]))
        self.assertEqual([r["run_id"] for r in store.blocked_dep_runs()], [t2_id])

        # Once T1 settles cleanly (`done` / `ready`), T2 unblocks and launches!
        self.store().transition(t1_id, ["manual"], "done")
        self.assertTrue(store.deps_satisfied(t2_id))
        self.launched.clear()
        tick3 = self.tick()
        self.assertEqual([s["run_id"] for s in tick3["started"]], [t2_id])
        self.assertEqual(self.row(t2_id)["status"], "running")

    def test_checkpoint_phases_and_observed_git_handoff(self):
        repo, wt, base = self.make_branch_wt("obs1")
        # 1. No commit ahead -> verified=False even if .loome-result.json says done.
        (wt / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "done", "summary": "claimed done without commit"}), encoding="utf-8"
        )
        obs0 = run_outcome.verify_observed_handoff(wt, base)
        self.assertEqual((obs0["commits_ahead"], obs0["dirty_files"], obs0["verified"]), (0, [], False))

        # 2. Dirty file present -> verified=False.
        (wt / "feature.py").write_text("x = 1\n", encoding="utf-8")
        obs_dirty = run_outcome.verify_observed_handoff(wt, base)
        self.assertEqual((obs_dirty["commits_ahead"], obs_dirty["dirty_files"], obs_dirty["verified"]),
                         (0, ["feature.py"], False))

        # 3. Committed cleanly -> verified=True, commits_ahead=1.
        _git(wt, "add", "feature.py")
        _git(wt, "commit", "-m", "implement feature")
        obs1 = run_outcome.verify_observed_handoff(wt, base)
        self.assertEqual((obs1["commits_ahead"], obs1["dirty_files"], obs1["verified"]), (1, [], True))

        # End-to-end phase checkpoints across start_run + autopilot._finished.
        repo_s, wt_s, _base_s = self.make_branch_wt("obs_start")
        prompt = self.tmp / "task.md"
        prompt.write_text("add feature", encoding="utf-8")

        class _PhaseRunner:
            assigns_session_id = True

            def build_argv(self, req):
                return ["stub"]

            def parse_output(self, out_txt, rc):
                return RunnerResult(status="done", session_id="s-obs", text="ok")

        def exec_and_commit(runner, req, on_pid):
            (wt_s / "added.py").write_text("a = 1\n", encoding="utf-8")
            _git(wt_s, "add", "added.py")
            _git(wt_s, "commit", "-m", "agent commit")
            return RunnerResult(status="done", session_id="s-obs", text="ok")

        with mock.patch("quota_runs.discover_runners", return_value={"stub": _PhaseRunner()}), \
             mock.patch("quota_runs._execute", side_effect=exec_and_commit):
            res = quota_runs.start_run(
                self.sr, self.sched_cfg, task_type="implement", cwd=str(wt_s),
                prompt_file=str(prompt), pool="stub", now=NOW,
            )
        self.assertEqual(res["run"]["status"], "ready")
        self.assertEqual(res["run"]["phase"], "verify")
        self.assertTrue(res["run"]["observed_git"]["verified"])
        self.assertEqual(res["run"]["observed_git"]["commits_ahead"], 1)

        # Now run autopilot._finished on an item run to verify verify -> review -> settled checkpoints.
        repo2, wt2, base2 = self.make_branch_wt("obs2")
        (wt2 / "work.py").write_text("y = 2\n", encoding="utf-8")
        _git(wt2, "add", "work.py")
        _git(wt2, "commit", "-m", "real work")
        (wt2 / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "done", "summary": "done with commit"}), encoding="utf-8"
        )
        self.mk(
            "r-item", "ready", worktree=str(wt2), branch="autopilot/obs2",
            start_args={
                "cwd": str(wt2),
                "autopilot": {
                    "item": {"id": "IN-1", "title": "t"},
                    "repo": str(repo2), "clone": str(wt2), "base": base2, "phase": "execute",
                },
            },
        )
        out = self.tick()
        self.assertEqual(out["errors"], [])
        row = self.row("r-item")
        ap = row["start_args"]["autopilot"]
        self.assertEqual(ap["phase"], "settled")
        self.assertTrue(ap["observed_git"]["verified"])
        self.assertEqual(ap["observed_git"]["commits_ahead"], 1)

        # Claiming 'done' in .loome-result.json with 0 commits ahead fails observed git verification.
        repo3, wt3, base3 = self.make_branch_wt("obs3")
        (wt3 / run_outcome.RESULT_FILE).write_text(
            json.dumps({"outcome": "done", "summary": "fake done"}), encoding="utf-8"
        )
        self.mk(
            "r-fake-done", "ready", worktree=str(wt3), branch="autopilot/obs3",
            start_args={
                "cwd": str(wt3),
                "autopilot": {
                    "item": {"id": "IN-2", "title": "t2"},
                    "repo": str(repo3), "clone": str(wt3), "base": base3, "phase": "execute",
                },
            },
        )
        out3 = self.tick()
        self.assertEqual(out3["errors"], [])
        row3 = self.row("r-fake-done")
        self.assertEqual(row3["status"], "manual")
        self.assertEqual(row3["error_code"], "no_commits")
        self.assertFalse(row3["start_args"]["autopilot"]["observed_git"]["verified"])
        self.assertEqual(row3["start_args"]["autopilot"]["observed_git"]["commits_ahead"], 0)

    def test_v2_db_backward_compatibility_and_cycle_validation(self):
        store = self.store()
        store.create_run("legacy-1", kind="background", status="queued", start_args={"cwd": str(self.tmp)})
        self.assertTrue(store.deps_satisfied("legacy-1"))
        self.assertEqual([r["run_id"] for r in store.ready_runs()], ["legacy-1"])
        with self.assertRaises(ValueError):
            store.validate_deps("legacy-1", ["legacy-1"])
        with self.assertRaises(ValueError):
            store.validate_deps("legacy-1", ["does-not-exist"])
        # Multi-hop cycle: A -> B -> A.
        store.create_run("dag-a", kind="background", status="queued", start_args={"cwd": str(self.tmp)})
        store.create_run("dag-b", kind="background", status="queued",
                         start_args={"cwd": str(self.tmp), "deps": ["dag-a"]})
        with self.assertRaisesRegex(ValueError, "cycle"):
            store.validate_deps("dag-a", ["dag-b"])


class ReviewRegressionTests(_CliBase):
    """[B-RV] Targeted regression tests for review findings 1-6."""

    def test_brv1_keyed_wake_compare_and_delete_non_starvation_and_error_safety(self):
        # 1. Compare-and-delete protects concurrent drop_run updates.
        wake.drop_run(self.sr, "r-cas", token="tok-1", source="run_send")
        snap = wake.pending_runs(self.sr)[0]
        wake.drop_run(self.sr, "r-cas", token="tok-2", source="hitl_answer")
        self.assertIsNone(
            wake.consume_run(
                self.sr, "r-cas",
                expected_updated_at=snap["updated_at"],
                expected_tokens=snap["tokens"],
            )
        )
        cur = wake.pending_runs(self.sr)[0]
        self.assertEqual(cur["tokens"], ["tok-1", "tok-2"])
        self.assertIsNotNone(
            wake.consume_run(
                self.sr, "r-cas",
                expected_updated_at=cur["updated_at"],
                expected_tokens=cur["tokens"],
            )
        )
        self.assertEqual(wake.pending_runs(self.sr), [])

        # 2. Error safety: if _messages fails, keyed wakes are not consumed.
        repo1, wt1, _ = self.make_branch_wt("err1")
        self.mk("r-err", "ready", task_type="implement", host="stub", session_id="s1",
                worktree=str(wt1), branch="autopilot/err1",
                start_args={"cwd": str(wt1), "task_type": "implement", "prompt_file": "p"})
        autopilot.send(self.sr, "r-err", "hello")
        with mock.patch.object(autopilot, "_messages", side_effect=RuntimeError("boom")):
            out_err = self.tick()
        self.assertTrue(any(e["phase"] == "messages" for e in out_err["errors"]))
        self.assertEqual([e["run_id"] for e in wake.pending_runs(self.sr)], ["r-err"])

        # 3. Non-starvation: an unkeyed wake alongside a keyed wake triggers full scan so legacy
        #    unkeyed runs are never starved.
        repo2, wt2, _ = self.make_branch_wt("unkeyed2")
        self.mk("r-unkeyed", "waiting", wait_reason="human", task_type="implement", host="stub",
                session_id="s2", worktree=str(wt2), branch="autopilot/unkeyed2",
                start_args={"cwd": str(wt2), "task_type": "implement", "prompt_file": "p"})
        item = _open_legacy_hitl(self.sr, hitl_type="clarification", title="Legacy?", choices=["go"],
                              origin={"kind": "run", "mode": "question", "run_id": "r-unkeyed"})
        hitl.close_item(self.sr, item["id"], reason="answered", answer="go", by="owner")
        wake.drop(self.sr, "legacy-external-wake")  # non-keyed wake file
        out_both = self.tick()
        self.assertEqual(out_both["answered"], [{"run_id": "r-unkeyed", "items": [item["id"]]}])
        self.assertEqual(wake.pending_runs(self.sr), [])

        # 4. Deferred when _head_code holds message; not consumed prematurely.
        repo3, wt3, _ = self.make_branch_wt("defer3")
        self.mk("r-defer", "ready", task_type="implement", host="stub", session_id="s3",
                worktree=str(wt3), branch="autopilot/defer3",
                start_args={"cwd": str(wt3), "task_type": "implement", "prompt_file": "p"})
        autopilot.send(self.sr, "r-defer", "pending msg")
        _git(wt3, "checkout", "-q", "-b", "wrong-branch")
        out_def = self.tick()
        self.assertEqual(out_def["held_messages"], [{"run_id": "r-defer", "code": "head_moved"}])
        pending_def = wake.pending_runs(self.sr)
        self.assertEqual([e["run_id"] for e in pending_def], ["r-defer"])
        self.assertTrue(pending_def[0]["deferred"])

    def test_brv2_verify_observed_handoff_neutralizes_fsmonitor_and_guards_base_sha(self):
        repo, wt, base = self.make_branch_wt("sec1")
        marker = self.tmp / "fsmonitor-ran"
        evil = self.tmp / "evil-fsmonitor.sh"
        evil.write_text(f"#!/bin/sh\ntouch {str(marker)!r}\nexit 1\n", encoding="utf-8")
        os.chmod(evil, 0o755)
        (wt / "clean.py").write_text("x = 1\n", encoding="utf-8")
        _git(wt, "add", "clean.py")
        _git(wt, "commit", "-m", "commit clean")
        _git(wt, "config", "core.fsmonitor", str(evil))

        obs = run_outcome.verify_observed_handoff(wt, base)
        self.assertFalse(marker.exists(), "core.fsmonitor must never execute")
        self.assertTrue(obs["verified"])
        self.assertEqual(obs["commits_ahead"], 1)

        for bad_sha in ("--all", "-n1", "--exec=evil", "not-hex-sha"):
            bad = run_outcome.verify_observed_handoff(wt, bad_sha)
            self.assertFalse(bad["verified"])
            self.assertEqual(bad["error"], "bad_base_sha")

    def test_brv3_and_brv4_atomic_custody_and_release_fail_closed_on_git_error(self):
        repo, wt, base = self.make_branch_wt("fc1")
        # Break git HEAD so verify_observed_handoff fails closed with head_unreadable.
        (wt / ".git").write_text("gitdir: /nonexistent/path/that/fails\n", encoding="utf-8")
        self.mk(
            "r-fc", "done", task_type="implement", host="stub", session_id="s-fc",
            worktree=str(wt), branch="autopilot/fc1",
            start_args={"cwd": str(wt), "autopilot": {"base": base}},
        )
        with self.assertRaises(autopilot.AutopilotError) as ctx:
            autopilot.release(self.sr, "r-fc")
        self.assertEqual(ctx.exception.extra.get("reason"), "head_unreadable")
        # Custody must revert cleanly from 'releasing' back to None.
        self.assertIsNone(self.row("r-fc")["start_args"]["autopilot"].get("custody"))

        # Concurrent releasing state blocks send(), retry(), and duplicate claim_release().
        store = self.store()
        self.mk("r-rel-lock", "ready", task_type="implement", host="stub", session_id="s-rl",
                worktree=str(repo), branch="main",
                start_args={"cwd": str(repo), "task_type": "implement"})
        self.assertTrue(store.claim_release("r-rel-lock", "ready"))
        self.assertFalse(store.claim_release("r-rel-lock", "ready"))
        self.assertFalse(store.mark_ready_follow_up("r-rel-lock"))
        with self.assertRaisesRegex(autopilot.AutopilotError, "releasing"):
            autopilot.send(self.sr, "r-rel-lock", "follow up during release")
        with self.assertRaisesRegex(autopilot.AutopilotError, "releasing"):
            autopilot.release(self.sr, "r-rel-lock")
        self.assertTrue(store.revert_release("r-rel-lock", "ready", None))
        self.assertTrue(store.mark_ready_follow_up("r-rel-lock"))

        # Verify send() on done, retry(), abandon(), and transition(..., exclude_custody=...) all fail
        # while claim_release() holds custody='releasing'.
        self.mk("r-rel-done", "done", task_type="implement", host="stub", session_id="s-rd",
                worktree=str(repo), branch="main",
                start_args={"cwd": str(repo), "task_type": "implement"})
        self.assertTrue(store.claim_release("r-rel-done", "done"))
        self.assertFalse(store.transition("r-rel-done", ["done"], "queued",
                                          exclude_custody=("abandoned", "releasing", "released")))
        with self.assertRaisesRegex(autopilot.AutopilotError, "releasing"):
            autopilot.send(self.sr, "r-rel-done", "follow up while releasing")
        self.assertEqual(self.row("r-rel-done")["status"], "done")

        self.mk("r-rel-man", "manual", task_type="implement", host="stub", session_id="s-rm",
                worktree=str(repo), branch="main", error_code="runner",
                start_args={"cwd": str(repo), "task_type": "implement"})
        self.assertTrue(store.claim_release("r-rel-man", "manual"))
        self.assertFalse(store.transition("r-rel-man", ["manual"], "queued",
                                          exclude_custody=("abandoned", "releasing", "released")))
        self.assertFalse(store.mark_manual("r-rel-man", "manual", exclude_custody=("releasing", "released")))
        with self.assertRaisesRegex(autopilot.AutopilotError, "releasing"):
            autopilot.retry(self.sr, "r-rel-man")
        with self.assertRaisesRegex(autopilot.AutopilotError, "releasing"):
            autopilot.abandon(self.sr, "r-rel-man", reason="late abandon")
        self.assertEqual(self.row("r-rel-man")["status"], "manual")
        self.assertEqual(self.row("r-rel-man")["start_args"]["autopilot"]["custody"], "releasing")

    def test_brv5_execute_sigterm_kills_agent_child_group_and_no_premature_sigkill(self):
        import signal
        import time

        # 1. Verify _execute installs a SIGTERM handler that kills the spawned child group.
        pid_file = self.tmp / "child_pid.txt"
        launcher_script = self.tmp / "run_exec.py"
        launcher_script.write_text(
            f"""import sys, time
from pathlib import Path
sys.path.insert(0, {str(REPO)!r})
sys.path.insert(0, {str(REPO / 'core' / 'delivery-workflow')!r})
import quota_runs
from core.runner.port import RunnerRequest, RunnerResult

class _R:
    def build_argv(self, req):
        return [sys.executable, "-c", "import time; time.sleep(30)"]
    def parse_output(self, out, rc):
        return RunnerResult(status="done")

def on_pid(pid):
    Path({str(pid_file)!r}).write_text(str(pid), encoding="utf-8")

quota_runs._execute(_R(), RunnerRequest(prompt="x", cwd=Path({str(self.tmp)!r}), model="", timeout=30), on_pid)
""",
            encoding="utf-8",
        )
        l_proc = subprocess.Popen([sys.executable, "-B", str(launcher_script)], start_new_session=True)
        self.addCleanup(lambda: (l_proc.kill(), l_proc.wait()) if l_proc.poll() is None else None)
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() or not pid_file.read_text(encoding="utf-8").strip():
            if time.monotonic() > deadline:
                self.fail("launcher did not write child pid")
            time.sleep(0.02)
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        self.assertTrue(liveness.pid_exists(child_pid))

        os.kill(l_proc.pid, signal.SIGTERM)
        rc = l_proc.wait(timeout=5)
        self.assertNotEqual(rc, 0)
        # Child group must be killed and not orphaned.
        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline and liveness.pid_exists(child_pid):
            time.sleep(0.02)
        self.assertFalse(liveness.pid_exists(child_pid), "agent child group was orphaned on launcher SIGTERM")

        # 2. Verify _wait_and_cleanup_launcher does not SIGKILL a launcher while row.get('pid') is absent.
        self.mk("r-nosigkill", "running", pid=None,
                start_args={"autopilot": {"launcher": {"pid": 99999, "started_at": "T1"}}})
        calls: list[tuple[int, int]] = []
        with mock.patch.object(autopilot, "_identity", return_value="ours"), \
             mock.patch.object(autopilot, "_signal", side_effect=lambda p, s: calls.append((p, s)) or True):
            sig_list, kill_list = autopilot._wait_and_cleanup_launcher(self.store(), "r-nosigkill", grace=0.05)
        self.assertEqual(sig_list, [99999])
        self.assertEqual(kill_list, [])
        self.assertEqual(calls, [(99999, signal.SIGTERM)])


class ApplyReviewFixesTests(_CliBase):
    """Regression tests for all 7 apply_review fixes + non-blocking cleanups."""

    def test_ar1_release_dirty_linked_git_worktree(self):
        repo = self.tmp / "real-repo"
        wt = self.tmp / "linked-wt"
        subprocess.run(["git", "init", str(repo)], check=True, stdout=subprocess.DEVNULL)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e", "commit", "--allow-empty", "-m", "init"],
            check=True, stdout=subprocess.DEVNULL,
        )
        (repo / "a.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-m", "a"],
            check=True, stdout=subprocess.DEVNULL,
        )
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-b", "feat-linked", str(wt)], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (wt / "a.txt").write_text("modified in linked wt\n", encoding="utf-8")
        (wt / "untracked.txt").write_text("new file\n", encoding="utf-8")

        self.mk("r-linked", "ready", worktree=str(wt), start_args={"autopilot": {"base": base_sha}})
        res = autopilot.release(self.sr, "r-linked")
        self.assertTrue(res["released"])
        self.assertEqual(res["custody"], "released")
        self.assertEqual(res["save"]["state"], "saved")
        saved_ref = res["save"]["ref"]
        self.assertTrue(saved_ref.startswith(autopilot.SAVED_PREFIX))
        verified = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--verify", saved_ref], text=True).strip()
        self.assertEqual(verified, res["save"]["commit"])

        # Linked worktree with symlinked .git fails closed.
        sym_wt = self.tmp / "linked-sym-wt"
        sym_wt.mkdir()
        (sym_wt / ".git").symlink_to(wt / ".git")
        self.mk("r-linked-sym", "ready", worktree=str(sym_wt), start_args={"autopilot": {"base": base_sha}})
        with self.assertRaises(autopilot.AutopilotError):
            autopilot.release(self.sr, "r-linked-sym")

    def test_ar2_releasing_custody_blocks_tick_phases(self):
        # 1. _messages skips custody='releasing'
        self.mk("r-rel-msg", "manual", start_args={"autopilot": {"custody": "releasing"}})
        autopilot._write_private(autopilot._inbox(self.sr, "r-rel-msg") / "001.msg", "hello")
        out_msg = {"messages": [], "held_messages": []}
        autopilot._messages(self.sr, self.store(), out_msg)
        self.assertEqual(out_msg["messages"], [])
        self.assertEqual(self.row("r-rel-msg")["status"], "manual")

        # 2. _transient_retries skips custody='releasing'
        self.mk("r-rel-trans", "manual", kind="background", error_code="transient_network",
                start_args={"autopilot": {"custody": "releasing"}})
        out_tr = {"requeued": []}
        autopilot._transient_retries(self.sr, self.store(), {"resume": {"max_attempts": 3}}, autopilot._utcnow(), out_tr)
        self.assertEqual(out_tr["requeued"], [])
        self.assertEqual(self.row("r-rel-trans")["status"], "manual")

        # 3. _finished skips custody='releasing'
        self.mk("r-rel-fin", "ready", worktree=str(self.tmp),
                start_args={"autopilot": {"custody": "releasing", "item": {"id": "IT-1", "title": "t"}}})
        out_fin = {"manual": [], "applied": [], "accepted": []}
        autopilot._finished(self.sr, self.store(), autopilot._Items(self.sr, {}, autopilot._utcnow()), out_fin)
        row_fin = self.row("r-rel-fin")
        self.assertEqual(row_fin["status"], "ready")
        self.assertNotIn("processed", row_fin["start_args"]["autopilot"])

        # 4. _cleanup skips custody='releasing'
        wt_inside = self.sr / "autopilot" / "clones" / "r-rel-clean"
        wt_inside.mkdir(parents=True)
        (wt_inside / "keep.txt").write_text("hi", encoding="utf-8")
        item = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="done?",
            choices=[autopilot.SAVE_AND_REMOVE, "keep folder"],
            origin={"kind": "run", "mode": "question", "run_id": "r-rel-clean"},
            gate="H6",
        )
        hitl.close_item(self.sr, item["id"], reason="answered", answer=autopilot.SAVE_AND_REMOVE, by="owner")
        self.mk("r-rel-clean", "manual", worktree=str(wt_inside),
                start_args={"autopilot": {"custody": "releasing", "items": [item["id"]]}})
        out_cl = {"cleaned": [], "warnings": []}
        autopilot._cleanup(self.sr, self.store(), out_cl)
        self.assertEqual(out_cl["cleaned"], [])
        self.assertTrue(wt_inside.exists())

    def test_ar3_unprocessed_ready_item_blocks_downstream_and_clears_dep_blocked(self):
        self.mk("r-up-item", "ready",
                start_args={"autopilot": {"item": {"id": "IT-9", "title": "t"}}})
        self.mk("r-down-item", "queued", start_args={"deps": ["r-up-item"]})
        st1 = self.store().dep_status("r-down-item")
        self.assertFalse(st1["satisfied"])
        self.assertFalse(st1["blocked"])
        self.assertEqual(st1["pending"], [{"run_id": "r-up-item", "status": "ready_unprocessed"}])

        # Once _finished marks processed='ready', downstream is unblocked.
        self.store().set_fields(
            "r-up-item",
            start_args={"autopilot": {"item": {"id": "IT-9", "title": "t"}, "processed": "ready"}},
        )
        st2 = self.store().dep_status("r-down-item")
        self.assertTrue(st2["satisfied"])

        # Stale error_code='dep_blocked' is cleared when upstream returns from manual to running.
        self.mk("r-up-flaky", "manual", error_code="boom")
        self.mk("r-down-flaky", "queued", error_code="dep_blocked", error_detail="dep_blocked",
                start_args={"deps": ["r-up-flaky"], "cwd": str(self.tmp), "prompt_file": "p", "task_type": "implement"})
        self.store().transition("r-up-flaky", ["manual"], "running", pid=os.getpid(),
                                pid_started_at=liveness.process_started_at(os.getpid()))
        self.config(enabled=True, slots={"background": 2})
        tick_res = self.tick()
        self.assertTrue(any(s.get("run_id") == "r-down-flaky" and s.get("reason") == "deps_pending"
                            for s in tick_res["skipped"]))
        self.assertIsNone(self.row("r-down-flaky")["error_code"])

    def test_ar4_cli_run_abandon_and_release_ignore_invalid_scheduling_config(self):
        self.mk("r-cli-ctrl", "manual", error_code="failed_step", worktree=str(self.tmp / "nonexistent-wt"))
        sched_path = self.home / ".loome" / "user" / "scheduling.json"
        sched_path.write_text("{not valid json", encoding="utf-8")

        c_ab, o_ab = self.cli("run", "abandon", "r-cli-ctrl", "--reason", "cli-test")
        self.assertEqual(c_ab, 0, o_ab)
        self.assertTrue(o_ab["data"]["abandoned"])
        self.assertEqual(o_ab["data"]["custody"], "abandoned")
        self.assertEqual(o_ab.get("warnings"), [])

        c_rel, o_rel = self.cli("run", "release", "r-cli-ctrl")
        self.assertEqual(c_rel, 0, o_rel)
        self.assertTrue(o_rel["data"]["released"])
        self.assertEqual(o_rel["data"]["custody"], "released")
        self.assertEqual(o_rel.get("warnings"), [])

    def test_ar5_start_run_with_deps_and_enqueue_false_atomic_insert(self):
        self.mk("r-up-dead", "manual", error_code="failed_step")
        observed_inserts: list[tuple[str, str | None]] = []
        orig_open = RunStore.open_background

        def spy_open(store_self, run_id, **kwargs):
            observed_inserts.append((run_id, kwargs.get("error_code")))
            return orig_open(store_self, run_id, **kwargs)

        prompt_file = self.tmp / "p.txt"
        prompt_file.write_text("hi", encoding="utf-8")
        with mock.patch.object(quota_runs, "discover_runners", return_value={"stub": object()}), \
             mock.patch.object(RunStore, "open_background", spy_open), \
             mock.patch.object(RunStore, "set_fields", side_effect=AssertionError("must not unguarded set_fields")):
            res = quota_runs.start_run(
                self.sr, self.sched_cfg,
                task_type="implement", cwd=str(self.tmp), prompt_file=str(prompt_file),
                deps=["r-up-dead"], enqueue=False,
            )
        child_id = res["run"]["run_id"]
        self.assertTrue(res["queued"])
        self.assertEqual(res["queue_reason"], "dep_blocked")
        self.assertEqual(observed_inserts, [(child_id, "dep_blocked")])
        self.assertEqual(self.row(child_id)["error_code"], "dep_blocked")

    def test_ar6_verify_observed_handoff_no_filter_exec_and_symlink_reject(self):
        repo = self.tmp / "evil-repo"
        marker = self.tmp / "filter-ran.marker"
        subprocess.run(["git", "init", str(repo)], check=True, stdout=subprocess.DEVNULL)
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-m", "init"],
            check=True, stdout=subprocess.DEVNULL,
        )
        base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        (repo / ".gitattributes").write_text("* filter=evil\n", encoding="utf-8")
        with (repo / ".git" / "config").open("a", encoding="utf-8") as fh:
            fh.write(f'\n[filter "evil"]\n\tclean = touch "{marker}" && cat\n\tsmudge = cat\n')
        (repo / "a.txt").write_text("two\n", encoding="utf-8")

        obs = run_outcome.verify_observed_handoff(repo, base_sha)
        self.assertFalse(marker.exists(), "repo-local clean filter executed during verify_observed_handoff")
        self.assertIsNone(obs.get("error"))
        self.assertIn("a.txt", obs["dirty_files"])
        self.assertIn(".gitattributes", obs["dirty_files"])

        sym_wt = self.tmp / "sym-wt"
        sym_wt.mkdir()
        (sym_wt / ".git").symlink_to(repo / ".git")
        obs_sym = run_outcome.verify_observed_handoff(sym_wt, base_sha)
        self.assertEqual(obs_sym.get("error"), "git_symlink")

    def test_ar7_wake_same_second_aba_seq_and_readonly_defer_check(self):
        with mock.patch.object(wake, "_now_iso", return_value="2026-12-23T06:00:00Z"):
            wake.drop_run(self.sr, "r-aba", token="tok-1")
            snap = wake.pending_runs(self.sr)
            self.assertEqual(len(snap), 1)
            entry = snap[0]
            self.assertEqual(entry["seq"], 1)
            # Same-second concurrent drop with token=None bumps seq without changing updated_at.
            wake.drop_run(self.sr, "r-aba", token=None)
            ok = wake.consume_run(
                self.sr, "r-aba",
                expected_updated_at=entry["updated_at"],
                expected_tokens=entry["tokens"],
                expected_seq=entry["seq"],
            )
            self.assertFalse(ok)
            still = wake.pending_runs(self.sr)
            self.assertEqual(len(still), 1)
            self.assertEqual(still[0]["seq"], 2)

        # _should_defer_wake must not write answer-*.msg into inbox.
        item = _open_legacy_hitl(
            self.sr, hitl_type="permission_admin", title="fix?",
            choices=[run_outcome.ANSWER_AND_CONTINUE, "keep folder"],
            origin={"kind": "run", "mode": "question", "run_id": "r-readonly-defer"},
            gate="H6",
        )
        hitl.close_item(self.sr, item["id"], reason="answered",
                        answer=run_outcome.ANSWER_AND_CONTINUE, by="owner")
        self.mk("r-readonly-defer", "manual", start_args={"autopilot": {"items": [item["id"]]}})
        self.assertTrue(autopilot._should_defer_wake(self.sr, self.row("r-readonly-defer")))
        self.assertFalse(autopilot._inbox(self.sr, "r-readonly-defer").exists())


if __name__ == "__main__":
    unittest.main()
