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
                     "autopilot_prepare", "autopilot_repro", "intake_push", "intake_overview", "feedback_notice"):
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


if __name__ == "__main__":
    unittest.main()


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
