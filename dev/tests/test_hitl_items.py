"""Tests for HITL items (autopilot phase 1, track C): store, outlets, dispatch, CLI.

[HITL1.AC1] store round trip, private permissions, symlink refusal
[HITL1.AC2] close and re-answer idempotence
[HITL1.AC3] answer dispatch for runs (wake file, answers_for_run, mark_consumed)
[HITL1.AC4] answer dispatch for chat threads (reply, G3 only for non-owner threads)
[HITL1.AC5] notify_policy send / hold / drop / failing command
[HITL1.AC6] blocking items go at once, normal items are queued until flush
[HITL1.AC7] G1, G2, G4 on outlet sends
[HITL1.AC8] deadline defaults
[HITL1.AC9] outlets load by OUTLET name; core names no outlet or channel
[HITL1.AC10] chat outlet: card, parse_card_action, send and reply through the sender
[HITL1.AC11] desktop-notification outlet escaping
[HITL1.AC12] CLI
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
DELIVERY = REPO / "core" / "delivery-workflow" / "delivery.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

from core.handoff import hitl  # noqa: E402

STUB_OUTLET = '''
import json, os
OUTLET = "{name}"
def _log(kind, payload):
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps({{"kind": kind, "outlet": OUTLET, **payload}}) + "\\n")
def send(item, config):
    _log("send", {{"id": item["id"], "owner_only": config["owner_only"]}})
    return {{"ok": True, "external_ref": "ref-" + item["id"]}}
def reply(origin, text, config):
    _log("reply", {{"text": text, "thread": origin.get("thread")}})
    return {{"ok": True}}
{extra}
'''

TARGET_EXTRA = '''
def target(item, config):
    return {"adapter": "stubadapter", "target_kind": "dm", "target": "owner-1"}
'''


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        self.root = self.tmp / "loome"  # a fake loome root holding stub outlet adapters
        self.log = self.tmp / "stub.log"
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "STUB_LOG": str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        self.add_outlet("stubchat")

    def add_outlet(self, name: str, port: str = "handoff", extra: str = "", pkg: str | None = None):
        d = self.root / "adapters" / (pkg or f"stub-{name}") / port
        d.mkdir(parents=True, exist_ok=True)
        (d / "outlet.py").write_text(STUB_OUTLET.format(name=name, extra=extra), encoding="utf-8")

    def config(self, **ac):
        path = self.sr / "config"
        path.mkdir(exist_ok=True)
        (path / "autopilot.json").write_text(json.dumps(ac), encoding="utf-8")

    def calls(self, kind=None):
        if not self.log.exists():
            return []
        rows = [json.loads(x) for x in self.log.read_text().splitlines() if x]
        return [r for r in rows if kind is None or r["kind"] == kind]

    def item(self, **kw):
        fields = dict(hitl_type="permission_admin", title="Allow push?", body="body",
                      choices=["yes", "no"], recommended="no", urgency="blocking",
                      origin={"kind": "run", "mode": "question", "run_id": "r1"})
        fields.update(kw)
        return hitl.open_item(self.sr, **fields)

    def ctx(self):
        return {"loome_root": self.root}


class StoreTests(Base):
    def test_round_trip_and_perms(self):  # [HITL1.AC1]
        it = self.item(body="mail me at a.b@example.com, token=abc123 in /Users/zed/x")
        self.assertTrue(it["id"].startswith("H-"))
        self.assertNotIn("a.b@example.com", it["body"])
        self.assertNotIn("abc123", it["body"])
        self.assertNotIn("/Users/zed", it["body"])
        got = hitl.get(self.sr, it["id"])
        self.assertEqual(got["status"], "open")
        self.assertEqual([i["id"] for i in hitl.list_items(self.sr)], [it["id"]])
        d, f = self.sr / "hitl", self.sr / "hitl" / "items.jsonl"
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        closed = hitl.close_item(self.sr, it["id"], reason="answered", answer="no", by="me")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(hitl.list_items(self.sr), [])
        self.assertEqual(len(hitl.list_items(self.sr, status=None)), 1)
        self.assertEqual(hitl.get(self.sr, it["id"])["answer"], "no")

    def test_missing_file_lists_empty_and_writes_nothing(self):  # [HITL1.AC1]
        self.assertEqual(hitl.list_items(self.sr), [])
        self.assertEqual(hitl.flush(self.sr, **self.ctx()), [])
        self.assertFalse((self.sr / "hitl").exists())

    def test_symlink_refused(self):  # [HITL1.AC1]
        real = self.tmp / "elsewhere"
        real.mkdir()
        (self.sr / "hitl").symlink_to(real)
        with self.assertRaises(hitl.HitlError):
            self.item()
        (self.sr / "hitl").unlink()
        (self.sr / "hitl").mkdir()
        (self.sr / "hitl" / "items.jsonl").symlink_to(real / "x.jsonl")
        with self.assertRaises(hitl.HitlError):
            self.item()

    def test_validation(self):  # [HITL1.AC1]
        with self.assertRaises(hitl.HitlError):
            self.item(hitl_type="bogus")
        with self.assertRaises(hitl.HitlError):
            self.item(recommended="maybe")
        with self.assertRaises(hitl.HitlError):
            self.item(urgency="soon")


class AnswerTests(Base):
    def test_reanswer_idempotent_and_conflict(self):  # [HITL1.AC2]
        it = self.item()
        first = hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        again = hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertEqual(first["item"]["answer"], again["item"]["answer"])
        self.assertEqual(first["item"]["updated_at"], again["item"]["updated_at"])
        with self.assertRaises(hitl.HitlError) as cm:
            hitl.answer(self.sr, it["id"], "no", by="me", **self.ctx())
        self.assertEqual(cm.exception.code, "conflict")
        with self.assertRaises(hitl.HitlError):
            hitl.close_item(self.sr, it["id"], reason="x")

    def test_choice_validated(self):  # [HITL1.AC2]
        it = self.item()
        with self.assertRaises(hitl.HitlError):
            hitl.answer(self.sr, it["id"], "maybe", by="me", **self.ctx())
        self.assertEqual(hitl.get(self.sr, it["id"])["status"], "open")
        free = self.item(choices=[], recommended=None)
        out = hitl.answer(self.sr, free["id"], "any free text", by="me", **self.ctx())
        self.assertEqual(out["item"]["answer"], "any free text")

    def test_run_origins_write_wake_file(self):  # [HITL1.AC3]
        for mode in ("deferred_tool", "question"):
            it = self.item(origin={"kind": "run", "mode": mode, "run_id": f"run-{mode}"})
            out = hitl.answer(self.sr, it["id"], "yes", text="edited", by="me", **self.ctx())
            wake = self.sr / "autopilot" / "wake" / it["id"]
            self.assertTrue(wake.is_file())
            self.assertEqual(wake.read_bytes(), b"")
            self.assertEqual(out["dispatch"]["mode"], mode)
            self.assertEqual(stat.S_IMODE((self.sr / "autopilot" / "wake").stat().st_mode), 0o700)
            got = hitl.answers_for_run(self.sr, f"run-{mode}")
            self.assertEqual([g["id"] for g in got], [it["id"]])
            self.assertEqual(got[0]["answer_text"], "edited")
            hitl.mark_consumed(self.sr, it["id"])
            self.assertEqual(hitl.answers_for_run(self.sr, f"run-{mode}"), [])
        self.assertEqual(self.calls(), [])  # nothing is resumed or sent here

    def test_unsupported_origin_stays_open(self):  # [HITL1.AC3]
        it = self.item(origin={"kind": "intake", "ref": "IN-1"})
        with self.assertRaises(hitl.HitlError) as cm:
            hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertIn("unsupported origin kind", str(cm.exception))
        self.assertEqual(hitl.get(self.sr, it["id"])["status"], "open")

    def test_chat_thread_owner_only_skips_g3(self):  # [HITL1.AC4]
        origin = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"id": "t1"}, "owner_only": True}
        it = self.item(origin=origin)
        out = hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertTrue(out["dispatch"]["ok"])
        self.assertEqual([c["text"] for c in self.calls("reply")], ["yes"])

    def test_chat_thread_group_needs_g3(self):  # [HITL1.AC4]
        origin = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"id": "g1"}, "owner_only": False}
        it = self.item(origin=origin)
        out = hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertFalse(out["dispatch"]["ok"])
        self.assertIn("G3", out["dispatch"]["error"])
        self.assertEqual(self.calls("reply"), [])
        it2 = self.item(origin=origin)
        out2 = hitl.answer(self.sr, it2["id"], "yes", text="with --text", by="me", confirmed=True, **self.ctx())
        self.assertTrue(out2["dispatch"]["ok"])
        self.assertEqual([c["text"] for c in self.calls("reply")], ["with --text"])


class NotifyTests(Base):
    def policy(self, verdict_code: str):
        script = self.tmp / "policy.py"
        script.write_text(verdict_code, encoding="utf-8")
        self.config(outlets=["stubchat"], notify_policy=[sys.executable, str(script)])

    def test_policy_send_hold_drop(self):  # [HITL1.AC5]
        # The policy sees the item JSON on stdin and answers on stdout.
        self.policy("import json,sys\nit=json.load(sys.stdin)\n"
                    "print({'A':'send','B':'hold','C':'drop'}[it['title'][0]])\n")
        sent, held, dropped = (self.item(title=t) for t in ("A one", "B two", "C three"))
        self.assertEqual(hitl.notify(self.sr, sent, **self.ctx())["action"], "sent")
        self.assertEqual(hitl.notify(self.sr, held, **self.ctx())["action"], "hold")
        self.assertEqual(hitl.notify(self.sr, dropped, **self.ctx())["action"], "drop")
        self.assertEqual([c["id"] for c in self.calls("send")], [sent["id"]])
        self.assertEqual(hitl.get(self.sr, held["id"])["policy"], "hold")
        # held and dropped items are never re-sent, even after a flush
        hitl.flush(self.sr, **self.ctx())
        self.assertEqual(len(self.calls("send")), 1)

    def test_absent_policy_sends(self):  # [HITL1.AC5]
        self.config(outlets=["stubchat"])
        self.assertEqual(hitl.notify(self.sr, self.item(), **self.ctx())["action"], "sent")

    def test_failing_policy_sends_with_warning(self):  # [HITL1.AC5]
        self.policy("import sys\nsys.exit(3)\n")
        it = self.item()
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertEqual(res["action"], "sent")
        self.assertTrue(res["warnings"])
        self.assertTrue(hitl.get(self.sr, it["id"])["policy_warning"])
        self.config(outlets=["stubchat"], notify_policy=["/nonexistent/policy-cmd"])
        res = hitl.notify(self.sr, self.item(), **self.ctx())
        self.assertEqual(res["action"], "sent")
        self.assertTrue(res["warnings"])

    def test_blocking_now_normal_queued_until_flush(self):  # [HITL1.AC6]
        self.config(outlets=["local", "stubchat"])
        blocking, normal = self.item(), self.item(urgency="normal")
        self.assertEqual(hitl.notify(self.sr, blocking, **self.ctx())["action"], "sent")
        self.assertEqual(hitl.notify(self.sr, normal, **self.ctx())["action"], "queued")
        self.assertEqual([c["id"] for c in self.calls("send")], [blocking["id"]])
        self.assertTrue(hitl.get(self.sr, normal["id"])["queued"])
        res = hitl.flush(self.sr, **self.ctx())
        self.assertEqual([r["id"] for r in res], [normal["id"]])
        got = hitl.get(self.sr, normal["id"])
        self.assertFalse(got["queued"])
        self.assertEqual(sorted(got["sent"]), ["local", "stubchat"])
        self.assertEqual(len(self.calls("send")), 2)

    def test_default_outlet_is_local(self):  # [HITL1.AC6]
        it = self.item()
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertEqual(res["sent"], ["local"])
        self.assertEqual(self.calls(), [])

    def test_flush_is_idempotent_g4(self):  # [HITL1.AC7]
        self.config(outlets=["stubchat"])
        it = self.item(urgency="normal")
        hitl.notify(self.sr, it, **self.ctx())
        hitl.flush(self.sr, **self.ctx())
        hitl.flush(self.sr, **self.ctx())
        hitl.notify(self.sr, it, **self.ctx())
        self.assertEqual(len(self.calls("send")), 1)

    def test_g3_for_non_owner_recipient(self):  # [HITL1.AC7]
        self.config(outlets=["stubchat"])
        it = self.item(hitl_type="clarification")  # routed to the reporter, not the owner alone
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertIn("G3", res["errors"]["stubchat"])
        self.assertEqual(self.calls("send"), [])
        res = hitl.notify(self.sr, it, confirmed=True, **self.ctx())
        self.assertEqual(res["errors"], {})
        self.assertEqual(len(self.calls("send")), 1)
        self.assertFalse(self.calls("send")[0]["owner_only"])

    def test_g2_allowlist_fail_closed(self):  # [HITL1.AC7]
        self.add_outlet("stubtarget", extra=TARGET_EXTRA)
        self.config(outlets=["stubtarget"])
        it = self.item()
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertIn("G2", res["errors"]["stubtarget"])
        self.assertEqual(self.calls("send"), [])
        allow = {"allowed_targets": {"users": ["owner-1"]}}
        res = hitl.notify(self.sr, it, handoff_cfg=allow, **self.ctx())
        self.assertEqual(res["errors"], {})
        self.assertEqual(len(self.calls("send")), 1)

    def test_failed_outlet_stays_queued_and_retries(self):  # [HITL1.AC7]
        self.config(outlets=["stubmissing"])
        it = self.item()
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertIn("stubmissing", res["errors"])
        self.assertTrue(res["queued"])


class DefaultsTests(Base):
    def test_due_defaults(self):  # [HITL1.AC8]
        past = "2026-01-01T00:00:00Z"
        now = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
        rec = self.item(deadline=past, recommended="yes", urgency="normal")
        dflt = self.item(deadline=past, default="no")
        hard = self.item(deadline=past, default="yes", hard_gate=True, gate="push")
        none = self.item(deadline=past, recommended=None)
        future = self.item(deadline="2027-01-01T00:00:00Z", default="no")
        nodl = self.item(default="no")
        got = {i["id"]: i["apply"] for i in hitl.due_defaults(self.sr, now)}
        self.assertEqual(got, {rec["id"]: "yes", dflt["id"]: "no", hard["id"]: "do not"})
        for skipped in (none, future, nodl):
            self.assertNotIn(skipped["id"], got)
        # the tick applies the value through answer; a hard gate's "do not" is accepted
        out = hitl.answer(self.sr, hard["id"], got[hard["id"]], by="deadline", **self.ctx())
        self.assertEqual(out["item"]["answer"], "do not")
        self.assertNotIn(hard["id"], [i["id"] for i in hitl.due_defaults(self.sr, now)])


class OutletLoadingTests(Base):
    def test_loaded_by_declared_name_from_both_ports(self):  # [HITL1.AC9]
        self.add_outlet("other-one", port="notify", pkg="somepkg")
        self.assertEqual(hitl.load_outlet(self.root, "stubchat").OUTLET, "stubchat")
        self.assertEqual(hitl.load_outlet(self.root, "other-one").OUTLET, "other-one")
        with self.assertRaises(hitl.HitlError) as cm:
            hitl.load_outlet(self.root, "nope")
        self.assertEqual(cm.exception.code, "adapter_missing")

    def test_real_adapters_declare_their_names(self):  # [HITL1.AC9]
        self.assertEqual(hitl.load_outlet(REPO, "dingtalk").OUTLET, "dingtalk")
        self.assertEqual(hitl.load_outlet(REPO, "macos-notify").OUTLET, "macos-notify")

    def test_core_names_no_outlet_or_channel(self):  # [HITL1.AC9]
        text = (REPO / "core" / "handoff" / "hitl.py").read_text(encoding="utf-8").lower()
        for banned in ("dingtalk", "macos", "osascript", "slack", "telegram", "wechat", "feishu", "dws"):
            self.assertIsNone(re.search(rf"\b{banned}\b", text), banned)


class DingTalkOutletTests(Base):
    def setUp(self):
        super().setUp()
        self.mod = _load("adapters/dingtalk/handoff/outlet.py", "dt_outlet")
        self.cmds = []

        def run_cmd(cmd, **_kw):
            self.cmds.append(cmd)
            return SimpleNamespace(returncode=0, stdout='{"messageId": "m1"}', stderr="")

        self.run_cmd = run_cmd

    def test_card_has_one_button_per_choice(self):  # [HITL1.AC10]
        it = self.item(choices=["yes", "no", "later"], recommended="no")
        card = self.mod.build_card(it)
        self.assertEqual([b["value"] for b in card["buttons"]],
                         [{"hitl_id": it["id"], "choice": c} for c in ("yes", "no", "later")])
        self.assertEqual([b["recommended"] for b in card["buttons"]], [False, True, False])
        self.assertIn("(recommended)", card["buttons"][1]["text"])
        free = self.mod.build_card(self.item(choices=[], recommended=None))
        self.assertTrue(free["free_text"])

    def test_parse_card_action(self):  # [HITL1.AC10]
        p = {"hitl_id": "H-0a1b2c3d", "choice": "yes"}
        self.assertEqual(self.mod.parse_card_action(p), ("H-0a1b2c3d", "yes"))
        self.assertEqual(self.mod.parse_card_action(json.dumps(p)), ("H-0a1b2c3d", "yes"))
        self.assertEqual(self.mod.parse_card_action({"value": json.dumps(p), "userId": "u"}), ("H-0a1b2c3d", "yes"))
        self.assertEqual(self.mod.parse_card_action({"actionValue": {"params": p}}), ("H-0a1b2c3d", "yes"))
        for bad in ({}, {"hitl_id": "x", "choice": "y"}, {"hitl_id": "H-0a1b2c3d"}, "not json", None):
            with self.assertRaises(ValueError):
                self.mod.parse_card_action(bad)

    def test_send_and_reply_go_through_sender(self):  # [HITL1.AC10]
        it = self.item(title="Push branch?")
        cfg = {"autopilot": {"outlet_config": {"dingtalk": {"owner": "staff-1"}}}, "handoff": {}}
        self.assertEqual(self.mod.target(it, cfg)["target"], "staff-1")
        rec = self.mod.send(it, cfg, run_cmd=self.run_cmd)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["external_ref"], "m1")
        self.assertIn("--to=staff-1", self.cmds[0])
        self.assertTrue(any("Push branch?" in part for part in self.cmds[0]))
        self.assertFalse(self.mod.send(it, {}, run_cmd=self.run_cmd)["ok"])  # no owner: receipt, no raise
        origin = {"kind": "chat_thread", "outlet": "dingtalk", "thread": {"target_kind": "group", "target": "cid9"}}
        self.assertTrue(self.mod.reply(origin, "done", {}, run_cmd=self.run_cmd)["ok"])
        self.assertIn("--group=cid9", self.cmds[-1])
        self.assertFalse(self.mod.reply({}, "done", {}, run_cmd=self.run_cmd)["ok"])

    def test_send_failure_is_a_receipt(self):  # [HITL1.AC10]
        def boom(cmd, **_kw):
            return SimpleNamespace(returncode=1, stdout="", stderr="denied")

        cfg = {"autopilot": {"outlet_config": {"dingtalk": {"owner": "staff-1"}}}}
        rec = self.mod.send(self.item(), cfg, run_cmd=boom)
        self.assertFalse(rec["ok"])
        self.assertIn("denied", rec["error"])


class MacOutletTests(Base):
    def setUp(self):
        super().setUp()
        self.mod = _load("adapters/macos/notify/outlet.py", "mac_outlet")

    def test_escaping_and_command(self):  # [HITL1.AC11]
        it = self.item(title='Say "hi" \\ now\nline2')
        fake = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(self.mod.subprocess, "run", return_value=fake) as run:
            rec = self.mod.send(it, {})
        self.assertTrue(rec["ok"])
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["osascript", "-e"])
        script = argv[2]
        self.assertTrue(script.startswith("display notification "))
        self.assertIn(r'Say \"hi\" \\ now line2', script)
        self.assertIn(f"hitl answer {it['id']}", script)
        self.assertNotIn("\n", script)

    def test_failure_never_raises(self):  # [HITL1.AC11]
        it = self.item()
        with mock.patch.object(self.mod.subprocess, "run", side_effect=FileNotFoundError("osascript")):
            self.assertFalse(self.mod.send(it, {})["ok"])
        bad = SimpleNamespace(returncode=1, stdout="", stderr="not allowed")
        with mock.patch.object(self.mod.subprocess, "run", return_value=bad):
            rec = self.mod.send(it, {})
        self.assertFalse(rec["ok"])
        self.assertIn("not allowed", rec["error"])


class CliTests(Base):
    def run_cli(self, *args):
        env = {**os.environ, "LOOME_STATE_ROOT": str(self.sr), "HOME": str(self.home)}
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], capture_output=True, text=True,
                              env=env, cwd=str(self.tmp))
        return proc.returncode, json.loads(proc.stdout)

    def test_list_without_file_then_answer_flow(self):  # [HITL1.AC12]
        code, out = self.run_cli("hitl", "list")
        self.assertEqual((code, out["ok"], out["data"]["items"]), (0, True, []))
        self.assertFalse((self.sr / "hitl").exists())
        it = self.item(urgency="normal", deadline="2027-01-01T00:00:00Z")
        hitl.notify(self.sr, it, **self.ctx())  # queued (default outlet is local)
        code, out = self.run_cli("hitl", "list", "--json")
        self.assertEqual(code, 0)
        self.assertEqual([r["id"] for r in out["data"]["flushed"]], [it["id"]])
        row = out["data"]["items"][0]
        self.assertEqual((row["id"], row["choices"], row["recommended"]), (it["id"], ["yes", "no"], "no"))
        self.assertEqual(row["origin"]["run_id"], "r1")
        code, out = self.run_cli("hitl", "show", it["id"])
        self.assertEqual(out["data"]["title"], "Allow push?")
        code, out = self.run_cli("hitl", "answer", it["id"], "yes", "--by", "me")
        self.assertEqual(code, 0)
        self.assertEqual(out["data"]["item"]["status"], "closed")
        self.assertTrue((self.sr / "autopilot" / "wake" / it["id"]).is_file())
        code, out = self.run_cli("hitl", "answer", it["id"], "no", "--by", "me")
        self.assertEqual((code, out["ok"]), (1, False))
        code, out = self.run_cli("hitl", "list")
        self.assertEqual(out["data"]["items"], [])
        code, out = self.run_cli("hitl", "list", "--all")
        self.assertEqual(len(out["data"]["items"]), 1)


if __name__ == "__main__":
    unittest.main()
