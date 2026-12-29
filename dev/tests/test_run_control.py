"""Run control for agent hosts: `run send|stop|retry`, `autopilot tick --intake`, `hitl flush`.

Ids [RUNCTL.ACn] name the checks. Fake HOME and state root, a recording launcher (no agent is
started) and a throwaway `sleep` process for stop; no real claude is run.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
from dev.tests.test_autopilot_tick import DELIVERY, Base  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import liveness, wake  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402
import quota_runs  # noqa: E402

STARTED = {"cwd": "/x", "prompt_file": "p", "task_type": "implement"}



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class Cli(Base):
    def cli(self, *args):
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)}
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], capture_output=True, text=True,
                              env=env, cwd=str(self.tmp))
        self.assertTrue(proc.stdout, proc.stderr[-1500:])
        return proc.returncode, json.loads(proc.stdout)

    def started_row(self, run_id, status, **fields):
        """A started background row on a real worktree, so the resume's HEAD check passes."""
        wt = self.make_worktree(self.make_repo(name=f"repo-{run_id}"), branch=f"autopilot/{run_id}")
        fields.setdefault("start_args", dict(STARTED))
        self.mk(run_id, status, host="h", session_id="s1", worktree=str(wt), branch=f"autopilot/{run_id}", **fields)


class ScheduledControlTests(Cli):
    """[IT-5c37d79f] Real control CLI, synthetic rows, local outlet and no agent process."""

    def setUp(self):
        super().setUp()
        self.config(enabled=True, outlets=["local"], slots={"background": 0})
        self.project = self.make_repo("project", remote=False)
        # Keep admission closed in the real CLI. Base.tick uses its recording launcher and fake reader.
        reader = self.tmp / "reader.py"
        reader.write_text("def read(): return {'pressure': 'critical'}\ndef boot_time(): return 'boot-1'\n")
        env = mock.patch.dict(os.environ, {
            "LOOME_ADMISSION_READER": str(reader),
            "LOOME_DATA_DB": str(self.tmp / "fixture.db"),
            "LOOME_DATA_CLI": str(REPO / "core" / "store" / "loome_data.py"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.result("data", "init")

    def timer(self, rid, status="manual", session=None, report="Which local fixture should I use?"):
        prompt = self.tmp / f"{rid}.txt"
        prompt.write_text("Summarize the local fixture.")
        info = self.project.stat()
        sa = {"cwd": str(self.project), "directory_id": [info.st_dev, info.st_ino],
              "prompt_file": str(prompt), "task_type": "chore",
              "last_result": {"text": report, "error": None}}
        self.store().open_background(rid, "chore", status=status, host="stub", branch="main",
                                     worktree=str(self.project), start_args=sa, scheduled=True)
        if status == "manual":
            self.store().set_fields(rid, error_code="runner")
        if session:
            self.store().record_session(rid, session_id=session)

    def result(self, *args):
        code, out = self.cli(*args)
        self.assertEqual(code, 0, out)
        return out["data"]

    def questions(self):
        tick = self.result("autopilot", "tick")
        self.assertFalse(tick["admission"]["admit"])
        self.assertEqual(tick["errors"], [])
        self.assertEqual(tick["started"], [])
        return {i["origin"]["run_id"]: self.result("hitl", "show", i["id"])
                for i in self.open_items("H6")}

    def test_timer_status_stop_send_retry(self):
        """[IT-5c37d79f] A stopped timer uses its own slot and carries a follow-up into retry."""
        self.timer("sample", "running", session="stub-session", report="")
        status = self.result("autopilot", "status")
        self.assertEqual(status["slots"]["scheduled"], {"used": 1, "limit": 1})
        self.assertEqual(status["slots"]["background"]["used"], 0)
        self.assertEqual(status["runs"]["running"][0]["kind"], "scheduled")
        stop = self.result("run", "stop", "sample")
        self.assertTrue(stop["stopped"])
        self.assertEqual(stop["signalled"], [])
        self.assertFalse(self.result("run", "stop", "sample")["stopped"])
        self.assertEqual(self.questions(), {})
        self.assertEqual(self.result("run", "list")["runs"][0]["status"], "manual")
        note = "Include the local summary."
        for duplicate in (False, True):
            self.assertEqual(self.result("run", "send", "sample", "--text", note)["duplicate"], duplicate)
        retry = self.result("run", "retry", "sample")
        self.assertEqual((retry["status"], retry["resume"]), ("queued", True))
        self.tick()
        self.assertEqual(len(self.launched), 1)
        args, name = self.launched[0]
        self.assertEqual((name, args[:2]), ("sample", ["run", "resume"]))
        self.assertEqual(Path(args[args.index("--prompt-file") + 1]).read_text().count(note), 1)

    def test_timer_h6_offers_only_supported_actions(self):
        """[IT-5c37d79f] Only a resumable question offers a reply. The project never offers deletion."""
        self.timer("fresh")
        self.timer("reply", session="stub-session")
        self.timer("empty", session="stub-empty", report="")
        questions = self.questions()
        self.assertEqual(set(questions), {"fresh", "reply"})
        self.assertTrue(any((r.get("binding") or {}).get("run_id") == "empty"
                            for r in hitl.list_ops_recovery(self.sr, status="open")))
        for rid, item in questions.items():
            expected = ["answer and continue", "keep folder"] if rid == "reply" else ["keep folder"]
            self.assertEqual(item["choices"], expected)
            self.assertNotIn("save and remove", item["body"])
            self.assertIn("It stays in place", item["body"])
            self.assertLessEqual(set(item["sent"]), {"local"})
        self.assertEqual(questions["fresh"]["recommended"], "keep folder")
        rows = {r["run_id"]: r for r in self.result("run", "list")["runs"]}
        self.assertIn("local fixture", rows["fresh"]["last_result"]["text"])
        self.result("hitl", "answer", questions["reply"]["id"], "answer and continue",
                    "--text", "Use the sample fixture.", "--by", "test")
        self.tick()
        self.assertEqual(len(self.launched), 1)
        args, name = self.launched[0]
        self.assertEqual((name, args[:2]), ("reply", ["run", "resume"]))
        self.assertIn("Use the sample fixture.", Path(args[args.index("--prompt-file") + 1]).read_text())
        self.assertFalse(self.result("run", "retry", "fresh")["resume"])
        self.assertTrue((self.project / "a.txt").exists())

    def test_timer_retry_rechecks_directory_before_launch(self):
        """[IT-5c37d79f] A directory swapped after retry is queued must never receive the session."""
        self.timer("retry", session="stub-session")
        self.assertTrue(self.result("run", "retry", "retry")["resume"])
        self.project.rename(self.tmp / "original")
        self.make_repo("project", remote=False)
        self.tick()
        self.assertEqual(self.launched, [])
        self.assertEqual(self.row("retry")["status"], "manual")
        self.assertEqual(self.row("retry")["error_code"], "head_unreadable")
        self.assertEqual(self.open_items("H6")[0]["choices"], ["keep folder"])

    def test_timer_replaced_directory_refuses_queued_reply(self):
        """[IT-5c37d79f] A replacement on the same branch invalidates even an already offered reply."""
        self.timer("moved", session="stub-session")
        item = self.questions()["moved"]
        self.assertIn("answer and continue", item["choices"])
        self.project.rename(self.tmp / "original")
        self.make_repo("project", remote=False)
        for args in (("run", "send", "moved", "--text", "continue"),
                     ("hitl", "answer", item["id"], "answer and continue", "--text", "fixture", "--by", "test")):
            code, out = self.cli(*args)
            self.assertNotEqual(code, 0, args)
            self.assertIn("head_unreadable", out["error"]["message"])
        self.assertEqual(self.result("hitl", "show", item["id"])["status"], "open")
        self.assertEqual(self.row("moved")["status"], "manual")
        self.assertFalse(list(autopilot._inbox(self.sr, "moved").glob("*.msg")))


class SendTests(Cli):
    def test_runctl_ac1_send_waits_for_a_stopped_run_then_resumes_with_the_text(self):
        """[RUNCTL.AC1] a message to a running run is queued; once it stops the tick resumes it with the text."""
        self.started_row("r1", "running", pid=os.getpid())
        code, out = self.cli("run", "send", "r1", "--text", "also handle the empty case")
        self.assertEqual((code, out["ok"], out["data"]["queued"]), (0, True, True))
        self.assertEqual(self.store().get_run("r1")["status"], "running")
        self.assertTrue((wake.wake_dir(self.sr) / "send-r1").is_file())
        self.tick()
        self.assertEqual(self.launched, [])  # still running: never injected into a live process
        self.store().transition("r1", ["running"], "ready", pid=None)
        self.tick()
        args, _ = self.launched[0]
        self.assertEqual(args[:2], ["run", "resume"])
        self.assertEqual(Path(args[args.index("--prompt-file") + 1]).read_text(), "also handle the empty case")
        self.assertEqual(self.row("r1")["status"], "running")
        self.assertEqual(len(list(autopilot._inbox(self.sr, "r1").glob("*.msg"))), 1)  # until the agent starts
        self.store().set_fields("r1", pid=os.getppid())  # the launcher recorded the agent's process
        self.tick()
        self.assertEqual(list(autopilot._inbox(self.sr, "r1").glob("*.msg")), [])

    def test_runctl_ac1_every_stopped_status_takes_a_message(self):
        """[RUNCTL.AC1] waiting (human), interrupted and manual runs are resumed with the message."""
        self.started_row("w", "waiting", wait_reason="input")
        self.started_row("m", "manual", error_code="x")
        self.started_row("i", "interrupted")
        for rid in ("w", "m", "i"):
            autopilot.send(self.sr, rid, f"hello {rid}")
        self.config(enabled=True, slots={"background": 3})
        out = self.tick()
        self.assertEqual(sorted(m["run_id"] for m in out["messages"]), ["m", "w"])
        self.assertEqual([r["run_id"] for r in out["requeued"]], ["i"])  # interrupted: through the crash resume
        self.assertEqual(sorted(n for _a, n in self.launched), ["i", "m", "w"])

    def test_runctl_ac1_quota_waits_keep_their_message(self):
        """[RUNCTL.AC1] a quota-waiting run is quota_runs' and is not resumed by a message."""
        self.started_row("q", "waiting", wait_reason="quota")
        autopilot.send(self.sr, "q", "hi")
        self.tick()
        self.assertEqual([a[:2] for a, _n in self.launched if a[1] == "resume"], [])
        self.assertEqual(self.row("q")["status"], "waiting")
        self.assertTrue(list(autopilot._inbox(self.sr, "q").glob("*.msg")))

    def test_runctl_ac1_identical_text_is_queued_once_and_messages_join(self):
        """[RUNCTL.AC1] the same text twice before delivery is one message; different ones go together."""
        self.started_row("r1", "manual", error_code="x")
        first = autopilot.send(self.sr, "r1", "same")
        again = autopilot.send(self.sr, "r1", "same")
        autopilot.send(self.sr, "r1", "other")
        self.assertEqual((first["duplicate"], again["duplicate"]), (False, True))
        self.tick()
        args, _ = self.launched[0]
        self.assertEqual(sorted(Path(args[args.index("--prompt-file") + 1]).read_text().split("\n\n")),
                         ["other", "same"])

    def test_runctl_ac1_interrupted_run_gets_the_preamble_and_the_crash_cap(self):
        """[RUNCTL.AC1] an interrupted run takes the message through the crash resume: preamble and attempt cap apply."""
        self.started_row("i", "interrupted")
        autopilot.send(self.sr, "i", "and also this")
        self.tick()
        text = Path(self.launched[0][0][self.launched[0][0].index("--prompt-file") + 1]).read_text()
        self.assertTrue(text.startswith(autopilot.RESUME_PREAMBLE))
        self.assertTrue(text.endswith("and also this"))
        sa = {"autopilot": {"crash_attempts": 3}}
        self.started_row("c", "interrupted", start_args={**STARTED, **sa})
        autopilot.send(self.sr, "c", "again")
        self.tick()
        self.assertEqual(self.row("c")["status"], "manual")
        self.assertEqual(self.row("c")["error_code"], "resume_attempts")

    def test_runctl_ac1_a_message_is_not_lost_when_the_launch_fails(self):
        """[RUNCTL.AC1] a spawn failure keeps the files and holds them; the next ticks do not loop; retry delivers."""
        self.started_row("r1", "manual", error_code="x")
        autopilot.send(self.sr, "r1", "keep me")

        def boom(args, name):
            raise OSError("nope")

        self.tick(launcher=boom)
        self.assertEqual(self.row("r1")["status"], "manual")
        self.tick()
        self.assertEqual(self.launched, [])
        self.assertTrue(self.row("r1")["start_args"]["autopilot"].get("hold_messages"))
        self.assertEqual(len(list(autopilot._inbox(self.sr, "r1").glob("*.msg"))), 1)
        self.assertIn("held", autopilot.send(self.sr, "r1", "second")["note"])
        autopilot.retry(self.sr, "r1")
        self.tick()
        text = Path(self.launched[0][0][self.launched[0][0].index("--prompt-file") + 1]).read_text()
        self.assertIn("keep me", text)
        self.assertIn("second", text)

    def test_runctl_ac1_a_missing_or_moved_worktree_keeps_the_message_and_the_run(self):
        """[RUNCTL.AC1] a ready run whose clone is gone refuses send; a HEAD that moved holds a queued message."""
        self.started_row("r1", "ready")
        autopilot.send(self.sr, "r1", "fine")
        wt = Path(self.row("r1")["worktree"])
        subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "other"], check=True, capture_output=True)
        out = self.tick()
        self.assertEqual(out["held_messages"], [{"run_id": "r1", "code": "head_moved"}])
        self.assertEqual(self.row("r1")["status"], "ready")
        self.assertEqual(self.launched, [])
        self.started_row("g", "ready")
        import shutil
        shutil.rmtree(self.row("g")["worktree"])
        with self.assertRaises(autopilot.AutopilotError):
            autopilot.send(self.sr, "g", "x")

    def test_runctl_ac1_a_run_waiting_on_a_person_refuses_a_message(self):
        """[RUNCTL.AC1] a human wait is answered with `hitl answer`, not resumed by free text."""
        self.started_row("h", "waiting", wait_reason="human")
        with self.assertRaisesRegex(autopilot.AutopilotError, "hitl answer"):
            autopilot.send(self.sr, "h", "x")

    def test_runctl_ac1_messages_of_a_finished_run_are_pruned(self):
        """[RUNCTL.AC1] a message queued for a run that then ended done is dropped by the tick and reported."""
        self.started_row("r1", "running")
        autopilot.send(self.sr, "r1", "too late")
        self.store().transition("r1", ["running"], "done")
        out = self.tick()
        self.assertEqual(out["dropped_messages"], [{"run_id": "r1", "reason": "done"}])
        self.assertEqual(list(autopilot._inbox(self.sr, "r1").glob("*.msg")), [])

    def test_runctl_ac1_inbox_paths_do_not_collide(self):
        """[RUNCTL.AC1] run ids that differ only in characters a name would flatten get separate inboxes."""
        self.assertNotEqual(autopilot._inbox(self.sr, "a/b"), autopilot._inbox(self.sr, "a_b"))

    def test_runctl_ac1_finished_unknown_and_chat_runs_refuse(self):
        """[RUNCTL.AC1] done, failed, unknown and chat runs refuse with a clear error."""
        self.mk("d", "done")
        self.mk("f", "failed")
        self.mk("c", "waiting", kind="chat")
        for rid, word in (("d", "finished"), ("f", "finished"), ("nope", "no run"), ("c", "background")):
            code, out = self.cli("run", "send", rid, "--text", "x")
            self.assertEqual((code != 0, out["ok"]), (True, False), rid)
            self.assertIn(word, out["error"]["message"])
        code, out = self.cli("run", "send", "d", "--text", "  ")
        self.assertFalse(out["ok"])


class RetryTests(Cli):
    def test_runctl_ac3_retry_requeues_and_the_tick_resumes(self):
        """[RUNCTL.AC3] a manual run with a session is queued with a resume and the tick resumes it."""
        self.started_row("r1", "manual", error_code="spawn_failed", error_detail="x")
        code, out = self.cli("run", "retry", "r1")
        self.assertEqual((code, out["data"]["status"], out["data"]["resume"]), (0, "queued", True))
        row = self.row("r1")
        self.assertEqual((row["status"], row["error_code"]), ("queued", None))
        self.tick()
        self.assertEqual(self.launched[0][0][:2], ["run", "resume"])

    def test_runctl_ac3_crash_budget_returns_after_the_resume_cap(self):
        """[RUNCTL.AC3] retry of a run the crash cap stopped resets crash_attempts so it can run again."""
        self.started_row("r1", "manual", error_code="resume_attempts")
        sa = self.row("r1")["start_args"]
        sa["autopilot"] = {"crash_attempts": 3}
        self.store().set_fields("r1", start_args=sa)
        autopilot.retry(self.sr, "r1")
        self.assertEqual(self.row("r1")["start_args"]["autopilot"]["crash_attempts"], 0)

    def test_runctl_ac3_never_started_run_starts_again_not_resumes(self):
        """[RUNCTL.AC3] a manual run that never had a session is queued for a fresh start."""
        self.mk("r1", "manual", error_code="spawn_failed", start_args=dict(STARTED))
        out = autopilot.retry(self.sr, "r1")
        self.assertFalse(out["resume"])
        self.tick()
        self.assertEqual(self.launched[0][0][:2], ["run", "start"])

    def test_runctl_ac3_launch_failure_without_a_session_starts_again(self):
        """[RUNCTL.AC3] a run whose host was picked but whose agent exited before any session
        (e.g. agy exit 2 on a bad argv) has nothing to resume, so retry starts it fresh."""
        self.mk("r1", "manual", error_code="exit_2", host="antigravity", start_args=dict(STARTED))
        out = autopilot.retry(self.sr, "r1")
        self.assertFalse(out["resume"])
        self.tick()
        self.assertEqual(self.launched[0][0][:2], ["run", "start"])

    def test_runctl_ac3_a_live_process_refuses_retry(self):
        """[RUNCTL.AC3] retry never starts a second writer on a session whose process is alive."""
        self.started_row("r1", "manual", error_code="stopped", pid=os.getpid())
        with self.assertRaisesRegex(autopilot.AutopilotError, "live process"):
            autopilot.retry(self.sr, "r1")
        self.assertEqual(self.row("r1")["status"], "manual")

    def test_runctl_ac3_other_statuses_refuse(self):
        """[RUNCTL.AC3] only failed, manual and interrupted runs are retried."""
        for status in ("running", "ready", "waiting", "queued", "done"):
            self.mk(f"x-{status}", status)
            with self.assertRaises(autopilot.AutopilotError):
                autopilot.retry(self.sr, f"x-{status}")

    def test_runctl_ac3_retry_refreshes_updated_repos_and_branch_when_clean_or_gone(self):
        """[RUNCTL.AC3] when intake repos/branch changed and old worktree is clean or gone, retry re-prepares."""
        old_repo = self.make_repo("old-repo", remote=True)
        new_repo = self.make_repo("new-repo", remote=True)
        subprocess.run(["git", "-C", str(new_repo), "checkout", "-q", "-b", "feature/fix"], check=True)
        (new_repo / "feat.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(new_repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(new_repo), "commit", "-q", "-m", "feat"], check=True)
        subprocess.run(["git", "-C", str(new_repo), "push", "-q", "origin", "feature/fix"], check=True)
        subprocess.run(["git", "-C", str(new_repo), "checkout", "-q", "main"], check=True)

        wt = self.sr / "autopilot" / "worktrees" / "clean-wt"
        wt.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", "--local", "--no-hardlinks", str(old_repo), str(wt)], check=True)
        subprocess.run(["git", "-C", str(wt), "checkout", "-q", "-b", "autopilot/in-1"], check=True)
        base = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        self.mk(
            "r-refresh", "manual", work_item_ref="wi-1", session_id="old-sess",
            worktree=str(wt), branch="autopilot/wi-1", error_code="no_commits",
            start_args={
                "cwd": str(wt),
                "autopilot": {
                    "item": {"id": "wi-1", "alias": "WI-1", "title": "Fix", "type": "bug", "repos": ["old-repo"]},
                    "repo": str(old_repo), "clone": str(wt), "base": base,
                },
            },
        )
        # Dirty worktree refuses refresh so unsaved work is never lost.
        (wt / "dirty.txt").write_text("unsaved", encoding="utf-8")
        updated_item = {"id": "wi-1", "alias": "WI-1", "status": "in_progress", "repos": ["new-repo"], "branch": "feature/fix"}
        with self.assertRaisesRegex(autopilot.AutopilotError, "unsaved work"):
            autopilot.retry(self.sr, "r-refresh", intake_item=updated_item)
        (wt / "dirty.txt").unlink()

        # Clean worktree refreshes repos/branch, removes clean clone, clears stale session, and prepares fresh workspace.
        res = autopilot.retry(self.sr, "r-refresh", intake_item=updated_item)
        self.assertTrue(res["refreshed"])
        self.assertFalse(res["resume"])
        self.assertFalse(wt.exists())
        row = self.row("r-refresh")
        self.assertEqual((row["status"], row["worktree"], row["session_id"]), ("queued", None, None))
        self.assertEqual(row["start_args"]["autopilot"]["item"]["repos"], ["new-repo"])
        self.assertEqual(row["start_args"]["autopilot"]["item"]["branch"], "feature/fix")

        started_calls = []
        repos = {"old-repo": old_repo, "new-repo": new_repo}
        self.tick(
            intake_ready=lambda: [],
            intake_start=lambda iid, key: started_calls.append((iid, key)),
            resolve_repo=lambda name: repos.get(name),
        )
        self.assertEqual(started_calls, [])  # already linked: does NOT call intake_start again
        self.assertEqual(self.launched[-1][0][:2], ["run", "start"])
        new_row = self.row("r-refresh")
        self.assertEqual(new_row["start_args"]["autopilot"]["repo"], str(new_repo))
        self.assertTrue((Path(new_row["worktree"]) / "feat.txt").is_file())

    def test_runctl_ac3_already_linked_prepare_failure_moves_to_manual_instead_of_deleting_run(self):
        """[RUNCTL.AC3] if a refreshed `already_linked` run fails workspace prep, keep it as `manual` for retry."""
        bad_repo = self.make_repo("r-no-remote", remote=False)
        good_repo = self.make_repo("r-good", remote=True)
        self.mk(
            "r-linked-fail", "manual", work_item_ref="wi-2", error_code="no_commits",
            start_args={
                "autopilot": {
                    "item": {"id": "wi-2", "alias": "WI-2", "title": "Fix", "type": "bug", "repos": ["other"]},
                },
            },
        )
        res = autopilot.retry(
            self.sr, "r-linked-fail",
            intake_item={"id": "wi-2", "alias": "WI-2", "status": "in_progress", "repos": ["r-no-remote"]},
        )
        self.assertTrue(res["refreshed"])
        repos = {"r-no-remote": bad_repo, "r-good": good_repo}
        out = self.tick(intake_ready=lambda: [], resolve_repo=lambda name: repos.get(name))
        row = self.row("r-linked-fail")
        self.assertIsNotNone(row)
        self.assertEqual((row["status"], row["error_code"]), ("manual", "no_remote_branch"))
        self.assertIn({"run_id": "r-linked-fail", "code": "no_remote_branch"}, out["manual"])

        # Owner corrects repo and retries again cleanly!
        res2 = autopilot.retry(
            self.sr, "r-linked-fail",
            intake_item={"id": "wi-2", "alias": "WI-2", "status": "in_progress", "repos": ["r-good"]},
        )
        self.assertTrue(res2["refreshed"])
        self.tick(intake_ready=lambda: [], resolve_repo=lambda name: repos.get(name))
        self.assertEqual(self.row("r-linked-fail")["status"], "running")
        self.assertEqual(self.launched[-1][0][:2], ["run", "start"])


class StopTests(Cli):
    """Start times are stubbed, so these checks do not depend on reading other processes."""

    def setUp(self):
        super().setUp()
        self.proc = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(lambda: (self.proc.kill(), self.proc.wait()))
        self.readable = True
        patch = mock.patch.object(liveness, "process_started_at",
                                  lambda pid: "T1" if self.readable and pid == self.proc.pid else None)
        patch.start()
        self.addCleanup(patch.stop)

    def test_runctl_ac2_stop_marks_manual_and_ends_the_verified_process(self):
        """[RUNCTL.AC2] a running run becomes manual (stopped), its process ends, and no manual-run item opens."""
        self.started_row("r1", "running", pid=self.proc.pid, pid_started_at="T1",
                         start_args={**STARTED, "autopilot": {"nonce": "n1"}})
        out = autopilot.stop(self.sr, "r1", grace=5)
        self.assertEqual((out["stopped"], out["signalled"]), (True, [self.proc.pid]))
        self.assertIsNotNone(self.proc.wait(10))
        row = self.row("r1")
        self.assertEqual((row["status"], row["error_code"]), ("manual", "stopped"))
        self.tick()
        self.assertEqual(self.open_items(), [])
        self.assertEqual(self.launched, [])

    def test_runctl_ac2_an_unverifiable_process_leaves_the_run_running(self):
        """[RUNCTL.AC2] no readable start time: nothing is signalled, the row stays running, the reason is given."""
        self.started_row("r1", "running", pid=self.proc.pid, pid_started_at="T1")
        self.readable = False
        out = autopilot.stop(self.sr, "r1", grace=0)
        self.assertEqual((out["stopped"], out["unverified"]), (False, [self.proc.pid]))
        self.assertIn("cannot verify", out["message"])
        self.assertEqual(self.row("r1")["status"], "running")
        self.assertIsNone(self.proc.poll())
        self.readable = True
        self.store().set_fields("r1", pid_started_at=None)  # never recorded
        self.assertFalse(autopilot.stop(self.sr, "r1", grace=0)["stopped"])
        self.assertEqual(self.row("r1")["status"], "running")
        self.assertIsNone(self.proc.poll())

    def test_runctl_ac2_a_reused_pid_is_not_signalled(self):
        """[RUNCTL.AC2] a pid whose readable start time differs from the recorded one is another process."""
        self.started_row("r1", "running", pid=self.proc.pid, pid_started_at="T0")
        out = autopilot.stop(self.sr, "r1", grace=0)
        self.assertEqual((out["stopped"], out["signalled"]), (True, []))
        self.assertIsNone(self.proc.poll())

    def test_runctl_ac2_an_agent_pid_recorded_during_the_stop_is_signalled(self):
        """[RUNCTL.AC2] the launcher recorded the agent pid just before the stop took effect: that pid is ended too."""
        self.started_row("r1", "running", pid=os.getpid(), pid_started_at=None)
        self.store().set_fields("r1", pid=None)
        real = RunStore.transition

        def late_pid(store, run_id, *a, **kw):
            store.set_guarded(run_id, None, pid=self.proc.pid, pid_started_at="T1")
            return real(store, run_id, *a, **kw)

        with mock.patch.object(RunStore, "transition", late_pid):
            out = autopilot.stop(self.sr, "r1", grace=5)
        self.assertEqual((out["stopped"], out["signalled"]), (True, [self.proc.pid]))
        self.assertIsNotNone(self.proc.wait(10))

    def test_runctl_ac2_the_launcher_ends_an_agent_it_could_not_record(self):
        """[RUNCTL.AC2] when the pid write is refused (run stopped or replaced), the spawned agent group is killed."""
        self.started_row("r1", "manual", error_code="stopped")
        quota_runs._on_pid_for(self.store(), "r1", "nonce")(self.proc.pid)
        self.assertIsNotNone(self.proc.wait(10))

    def test_runctl_ac2_not_running_is_a_no_op(self):
        """[RUNCTL.AC2] a run that is not running is left alone, with a clear message."""
        self.started_row("r1", "ready")
        code, out = self.cli("run", "stop", "r1")
        self.assertEqual((code, out["ok"], out["data"]["stopped"]), (0, True, False))
        self.assertIn("not running", out["data"]["message"])
        self.assertEqual(self.row("r1")["status"], "ready")


class IntakeTickTests(Base):
    def items(self):
        return [{"id": f"i{k}", "alias": f"IN-{k}", "title": f"t{k}", "kind": "feature", "summary": None,
                 "repos": ["r"]} for k in (1, 2)]

    def go(self, ref, **kw):
        repo = self.repo = getattr(self, "repo", None) or self.make_repo()
        return self.tick(intake_only=ref, intake_ready=self.items, resolve_repo=lambda n: repo,
                         intake_start=lambda i, k: self.started_items.append((i, k)), **kw)

    def test_runctl_ac4_only_the_named_item_starts(self):
        """[RUNCTL.AC4] `--intake` starts that item (by alias) instead of the first ready one."""
        self.go("IN-2")
        self.assertEqual(self.started_items, [("i2", "IN-2")])
        self.assertEqual(len(self.launched), 1)

    def test_runctl_ac4_unknown_item_starts_nothing(self):
        """[RUNCTL.AC4] an item that is not ready is reported skipped; nothing else starts."""
        out = self.go("IN-9")
        self.assertEqual(out["skipped"], [{"item": "IN-9", "reason": "item_not_ready"}])
        self.assertEqual((self.started_items, self.launched), ([], []))

    def test_runctl_ac4_admission_and_slots_still_apply(self):
        """[RUNCTL.AC4] a closed admission starts nothing and says so; a full slot starts nothing."""
        self.reader.pressure = "critical"
        out = self.go("IN-1")
        self.assertEqual(self.launched, [])
        self.assertTrue(any("admission is closed" in w for w in out["warnings"]))
        self.reader.pressure = "normal"
        self.mk("busy", "running", pid=os.getpid(), start_args=dict(STARTED))
        self.go("IN-1")
        self.assertEqual(self.launched, [])

    def test_runctl_ac4_disabled_and_full_slots_say_so(self):
        """[RUNCTL.AC4] nothing started is never silent: the skip names autopilot_disabled or no_slot."""
        self.mk("busy", "running", pid=os.getpid(), start_args=dict(STARTED))
        out = self.go("IN-1")
        self.assertEqual(out["skipped"], [{"item": "IN-1", "reason": "no_slot"}])
        self.config(enabled=False)
        out = self.go("IN-1")
        self.assertEqual(out["skipped"], [{"item": "IN-1", "reason": "autopilot_disabled"}])

    def test_runctl_ac4_cli_flag_is_accepted(self):
        """[RUNCTL.AC4] `autopilot tick --work-item` is a registered flag."""
        code, out = Cli.cli(self, "autopilot", "tick", "--work-item", "WI-1")
        self.assertEqual(code, 0, out)


class HitlFlushTests(Cli):
    def queued_item(self):
        item = _open_legacy_hitl(self.sr, hitl_type="clarification", title="q", choices=["a", "b"], urgency="normal",
                              origin={"kind": "run", "mode": "question", "run_id": "r1"})
        hitl.notify(self.sr, item, loome_root=REPO, handoff_cfg={}, delivery_cfg={})
        return item

    def test_runctl_ac5_list_is_read_only_and_flush_sends(self):
        """[RUNCTL.AC5] `hitl list` leaves queued items queued; `hitl flush` sends them."""
        item = self.queued_item()
        self.assertTrue(hitl.get(self.sr, item["id"])["queued"])
        code, out = self.cli("hitl", "list")
        self.assertEqual(code, 0)
        self.assertNotIn("flushed", out["data"])
        self.assertEqual([i["id"] for i in out["data"]["items"]], [item["id"]])
        self.assertTrue(hitl.get(self.sr, item["id"])["queued"])
        code, out = self.cli("hitl", "flush")
        self.assertEqual([r["id"] for r in out["data"]["flushed"]], [item["id"]])
        self.assertFalse(hitl.get(self.sr, item["id"])["queued"])

    def test_runctl_ac5_the_tick_still_flushes(self):
        """[RUNCTL.AC5] queued items still go out on every tick, so nothing relied on `hitl list`."""
        item = self.queued_item()
        out = self.tick()
        self.assertEqual([r["id"] for r in out["flushed"]], [item["id"]])


if __name__ == "__main__":
    unittest.main()
