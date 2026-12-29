"""DingTalk owner cards (requirement IN-9691ebe6): HITL item -> shared card spec, `notify` sender, receipts.

Python only builds spec dicts; the user-visible text form is rendered by `dws dev connect notify`.

[DC.AC1] item -> spec golden fixtures (choices, quick replies, each autopilot hitl_type, intake push/overview, feedback)
[DC.AC2] sender.send_card argv, stdin spec, G1 redaction of every string field, failures
[DC.AC3] outlet.parse_card_action accepts {event, context}
[DC.AC4] outlet.send uses the card path; receipt carries degraded "text" only when dws fell back
[DC.AC5] contract: `dws dev connect notify --dry-run` accepts every fixture (needs DWS_BIN)

Golden fixtures live in dev/tests/fixtures/dingtalk_cards/*.json as {"item": ..., "spec": ...};
set LOOME_UPDATE_GOLDEN=1 to rewrite the "spec" parts, then review the diff.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "dev" / "tests" / "fixtures" / "dingtalk_cards"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


card = _load("adapters/dingtalk/handoff/card.py", "dt_card")
sender = _load("adapters/dingtalk/handoff/sender.py", "dt_sender_cards")
outlet = _load("adapters/dingtalk/handoff/outlet.py", "dt_outlet_cards")

CTX = {"owner_dm": {"adapter": "dingtalk", "target": "staff-1"},
       "settings": {"robot_code": "ROBOT1", "unified_app_id": "APP1"}}
# `dws dev connect notify` prints the unified result envelope; the result is under "data".
OK_OUT = json.dumps({"ok": True, "outcome": "success",
                     "data": {"success": True, "delivered": "card", "outTrackIds": ["dws_owner_1"]}})


def fixtures():
    return sorted(FIXTURES.glob("*.json"))


class SpecGoldenTests(unittest.TestCase):
    def test_fixtures_exist_for_every_kind(self):  # [DC.AC1]
        names = {p.stem for p in fixtures()}
        for want in ("choices", "quick_replies", "free_text", "autopilot_h6", "autopilot_h4", "autopilot_gate",
                     "autopilot_prepare", "autopilot_repro", "autopilot_repro_changed", "intake_push", "intake_push_blocked",
                     "intake_overview", "intake_overview_declined", "feedback_notice"):
            self.assertIn(want, names)

    def test_item_to_spec_matches_golden(self):  # [DC.AC1]
        for path in fixtures():
            data = json.loads(path.read_text(encoding="utf-8"))
            spec = card.item_card(data["item"])
            if os.environ.get("LOOME_UPDATE_GOLDEN") == "1":
                data["spec"] = spec
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(spec, data["spec"], path.name)

    def test_every_golden_spec_meets_the_contract_limits(self):  # [DC.AC1]
        for path in fixtures():
            spec = json.loads(path.read_text(encoding="utf-8"))["spec"]
            self.assertEqual(spec["v"], 1)
            self.assertLessEqual(len(spec["summary"]), 40, path.name)
            self.assertFalse(spec["summary"].endswith("。"))
            self.assertLessEqual(len(spec.get("body", "")), 6000)
            self.assertLessEqual(len(spec.get("facts", [])), 20)
            self.assertLessEqual(len(spec.get("actions", [])), 6)
            for a in spec.get("actions", []):
                self.assertLessEqual(len(a["label"]), 12, a)
                self.assertRegex(a["event"], r"^[a-z][a-z0-9_.]{0,31}$")
                self.assertLessEqual(len(a["context"]), 8)
                for v in a["context"].values():
                    self.assertIsInstance(v, str)
                    self.assertLessEqual(len(v), card.CONTEXT_VALUE_MAX)
            for f in spec.get("facts", []):
                self.assertNotIn("\n", f["value"])
            self.assertNotRegex(spec.get("body", ""), r"(?m)^#{1,6} ")
            self.assertLessEqual(set(spec), {"v", "category", "summary", "status", "body", "facts", "actions", "footer"})

    def test_choices_recommended_is_primary_and_suffixed(self):  # [DC.AC1]
        it = {"id": "H-0a1b2c3d", "hitl_type": "triage_decision", "title": "Ship it?", "body": "b",
              "choices": ["a", "b"], "recommended": "b", "deadline": "2026-12-09 10:00", "quick_replies": []}
        spec = card.item_card(it)
        self.assertEqual(spec["category"], "待你决定")
        self.assertEqual([a["label"] for a in spec["actions"]], ["a", "b（建议）"])
        self.assertEqual([a["style"] for a in spec["actions"]], ["default", "primary"])
        self.assertEqual(spec["actions"][1]["context"], {"hitl_id": "H-0a1b2c3d", "choice": "b"})
        self.assertEqual(spec["facts"], [{"key": "截止", "value": "2026-12-09 10:00"}])
        self.assertEqual(spec["footer"], {"hint": "也可以回复「H-0a1b2c3d 选项」"})

    def test_overlong_fields_are_clamped_not_rejected(self):  # [DC.AC1]
        it = {"id": "H-0a1b2c3d", "hitl_type": "clarification", "title": "t" * 100, "body": "x" * 7000,
              "choices": [f"choice-number-{i}" for i in range(9)], "recommended": None, "quick_replies": []}
        spec = card.item_card(it)
        self.assertLessEqual(len(spec["summary"]), 40)
        self.assertLessEqual(len(spec["body"]), 6000)
        self.assertEqual(len(spec["actions"]), 6)
        self.assertTrue(all(len(a["label"]) <= 12 for a in spec["actions"]))

    def test_heading_lines_in_body_are_neutralised(self):  # [DC.AC1]
        it = {"id": "H-0a1b2c3d", "hitl_type": "clarification", "title": "t", "body": "# Title\nok\n### x",
              "choices": [], "quick_replies": []}
        self.assertNotRegex(card.item_card(it)["body"], r"(?m)^#{1,6} ")


class SenderCardTests(unittest.TestCase):
    def run_cmd(self, out=OK_OUT, rc=0, err=""):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return SimpleNamespace(returncode=rc, stdout=out, stderr=err)
        return run, calls

    def spec(self, **over):
        return {"v": 1, "summary": "s", **over}

    def test_argv_and_stdin(self):  # [DC.AC2]
        run, calls = self.run_cmd()
        res = sender.send_card(self.spec(), "staff-1", "ROBOT1", "APP1", run_cmd=run, dws_bin="dws")
        cmd, kw = calls[0]
        self.assertEqual(cmd, ["dws", "dev", "connect", "notify", "--robot-code=ROBOT1", "--users=staff-1",
                               "--unified-app-id=APP1", "--spec=-", "--format=json"])
        self.assertEqual(json.loads(kw["input"]), self.spec())
        self.assertEqual((res["ok"], res["delivered"], res["external_ref"]), (True, "card", "dws_owner_1"))

    def test_without_app_id_and_dry_run(self):  # [DC.AC2]
        run, calls = self.run_cmd()
        sender.send_card(self.spec(), "staff-1", "ROBOT1", None, run_cmd=run, dws_bin="dws", dry_run=True)
        self.assertNotIn("--unified-app-id", " ".join(calls[0][0]))
        self.assertEqual(calls[0][0][-1], "--dry-run")

    def test_every_string_field_is_redacted_but_structure_is_kept(self):  # [DC.AC2]
        run, calls = self.run_cmd()
        secret = "token=abcd1234efgh5678ijkl9012mnop3456"
        mail = "a.b@example.com"
        spec = {"v": 1, "category": f"c {mail}", "summary": f"s {mail}", "status": {"level": "warn", "text": secret},
                "body": f"b {secret}", "facts": [{"key": mail, "value": secret}],
                "actions": [{"label": mail, "event": "reply", "context": {"text": secret}, "style": "default",
                             "text": secret}],
                "footer": {"ref": mail, "hint": secret}}
        sender.send_card(spec, "staff-1", "R", "A", run_cmd=run, dws_bin="dws")
        sent = calls[0][1]["input"]
        self.assertNotIn("example.com", sent)
        self.assertNotIn("abcd1234", sent)
        data = json.loads(sent)
        self.assertEqual(data["v"], 1)
        self.assertEqual(data["status"]["level"], "warn")
        self.assertEqual(data["actions"][0]["event"], "reply")
        self.assertEqual(data["actions"][0]["style"], "default")
        self.assertIn("<redacted>", data["actions"][0]["context"]["text"])
        self.assertEqual(spec["body"], f"b {secret}")  # the caller's spec is not mutated

    def test_failures_raise(self):  # [DC.AC2]
        for out, rc, err in ((OK_OUT, 3, '{"error": {"category": "validation"}}'), ("", 1, "boom"),
                             (json.dumps({"ok": True, "data": {"success": False}}), 0, ""),
                             (json.dumps({"ok": False, "outcome": "failure"}), 0, ""),
                             (json.dumps({"success": True, "delivered": "card"}), 0, "")):
            run, _ = self.run_cmd(out, rc, err)
            with self.assertRaises(sender.HandoffError):
                sender.send_card(self.spec(), "staff-1", "R", "A", run_cmd=run, dws_bin="dws")
        run, _ = self.run_cmd()
        for bad in ("-x", ""):
            with self.assertRaises(sender.HandoffError):
                sender.send_card(self.spec(), bad, "R", "A", run_cmd=run, dws_bin="dws")
        with self.assertRaises(sender.HandoffError):
            sender.send_card(self.spec(), "u", "--bad", "A", run_cmd=run, dws_bin="dws")
        with self.assertRaises(sender.HandoffError):
            sender.send_card(self.spec(), "u", "R", "--bad", run_cmd=run, dws_bin="dws")

    def test_timeout_raises(self):  # [DC.AC2]
        def slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
        with self.assertRaises(sender.HandoffError):
            sender.send_card(self.spec(), "u", "R", "A", run_cmd=slow, dws_bin="dws")


class OutletCardTests(unittest.TestCase):
    ITEM = {"id": "H-0a1b2c3d", "hitl_type": "permission_admin", "title": "Push branch?", "body": "b",
            "choices": ["yes", "no"], "recommended": "no", "deadline": None, "urgency": "blocking",
            "quick_replies": []}

    def test_parse_card_action_accepts_event_and_context(self):  # [DC.AC3]
        ctx = {"hitl_id": "H-0a1b2c3d", "choice": "yes"}
        want = ("H-0a1b2c3d", "yes")
        self.assertEqual(outlet.parse_card_action({"event": "hitl_answer", "context": ctx}), want)
        self.assertEqual(outlet.parse_card_action({"event": "hitl_answer", "context": json.dumps(ctx)}), want)
        self.assertEqual(outlet.parse_card_action(json.dumps({"event": "hitl_answer", "context": ctx})), want)
        for bad in ({"event": "reply", "context": {"text": "hi"}}, {"event": "hitl_answer", "context": {}},
                    {"event": "hitl_answer"}):
            with self.assertRaises(ValueError):
                outlet.parse_card_action(bad)

    def test_send_goes_through_notify_with_the_card_spec(self):  # [DC.AC4]
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return SimpleNamespace(returncode=0, stdout=OK_OUT, stderr="")
        rec = outlet.send(self.ITEM, CTX, run_cmd=run)
        cmd, kw = calls[0]
        self.assertEqual(cmd[1:4], ["dev", "connect", "notify"])
        for flag in ("--robot-code=ROBOT1", "--users=staff-1", "--unified-app-id=APP1"):
            self.assertIn(flag, cmd)
        self.assertEqual(json.loads(kw["input"])["actions"][1]["context"], {"hitl_id": "H-0a1b2c3d", "choice": "no"})
        self.assertEqual(rec, {"ok": True, "external_ref": "dws_owner_1", "delivered": "card"})
        self.assertNotIn("degraded", rec)

    def test_receipt_is_degraded_only_when_dws_fell_back_to_text(self):  # [DC.AC4]
        text_out = json.dumps({"ok": True, "outcome": "success",
                               "data": {"success": True, "delivered": "text", "outTrackIds": [], "fallback": "card failed"}})
        rec = outlet.send(self.ITEM, CTX, run_cmd=lambda c, **k: SimpleNamespace(returncode=0, stdout=text_out, stderr=""))
        self.assertEqual((rec["ok"], rec["degraded"], rec["delivered"]), (True, "text", "text"))
        self.assertIsNone(rec["external_ref"])

    def test_dws_bin_setting_picks_the_binary(self):
        # Deploy 2026-12-09: the `dws` on PATH can be an upstream build without `dev connect notify`;
        # `outlet_settings.dingtalk.dws_bin` names the bot's build.
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout=OK_OUT, stderr="")
        ctx = {"owner_dm": CTX["owner_dm"], "settings": {**CTX["settings"], "dws_bin": "/opt/bot/dws-with-router"}}
        self.assertTrue(outlet.send(self.ITEM, ctx, run_cmd=run)["ok"])
        self.assertEqual(calls[0][0], "/opt/bot/dws-with-router")

    def test_send_without_app_id_still_sends_and_failures_are_receipts(self):  # [DC.AC4]
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout=OK_OUT, stderr="")
        ctx = {"owner_dm": CTX["owner_dm"], "settings": {"robot_code": "R"}}
        self.assertTrue(outlet.send(self.ITEM, ctx, run_cmd=run)["ok"])
        self.assertFalse(any(p.startswith("--unified-app-id") for p in calls[0]))
        self.assertFalse(outlet.send(self.ITEM, {"owner_dm": CTX["owner_dm"]}, run_cmd=run)["ok"])  # no robot code
        self.assertFalse(outlet.send(self.ITEM, {"owner_dm": None}, run_cmd=run)["ok"])
        bad = outlet.send(self.ITEM, CTX, run_cmd=lambda c, **k: SimpleNamespace(returncode=1, stdout="", stderr="no"))
        self.assertFalse(bad["ok"])


@unittest.skipUnless(os.environ.get("DWS_BIN"), "DWS_BIN not set: the `dws dev connect notify --dry-run` contract test is skipped")
class DwsContractTests(unittest.TestCase):
    def test_dws_accepts_every_fixture_spec(self):  # [DC.AC5]
        for path in fixtures():
            spec = json.loads(path.read_text(encoding="utf-8"))["spec"]
            proc = subprocess.run(
                [os.environ["DWS_BIN"], "dev", "connect", "notify", "--robot-code=R", "--users=u1", "--spec=-",
                 "--format=json", "--dry-run"], input=json.dumps(spec, ensure_ascii=False),
                capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, f"{path.name}: {proc.stderr or proc.stdout}")



# --- review fixes ------------------------------------------------------------------------------

def _bad_spec_reasons(spec):
    """The dws validation rules (internal/helpers/owner_card.go) that item cards can break."""
    out = []
    if not spec.get("summary", "").strip() or "\n" in spec["summary"] or "\r" in spec["summary"]:
        out.append("summary")
    in_code = False
    for line in spec.get("body", "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if re.match(r"^\s{0,3}```", line):
            in_code = not in_code
        elif not in_code and re.match(r"^\s{0,3}#{1,6}(\s|$)", line):
            out.append("heading")
    for f in spec.get("facts", []):
        if not f["key"].strip() or not f["value"].strip() or "\n" in f["value"] + f["key"]:
            out.append("fact")
    for a in spec.get("actions", []):
        for field in ("label", "text"):
            if not a[field].strip() or "\n" in a[field] or "\r" in a[field] or len(a[field]) > (12 if field == "label" else 1024):
                out.append(f"action.{field}")
        if a["event"] == "reply" and not a["context"].get("text", "").strip():
            out.append("reply text")
    return out


NASTY_BODIES = ["  # indented", "   ### three spaces", "#", "##", "ok\r# crlf heading\r\nnext", "a\r\n#\r\nb",
                "```\n# inside fence\n```\nafter", "# #  # nested"]


def _item(**over):
    base = {"id": "H-0a1b2c3d", "hitl_type": "triage_decision", "title": "t", "body": "", "choices": [],
            "recommended": None, "deadline": None, "urgency": "normal", "quick_replies": []}
    base.update(over)
    return base


class ReviewFixTests(unittest.TestCase):
    def test_headings_follow_the_dws_rule(self):  # review 1, 7
        for body in NASTY_BODIES:
            spec = card.item_card(_item(body=body))
            self.assertEqual(_bad_spec_reasons(spec), [], (body, spec.get("body")))
        fenced = card.item_card(_item(body="```\n# inside fence\n```\nafter"))["body"]
        self.assertIn("# inside fence", fenced)  # fenced code is left untouched
        self.assertEqual(card.item_card(_item(body="  # indented\ntext"))["body"], "indented\ntext")
        self.assertEqual(card.item_card(_item(body="#hashtag"))["body"], "#hashtag")  # not a heading

    def test_actions_and_summary_follow_the_dws_rules(self):  # review 7
        nasty = _item(title="。", choices=["a\nb", " ", "c"], recommended="a\nb",
                      quick_replies=[])
        spec = card.item_card(nasty)
        self.assertEqual(_bad_spec_reasons(spec), [])
        self.assertTrue(spec["summary"].strip())
        q = card.item_card(_item(title="\n", quick_replies=[{"label": " ", "text": "x\ny"}, {"label": "ok", "text": " "}]))
        self.assertEqual(_bad_spec_reasons(q), [])
        self.assertEqual([a["text"] for a in q["actions"]], ["x y"])

    def test_more_than_six_choices_keep_the_recommended_one_and_list_all(self):  # review 3
        choices = [f"opt{i}" for i in range(9)]
        spec = card.item_card(_item(choices=choices, recommended="opt8", body="b"))
        self.assertEqual(len(spec["actions"]), 6)
        self.assertIn("opt8", [a["context"]["choice"] for a in spec["actions"]])
        self.assertEqual([a["style"] for a in spec["actions"]].count("primary"), 1)
        for c in choices:
            self.assertIn(c, spec["body"])
        self.assertTrue(spec["body"].startswith("b"))

    def test_more_than_six_quick_replies_are_listed(self):  # review 3
        quick = [{"label": f"r{i}", "text": f"IN-1 r{i}"} for i in range(8)]
        spec = card.item_card(_item(quick_replies=quick))
        self.assertEqual(len(spec["actions"]), 6)
        self.assertIn("IN-1 r7", spec["body"])
        self.assertIn("IN-1 r6", spec["body"])
        self.assertNotIn("IN-1 r0", spec["body"])  # shown as buttons
        over = card.item_card(_item(quick_replies=[{"label": "x", "text": "y" * 1100}]))
        self.assertNotIn("actions", over)
        self.assertIn("y" * 50, over["body"])

    def test_recommended_label_is_not_clamped_twice(self):  # review 4
        spec = card.item_card(_item(choices=["rebase first", "x"], recommended="rebase first"))
        label = spec["actions"][0]["label"]
        self.assertEqual(len(label), 12)
        self.assertTrue(label.endswith("（建议）"))
        self.assertEqual(label, "rebase …（建议）")
        short = card.item_card(_item(choices=["abc"], recommended="abc"))["actions"][0]["label"]
        self.assertEqual(short, "abc（建议）")

    def test_parse_card_action_event_and_context_precedence(self):  # review 5
        good = {"hitl_id": "H-0a1b2c3d", "choice": "yes"}
        with self.assertRaises(ValueError):
            outlet.parse_card_action({"event": "reply", "context": good})
        with self.assertRaises(ValueError):
            outlet.parse_card_action({"event": "feedback", "hitl_id": "H-0a1b2c3d", "choice": "x"})
        other = {"hitl_id": "H-ffffffff", "choice": "no"}
        self.assertEqual(outlet.parse_card_action({"event": "hitl_answer", "value": other, "context": good}),
                         ("H-0a1b2c3d", "yes"))
        self.assertEqual(outlet.parse_card_action({"context": good, "value": other}), ("H-0a1b2c3d", "yes"))

    def test_missing_delivered_is_degraded(self):  # nit
        out = json.dumps({"ok": True, "data": {"success": True, "outTrackIds": ["x"]}})
        rec = outlet.send(OutletCardTests.ITEM, CTX,
                          run_cmd=lambda c, **k: SimpleNamespace(returncode=0, stdout=out, stderr=""))
        self.assertEqual(rec["degraded"], "text")

    def test_commas_in_target_are_refused(self):  # nit
        with self.assertRaises(sender.HandoffError):
            sender.send_card({"v": 1, "summary": "s"}, "u1,u2", "R", "A", dws_bin="dws",
                             run_cmd=lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))

    def test_invalid_spec_falls_back_to_plain_text(self):  # review 2
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            if cmd[1:4] == ["dev", "connect", "notify"]:
                return SimpleNamespace(returncode=3, stdout="", stderr='{"error":{"category":"validation"}}')
            return SimpleNamespace(returncode=0, stdout='{"success": true, "messageId": "m9"}', stderr="")
        item = _item(title="Branch ready for IN-7", hitl_type="acceptance_release", body="b\n# h", choices=["accept", "rework"],
                     deadline="2026-12-09 10:00")
        rec = outlet.send(item, CTX, run_cmd=run)
        self.assertEqual((rec["ok"], rec["degraded"], rec["delivered"], rec["external_ref"]), (True, "text", "text", "m9"))
        self.assertEqual(len(calls), 2)
        fb = calls[1]
        self.assertEqual(fb[1:3], ["chat", "+messages-send"])
        for flag in ("--as=bot", "--robot-code=ROBOT1", "--users=staff-1"):
            self.assertIn(flag, fb)
        text = next(p for p in fb if p.startswith("--text="))
        for want in ("【待你验收】", "IN-7 的分支已就绪", "截止", "接受", "返工", "H-0a1b2c3d"):
            self.assertIn(want, text)
        # a failing fallback is a failed receipt, and other dws failures are not retried as text
        calls.clear()
        boom = lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="net")  # noqa: E731
        self.assertFalse(outlet.send(item, CTX, run_cmd=boom)["ok"])

    def test_item_text_is_chinese_plain_text(self):  # review 2
        t = card.item_text(_item(title="Branch ready for IN-7", hitl_type="acceptance_release", choices=["accept"],
                                 recommended="accept", quick_replies=[]))
        self.assertTrue(t.startswith("【待你验收】IN-7 的分支已就绪，待验收"))
        self.assertIn("接受（建议）", t)
        self.assertIn("H-0a1b2c3d", t)
        q = card.item_text(_item(quick_replies=[{"label": "接受", "text": "IN-1 接受"}]))
        self.assertIn("IN-1 接受", q)


class AutopilotTranslationTests(unittest.TestCase):
    """Fixed autopilot titles and bodies, produced by autopilot.py's own code paths, all translate."""

    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.ap = _load("core/delivery-workflow/autopilot.py", "ap_for_cards")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sr = Path(cls.tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def items(self):
        ap, opened = self.ap, []

        class Items(ap._Items):
            def _cap(self, **kw):
                opened.append({"id": "H-0a1b2c3d", "urgency": "normal", "deadline": None, "recommended": None,
                               "quick_replies": [], **kw})
                return opened[-1]

            def ask_human(self, *, notify: bool = True, **kw):
                return self._cap(**kw)

            def request_hard_gate(self, *, notify: bool = True, **kw):
                return self._cap(hard_gate=True, **kw)

            def request_acceptance(self, *, notify: bool = True, **kw):
                return self._cap(**kw)

            def post_notice(self, *, notify: bool = True, **kw):
                return self._cap(choices=[], **kw)

        its = Items(self.sr, {}, __import__("datetime").datetime(2026, 12, 8))
        row = {"run_id": "r-1", "worktree": "/w", "branch": "feat/x"}
        its.h6(row, "no_commits")
        its.h4(row, "loome", "main")
        for folder in (None, "its uncommitted work was saved as refs/loome/saved/r-1 and the run directory was removed.",
                       "the run directory was kept (secret_path)."):
            its.h4(row, "svc", "c0", None, folder, {"ok": False, "code": "review_must_fix", "detail": "缺少导出"})
            its.h4(row, "svc", "c0", None, folder,
                   {"ok": True, "review": "autopilot/reviews/ok.json", "pre_review": True, "review_gate": "required"})
            its.h4(row, "svc", "c0", None, folder,
                   {"ok": False, "code": "review_must_fix", "detail": "缺少测试", "pre_review": True,
                    "review_gate": "required"})
        its.gate(row, [{"tool": "Bash", "_class": "GATE", "source": "host", "command_prefix": "git push", "path_class": "outside"}])
        ap._summary_add(self.sr, row, "IN-9", "2026-12-05", [
            {"tool": "Bash", "command_prefix": "npm", "kind": "unknown"}, {"tool": "Read", "path_class": "relative"}])
        ap._denial_summary(self.sr, its, {})
        c = SimpleNamespace(sr=self.sr, items=its)
        for _ in range(ap.MAX_PREPARE_FAILURES):
            ap._prepare_failed(c, row, "item-1", "worktree_failed")
        for status, kw in (("stopped", {}),):
            row2 = {"run_id": "r-2", "start_args": {"autopilot": {"repro": {"id": "i1", "alias": "BUG-4"}}}}
            ap._repro_finished(self.sr, None, its, row2, status, None, {"warnings": [], "reproduced": []})
        return opened

    def test_every_fixed_title_and_body_translates(self):
        opened = self.items()
        self.assertGreaterEqual(len(opened), 5)
        for it in opened:
            spec = card.item_card(it)
            for field in (spec["summary"], spec.get("body", "")):
                self.assertNotRegex(field, r"[A-Za-z]{4,} [a-z]{3,} [a-z]{3,}", (it["title"], field))
            self.assertRegex(spec["summary"], r"[\u4e00-\u9fff]", it["title"])
            self.assertRegex(spec["body"], r"[\u4e00-\u9fff]", it["title"])
            self.assertNotIn("denied", spec["body"] + spec["summary"])

    def test_denial_summary_notice_reads_in_chinese(self):
        spec = next(card.item_card(it) for it in self.items() if "unclassified denied" in it["title"])
        self.assertIn("未归类", spec["summary"])
        self.assertIn("任务 IN-9 ×1：Bash，命令前缀 npm，类型 unknown", spec["body"])
        self.assertNotIn("run IN-9", spec["body"])

    def test_translated_values_are_kept(self):
        spec = {it["title"] + it["body"]: card.item_card(it) for it in self.items()}
        gate = next(s for t, s in spec.items() if "denied request" in t and "GATE" in s["body"])
        self.assertIn("Bash", gate["body"])
        self.assertIn("git push", gate["body"])
        self.assertIn("GATE", gate["body"])
        h6 = next(s for t, s in spec.items() if "needs a person" in t)
        self.assertIn("no_commits", h6["body"])
        self.assertIn("feat/x", h6["body"])

    def test_scheduled_notice_keeps_the_project_and_translates_the_reason(self):
        """[IT-5c37d79f] A scheduled task runs in a project directory, never a disposable clone."""
        ap = self.ap

        class Items(ap._Items):
            def _cap(self, **kw):
                return {"id": "H-0a1b2c3d", "deadline": None, "quick_replies": [], **kw}

            def ask_human(self, *, notify: bool = True, **kw):
                return self._cap(**kw)

            def request_hard_gate(self, *, notify: bool = True, **kw):
                return self._cap(hard_gate=True, **kw)

        items = Items(self.sr, {}, __import__("datetime").datetime(2026, 12, 8))
        for code in ("pool_disabled", "quota_gate", "unsupported_request"):
            with self.subTest(code=code):
                it = items.h6({"run_id": "r-1", "kind": "scheduled", "worktree": "/w", "branch": "feat/x"}, code)
                if it.get("channel") == "ops_recovery":
                    self.assertEqual(it["code"], code)
                    continue
                spec = card.item_card(it)
                self.assertEqual(it["choices"], ["keep folder"])
                self.assertEqual(it["recommended"], "keep folder")
                self.assertNotIn(code, spec["summary"])
                self.assertIn("保留项目目录", spec["body"])
                self.assertNotIn("This job", spec["body"])
                self.assertNotIn("删除目录", json.dumps(spec, ensure_ascii=False))

    def test_reason_codes_read_in_chinese(self):
        # Codes autopilot.py hands to the manual-run notice (IN-cc00a1a1): the owner reads a phrase, the code stays in the body.
        codes = ("no_commits", "head_moved", "head_unreadable", "branch_pushed", "branch_exists", "fetch_back_failed",
                 "resume_attempts", "manual", "interrupted", "quota", "runner", "runner_waiting", "stopped",
                 # quota_runs.py marks these runs manual; the autopilot then opens the same notice.
                 "no_start_args", "spawn_failed", "timeout", "quota_attempts", "quota_auto_continue_off",
                 "start_failed", "resume_failed", "resume_usage", "no_runner", "no_session")
        ap, opened = self.ap, []

        class Items(ap._Items):
            def _cap(self, **kw):
                opened.append({"id": "H-0a1b2c3d", "urgency": "normal", "deadline": None, "recommended": None,
                               "quick_replies": [], **kw})
                return opened[-1]

            def ask_human(self, *, notify: bool = True, **kw):
                return self._cap(**kw)

            def request_hard_gate(self, *, notify: bool = True, **kw):
                return self._cap(hard_gate=True, **kw)

        items = Items(self.sr, {}, __import__("datetime").datetime(2026, 12, 8))
        for code in codes:
            it = items.h6({"run_id": "r-1", "worktree": "/w", "branch": "feat/x"}, code)
            if it.get("channel") == "ops_recovery":
                it = {"id": it["id"], "hitl_type": "permission_admin", "title": it["title"],
                      "body": it["detail"], "outcome": {"structured": False},
                      "choices": ["keep folder"], "urgency": "normal", "deadline": None,
                      "gate": "H6", "origin": {"kind": "run", "mode": "question", "run_id": "r-1", "purpose": "autopilot_notice"},
                      "recommended": None, "quick_replies": []}
            spec = card.item_card(it)
            self.assertNotIn(code, spec["summary"], code)
            if code == "manual":
                self.assertEqual(spec["summary"], "任务 r-1 需要人工处理")
                self.assertIn("任务 r-1 已转人工，不会自动继续", spec["body"])
                continue
            self.assertRegex(spec["summary"], r"需要人工处理：[\u4e00-\u9fff]", code)
            self.assertIn(f"（{card.REASON_LABEL[code]}，{code}）", spec["body"], code)
        unknown = card.item_card(items.h6({"run_id": "r-1"}, "something_new"))
        self.assertIn("something_new", unknown["summary"])


@unittest.skipUnless(os.environ.get("DWS_BIN"), "DWS_BIN not set: the dws dry-run checks are skipped")
class DwsRuleTests(unittest.TestCase):
    def dry(self, spec):
        return subprocess.run([os.environ["DWS_BIN"], "dev", "connect", "notify", "--robot-code=R", "--users=u1",
                               "--spec=-", "--format=json", "--dry-run"],
                              input=json.dumps(spec, ensure_ascii=False), capture_output=True, text=True, timeout=60)

    def test_nasty_items_pass_dws_validation(self):
        items = [_item(body=b) for b in NASTY_BODIES]
        items += [_item(title="。", choices=["a\nb", " ", "c"], recommended="a\nb"),
                  _item(choices=[f"opt{i}" for i in range(9)], recommended="opt8"),
                  _item(quick_replies=[{"label": f"r{i}", "text": f"IN-1 r{i}"} for i in range(8)]),
                  _item(choices=["rebase first"], recommended="rebase first")]
        for it in items:
            proc = self.dry(card.item_card(it))
            self.assertEqual(proc.returncode, 0, (it, proc.stderr or proc.stdout))

    def test_dws_rejects_what_the_python_rules_reject(self):
        for bad in ({"v": 1, "summary": " "}, {"v": 1, "summary": "s", "body": "  # h"},
                    {"v": 1, "summary": "s", "actions": [{"label": "l", "event": "x", "text": "a\nb", "context": {}}]}):
            self.assertEqual(self.dry(bad).returncode, 3, bad)

    def test_dws_golden_specs_validate(self):
        golden = Path(os.environ["DWS_BIN"]).resolve().parent / "internal" / "helpers" / "testdata" / "ownercard"
        specs = sorted(golden.glob("*.spec.json"))
        if not specs:
            self.skipTest(f"no dws golden specs under {golden}")
        for path in specs:
            proc = subprocess.run([os.environ["DWS_BIN"], "dev", "connect", "notify", "--robot-code=R",
                                   "--users=u1", f"--spec=@{path}", "--format=json", "--dry-run"],
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, f"{path.name}: {proc.stderr or proc.stdout}")


class LongQuickReplyTests(unittest.TestCase):
    def test_accept_all_with_many_items_keeps_its_button(self):  # IN-9691ebe6: was dropped above 256 chars
        text = "全部按建议：" + "、".join(f"IN-{i:08x}" for i in range(40))
        self.assertGreater(len(text), 256)
        item = {"id": "H-0a1b2c3d", "hitl_type": "notice", "title": "待决定 intake：40 条", "body": "b",
                "choices": [], "recommended": None, "deadline": None, "urgency": "info",
                "quick_replies": [{"label": "✅ 全部按建议（40 条）", "text": text}]}
        actions = card.item_card(item)["actions"]
        self.assertEqual(actions[0]["context"], {"text": text})
        self.assertEqual(actions[0]["text"], text)


if __name__ == "__main__":
    unittest.main()
