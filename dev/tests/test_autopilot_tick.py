"""Autopilot phase 1, track D: the tick, `autopilot status` and the trigger.

Ids [AP-TICK.ACn] name the checks. Fake HOME and state root, a stub admission reader, a recording
launcher (no process is started) and temporary git repos; no real claude is run.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import plistlib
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

import autopilot  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import liveness, wake  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402

GIB = 1024 ** 3
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
SCHED = {"auto_continue": {"enabled": True, "max_attempts": 3}, "kind_task_type": {"feature": "implement"}}

STUB_OUTLET = '''
import json, os
def send(item, ctx):
    return {"ok": True}
def reply(origin, text, ctx):
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps({"text": text}) + "\\n")
    return {"ok": True}
def target(item, ctx):
    return {"adapter": "stubadapter", "target_kind": "dm", "target": "owner-1"}
def reply_target(origin, ctx):
    return {"adapter": "stubadapter", "target_kind": "dm", "target": "owner-1"}
'''


class Reader:
    """Stub admission reader (the same contract as adapters/*/admission/reader.py)."""

    def __init__(self):
        self.pressure, self.boot = "normal", "boot-1"

    def read(self):
        return {"disk_free": 500 * GIB, "disk_total": 1000 * GIB, "compressed": 0, "ram": 32 * GIB,
                "swap_used": 0, "pressure": self.pressure}

    def boot_time(self):
        return self.boot


def git(*args, cwd=None):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args], cwd=cwd,
                   check=True, capture_output=True)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "STUB_LOG": str(self.tmp / "stub.log")})
        env.start()
        self.addCleanup(env.stop)
        self.config(enabled=True)
        self.reader = Reader()
        self.launched: list[tuple[list[str], str]] = []
        self.started_items: list[tuple[str, str]] = []

    def config(self, **cfg):
        d = self.sr / "config"
        d.mkdir(exist_ok=True)
        (d / "autopilot.json").write_text(json.dumps(cfg), encoding="utf-8")

    def launcher(self, args, name):
        self.launched.append((args, name))
        return 4242

    def tick(self, **kw):
        kw.setdefault("reader", self.reader)
        kw.setdefault("launcher", self.launcher)
        kw.setdefault("sched_cfg", SCHED)
        return autopilot.tick(self.sr, **kw)

    def store(self) -> RunStore:
        return RunStore(default_db_path(self.sr))

    def row(self, run_id):
        return self.store().get_run(run_id)

    def make_repo(self, name="repo") -> Path:
        repo = self.tmp / name
        repo.mkdir()
        git("init", "-q", "-b", "main", cwd=repo)
        (repo / "a.txt").write_text("x")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "init", cwd=repo)
        return repo

    def make_worktree(self, repo: Path, branch="autopilot/x") -> Path:
        wt = self.tmp / f"wt-{branch.replace('/', '-')}"
        git("worktree", "add", "-q", "-b", branch, str(wt), cwd=repo)
        return wt

    def mk(self, run_id, status, kind="background", **fields):
        self.store().create_run(run_id, kind=kind, status=status, **fields)

    def open_items(self, gate=None):
        return [i for i in hitl.list_items(self.sr) if gate is None or i.get("gate") == gate]


class LockAndWakeTests(Base):
    def test_ap_tick_ac1_second_tick_exits_busy(self):
        """[AP-TICK.AC1] a held tick lock makes the second tick exit busy without doing anything."""
        (self.sr / "autopilot").mkdir()
        fd = os.open(str(self.sr / "autopilot" / "tick.lock"), os.O_WRONLY | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            out = self.tick()
            self.assertTrue(out["busy"])
            self.assertIn("another tick running", out["message"])
        finally:
            os.close(fd)
        self.assertFalse(self.tick()["busy"])

    def test_ap_tick_ac1_threads_run_one_tick_at_a_time(self):
        """[AP-TICK.AC1] concurrent ticks: while one runs the other is busy."""
        gate, inside, results = threading.Event(), threading.Event(), []

        def slow(args, name):
            inside.set()
            gate.wait(5)
            return 1

        self.mk("q1", "queued", kind="chat", start_args={"cwd": str(self.tmp), "prompt_file": "p", "task_type": "t"})
        t = threading.Thread(target=lambda: results.append(self.tick(launcher=slow)))
        t.start()
        self.assertTrue(inside.wait(5))
        self.assertTrue(self.tick()["busy"])
        gate.set()
        t.join()
        self.assertFalse(results[0]["busy"])

    def test_ap_tick_ac2_wake_files_are_consumed(self):
        """[AP-TICK.AC2] wake files are renamed and removed."""
        wake.drop(self.sr, "a")
        wake.drop(self.sr, "b")
        out = self.tick()
        self.assertEqual(out["wake_consumed"], 2)
        self.assertEqual(list(wake.wake_dir(self.sr).iterdir()), [])


class LivenessTests(Base):
    def test_ap_tick_ac3_boot_change_marks_interrupted(self):
        """[AP-TICK.AC3] a changed boot time interrupts running rows (and the resume is queued)."""
        repo = self.make_repo()
        wt = self.make_worktree(repo)
        self.mk("r1", "running", pid=os.getpid(), pid_started_at=liveness.process_started_at(os.getpid()),
                boot_time="boot-old", worktree=str(wt), branch="autopilot/x",
                start_args={"cwd": str(wt), "prompt_file": "p"})
        out = self.tick()
        self.assertEqual(out["interrupted"], [{"run_id": "r1", "reason": "boot_changed"}])
        self.assertEqual(self.launched[0][0][:3], ["run", "resume", "--run-id"])

    def test_ap_tick_ac4_dead_pid_marks_interrupted(self):
        """[AP-TICK.AC4] a pid that no longer exists interrupts the row."""
        p = subprocess.Popen(["true"])
        p.wait()
        self.mk("r1", "running", pid=p.pid, boot_time="boot-1")
        out = self.tick()
        self.assertEqual(out["interrupted"], [{"run_id": "r1", "reason": "pid_gone"}])

    @unittest.skipUnless(liveness.process_started_at(os.getpid()), "ps unavailable")
    def test_ap_tick_ac4_pid_reuse_mismatch_marks_interrupted(self):
        """[AP-TICK.AC4] an alive pid with another start time is a different process."""
        self.mk("r1", "running", pid=os.getpid(), pid_started_at="Thu Jan  1 00:00:00 1970")
        self.assertEqual(self.tick()["interrupted"][0]["reason"], "pid_gone")

    def test_ap_tick_ac4_live_run_is_left_alone(self):
        """[AP-TICK.AC4] same boot, same process: nothing happens; a young pid-less row gets a grace."""
        self.mk("r1", "running", pid=os.getpid(), pid_started_at=liveness.process_started_at(os.getpid()),
                boot_time="boot-1")
        self.mk("r2", "running")
        out = self.tick()
        self.assertEqual(out["interrupted"], [])
        self.assertEqual(self.row("r1")["status"], "running")


class ResumeTests(Base):
    def interrupted(self, run_id="r1", attempts=0, branch="autopilot/x", checkout=None):
        repo = self.make_repo()
        wt = self.make_worktree(repo)
        if checkout:
            git("checkout", "-q", "-b", checkout, cwd=wt)
        self.mk(run_id, "interrupted", worktree=str(wt), branch=branch, session_id="s1",
                start_args={"cwd": str(wt), "prompt_file": "p", "autopilot": {"crash_attempts": attempts}})
        return wt

    def test_ap_tick_ac5_under_the_cap_resumes_with_the_preamble(self):
        """[AP-TICK.AC5] an interrupted run under the cap resumes with the fixed preamble."""
        self.interrupted(attempts=1)
        out = self.tick()
        args, _ = self.launched[0]
        self.assertEqual(args[:4], ["run", "resume", "--run-id", "r1"])
        prompt = Path(args[args.index("--prompt-file") + 1]).read_text()
        self.assertIn("git status", prompt)
        row = self.row("r1")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["start_args"]["autopilot"]["crash_attempts"], 2)
        self.assertEqual(out["started"][0]["reason"], "crash")

    def test_ap_tick_ac5_at_the_cap_goes_manual_with_an_h6_item(self):
        """[AP-TICK.AC5] at the cap: manual and one H6 item (default: keep waiting)."""
        self.interrupted(attempts=3)
        self.tick()
        self.tick()
        row = self.row("r1")
        self.assertEqual((row["status"], row["error_code"]), ("manual", "resume_attempts"))
        items = self.open_items("H6")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["hitl_type"], "permission_admin")
        self.assertIsNone(items[0]["default"])
        self.assertEqual(self.launched, [])

    def test_ap_tick_ac6_head_off_the_branch_goes_manual(self):
        """[AP-TICK.AC6] the worktree HEAD left the row's branch: manual, H6, no resume."""
        self.interrupted(checkout="elsewhere")
        self.tick()
        self.assertEqual((self.row("r1")["status"], self.row("r1")["error_code"]), ("manual", "head_moved"))
        self.assertEqual(len(self.open_items("H6")), 1)
        self.assertEqual(self.launched, [])

    def test_ap_tick_ac6_unreadable_state_goes_manual(self):
        """[AP-TICK.AC6] no worktree or branch recorded: the state cannot be read, so manual."""
        self.mk("r1", "interrupted", start_args={"cwd": "/nowhere"})
        self.tick()
        self.assertEqual(self.row("r1")["error_code"], "head_unreadable")
        self.assertEqual(len(self.open_items("H6")), 1)

    def test_ap_tick_ac7_answered_human_wait_resumes_with_the_answer(self):
        """[AP-TICK.AC7] the answer text becomes the resume prompt; the item is consumed."""
        self.mk("r1", "waiting", wait_reason="human", session_id="s1", start_args={"cwd": str(self.tmp), "prompt_file": "p"})
        item = hitl.open_item(self.sr, hitl_type="clarification", title="which?", choices=["A", "B"],
                              origin={"kind": "run", "mode": "question", "run_id": "r1"})
        hitl.answer(self.sr, item["id"], "A", text="use A because it is smaller", by="owner")
        out = self.tick()
        args, _ = self.launched[0]
        self.assertEqual(args[:4], ["run", "resume", "--run-id", "r1"])
        self.assertEqual(Path(args[args.index("--prompt-file") + 1]).read_text(), "use A because it is smaller")
        self.assertTrue(hitl.get(self.sr, item["id"])["consumed"])
        self.assertEqual(self.row("r1")["status"], "running")
        self.assertEqual(out["answered"][0]["items"], [item["id"]])
        self.tick()  # idempotent: nothing more to resume
        self.assertEqual(len(self.launched), 1)

    def test_ap_tick_ac7_deferred_tool_answer_is_written_for_the_hook(self):
        """[AP-TICK.AC7] a deferred tool call: the answer file is written, and the run is resumed as a plain question."""
        self.mk("r1", "waiting", wait_reason="human", session_id="s1", start_args={"cwd": str(self.tmp), "prompt_file": "p"})
        item = hitl.open_item(self.sr, hitl_type="permission_admin", title="run tests?", choices=["allow", "deny"],
                              origin={"kind": "run", "mode": "deferred_tool", "run_id": "r1"})
        hitl.answer(self.sr, item["id"], "allow", by="owner")
        self.tick()
        data = json.loads((self.sr / "autopilot" / "answers" / "r1.json").read_text())
        self.assertEqual(data["answer"], "allow")
        self.assertEqual(self.launched[0][0][:2], ["run", "resume"])


class DefaultsTests(Base):
    def make_items(self):
        past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        origin = {"kind": "run", "mode": "question", "run_id": "rx"}
        soft = hitl.open_item(self.sr, hitl_type="clarification", title="q", choices=["a", "b"], default="a",
                              deadline=past, origin=origin)
        hard = hitl.open_item(self.sr, hitl_type="permission_admin", title="push?", choices=["do not", "go"],
                              hard_gate=True, deadline=past, origin=origin)
        return soft, hard

    def check(self, soft, hard):
        s, h = hitl.get(self.sr, soft["id"]), hitl.get(self.sr, hard["id"])
        self.assertEqual((s["status"], s["answer"], s["answered_by"]), ("closed", "a", "autopilot:default"))
        self.assertEqual((h["status"], h["answer"]), ("closed", "do not"))

    def test_ap_tick_ac8_deadline_defaults_are_applied(self):
        """[AP-TICK.AC8] a due default is applied by autopilot:default; a hard gate gets "do not"."""
        soft, hard = self.make_items()
        out = self.tick()
        self.check(soft, hard)
        self.assertEqual(len(out["defaults_applied"]), 2)

    def test_ap_tick_ac14_disabled_applies_defaults_but_starts_nothing(self):
        """[AP-TICK.AC14] enabled=false: deadline defaults still apply, nothing starts or changes."""
        self.config(enabled=False)
        self.mk("q1", "queued", kind="chat", start_args={"cwd": str(self.tmp), "prompt_file": "p", "task_type": "t"})
        self.mk("r1", "running", pid=999999, boot_time="old")
        soft, hard = self.make_items()
        out = self.tick(intake_ready=lambda: [{"id": "i1", "repos": ["r"]}])
        self.check(soft, hard)
        self.assertFalse(out["enabled"])
        self.assertEqual(self.launched, [])
        self.assertEqual(self.row("q1")["status"], "queued")
        self.assertEqual(self.row("r1")["status"], "running")


class StartTests(Base):
    def items(self, n=2):
        return [{"id": f"i{k}", "alias": f"IN-{k}", "title": f"t{k}", "kind": "feature", "summary": None,
                 "repos": ["r"]} for k in range(1, n + 1)]

    def start_hook(self, item_id, key):
        self.started_items.append((item_id, key))

    def test_ap_tick_ac9_admission_pause_starts_nothing_and_status_shows_reasons(self):
        """[AP-TICK.AC9] a paused admission skips every start and resume; status names the reasons."""
        self.reader.pressure = "critical"
        self.mk("q1", "queued", kind="chat", start_args={"cwd": str(self.tmp), "prompt_file": "p", "task_type": "t"})
        self.mk("w1", "waiting", wait_reason="human", session_id="s")
        out = self.tick(intake_ready=lambda: self.items(), intake_start=self.start_hook,
                        resolve_repo=lambda n: self.make_repo())
        self.assertFalse(out["admission"]["admit"])
        self.assertEqual(self.launched, [])
        self.assertEqual(self.started_items, [])
        self.assertEqual(self.row("q1")["status"], "queued")
        st = autopilot.status(self.sr, reader=self.reader)
        self.assertFalse(st["admission"]["admit"])
        self.assertTrue(any("pressure" in r for r in st["admission"]["reasons"]))
        self.assertTrue(any("pressure" in r for r in st["last_tick"]["admission"]["reasons"]))

    def test_ap_tick_ac10_background_slot_limit_of_one_holds(self):
        """[AP-TICK.AC10] two ready items, one background slot: one starts, now and on the next tick."""
        repo = self.make_repo()
        kw = dict(intake_ready=lambda: self.items(), intake_start=self.start_hook, resolve_repo=lambda n: repo)
        out = self.tick(**kw)
        self.assertEqual(len(self.launched), 1)
        args, _ = self.launched[0]
        self.assertEqual(args[:2], ["run", "start"])
        self.assertIn("--run-id", args)
        self.assertEqual(args[args.index("--kind") + 1], "feature")
        cwd = Path(args[args.index("--cwd") + 1])
        self.assertTrue(cwd.is_dir())
        self.assertEqual(self.started_items, [("i1", "IN-1")])
        self.assertIn("implement", Path(args[args.index("--prompt-file") + 1]).read_text())
        self.assertIn("not pushed", Path(args[args.index("--prompt-file") + 1]).read_text())
        rows = self.store().list_runs(kind="background")
        self.assertEqual([(r["status"], r["intake_ref"], r["branch"]) for r in rows],
                         [("running", "i1", "autopilot/IN-1")])
        self.assertEqual(out["t2_exceptions"], [{"what": "intake start", "item": "i1"}])
        self.assertIn("t2_exception", (self.sr / "autopilot" / "tick.log").read_text())
        self.tick(**kw)
        self.assertEqual(len(self.launched), 1)
        self.assertEqual(self.store().count("background"), 1)

    def test_ap_tick_ac10_unstartable_items_do_not_block_the_queue(self):
        """[AP-TICK.AC10] an item without exactly one resolvable repo is skipped, the next one starts."""
        repo = self.make_repo()
        items = [{"id": "i0", "alias": "IN-0", "title": "x", "kind": "feature", "repos": []},
                 *self.items(1)]
        out = self.tick(intake_ready=lambda: items, intake_start=self.start_hook, resolve_repo=lambda n: repo)
        self.assertEqual(out["skipped"], [{"item": "i0", "reason": "needs_exactly_one_repo"}])
        self.assertEqual(self.started_items, [("i1", "IN-1")])

    def test_ap_tick_ac11_queued_chat_runs_start_under_the_chat_slot(self):
        """[AP-TICK.AC11] queued chat rows take chat slots (limit 2), not background ones."""
        for k in range(3):
            self.mk(f"c{k}", "queued", kind="chat",
                    start_args={"cwd": str(self.tmp), "prompt_file": "p", "task_type": "chat"})
        self.mk("bg", "running", pid=os.getpid(), pid_started_at=liveness.process_started_at(os.getpid()),
                boot_time="boot-1")
        self.tick()
        starts = [a for a, _ in self.launched if a[:2] == ["run", "start"]]
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[0][starts[0].index("--task-type") + 1], "chat")
        self.assertEqual(sorted(r["status"] for r in self.store().list_runs(kind="chat")),
                         ["queued", "running", "running"])

    def test_ap_tick_ac11_chat_notice_goes_through_the_outlet_reply(self):
        """[AP-TICK.AC11] a queued chat run's start is announced with the outlet contract's reply."""
        root = self.tmp / "loome"
        d = root / "adapters" / "stubchat" / "handoff"
        d.mkdir(parents=True)
        (d / "outlet.py").write_text(STUB_OUTLET)
        (self.sr / "identities.json").write_text(json.dumps(
            {"me": {"channels": {"stubadapter": {"actor_id": "owner-1"}}}}))
        ctx = {"loome_root": root, "handoff_cfg": {"allowed_targets": {"users": ["owner-1"]}},
               "delivery_cfg": {"roles": {"owner": "me"}, "hitl": {"default_adapter": "stubadapter"}}}
        origin = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"kind": "dm", "id": "owner-1"}}
        self.mk("c1", "queued", kind="chat", start_args={"cwd": str(self.tmp), "prompt_file": "p",
                                                         "task_type": "chat", "origin": origin})
        self.tick(hitl_ctx=ctx)
        sent = [json.loads(x)["text"] for x in (self.tmp / "stub.log").read_text().splitlines()]
        self.assertEqual(sent, [autopilot.CHAT_START_NOTICE])


class FinishedTests(Base):
    def test_ap_tick_ac15_ready_row_opens_one_h4_item_across_ticks(self):
        """[AP-TICK.AC15] a ready background row gets one acceptance item, however often the tick runs."""
        self.mk("r1", "ready", intake_ref="i1", branch="autopilot/IN-1", worktree="/w", start_args={})
        for _ in range(3):
            self.tick()
        items = self.open_items("H4")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["hitl_type"], "acceptance_release")
        self.assertIsNone(items[0]["default"])  # keeps waiting at the deadline
        self.assertEqual(len(hitl.list_items(self.sr)), 1)

    def test_ap_tick_ac16_gate_denial_opens_a_hard_gate_item(self):
        """[AP-TICK.AC16] a user-denied request: permission_admin, hard gate, default "do not"."""
        denials = [{"tool": "Bash", "source": "user"}, {"tool": "Read", "source": "policy"}]
        self.mk("r1", "ready", intake_ref="i1", start_args={"denials": denials})
        out = self.tick()
        gate = self.open_items("GATE")
        self.assertEqual(len(gate), 1)
        item = gate[0]
        self.assertEqual((item["hitl_type"], item["hard_gate"], item["default"]),
                         ("permission_admin", True, "do not"))
        self.assertIn("Bash", item["body"])
        self.assertNotIn("Read", item["body"])  # a SKIP denial is not raised
        self.assertEqual(sorted(d["class"] for d in out["denials"]), ["GATE", "SKIP"])
        self.assertEqual(autopilot.classify_denial({"tool": "x", "class": "EQ"}), "EQ")
        self.tick()
        self.assertEqual(len(self.open_items("GATE")), 1)

    def test_ap_tick_ac17_manual_row_gets_an_h6_item(self):
        """[AP-TICK.AC17] a row another path left manual is raised once as H6."""
        self.mk("r1", "manual", error_code="quota_attempts", start_args={})
        self.tick()
        self.tick()
        items = self.open_items("H6")
        self.assertEqual(len(items), 1)
        self.assertIn("quota_attempts", items[0]["title"])


def tree_hash(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        else:
            out[str(p.relative_to(root)) + "/"] = None
    return out


class StatusTests(Base):
    def test_ap_tick_ac12_status_writes_nothing(self):
        """[AP-TICK.AC12] status leaves the state directory exactly as it was."""
        self.mk("r1", "ready", intake_ref="i1", branch="b", start_args={})
        self.mk("r2", "waiting", wait_reason="human")
        hitl.open_item(self.sr, hitl_type="clarification", title="which?", choices=["A", "B"],
                       origin={"kind": "run", "mode": "question", "run_id": "r2"})
        self.tick()
        before = tree_hash(self.sr)
        st = autopilot.status(self.sr, reader=self.reader)
        self.assertEqual(tree_hash(self.sr), before)
        self.assertEqual(st["slots"]["background"], {"used": 0, "limit": 1})
        self.assertEqual({k: len(v) for k, v in st["runs"].items()}, {"ready": 1, "waiting": 1})
        self.assertEqual(st["runs"]["ready"][0]["branch"], "b")
        self.assertEqual(st["hitl"]["open"], 2)
        which = [i for i in st["hitl"]["first"] if i["title"] == "which?"]
        self.assertEqual(which[0]["choices"], ["A", "B"])
        self.assertIsNotNone(st["last_tick"])
        self.assertIn("slots:", st["text"])

    def test_ap_tick_ac12_status_on_an_empty_state_root_creates_nothing(self):
        """[AP-TICK.AC12] no database, no config: status still answers and creates nothing."""
        empty = self.tmp / "empty"
        empty.mkdir()
        st = autopilot.status(empty, reader=self.reader)
        self.assertEqual(st["runs"], {})
        self.assertEqual(list(empty.iterdir()), [])

    def test_ap_tick_ac13_trigger_prints_a_valid_plist_with_the_wake_dir(self):
        """[AP-TICK.AC13] the printed job is valid, names the wake dir and is never installed."""
        text = autopilot.render_trigger(self.sr, workdir=self.tmp)
        plist = plistlib.loads(text.encode())
        self.assertEqual(plist["QueueDirectories"], [str(wake.wake_dir(self.sr.resolve()))])
        self.assertEqual(plist["StartInterval"], 300)
        self.assertTrue(plist["AbandonProcessGroup"])
        self.assertIn("ThrottleInterval", plist)
        self.assertEqual(plist["ProgramArguments"][2:], ["autopilot", "tick"])
        self.assertTrue(Path(plist["ProgramArguments"][1]).is_absolute())
        self.assertEqual(plist["EnvironmentVariables"]["HOME"], str(self.home))
        self.assertIn("USER", plist["EnvironmentVariables"])
        self.assertEqual(list(self.home.rglob("*.plist")), [])

    def test_ap_tick_ac13_trigger_cli_requires_print_and_uses_one_template(self):
        """[AP-TICK.AC13] the CLI prints with --print only; two templates are refused."""
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "PYTHONDONTWRITEBYTECODE": "1"}
        bad = subprocess.run([sys.executable, str(DELIVERY), "autopilot", "trigger"], env=env,
                             capture_output=True, text=True)
        self.assertEqual(json.loads(bad.stdout)["error"]["code"], "usage")
        good = subprocess.run([sys.executable, str(DELIVERY), "autopilot", "trigger", "--print"], env=env,
                              capture_output=True, text=True, cwd=str(self.tmp))
        job = json.loads(good.stdout)["data"]["job"]
        self.assertIn("QueueDirectories", job)
        adapters = self.tmp / "ad"
        for name in ("one", "two"):
            (adapters / name / "trigger").mkdir(parents=True)
            (adapters / name / "trigger" / "x.template").write_text("x")
        with self.assertRaises(autopilot.AutopilotError):
            autopilot.trigger_template(adapters)

    def test_ap_tick_ac18_cli_tick_and_status_run_end_to_end(self):
        """[AP-TICK.AC18] `autopilot tick` and `autopilot status --json` work through delivery.py."""
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run([sys.executable, str(DELIVERY), "autopilot", "tick"], env=env,
                              capture_output=True, text=True, cwd=str(self.tmp))
        env_out = json.loads(proc.stdout)
        self.assertTrue(env_out["ok"], proc.stdout)
        self.assertFalse(env_out["data"]["busy"])
        proc = subprocess.run([sys.executable, str(DELIVERY), "autopilot", "status", "--json"], env=env,
                              capture_output=True, text=True, cwd=str(self.tmp))
        data = json.loads(proc.stdout)["data"]
        self.assertTrue(data["enabled"])
        self.assertIsNotNone(data["last_tick"])


class RunnerPortTests(unittest.TestCase):
    def test_ap_tick_ac19_background_dev_run_argv_is_unrestricted_in_the_sandbox(self):
        """[AP-TICK.AC19] sandbox=True adds the sandbox setting; restricted=False drops --restricted."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "claude_runner_t", REPO / "adapters" / "claude-code" / "runner" / "claude_runner.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        from core.runner.port import RunnerRequest
        runner = mod.ClaudeRunner()
        dev = runner.build_argv(RunnerRequest(prompt="p", cwd=Path("/x"), restricted=False, sandbox=True,
                                              tools=("Bash", "Edit", "Write"), allowed_tools=("Bash",)))
        self.assertNotIn("--restricted", dev)
        self.assertEqual(json.loads(dev[dev.index("--settings") + 1]), {"sandbox": {"enabled": True}})
        self.assertEqual(dev[dev.index("--tools") + 1], "Bash,Edit,Write")
        self.assertEqual(dev[dev.index("--permission-mode") + 1], "dontAsk")
        chat = runner.build_argv(RunnerRequest(prompt="p", cwd=Path("/x")))
        self.assertIn("--restricted", chat)
        self.assertNotIn("--settings", chat)
        res = mod.parse_stream([json.dumps({"type": "result", "result": "ok", "session_id": "s",
                                            "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "x"}}]})])
        self.assertEqual(res.denials, ({"tool": "Bash", "source": "policy"},))


if __name__ == "__main__":
    unittest.main()
