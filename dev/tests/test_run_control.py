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

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
from dev.tests.test_autopilot_tick import DELIVERY, Base  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import liveness, wake  # noqa: E402

STARTED = {"cwd": "/x", "prompt_file": "p", "task_type": "implement"}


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


class SendTests(Cli):
    def test_runctl_ac1_send_waits_for_a_stopped_run_then_resumes_with_the_text(self):
        """[RUNCTL.AC1] a message to a running run is queued; once it stops the tick resumes it with the text."""
        self.started_row("r1", "running", pid=os.getpid(), pid_started_at=liveness.process_started_at(os.getpid()))
        code, out = self.cli("run", "send", "r1", "--text", "also handle the empty case")
        self.assertEqual((code, out["ok"], out["data"]["queued"]), (0, True, True))
        self.assertEqual(self.store().get_run("r1")["status"], "running")
        self.assertTrue((wake.wake_dir(self.sr) / "send-r1").is_file())
        self.tick()
        self.assertEqual(self.launched, [])  # still running: never injected into a live process
        self.store().transition("r1", ["running"], "ready")
        self.tick()
        args, _ = self.launched[0]
        self.assertEqual(args[:2], ["run", "resume"])
        self.assertEqual(Path(args[args.index("--prompt-file") + 1]).read_text(), "also handle the empty case")
        self.assertEqual(self.row("r1")["status"], "running")
        self.assertEqual(list((self.sr / "autopilot" / "inbox" / "r1").glob("*.msg")), [])

    def test_runctl_ac1_every_stopped_status_takes_a_message(self):
        """[RUNCTL.AC1] waiting (human), interrupted and manual runs are resumed with the message."""
        self.started_row("w", "waiting", wait_reason="human")
        self.started_row("m", "manual", error_code="x")
        self.started_row("i", "interrupted")
        for rid in ("w", "m", "i"):
            autopilot.send(self.sr, rid, f"hello {rid}")
        self.config(enabled=True, slots={"background": 3})
        out = self.tick()
        self.assertEqual(sorted(m["run_id"] for m in out["messages"]), ["i", "m", "w"])
        self.assertEqual(sorted(n for _a, n in self.launched), ["i", "m", "w"])

    def test_runctl_ac1_quota_waits_keep_their_message(self):
        """[RUNCTL.AC1] a quota-waiting run is quota_runs' and is not resumed by a message."""
        self.started_row("q", "waiting", wait_reason="quota")
        autopilot.send(self.sr, "q", "hi")
        self.tick()
        self.assertEqual([a[:2] for a, _n in self.launched if a[1] == "resume"], [])
        self.assertEqual(self.row("q")["status"], "waiting")
        self.assertTrue(list((self.sr / "autopilot" / "inbox" / "q").glob("*.msg")))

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

    def test_runctl_ac3_other_statuses_refuse(self):
        """[RUNCTL.AC3] only failed, manual and interrupted runs are retried."""
        for status in ("running", "ready", "waiting", "queued", "done"):
            self.mk(f"x-{status}", status)
            with self.assertRaises(autopilot.AutopilotError):
                autopilot.retry(self.sr, f"x-{status}")


class StopTests(Cli):
    def setUp(self):
        super().setUp()
        self.proc = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (self.proc.kill(), self.proc.wait()))

    def test_runctl_ac2_stop_marks_manual_and_ends_the_verified_process(self):
        """[RUNCTL.AC2] a running run becomes manual (stopped), its process ends, and no manual-run item opens."""
        started = liveness.process_started_at(self.proc.pid)
        self.started_row("r1", "running", pid=self.proc.pid, pid_started_at=started,
                         start_args={**STARTED, "autopilot": {"nonce": "n1"}})
        code, out = self.cli("run", "stop", "r1")
        self.assertEqual((code, out["data"]["stopped"], out["data"]["signalled"]), (0, True, [self.proc.pid]))
        self.assertIsNotNone(self.proc.wait(10))
        row = self.row("r1")
        self.assertEqual((row["status"], row["error_code"]), ("manual", "stopped"))
        self.tick()
        self.assertEqual(self.open_items(), [])
        self.assertEqual(self.launched, [])

    def test_runctl_ac2_a_reused_pid_is_not_signalled(self):
        """[RUNCTL.AC2] a pid whose start time differs from the recorded one is another process: not signalled."""
        self.started_row("r1", "running", pid=self.proc.pid, pid_started_at="Mon Jan  1 00:00:00 2001")
        out = autopilot.stop(self.sr, "r1", grace=0)
        self.assertEqual((out["stopped"], out["signalled"], out["unverified"]), (True, [], [self.proc.pid]))
        self.assertIsNone(self.proc.poll())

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

    def test_runctl_ac4_cli_flag_is_accepted(self):
        """[RUNCTL.AC4] `autopilot tick --intake` is a registered flag."""
        code, out = Cli.cli(self, "autopilot", "tick", "--intake", "IN-1")
        self.assertEqual(code, 0, out)


class HitlFlushTests(Cli):
    def queued_item(self):
        item = hitl.open_item(self.sr, hitl_type="clarification", title="q", choices=["a", "b"], urgency="normal",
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
