"""A stopped autopilot run shows its actual problem and takes the answer in place (D-45bb8c5c).

Ids [RO.ACn] name the checks. Fake HOME and state root, temporary repositories, no real agent.
"""

from __future__ import annotations

import importlib.util
import json
import os
import random
import subprocess
import sys
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import autopilot  # noqa: E402
import quota_runs  # noqa: E402
import run_outcome  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.runner.port import RunnerResult  # noqa: E402
from dev.tests.test_autopilot_tick import DELIVERY, Base, git  # noqa: E402

ANSWER = "answer and continue"
SAVE, KEEP = "save and remove", "keep folder"
NEEDS = [
    {"kind": "decision", "question": "Which export format?", "why": "The item names none.",
     "options": ["CSV", "XLSX"], "recommended": "CSV"},
    {"kind": "info", "question": "Where is the column list?", "why": "", "options": [], "recommended": None},
]
DECIDE = {"outcome": "needs_decision", "summary": "The export is half built; two answers are missing.",
          "done": ["Read the export code"], "left": ["Write the file"], "needs": NEEDS}


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OutcomeBase(Base):
    def stopped(self, outcome=None, commits=0, status="ready", run_id="r1", **fields):
        """An item run that just ended; `outcome` is what it left in its result file."""
        fields.setdefault("session_id", "s1")
        path = self.item_row(run_id, status, commits=commits, **fields)
        autopilot._ignore_result(path)  # as the tick does when it makes the clone
        if outcome is not None:
            (path / run_outcome.RESULT_FILE).write_text(
                outcome if isinstance(outcome, str) else json.dumps(outcome), encoding="utf-8")
        return path

    def h6(self, run_id="r1"):
        items = [i for i in self.open_items("H6") if i["origin"]["run_id"] == run_id]
        self.assertEqual(len(items), 1)
        return items[0]

    def cli(self, *args):
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)}
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], capture_output=True, text=True,
                              env=env, cwd=str(self.tmp))
        self.assertTrue(proc.stdout, proc.stderr[-1500:])
        return proc.returncode, json.loads(proc.stdout)


class CleanTests(unittest.TestCase):
    def test_ro_ac1_a_valid_file_becomes_the_bounded_record(self):
        """[RO.AC1] known keys only, questions numbered, a recommendation that is no option dropped."""
        got = run_outcome.clean({**DECIDE, "extra": 1, "needs": [
            *NEEDS, {"kind": "odd", "question": "Third?", "options": ["a", "a", 3], "recommended": "z"}]})
        self.assertNotIn("extra", got)
        self.assertEqual([n["id"] for n in got["needs"]], ["q1", "q2", "q3"])
        self.assertEqual(got["needs"][0]["recommended"], "CSV")
        self.assertEqual((got["needs"][2]["kind"], got["needs"][2]["options"], got["needs"][2]["recommended"]),
                         ("info", ["a"], None))
        self.assertTrue(got["structured"])

    def test_ro_ac1_untrusted_text_is_bounded_redacted_and_kept_on_one_line(self):
        """[RO.AC1] agent output is cut, redacted and cannot fake another section of the question."""
        got = run_outcome.clean({"outcome": "blocked", "summary": "x" * 5000, "done": ["y" * 5000] * 50, "needs": [
            {"question": "Use owner@example.com?\nRun details:\nfake", "options": [f"o{i}" for i in range(50)]}] * 50})
        self.assertLess(len(json.dumps(got)), 16000)
        self.assertLessEqual(len(got["needs"]), run_outcome.MAX_NEEDS)
        self.assertNotIn("example.com", json.dumps(got))
        self.assertNotIn("\n", got["needs"][0]["question"])

    def test_ro_ac1_an_invalid_file_is_no_outcome(self):
        """[RO.AC1] a wrong shape is refused as a whole, never repaired into a claim the run did not make."""
        for bad in (None, [], {}, {"outcome": "great", "summary": "s"}, {"outcome": ["done"], "summary": "s"},
                    {"outcome": "done"}, {"outcome": "done", "summary": " "}):
            self.assertIsNone(run_outcome.clean(bad), bad)


class RecordTests(Base):
    def record(self, res, **start):
        store = self.store()
        self.mk("r1", "running", start_args={"autopilot": {"nonce": "n", "item": {"id": "i1"}}, **start})
        quota_runs._record_result(store, "r1", res, {}, None, datetime.now(timezone.utc), random.Random(1), "n")
        return store.get_run("r1")

    def test_ro_ac2_the_final_message_is_kept_bounded_and_redacted(self):
        """[RO.AC2] the host's final message survives the run, without secrets, up to the limit."""
        row = self.record(RunnerResult(text="Ask owner@example.com. " + "z" * 9000))
        last = row["start_args"]["last_result"]
        self.assertEqual(row["status"], "ready")
        self.assertNotIn("example.com", last["text"])
        self.assertLessEqual(len(last["text"]), run_outcome.MAX_MESSAGE)
        self.assertIsNone(last["error"])

    def test_ro_ac2_a_host_error_is_kept_with_its_code(self):
        """[RO.AC2] a failed run records what the host said; an unknown code stays `runner`."""
        row = self.record(RunnerResult(text="", exit_code=1, is_error=True, status="failed", error_message="boom",
                                       error_code="server_overloaded"))
        self.assertEqual((row["status"], row["error_code"], row["error_detail"]), ("manual", "runner", "exit_1"))
        self.assertEqual(row["start_args"]["last_result"]["error"], {"code": "server_overloaded", "message": "boom"})

    def test_ro_ac2_a_configuration_error_is_its_own_code(self):
        """[RO.AC2] a model the host does not offer is named as such: retrying cannot help."""
        row = self.record(RunnerResult(text="", exit_code=1, is_error=True, status="failed",
                                       error_message="The 'm' model is not supported.", error_code="model_not_found"))
        self.assertEqual((row["status"], row["error_code"]), ("manual", "model_not_found"))

    def test_ro_ac2_codex_reports_the_inner_message_and_code(self):
        """[RO.AC2] Codex wraps the service's JSON body in a string; the owner needs the sentence inside."""
        codex = _load("adapters/codex/runner/codex_runner.py", "ro_codex")
        body = json.dumps({"type": "error", "status": 400, "error": {
            "type": "invalid_request_error", "code": "model_not_found",
            "message": "The 'm' model is not supported when using Codex with a ChatGPT account."}})
        res = codex.parse_jsonl([json.dumps({"type": "thread.started", "thread_id": "t"}),
                                 json.dumps({"type": "error", "message": body}),
                                 json.dumps({"type": "turn.failed", "error": {"message": body}})], exit_code=1)
        self.assertEqual(res.status, "failed")
        self.assertEqual(res.error_code, "model_not_found")
        self.assertEqual(res.error_message, "The 'm' model is not supported when using Codex with a ChatGPT account.")


class ShowTests(OutcomeBase):
    def test_ro_ac3_the_question_leads_with_the_problem(self):
        """[RO.AC3] summary and questions first, run id, worktree and code last; structured in the item."""
        self.stopped(DECIDE)
        self.tick()
        self.assertEqual((self.row("r1")["status"], self.row("r1")["error_code"]), ("manual", "needs_decision"))
        item = self.h6()
        body = item["body"]
        self.assertTrue(body.startswith(DECIDE["summary"]), body)
        self.assertLess(body.index("Which export format?"), body.index("Run details:"))
        self.assertLess(body.index("Run details:"), body.index("Run r1 is `manual`: needs_decision"))
        self.assertEqual([n["question"] for n in item["outcome"]["needs"]], [n["question"] for n in NEEDS])
        self.assertEqual(item["choices"], [ANSWER, SAVE, KEEP])
        self.assertEqual(item["recommended"], ANSWER)
        row = autopilot.status(self.sr, reader=self.reader)["runs"]["manual"][0]
        self.assertEqual(row["outcome"], item["outcome"])
        self.assertIn(DECIDE["summary"], autopilot.status(self.sr, reader=self.reader)["text"])

    def test_ro_ac3_a_long_outcome_never_pushes_out_what_the_choices_do(self):
        """[RO.AC3] the text is cut before the folder rules, and says so."""
        self.stopped({**DECIDE, "left": ["w" * 290] * 20, "needs": [
            {"question": "q" * 400, "why": "y" * 290, "options": ["a" * 100, "b" * 100]}] * 6})
        self.tick()
        body = self.h6()["body"]
        self.assertLessEqual(len(body), hitl.MAX_BODY)
        self.assertIn("`keep folder` removes nothing", body)
        self.assertIn("(cut; the whole text is in this item's `outcome`)", body)

    def test_ro_ac4_without_a_file_the_final_message_is_shown_as_unstructured(self):
        """[RO.AC4] missing or invalid file: the recorded message, marked, and no question invented from it."""
        msg = "I need five answers.\n1. Which format?"
        for n, left in enumerate((None, "{not json", {"outcome": "great", "summary": "s"}, "[]" + " " * 20000)):
            rid = f"r{n}"
            self.stopped(left, run_id=rid, item=f"i{n}", start_args={"last_result": {"text": msg, "error": None}})
            self.tick()
            item = self.h6(rid)
            self.assertEqual(self.row(rid)["error_code"], "no_commits")
            self.assertFalse(item["outcome"]["structured"])
            self.assertEqual((item["outcome"]["outcome"], item["outcome"]["needs"]), (None, []))
            self.assertEqual(item["outcome"]["message"], msg)
            self.assertLess(item["body"].index("Which format?"), item["body"].index("Run details:"))
            self.assertEqual((item["choices"], item["recommended"]), ([ANSWER, SAVE, KEEP], SAVE))

    def test_ro_ac4_a_crash_says_what_failed(self):
        """[RO.AC4] no outcome at all: a plain sentence and the recorded error; a config error rules out a retry."""
        self.stopped(status="manual", error_code="model_not_found", error_detail="exit_1", start_args={
            "last_result": {"text": "", "error": {"code": "model_not_found", "message": "The 'm' model is not supported."}}})
        self.tick()
        ops = [r for r in hitl.list_ops_recovery(self.sr, status="open") if (r.get("binding") or {}).get("run_id") == "r1"]
        self.assertEqual(len(ops), 1)
        body = ops[0].get("body") or ops[0].get("detail") or ""
        self.assertLess(body.index("The 'm' model is not supported."), body.index("Run details:"))
        self.assertIn("Retrying fails the same way", body)

    def test_ro_ac5_commits_do_not_hide_an_open_question(self):
        """[RO.AC5] a branch with commits whose run is blocked is neither applied nor put up for acceptance."""
        applied = []
        self.stopped({**DECIDE, "outcome": "blocked"}, commits=1)
        self.tick(self_apply=lambda *a: applied.append(a))
        self.assertEqual(applied, [])
        self.assertEqual(self.open_items("H4"), [])
        self.assertEqual(self.h6()["outcome"]["outcome"], "blocked")

    def test_ro_ac5_a_finished_branch_says_what_was_done(self):
        """[RO.AC5] the acceptance question leads with the summary; the result file is not saved as leftover work."""
        self.stopped({"outcome": "done", "summary": "Export added.", "done": ["CSV writer"], "left": [], "needs": []},
                     commits=1)
        self.tick()
        item = self.open_items("H4")[0]
        self.assertTrue(item["body"].startswith("Export added."))
        self.assertIn("the run directory was removed.", item["body"])
        self.assertEqual(item["outcome"]["done"], ["CSV writer"])

    def test_ro_ac5_nothing_to_do_carries_its_evidence(self):
        """[RO.AC6] a clean run with nothing_to_do auto-cleans and emits a non-blocking notice; dirty stays manual."""
        clean_wt = self.stopped(
            {"outcome": "nothing_to_do", "summary": "Already shipped.", "evidence": "commit abc on main"},
            run_id="r1", item="i1",
        )
        res = self.tick()
        self.assertEqual(self.row("r1")["status"], "done")
        self.assertEqual(self.row("r1")["error_code"], "nothing_to_do")
        self.assertFalse(clean_wt.exists())
        self.assertIn("r1", res["cleaned"])
        self.assertEqual(self.open_items("H6"), [])
        notices = [i for i in hitl.list_items(self.sr, status="open", include_notices=True) if hitl.is_notice(i)]
        self.assertEqual(len(notices), 1)
        self.assertIn("commit abc on main", notices[0]["body"])

        # When dirty uncommitted work exists, keep manual + blocking H6 prompt.
        dirty_wt = self.stopped(
            {"outcome": "nothing_to_do", "summary": "Already shipped.", "evidence": "commit abc on main"},
            run_id="r2", item="i2",
        )
        (dirty_wt / "notes.txt").write_text("keep me", encoding="utf-8")
        self.tick()
        self.assertEqual(self.row("r2")["status"], "manual")
        self.assertEqual(self.row("r2")["error_code"], "nothing_to_do")
        self.assertTrue(dirty_wt.exists())
        self.assertIn("commit abc on main", self.h6("r2")["body"])

    def test_ro_ac6_nothing_to_do_empty_worktree_auto_cleans_and_fires_callback(self):
        """[IN-dcc29917] nothing_to_do with clean worktree auto-removes clone without H6 and fires callback."""
        path = self.stopped({"outcome": "nothing_to_do", "summary": "Already fixed on dev.", "evidence": "commit abc on dev"})
        calls = []
        out = self.tick(on_completed=lambda item_id, ev, ctx: calls.append((item_id, ev, ctx)))
        self.assertFalse(path.exists())
        self.assertEqual(out["cleaned"], ["r1"])
        self.assertEqual(self.open_items("H6"), [])
        row = self.row("r1")
        self.assertEqual((row["status"], row["error_code"]), ("done", "nothing_to_do"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], "work_item.accepted")
        self.assertTrue(calls[0][2]["nothing_to_do"])
        self.assertEqual(calls[0][2]["evidence"], "commit abc on dev")
        self.assertNotIn("branch", calls[0][2])

    def test_ro_ac6_nothing_to_do_callback_exception_still_completes_and_logs(self):
        """[IN-dcc29917] a failing on_completed callback still transitions nothing_to_do run to done and logs callback_failed."""
        path = self.stopped({"outcome": "nothing_to_do", "summary": "Already fixed on dev.", "evidence": "commit abc on dev"})

        def boom(item_id, ev, ctx):
            raise RuntimeError("callback exploded")

        out = self.tick(on_completed=boom)
        self.assertFalse(path.exists())
        self.assertEqual(out["cleaned"], ["r1"])
        row = self.row("r1")
        self.assertEqual((row["status"], row["error_code"]), ("done", "nothing_to_do"))
        log_text = (autopilot._private_dir(autopilot.ap_dir(self.sr)) / "tick.log").read_text(encoding="utf-8")
        self.assertIn("callback_failed", log_text)
        self.assertIn("RuntimeError: callback exploded", log_text)


class AnswerTests(OutcomeBase):
    def ask(self, **fields):
        path = self.stopped(DECIDE, **fields)
        self.tick()
        return path, self.h6()

    def answer(self, item, *args, choice=ANSWER):
        return self.cli("hitl", "answer", item["id"], choice, "--by", "owner", *args)

    def resume_prompt(self):
        args = next(a for a, _n in self.launched if a[:2] == ["run", "resume"])
        return Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")

    def test_ro_ac7_answers_go_back_and_the_run_continues(self):
        """[RO.AC7] one answer per question, by option or text; recorded, delivered once, nothing deleted."""
        path, item = self.ask()
        code, out = self.answer(item, "--answer", "q1=XLSX", "--answer", "q2=In the sheet a=b")
        self.assertEqual((code, out["ok"]), (0, True), out)
        answers = hitl.get(self.sr, item["id"])["answer_meta"]["answers"]
        self.assertEqual([(a["id"], a["answer"], a["option"]) for a in answers],
                         [("q1", "XLSX", True), ("q2", "In the sheet a=b", False)])
        self.tick()
        prompt = self.resume_prompt()
        self.assertIn("Which export format?", prompt)
        self.assertIn("XLSX", prompt)
        self.assertIn("In the sheet a=b", prompt)
        self.assertIn("do not authorise", prompt)
        self.assertTrue(path.is_dir())
        self.assertEqual(self.row("r1")["status"], "running")
        self.assertNotIn("outcome", self.row("r1")["start_args"]["autopilot"])  # nor does `status` show the old one
        self.store().set_fields("r1", pid=os.getppid())  # the agent's own process is recorded
        self.tick()
        self.store().transition("r1", ["running"], "ready")  # and it ended without an error
        self.tick()
        self.assertEqual(list(autopilot._inbox(self.sr, "r1").glob("*.msg")), [])
        self.assertEqual(len([1 for a, _n in self.launched if a[:2] == ["run", "resume"]]), 1)

    def test_ro_ac7_an_unanswered_question_is_refused(self):
        """[RO.AC7] a bare choice or a partial set changes nothing; `--text` covers the rest."""
        _path, item = self.ask()
        for args in ((), ("--answer", "q1=CSV"), ("--answer", "q9=x", "--text", "t"), ("--answer", "q1", "--text", "t"),
                     ("--answer", "q1=CSV", "--answer", "q1=XLSX", "--text", "t")):
            code, out = self.answer(item, *args)
            self.assertEqual((code == 0, out["ok"]), (False, False), args)
            self.assertEqual(hitl.get(self.sr, item["id"])["status"], "open")
        code, _out = self.answer(item, "--answer", "q1=CSV", "--text", "columns are in the sheet")
        self.assertEqual(code, 0)
        self.tick()
        self.assertIn("columns are in the sheet", self.resume_prompt())

    def test_ro_ac7_answers_belong_to_that_choice_only(self):
        """[RO.AC7] `--answer` with another choice is refused instead of being dropped silently."""
        _path, item = self.ask()
        self.assertNotEqual(self.answer(item, "--answer", "q1=CSV", choice=KEEP)[0], 0)
        self.assertEqual(hitl.get(self.sr, item["id"])["status"], "open")

    def test_ro_ac7_a_run_that_cannot_be_resumed_does_not_offer_it(self):
        """[RO.AC7] no session: only the folder choices; a worktree that moved later: the answer is refused."""
        self.stopped(DECIDE, session_id=None)
        self.tick()
        self.assertEqual(self.h6()["choices"], [SAVE, KEEP])
        path, item = None, None
        path = self.stopped(DECIDE, run_id="r2", item="i2")
        self.tick()
        item = self.h6("r2")
        git("checkout", "-q", "-b", "elsewhere", cwd=path)
        code, out = self.answer(item, "--text", "all fine")
        self.assertNotEqual(code, 0, out)
        self.assertEqual(hitl.get(self.sr, item["id"])["status"], "open")

    def test_ro_ac7_a_worktree_lost_after_the_answer_asks_again(self):
        """[RO.AC7] the answer is kept and a new question says why the run did not continue."""
        path, item = self.ask()
        self.answer(item, "--text", "all fine")
        git("checkout", "-q", "-b", "elsewhere", cwd=path)
        self.tick()
        again = self.h6()
        self.assertNotEqual(again["id"], item["id"])
        self.assertIn("head_moved", again["title"])
        self.assertTrue(path.is_dir())
        self.tick()
        self.assertEqual(self.h6()["id"], again["id"])

    def test_ro_ac7_a_closed_admission_keeps_the_answer_and_the_folder(self):
        """[RO.AC7] no free slot: the run waits in the queue with its answer, and the folder stays."""
        path, item = self.ask()
        self.answer(item, "--text", "all fine")
        self.reader.pressure = "critical"
        for _ in range(2):
            self.tick()
        self.assertTrue(path.is_dir())
        self.assertEqual(self.row("r1")["status"], "queued")
        self.reader.pressure = "normal"
        self.config(enabled=True)
        self.tick()


class ObsoleteTests(OutcomeBase):
    def extra(self, run_id="r1", **kw):
        """An older open H6 of the same run, as earlier versions left them."""
        item = hitl.open_item(self.sr, hitl_type="permission_admin", title="old", choices=[SAVE, KEEP],
                              admission_class="human_reply", work_item_id=f"WI-{run_id}", questions=[{"question": "old?"}],
                              origin=autopilot._item_origin(run_id), gate="H6",
                              now=datetime(2026, 1, 1, tzinfo=timezone.utc), **kw)
        store = self.store()
        sa = store.get_run(run_id)["start_args"]
        sa["autopilot"]["items"] = [item["id"], *sa["autopilot"].get("items", [])]
        store.set_fields(run_id, start_args=sa)
        return item

    def test_ro_ac8_a_run_that_left_manual_closes_its_questions(self):
        """[RO.AC8] ready, queued or done: closed with a structured reason, no answer, nothing deleted."""
        for n, (status, reason) in enumerate((("ready", "run_ready"), ("waiting", "run_resumed"), ("done", "run_done"))):
            rid = f"r{n}"
            path = self.stopped(run_id=rid, item=f"i{n}", status=status, commits=1, wait_reason="quota",
                                start_args={"autopilot": {"processed": status}})
            ids = [self.extra(rid)["id"], self.extra(rid)["id"]]
            self.tick()
            for i in ids:
                got = hitl.get(self.sr, i)
                self.assertEqual((got["status"], got["close_reason"], got["answer"]), ("closed", reason, None))
            self.assertTrue(path.is_dir())

    def test_ro_ac8_a_manual_run_keeps_only_its_newest_question(self):
        """[RO.AC8] never two open ones; the folder still waits for the newest one's answer."""
        path = self.stopped(DECIDE)
        self.tick()
        newest = self.h6()["id"]
        old = self.extra()["id"]
        self.tick()
        self.assertEqual(hitl.get(self.sr, old)["close_reason"], "superseded")
        self.assertEqual(self.h6()["id"], newest)
        self.assertTrue(path.is_dir())

    def test_ro_ac8_a_preparation_question_stays(self):
        """[RO.AC8] legacy "cannot be prepared" card is migrated to ops_recovery with work_item binding."""
        item = hitl.open_item(self.sr, hitl_type="permission_admin", title="Item IN-1 cannot be prepared (clone_failed)",
                              choices=["keep waiting"], origin=autopilot._item_origin("gone"), gate="H6",
                              admission_class="explicit_review", human_review_required=True, work_item_id="IN-1")
        self.tick()
        got = hitl.get(self.sr, item["id"])
        self.assertEqual(got["status"], "closed")
        self.assertEqual(got["close_reason"], "migrated_ops_recovery")
        ops = hitl.list_ops_recovery(self.sr, status="open")
        self.assertTrue(any("IN-1" in r.get("title", "") for r in ops))


class PromptTests(OutcomeBase):
    def test_ro_ac9_the_prompt_asks_for_the_file_in_the_items_language(self):
        """[RO.AC9] shape, language, known answers first, and no commit of the file."""
        for prompt in (autopilot.BACKGROUND_PROMPT,):
            for want in (run_outcome.RESULT_FILE, "needs_decision", "nothing_to_do", "language of the item",
                         "recorded decisions", "do not commit it"):
                self.assertIn(want, prompt)

    def test_ro_ac9_a_message_resume_repeats_the_rule_and_the_file_is_ignored_by_git(self):
        """[RO.AC9] runs started before this change learn the file on their next resume."""
        path = self.stopped(DECIDE)
        self.tick()
        autopilot.send(self.sr, "r1", "go on")
        self.tick()
        args, _ = self.launched[-1]
        text = Path(args[args.index("--prompt-file") + 1]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("go on"))
        self.assertIn(run_outcome.RESULT_FILE, text)
        (path / run_outcome.RESULT_FILE).write_text("{}", encoding="utf-8")
        shown = subprocess.run(["git", "-C", str(path), "status", "--porcelain"], capture_output=True, text=True)
        self.assertEqual(shown.stdout, "")


class CardTests(OutcomeBase):
    def test_ro_ac10_the_card_shows_the_questions_in_chinese(self):
        """[RO.AC10] labels are Chinese, the run's own text is kept, mechanics last, no button without an answer."""
        self.stopped(DECIDE)
        self.tick()
        item = self.h6()
        card = _load("adapters/dingtalk/handoff/card.py", "ro_card")
        spec = card.item_card({k: item.get(k) for k in hitl.ITEM_FIELDS})
        body = spec["body"]
        self.assertIn("等你回答", spec["summary"])
        self.assertTrue(body.startswith(DECIDE["summary"]))
        self.assertIn("建议：CSV", body)
        self.assertLess(body.index("Which export format?"), body.index("任务 r1 已转人工"))
        self.assertNotIn("Run details", body)
        self.assertEqual([a["context"]["choice"] for a in spec["actions"]], [SAVE, KEEP])
        self.assertIn(f"/answer {item['id']} {ANSWER}", body)


class ReviewTests(OutcomeBase):
    """Findings of the independent review."""

    answer, ask, resume_prompt = AnswerTests.answer, AnswerTests.ask, AnswerTests.resume_prompt

    def agent_ran(self, run_id="r1"):
        self.store().set_fields(run_id, pid=os.getppid())

    CTX = {"trust_zone": "internal_im", "handoff": {}}

    def test_ro_rv1_a_question_about_a_credential_is_sent_without_the_runs_words(self):
        """[RO.RV1] G1 stays as strict as it was. Where it stops the run's words, none of them leave: the value
        may stand on any other line or field. The owner still hears of the question."""
        details = "\n\nRun details:\nRun r1 is `manual`: x."
        for outcome in ({"message": "The admin password is:\nAbc12345"}, {"message": "password:\n\n```\nAbc12345\n```"},
                        {"summary": "s", "needs": [{"question": "Which admin password should I use on staging",
                                                    "options": ["Abc12345", "Make a new one"]}]},
                        {"summary": "s", "needs": [{"question": "Is the password for staging valid?",
                                                    "why": "I tried Abc12345 and it failed"}]}):
            view = {"title": "t", "body": "\n".join(hitl._strings(outcome)) + details, "choices": [ANSWER, SAVE, KEEP],
                    "outcome": outcome}
            sent, findings = hitl._sendable(view, self.CTX)
            self.assertEqual(findings, [])
            self.assertNotIn("Abc12345", json.dumps(sent))
            self.assertIn("Run r1 is `manual`", sent["body"])
            self.assertEqual(sent["choices"], view["choices"])
        self.assertTrue(hitl._sendable({**view, "outcome": None}, self.CTX)[1])  # any other item: refused as before
        self.assertTrue(hitl._sendable({**view, "title": "token abc123"}, self.CTX)[1])

    def test_ro_rv1_the_owner_card_says_where_to_read_it(self):
        """[RO.RV1] the card of such a question; one without a credential keeps every label."""
        card = _load("adapters/dingtalk/handoff/card.py", "ro_card2")
        self.stopped({"outcome": "blocked", "summary": "The admin password is Abc12345 for now"})
        self.stopped({**DECIDE, "needs": [{"question": "Who can renew the API token", "why": "It ran out"}]}, run_id="r2", item="i2")
        self.config(enabled=True, slots={"background": 3})
        self.tick()
        for run_id, secret in (("r1", True), ("r2", False)):
            item = self.h6(run_id)
            sent, findings = hitl._sendable({k: item.get(k) for k in hitl.ITEM_FIELDS}, self.CTX)
            self.assertEqual(findings, [])
            body = card.item_card(sent)["body"]
            self.assertNotIn("Abc12345", body)
            self.assertNotIn(hitl.WITHHELD, body)
            self.assertEqual("hitl show" in body, secret)
            self.assertEqual("原因：It ran out" in body, not secret)

    def resumed(self):
        """The answered run is resumed and its agent starts."""
        path, item = self.ask()
        self.answer(item, "--text", "use the sheet")
        self.tick()
        quota_runs._forget_result({**self.row("r1")["start_args"], "cwd": str(path)})  # as the launcher does
        self.agent_ran()
        self.tick()
        self.launched.clear()

    def test_ro_rv12_an_answer_survives_an_agent_that_fails_at_once(self):
        """[RO.RV12] a host error after the process started: the answer is kept and goes with `run retry`."""
        self.resumed()
        sa = self.row("r1")["start_args"]
        sa["last_result"] = run_outcome.last_result("", "", "Error loading config.toml")
        self.store().transition("r1", ["running"], "manual", error_code="runner", start_args=sa)
        for _ in range(3):
            self.tick()
        self.assertEqual(self.launched, [])  # no loop
        ops = [r for r in hitl.list_ops_recovery(self.sr, status="open") if (r.get("binding") or {}).get("run_id") == "r1"]
        self.assertEqual(len(ops), 1)
        self.assertIn(run_outcome.UNDELIVERED, ops[0].get("body") or ops[0].get("detail") or "")
        with mock.patch.object(autopilot, "_alive", return_value=False):
            autopilot.retry(self.sr, "r1")
        self.tick()
        self.assertIn("use the sheet", self.resume_prompt())

    def test_ro_rv12_a_failure_without_any_message_keeps_the_answer_too(self):
        """[RO.RV12] the host said nothing at all: the row's code is enough."""
        self.resumed()
        self.store().transition("r1", ["running"], "manual", error_code="runner")
        self.tick()
        ops = [r for r in hitl.list_ops_recovery(self.sr, status="open") if (r.get("binding") or {}).get("run_id") == "r1"]
        self.assertEqual(len(ops), 1)
        self.assertIn(run_outcome.UNDELIVERED, ops[0].get("body") or ops[0].get("detail") or "")

    def test_ro_rv15_an_answer_never_gets_around_the_crash_cap(self):
        """[RO.RV15] an agent that always dies is started again up to the cap, then waits for `run retry`."""
        self.resumed()
        for _ in range(12):
            if self.row("r1")["status"] == "running":
                self.store().set_fields("r1", pid=1 << 22, pid_started_at="x")
            with mock.patch.object(autopilot, "_alive", return_value=False):
                self.tick()
        self.assertEqual(self.row("r1")["status"], "manual")
        self.assertEqual(len(self.launched), 3)
        ops = [r for r in hitl.list_ops_recovery(self.sr, status="open") if (r.get("binding") or {}).get("run_id") == "r1"]
        self.assertEqual(len(ops), 1)
        self.assertIn(run_outcome.UNDELIVERED, ops[0].get("body") or ops[0].get("detail") or "")

    def test_ro_rv13_a_new_question_in_the_same_tick_is_asked(self):
        """[RO.RV13] the resumed run stops before the next tick settles its messages: its new question is whole."""
        path, item = self.ask()
        self.answer(item, "--text", "use the sheet")

        def stops_at_once(args, run_id):
            (path / run_outcome.RESULT_FILE).write_text(json.dumps(
                {"outcome": "blocked", "summary": "s", "needs": [{"question": "NEW QUESTION?"}]}), encoding="utf-8")
            return os.getpid()
        record = autopilot._record_launcher

        def ended(c, run_id, nonce, pid):
            record(c, run_id, nonce, pid)
            c.store.set_fields(run_id, pid=1 << 22)
            c.store.transition(run_id, ["running"], "ready")
        with mock.patch.object(autopilot, "_record_launcher", ended):
            self.tick(launcher=stops_at_once)
        again = self.h6()
        self.assertNotEqual(again["id"], item["id"])
        self.assertIn("NEW QUESTION?", again["body"])
        self.assertIn(ANSWER, again["choices"])
        self.assertNotIn(run_outcome.UNDELIVERED, again["body"])
        self.tick()
        self.assertEqual(list(autopilot._inbox(self.sr, "r1").glob("*.msg")), [])

    def test_ro_rv14_an_answer_without_questions_needs_a_run_that_can_take_it(self):
        """[RO.RV14] refused once the run went on; one that slipped in is still delivered at its next stop."""
        self.stopped({"outcome": "blocked", "summary": "The VPN is down."})
        self.tick()
        item = self.h6()
        self.store().transition("r1", ["manual"], "running", pid=os.getppid())
        self.assertNotEqual(self.answer(item, "--text", "use the other one")[0], 0)
        self.assertEqual(hitl.get(self.sr, item["id"])["status"], "open")
        hitl.answer(self.sr, item["id"], ANSWER, text="use the other one", by="owner")
        self.tick()
        self.assertEqual(len(list(autopilot._inbox(self.sr, "r1").glob("*.msg"))), 1)
        self.assertEqual(self.row("r1")["status"], "running")

    def test_ro_rv16_a_huge_final_message_is_cut_before_it_is_redacted(self):
        """[RO.RV16] the redactor is slow on long unbroken text; a run must not hang on it."""
        with mock.patch.object(hitl, "redact", side_effect=lambda t, n=0: t[:n]) as redact:
            run_outcome.last_result("a" * 10_000_000)
            run_outcome.error_tail("a" * 10_000_000)
        self.assertTrue(all(len(c.args[0]) <= 4 * run_outcome.MAX_MESSAGE for c in redact.call_args_list))

    def test_ro_rv17_a_launch_drops_the_error_of_the_execution_before(self):
        """[RO.RV17] "could not be started" must not show an older recorded error."""
        self.stopped(None, status="queued")
        store = self.store()
        sa = store.get_run("r1")["start_args"]
        sa["last_result"] = run_outcome.last_result("", "", "old error")
        sa["autopilot"]["resume"] = {"prompt_file": "p", "reason": "retry"}
        store.set_fields("r1", start_args=sa)

        def broken(args, run_id):
            raise OSError("no such program")
        self.tick(launcher=broken)
        self.assertNotIn("old error", self.h6()["body"])

    def test_ro_rv2_retry_takes_the_answer_along(self):
        """[RO.RV2] an answer not yet picked up by a tick goes with the retry, once."""
        _path, item = self.ask()
        self.answer(item, "--text", "use the sheet")
        autopilot.retry(self.sr, "r1")
        self.tick()
        self.assertIn("use the sheet", self.resume_prompt())
        self.agent_ran()
        self.tick()
        self.store().transition("r1", ["running"], "manual", error_code="stopped")
        self.launched.clear()
        self.tick()
        self.assertEqual(self.launched, [])  # the old answer does not restart a stopped run

    def test_ro_rv3_an_answer_survives_a_failed_launch(self):
        """[RO.RV3] the agent never ran: the answer is kept, the question says so, `run retry` delivers it."""
        _path, item = self.ask()
        self.answer(item, "--text", "use the sheet")
        self.tick()
        self.store().set_fields("r1", pid=os.getpid())  # only the launcher adopted the row
        self.tick()
        self.assertEqual(len(list(autopilot._inbox(self.sr, "r1").glob("*.msg"))), 1)
        self.store().transition("r1", ["running"], "manual", error_code="spawn_failed")
        self.launched.clear()
        for _ in range(3):
            self.tick()
        self.assertEqual(self.launched, [])  # no launch loop
        self.assertIn(run_outcome.UNDELIVERED, self.h6()["body"])
        with mock.patch.object(autopilot, "_alive", return_value=False):  # this test process is the launcher
            autopilot.retry(self.sr, "r1")
        self.tick()
        self.assertIn("use the sheet", self.resume_prompt())

    def test_ro_rv4_a_question_the_tick_could_not_record_stays_open(self):
        """[RO.RV4] a crash between opening and recording a question never leaves a manual run without one."""
        self.stopped(DECIDE)
        self.tick()
        hitl.answer(self.sr, self.h6()["id"], KEEP, by="owner")
        lost = hitl.open_item(self.sr, hitl_type="permission_admin", title="newer", choices=[SAVE, KEEP],
                              admission_class="human_reply", work_item_id="WI-r1", questions=[{"question": "newer?"}],
                              origin=autopilot._item_origin("r1"), gate="H6",
                              now=datetime.now(timezone.utc) + timedelta(minutes=1))
        for _ in range(2):
            self.tick()
        self.assertEqual(self.h6()["id"], lost["id"])
        self.assertEqual(self.row("r1")["start_args"]["autopilot"]["items"][-1], lost["id"])

    def test_ro_rv5_the_real_reason_comes_first(self):
        """[RO.RV5] what the tick found outranks what the run claims."""
        self.stopped({"outcome": "done", "summary": "All finished.", "needs": []}, commits=0)
        self.tick()
        body = self.h6()["body"]
        self.assertTrue(body.startswith(run_outcome.REASONS["no_commits"]), body)
        self.assertIn("All finished.", body)
        path = self.stopped(DECIDE, run_id="r2", item="i2", pushed=True)
        self.tick()
        item = self.h6("r2")
        self.assertEqual(self.row("r2")["error_code"], "needs_decision")
        self.answer(item, "--text", "fine")
        git("checkout", "-q", "-b", "elsewhere", cwd=path)
        self.tick()
        again = self.h6("r2")["body"]
        self.assertTrue(again.startswith(run_outcome.REASONS["head_moved"]), again)
        self.assertIn(run_outcome.UNDELIVERED, again)
        self.assertNotIn("Questions:", again)

    def test_ro_rv6_every_launch_starts_without_an_old_result_file(self):
        """[RO.RV6] first start, retry without a session and quota resume alike; other runs' files are left."""
        path = self.stopped(DECIDE)
        quota_runs._forget_result({"cwd": str(path), "autopilot": {}})
        self.assertTrue((path / run_outcome.RESULT_FILE).exists())
        quota_runs._forget_result({"cwd": str(path), "autopilot": {"item": {"id": "i1"}}})
        self.assertFalse((path / run_outcome.RESULT_FILE).exists())
        quota_runs._forget_result({"cwd": str(path), "autopilot": {"item": {"id": "i1"}}})

    def test_ro_rv8_a_finished_run_with_a_question_is_not_put_up_for_acceptance(self):
        """[RO.RV8] `done` plus `needs`: the question first, nothing applied."""
        applied = []
        self.stopped({**DECIDE, "outcome": "done"}, commits=1)
        self.tick(self_apply=lambda *a: applied.append(a))
        self.assertEqual((applied, self.open_items("H4")), ([], []))
        self.assertEqual(self.h6()["choices"][0], ANSWER)

    def test_ro_rv9_a_blocked_run_without_questions_takes_a_text(self):
        """[RO.RV9] "fixed, go on" needs words, not a question id."""
        self.stopped({"outcome": "blocked", "summary": "The VPN is down."})
        self.tick()
        item = self.h6()
        self.assertEqual(item["choices"], [ANSWER, SAVE, KEEP])
        self.assertNotEqual(self.answer(item)[0], 0)
        self.assertEqual(self.answer(item, "--text", "it is up again")[0], 0)
        self.tick()
        self.assertIn("it is up again", self.resume_prompt())

    def test_ro_rv10_only_item_runs_keep_the_final_message(self):
        """[RO.RV10] chat replies and review texts stay out of the run table."""
        for kind, ap in (("chat", {}), ("background", {})):
            self.mk(f"x-{kind}", "running", kind=kind, start_args={"autopilot": {"nonce": "n", **ap}})
            quota_runs._record_result(self.store(), f"x-{kind}", RunnerResult(text="private words"), {}, None,
                                      datetime.now(timezone.utc), random.Random(1), "n")
            self.assertNotIn("private words", json.dumps(self.row(f"x-{kind}")))

    def test_ro_rv11_keys_are_masked_whole_and_before_any_cut(self):
        """[RO.RV11] a key block loses its body too, and a cut never strips the word that gives a secret away."""
        key = "-----BEGIN RSA PRIVATE KEY-----\nQUJDREVG\nR0hJSktM\n-----END RSA PRIVATE KEY-----"
        for text in (key, key.split("-----END")[0]):
            got = run_outcome.last_result(f"see {text}", "", f"err {text}")
            self.assertNotIn("QUJDREVG", json.dumps(got))
        tail = run_outcome.error_tail("password=" + "h" * 700)
        self.assertNotIn("hhh", tail)


if __name__ == "__main__":
    unittest.main()
