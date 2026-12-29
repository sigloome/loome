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
[HITL1.AC10] chat outlet: card send (see also test_dingtalk_cards), parse_card_action, reply through the sender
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
NAME = "{name}"
def _log(kind, payload):
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps({{"kind": kind, "outlet": NAME, **payload}}) + "\\n")
def send(item, ctx):
    _log("send", {{"id": item["id"], "fields": sorted(item), "ctx": sorted(ctx), "settings": ctx.get("settings")}})
    return {{"ok": True, "external_ref": "ref-" + item["id"]}}
def reply(origin, text, ctx):
    _log("reply", {{"text": text, "thread": origin.get("thread")}})
    return {{"ok": True}}
{extra}
'''

# Default declared targets: the owner DM for sends, the origin's thread for replies.
TARGETS = '''
def target(item, ctx):
    return {"adapter": "stubadapter", "target_kind": "dm", "target": "owner-1"}
def reply_target(origin, ctx):
    t = origin["thread"]
    return {"adapter": "stubadapter", "target_kind": t["kind"], "target": t["id"]}
'''
GROUP_TARGET = '''
def target(item, ctx):
    return {"adapter": "stubadapter", "target_kind": "group", "target": "g1"}
'''
ALLOW = {"allowed_targets": {"users": ["owner-1"], "groups": ["g1"]}}
DELIVERY_CFG = {"roles": {"owner": "me"}, "hitl": {"default_adapter": "stubadapter"}}
IDENTITIES = {"me": {"channels": {"stubadapter": {"actor_id": "owner-1"}}}}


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
        (self.sr / "identities.json").write_text(json.dumps(IDENTITIES), encoding="utf-8")
        self.add_outlet("stubchat")

    def add_outlet(self, name: str, port: str = "handoff", extra: str = TARGETS):
        d = self.root / "adapters" / name / port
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
                      work_item_id="WI-test",
                      questions=[{"question": kw.get("title", "Allow push?"), "choices": kw.get("choices") or ["yes", "no"]}],
                      origin={"kind": "run", "mode": "question", "run_id": "r1"})
        fields.update(kw)
        return hitl.open_item(self.sr, **fields)

    def ctx(self, **over):
        return {"loome_root": self.root, "handoff_cfg": ALLOW, "delivery_cfg": DELIVERY_CFG, **over}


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


class QuickReplyStoreTests(Base):
    def test_quick_replies_are_stored_and_validated(self):
        it = self.item(quick_replies=[{"label": "Yes", "text": "H yes"}, {"label": "Ask", "text": "tell me more"}])
        self.assertEqual(hitl.get(self.sr, it["id"])["quick_replies"],
                         [{"label": "Yes", "text": "H yes"}, {"label": "Ask", "text": "tell me more"}])
        self.assertEqual(self.item()["quick_replies"], [])
        for bad in ("x", [{"label": "a"}], [{"label": "", "text": "t"}], [{"label": "a", "text": 1}],
                    [{"label": "a", "text": "t"}] * 13, [{"label": "a" * 41, "text": "t"}],
                    [{"label": "a", "text": "t" * 501}]):
            with self.assertRaises(hitl.HitlError, msg=bad):
                self.item(quick_replies=bad)

    def test_payload_stored_validated_and_redacted(self):  # [WI-70ad9db8]
        it = self.item(payload={
            "kind": "telemetry_proposal",
            "cluster_key": "permission:bash:loome",
            "cluster_ref": "telemetry-cluster:deadbeef0123",
            "target_repo": "loome",
            "signal_count": 2,
            "total_events": 5,
            "hosts": ["codex"],
            "members": [{"id": "wi-11111111-2222-3333-4444-555555555555", "label": "WI-1", "title": "email a@b.com"}],
            "choice_effects": {"accept": {"label": "接受并立项", "effect": "创建工作项", "reversible": True}},
        })
        saved = hitl.get(self.sr, it["id"])["payload"]
        self.assertEqual(saved["kind"], "telemetry_proposal")
        self.assertEqual(saved["cluster_key"], "permission:bash:loome")
        self.assertEqual(saved["members"][0]["id"], "wi-11111111-2222-3333-4444-555555555555")
        self.assertEqual(saved["members"][0]["title"], "email <email>")
        self.assertNotIn("payload", hitl.ITEM_FIELDS)
        for bad in ("x", {}, {"kind": ""}, {"kind": 123}):
            with self.assertRaises(hitl.HitlError, msg=bad):
                self.item(payload=bad)
        # Projecting an item with a wi-<uuid> in payload through ITEM_FIELDS drops raw payload
        # so external outlet G1 scans never false-positive on structured IDs.
        projected = {k: saved_item[k] for k in hitl.ITEM_FIELDS if k in (saved_item := hitl.get(self.sr, it["id"]))}
        ctx = {"trust_zone": "internal_im", "handoff": {}}
        self.assertEqual(hitl._findings(projected, ctx), [])
        # G1 scan still covers payload strings when present directly in a view.
        view = {
            "id": it["id"],
            "hitl_type": "triage_decision",
            "title": "t",
            "body": "b",
            "choices": ["accept"],
            "outcome": {"summary": "ok"},
            "payload": {"kind": "telemetry_proposal", "note": "sk-proj-123456789012345678901234567890"},
        }
        self.assertTrue(hitl._findings(view, ctx))
        copy_view, findings = hitl._sendable(view, ctx)
        self.assertEqual(findings, [])
        self.assertTrue(copy_view["payload"]["withheld"])
        # Fail-closed when outcome is absent and payload carries a secret.
        no_outcome_view = {
            "id": it["id"],
            "hitl_type": "triage_decision",
            "title": "t",
            "body": "b",
            "choices": ["accept"],
            "payload": {"kind": "telemetry_proposal", "note": "sk-proj-123456789012345678901234567890"},
        }
        copy_no_out, findings_no_out = hitl._sendable(no_outcome_view, ctx)
        self.assertIn("token", findings_no_out)
        self.assertIs(copy_no_out, no_outcome_view)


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
        it = self.item(origin={"kind": "work_item", "ref": "WI-1"})
        with self.assertRaises(hitl.HitlError) as cm:
            hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertIn("unsupported origin kind", str(cm.exception))
        self.assertEqual(hitl.get(self.sr, it["id"])["status"], "open")

    def test_record_origin_closes_and_hands_the_answer_back(self):  # [HITL1.AC3]
        origin = {"kind": "record", "record_kind": "work_item", "ref": "wi-1", "basis": "b1"}
        it = self.item(origin=origin, choices=["accept", "defer"], urgency="normal", recommended="accept")
        out = hitl.answer(self.sr, it["id"], "accept", text="why", by="me", **self.ctx())
        self.assertEqual(out["item"]["status"], "closed")
        self.assertEqual(out["dispatch"], {"kind": "record", "record_kind": "work_item", "ref": "wi-1",
                                           "basis": "b1", "answer": "accept", "text": "why", "meta": None})
        self.assertEqual(self.calls(), [])  # nothing is sent, resumed or woken here
        self.assertFalse((self.sr / "autopilot").exists())
        again = hitl.answer(self.sr, it["id"], "accept", text="why", by="me", **self.ctx())
        self.assertEqual(again["dispatch"]["answer"], "accept")

    def test_answer_meta_is_stored_and_must_not_change_on_a_re_answer(self):  # [HITL1.AC3]
        origin = {"kind": "record", "record_kind": "work_item", "ref": "wi-1", "basis": "b1"}
        it = self.item(origin=origin, choices=["accept", "defer"], urgency="normal", recommended="accept")
        meta ={"priority": "P1", "reason": "r"}
        out = hitl.answer(self.sr, it["id"], "accept", by="me", meta=meta, **self.ctx())
        self.assertEqual(out["dispatch"]["meta"], meta)
        self.assertEqual(hitl.get(self.sr, it["id"])["answer_meta"], meta)
        same = hitl.answer(self.sr, it["id"], "accept", by="me", meta=meta, **self.ctx())
        self.assertEqual(same["dispatch"]["meta"], meta)
        omitted = hitl.answer(self.sr, it["id"], "accept", by="me", **self.ctx())
        self.assertEqual(omitted["dispatch"]["meta"], meta)
        with self.assertRaises(hitl.HitlError):
            hitl.answer(self.sr, it["id"], "accept", by="me", meta={"priority": "P2", "reason": "r"}, **self.ctx())

    def test_record_origin_needs_a_record_kind_and_ref(self):  # [HITL1.AC3]
        for bad in ({"kind": "record", "ref": "wi-1"}, {"kind": "record", "record_kind": "work_item"},
                    {"kind": "record", "record_kind": "", "ref": "x"}):
            it = self.item(origin=bad)
            with self.assertRaises(hitl.HitlError) as cm:
                hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
            self.assertIn("record origin needs", str(cm.exception))
            self.assertEqual(hitl.get(self.sr, it["id"])["status"], "open")

    def test_chat_thread_owner_dm_skips_g3(self):  # [HITL1.AC4]
        origin = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"kind": "dm", "id": "owner-1"}}
        it = self.item(origin=origin)
        out = hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertTrue(out["dispatch"]["ok"])
        self.assertEqual([c["text"] for c in self.calls("reply")], ["yes"])

    def test_group_thread_needs_g3_and_origin_flag_is_ignored(self):  # [HITL1.AC4]
        origin = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"kind": "group", "id": "g1"},
                  "owner_only": True}  # a claim in the origin is never trusted
        it = self.item(origin=origin)
        out = hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertFalse(out["dispatch"]["ok"])
        self.assertIn("G3", out["dispatch"]["error"])
        self.assertIn("'yes'", out["dispatch"]["error"])  # the refusal echoes the redacted reply text
        self.assertEqual(self.calls("reply"), [])

    def test_refused_reply_retries_on_the_same_item(self):  # [HITL1.AC4]
        origin = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"kind": "group", "id": "g1"}}
        it = self.item(origin=origin)
        first = hitl.answer(self.sr, it["id"], "yes", text="note", by="me", **self.ctx())
        self.assertFalse(first["dispatch"]["ok"])
        self.assertEqual(self.calls("reply"), [])
        again = hitl.answer(self.sr, it["id"], "yes", text="note", by="me", confirmed=True, **self.ctx())
        self.assertTrue(again["dispatch"]["ok"])
        self.assertEqual([c["text"] for c in self.calls("reply")], ["note"])
        self.assertTrue(hitl.get(self.sr, it["id"])["reply"]["ok"])
        hitl.answer(self.sr, it["id"], "yes", text="note", by="me", confirmed=True, **self.ctx())
        self.assertEqual(len(self.calls("reply")), 1)  # G4: never replied twice
        with self.assertRaises(hitl.HitlError):
            hitl.answer(self.sr, it["id"], "no", by="me", confirmed=True, **self.ctx())

    def test_reply_g2_and_fail_closed(self):  # [HITL1.AC4]
        group = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"kind": "group", "id": "g9"}}
        out = hitl.answer(self.sr, self.item(origin=group)["id"], "yes", by="me", confirmed=True, **self.ctx())
        self.assertIn("G2", out["dispatch"]["error"])
        self.add_outlet("stubbare", extra="")  # no reply_target
        bare = {"kind": "chat_thread", "outlet": "stubbare", "thread": {"kind": "dm", "id": "owner-1"}}
        out = hitl.answer(self.sr, self.item(origin=bare)["id"], "yes", by="me", confirmed=True, **self.ctx())
        self.assertFalse(out["dispatch"]["ok"])
        self.assertEqual(self.calls("reply"), [])

    def test_reply_refuses_owner_device_target(self):  # [HITL1.AC4]
        self.add_outlet("stubdev", extra='\ndef reply_target(origin, ctx):\n    return {"owner_device": True}\n')
        origin = {"kind": "chat_thread", "outlet": "stubdev", "thread": {"kind": "dm", "id": "owner-1"}}
        out = hitl.answer(self.sr, self.item(origin=origin)["id"], "yes", by="me", confirmed=True, **self.ctx())
        self.assertFalse(out["dispatch"]["ok"])
        self.assertEqual(self.calls("reply"), [])

    def test_reanswer_retouches_wake_file(self):  # [HITL1.AC3]
        it = self.item()
        hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        wake = self.sr / "autopilot" / "wake" / it["id"]
        wake.unlink()  # as if the process died before the file was written
        hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx())
        self.assertTrue(wake.is_file())

    def test_bad_routing_config_is_a_per_outlet_error(self):  # [HITL1.AC7]
        (self.sr / "identities.json").write_text("[not an object", encoding="utf-8")
        self.config(outlets=["local", "stubchat"])
        res = hitl.notify(self.sr, self.item(), **self.ctx())
        self.assertEqual(res["sent"], ["local"])
        self.assertIn("context failed", res["errors"]["stubchat"])
        self.assertTrue(res["queued"])

    def test_concurrent_answers_dispatch_once(self):  # [HITL1.AC4]
        import threading
        results = []
        run_origin = {"kind": "run", "mode": "question", "run_id": "rc"}
        chat = {"kind": "chat_thread", "outlet": "stubchat", "thread": {"kind": "dm", "id": "owner-1"}}
        for origin in (chat, run_origin):
            it = self.item(origin=origin)
            threads = [threading.Thread(target=lambda: results.append(
                hitl.answer(self.sr, it["id"], "yes", by="me", **self.ctx()))) for _ in range(6)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(len(self.calls("reply")), 1)
        # a run answer is idempotent (wake file touched each time): one file, one answer
        self.assertEqual(len(list((self.sr / "autopilot" / "wake").iterdir())), 1)
        self.assertEqual({r["item"]["answer"] for r in results}, {"yes"})


class GitShaRedactionTests(Base):
    """[HITL1.AC7] Keep full commit IDs even when their digits resemble a phone number."""

    sha = "bd479c6293cc8d822a04516436566756ddd2c2d0"

    def test_commit_round_trip_and_g1(self):
        import observations
        from adapters.dingtalk.handoff import sender
        from core.handoff import drafts

        text = f"commit `{self.sha}`\n  提交{self.sha}。"
        with self.subTest("HITL"):
            self.config(outlets=["stubchat"])
            item = self.item(body=text)
            stored = hitl.get(self.sr, item["id"])
            self.assertEqual(stored["body"], text)
            self.assertEqual(hitl.notify(self.sr, stored, **self.ctx())["action"], "sent")
            self.assertEqual([call["id"] for call in self.calls("send")], [item["id"]])
        with self.subTest("G1"):
            self.assertTrue(drafts.scan_trust_zone(text, "public_oss")["clean"])
        with self.subTest("DingTalk"):
            self.assertEqual(sender._sanitize_body(text), (text, []))
        with self.subTest("observation"):
            self.assertEqual(observations.redact_text(self.sha, preserve_git_sha=True), self.sha)
            self.assertNotIn(self.sha, observations.redact_text(self.sha))

    def test_credentials_and_actual_phones_stay_private(self):
        import observations
        from adapters.dingtalk.handoff import sender
        from core.handoff import drafts

        for raw, sensitive, category in (
            (f"secret={self.sha}", self.sha, "secret assignment"),
            (f"token={self.sha}", self.sha, "secret assignment"),
            (f"Authorization: Bearer {self.sha}", self.sha, "authorization header"),
            (f"Authorization: Bearer\r\n {self.sha}", self.sha, "authorization header"),
            (f'Authorization: Bearer "{self.sha}"', self.sha, "authorization header"),
            (f'Authorization: Bearer "\r\n {self.sha}"', self.sha, "authorization header"),
            (f'Authorization: Bearer " {self.sha}"', self.sha, "authorization header"),
            (f"Authorization: Basic\n{self.sha}", self.sha, "authorization header"),
            ("Authorization: Basic mysecret\nAccept: application/json", "mysecret", "authorization header"),
            ("Authorization: Bearer mocktoken\nNext: example", "mocktoken", "authorization header"),
            ("Authorization: Basic YTpiY2Q=\nNext: value", "YTpiY2Q=", "authorization header"),
            (f"Authorization: Basic abc:{self.sha}", self.sha, "authorization header"),
            (f"Authorization: Custom+Scheme {self.sha}", self.sha, "authorization header"),
            (f"token=Bearer {self.sha}", self.sha, "secret assignment"),
            (f"Authorization: ApiKey {self.sha}", self.sha, "authorization header"),
            (json.dumps({"Authorization": f"Bearer {self.sha}"}), self.sha, "authorization header"),
            (f"{self.sha} 13800138000", "13800138000", "phone number"),
        ):
            with self.subTest(category):
                self.assertEqual(drafts.scan_trust_zone(raw, "public_oss")["findings"], [category])
                cleaned, findings = sender._sanitize_body(raw)
                self.assertEqual(findings, [category])
                for value in (cleaned, hitl.redact(raw), observations.redact_text(raw, preserve_git_sha=True)):
                    self.assertNotIn(sensitive, value)
                    if category == "phone number":
                        self.assertEqual(value, f"{self.sha} <phone>")

    def test_auth_scheme_does_not_consume_the_next_field(self):
        import observations
        from adapters.dingtalk.handoff import sender

        for sep in ("\npassword: ", " password: ", "\r\n  password: ", " password= ", ' password="',
                    "\nx-api-key: ", " db_password= ", " access_token= ", " password = ",
                    ' "password": "', " password ", " db_password ", ' password "',
                    " password=\n", " password: \n", " password\n", " password \n",
                    " password\r\n ", ' password\n"', "\npassword\n: "):
            for prefix in ("Authorization: disabled", "Authorization: Bearer", "token=Bearer"):
                raw = f"{prefix}{sep}{self.sha}"
                for cleaned in (hitl.redact(raw), sender._sanitize_body(raw)[0],
                                observations.redact_text(raw, preserve_git_sha=True)):
                    self.assertNotIn(self.sha, cleaned)

        for sep in (" password: ", "\npassword: ", " password =", " password "):
            raw = f"Authorization: Basic mysecret{sep}{self.sha}"
            self.assertNotIn("mysecret", hitl.redact(raw))
            self.assertNotIn(self.sha, hitl.redact(raw))

    def test_quota_result_credential_boundaries(self):
        import signals

        for raw in (
            'password=syntheticValue',
            'password="nonsecret syntheticValue"',
            "password='nonsecret syntheticValue'",
            'password=\n "syntheticValue"',
            'password="nonsecret\nsyntheticValue"',
            '{"password":"nonsecret syntheticValue", "ok":"done"}',
            'password="nonsecret \\"test\\" syntheticValue"',
            'password="nonsecret syntheticValue',
            'Authorization: Bearer syntheticValue',
            'password=pass token=syntheticValue',
            'password="<redacted> syntheticValue"',
        ):
            with self.subTest(raw=raw):
                for redact in (hitl.redact, signals.redact):
                    cleaned = redact(raw)
                    self.assertNotIn("syntheticValue", cleaned)
                    self.assertEqual(redact(cleaned), cleaned)
                    if raw.startswith("{"):
                        self.assertEqual(json.loads(cleaned)["ok"], "done")

    def test_quoted_credentials_are_redacted_before_truncation(self):
        import inputs
        import observations
        import signals
        from adapters.dingtalk.handoff import sender

        for field in (
            'password="not a syntheticValue"', 'password="not\na syntheticValue"',
            "password= \r\n 'not a syntheticValue'", 'password="not \\"a\\" syntheticValue"',
            r'password="token\": not syntheticValue"', 'dbPassword "not syntheticValue"',
            r'password="/home/mock\" suffix syntheticValue"', r"token='/Users/mock\' suffix syntheticValue'",
            r"password='password\'=new syntheticValue'", 'password="token\': not syntheticValue"',
            r"password='not \'a\' syntheticValue'", r'password="not a syntheticValue\\"',
            r'password=\"not a syntheticValue\"', '"db_password": "not, a; syntheticValue"',
            'password="not a syntheticValue"token="more adjacentValue"',
            'password="" token="more adjacentValue"', 'password="not a syntheticValue" token=adjacentValue',
            'password="not a syntheticValue" "access_token": "more adjacentValue"',
            'Authorization: Bearer "not a syntheticValue"', 'Authorization: "Basic not a syntheticValue"',
            'token=Bearer "not a syntheticValue"', 'Authorization: disabled password="not a syntheticValue"',
            'Authorization: Bearer "password": "not a syntheticValue"',
            'token=Bearer password "not a syntheticValue"', 'password="not a syntheticValue" password=adjacentValue',
            json.dumps(json.dumps({"password": "a syntheticValue", "note": "public body"})),
            json.dumps({"password": 'not "a" syntheticValue', "token": "more adjacentValue"}),
        ):
            raw = f"before {field} after"
            with self.subTest(field=field):
                self.assertIsNotNone(signals.find_sensitive_data(raw))
                for result in (signals.redact(raw), hitl.redact(raw), observations.redact_text(raw),
                               inputs._redact_long(raw, 400), sender._sanitize_body(raw)[0]):
                    self.assertNotRegex(result, "syntheticValue|adjacentValue")
                    self.assertIn("<redacted>", result)
                    self.assertTrue(result.startswith("before ") and result.endswith(" after"), result)

    def test_quoted_body_and_escaped_json_survive_redaction(self):
        import observations
        import signals

        self.assertEqual(hitl.redact('Authorization: Bearer "a syntheticValue" after'),
                         "Authorization: <redacted> after")
        body = 'password=existingsecret\n"public title line" after'
        with self.subTest("body"):
            self.assertEqual(hitl.redact(body), 'password=<redacted>\n"public title line" after')
        nested = json.dumps(json.dumps({"password": 'a "test" syntheticValue', "note": "public body"}))
        wrapped = json.dumps(r"password='first\'x\' syntheticValue' token=adjacentValue")
        for redact in (signals.redact, hitl.redact, observations.redact_text):
            with self.subTest(redact=redact):
                self.assertEqual(json.loads(json.loads(redact(nested))),
                                 {"password": "<redacted>", "note": "public body"})
            with self.subTest(wrapped=redact):
                self.assertEqual(json.loads(redact(wrapped)), "password='<redacted>' token=<redacted>")

    def test_unclosed_or_long_quoted_credentials_and_public_sha(self):
        import signals

        for value in ('"not a syntheticValue', "'not\na syntheticValue", '"first ' + '\\"' * 50000 + 'tail'):
            raw = "password=" + value
            for redact in (hitl.redact, signals.redact):
                self.assertEqual(redact(raw), "password=" + value[0] + "<redacted>")
        raw = f'password="not {self.sha}"\n  published "{self.sha}"'
        self.assertEqual(hitl.redact(raw).count(self.sha), 1)
        self.assertTrue(hitl.redact(raw).endswith(f'\n  published "{self.sha}"'))
        self.assertNotIn(self.sha, signals.redact(raw))

    def test_long_ids_are_masked_as_a_whole_even_next_to_chinese(self):
        import observations
        import signals

        for value in (self.sha + "b", self.sha.upper(), "a1" * 20 + "e", "a1" * 19 + "e"):
            text = f"编号{value}。"
            with self.subTest(value):
                self.assertEqual(signals.find_sensitive_data(text), "long credential-like string")
                self.assertEqual(hitl.redact(text), "编号<id>。")
                self.assertEqual(observations.redact_text(text), "编号<id>。")
                self.assertEqual(signals.redact(text), "编号<id>。")

    def test_only_standalone_lowercase_full_hashes_are_exempt(self):
        from core.handoff import drafts

        for value in (self.sha.upper(), self.sha[:-1], "x" + self.sha, self.sha + "_", "-" + self.sha):
            with self.subTest(value):
                self.assertFalse(drafts.scan_trust_zone(value, "public_oss")["clean"])
                self.assertNotEqual(hitl.redact(value), value)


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

    def test_g3_decided_by_declared_target(self):  # [HITL1.AC7]
        self.add_outlet("stubgroup", extra=GROUP_TARGET)
        self.config(outlets=["stubgroup"])
        it = self.item(hitl_type="clarification")
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertIn("G3", res["errors"]["stubgroup"])
        self.assertEqual(self.calls("send"), [])
        res = hitl.notify(self.sr, it, confirmed=True, **self.ctx())
        self.assertEqual(res["errors"], {})
        self.assertEqual(len(self.calls("send")), 1)
        # owner-only follows the real target, not the routing role: a clarification item sent
        # to the owner DM needs no confirmation
        self.config(outlets=["stubchat"])
        res = hitl.notify(self.sr, self.item(hitl_type="clarification"), **self.ctx())
        self.assertEqual(res["errors"], {})

    def test_g2_allowlist_fail_closed(self):  # [HITL1.AC7]
        self.config(outlets=["stubchat"])
        it = self.item()
        res = hitl.notify(self.sr, it, **self.ctx(handoff_cfg={}))
        self.assertIn("G2", res["errors"]["stubchat"])
        self.assertEqual(self.calls("send"), [])
        res = hitl.notify(self.sr, it, **self.ctx())
        self.assertEqual(res["errors"], {})
        self.assertEqual(len(self.calls("send")), 1)

    def test_outlet_without_target_is_refused(self):  # [HITL1.AC7]
        self.add_outlet("stubbare", extra="")
        self.config(outlets=["stubbare"])
        res = hitl.notify(self.sr, self.item(), confirmed=True, **self.ctx())
        self.assertIn("target", res["errors"]["stubbare"])
        self.assertEqual(self.calls("send"), [])

    def test_quick_replies_go_through_the_g1_scan(self):
        self.config(outlets=["stubchat"])
        res = hitl.notify(self.sr, self.item(quick_replies=[{"label": "send", "text": "password=hunter2"}]),
                          **self.ctx())
        self.assertIn("stubchat", res["errors"])
        self.assertFalse(self.calls("send"))

    def test_notice_stays_open_on_failure_and_closes_when_flushed(self):
        """[IN-a3bdcc86] A notice stays open while an outlet fails and closes once a later flush delivers it."""
        fail_flag = self.tmp / "notice.fail"
        fail_flag.write_text("1", encoding="utf-8")
        flaky = TARGETS + (
            '\ndef send(item, ctx):\n'
            f'    if os.path.exists({str(fail_flag)!r}):\n'
            '        return {"ok": False, "error": "sandbox lock denied"}\n'
            '    _log("send", {"id": item["id"]})\n'
            '    return {"ok": True}\n'
        )
        self.add_outlet("stubflaky", extra=flaky)
        self.config(outlets=["local", "stubflaky"])
        notice = self.item(
            hitl_type="triage_decision", choices=[], recommended=None, urgency="normal",
            origin={"kind": "notice", "record_kind": "work_item"},
        )
        hitl.notify(self.sr, notice, **self.ctx())
        first = hitl.flush(self.sr, **self.ctx())
        self.assertEqual(len(first), 1)
        cur = hitl.get(self.sr, notice["id"])
        self.assertEqual((cur["status"], cur["queued"], sorted(cur["sent"])), ("open", True, ["local"]))
        self.assertIn("stubflaky", cur["send_errors"])
        fail_flag.unlink()
        second = hitl.flush(self.sr, **self.ctx())
        self.assertEqual(len(second), 1)
        cur = hitl.get(self.sr, notice["id"])
        self.assertEqual((cur["status"], cur["close_reason"], cur["queued"]), ("closed", "notice", False))
        self.assertEqual(sorted(cur["sent"]), ["local", "stubflaky"])
        self.assertEqual(len(self.calls("send")), 1)

    def test_other_notices_are_left_to_their_opener(self):
        """[IN-a3bdcc86] only the work item overview closes by itself once delivered."""
        self.config(outlets=["stubchat"])
        for origin in ({"kind": "notice", "record_kind": "feedback"}, {"kind": "notice"}):
            it = self.item(hitl_type="triage_decision", choices=[], recommended=None, urgency="normal", origin=origin)
            hitl.notify(self.sr, it, **self.ctx())
            hitl.flush(self.sr, **self.ctx())
            cur = hitl.get(self.sr, it["id"])
            self.assertEqual((cur["status"], cur["queued"]), ("open", False), origin)

    def test_outlets_see_only_needed_fields(self):  # [HITL1.AC7]
        self.config(outlets=["stubchat"])
        hitl.notify(self.sr, self.item(origin={"kind": "run", "mode": "question", "run_id": "r"}), **self.ctx())
        row = self.calls("send")[0]
        self.assertNotIn("origin", row["fields"])
        self.assertNotIn("sent", row["fields"])
        self.assertEqual((row["ctx"], row["settings"]), (["owner_dm", "settings"], {}))

    def test_each_outlet_gets_only_its_own_settings(self):  # sends as the bot need the robot code
        self.config(outlets=["stubchat"], outlet_settings={"stubchat": {"robot_code": "R1"}, "other": {"x": 1}})
        hitl.notify(self.sr, self.item(), **self.ctx())
        self.assertEqual(self.calls("send")[0]["settings"], {"robot_code": "R1"})

    def test_one_broken_outlet_does_not_stop_the_others(self):  # [HITL1.AC7]
        self.add_outlet("stubboom", extra=TARGETS + "\ndef send(item, ctx):\n    raise RuntimeError('boom')\n")
        broken = self.root / "adapters" / "stubsyntax" / "handoff"
        broken.mkdir(parents=True)
        (broken / "outlet.py").write_text("def (:\n", encoding="utf-8")
        self.config(outlets=["stubboom", "stubsyntax", "stubchat"])
        res = hitl.notify(self.sr, self.item(), **self.ctx())
        self.assertEqual(sorted(res["errors"]), ["stubboom", "stubsyntax"])
        self.assertEqual(res["sent"], ["stubchat"])
        self.assertTrue(res["queued"])

    def test_concurrent_blocking_sends_once(self):  # [HITL1.AC7]
        import threading
        self.config(outlets=["stubchat"])
        it = self.item()
        ts = [threading.Thread(target=lambda: hitl.notify(self.sr, it["id"], **self.ctx())) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(self.calls("send")), 1)

    def test_invalid_config_raises(self):  # [HITL1.AC6]
        (self.sr / "config").mkdir()
        (self.sr / "config" / "autopilot.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(hitl.HitlError):
            hitl.notify(self.sr, self.item(), **self.ctx())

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
        dflt = self.item(deadline=past, default="no", recommended="yes", urgency="normal")
        hard = self.item(deadline=past, default="yes", hard_gate=True, gate="push")
        rec_only = self.item(deadline=past, recommended="yes")
        future = self.item(deadline="2027-01-01T00:00:00Z", default="no")
        nodl = self.item(default="no")
        got = {i["id"]: i["apply"] for i in hitl.due_defaults(self.sr, now)}
        self.assertEqual(got, {dflt["id"]: "no", hard["id"]: "do not"})  # never the recommendation
        for skipped in (rec_only, future, nodl):
            self.assertNotIn(skipped["id"], got)
        # the tick applies the value through answer; a hard gate's "do not" is accepted
        out = hitl.answer(self.sr, hard["id"], got[hard["id"]], by="deadline", **self.ctx())
        self.assertEqual(out["item"]["answer"], "do not")
        self.assertNotIn(hard["id"], [i["id"] for i in hitl.due_defaults(self.sr, now)])

    def test_triage_and_acceptance_keep_waiting(self):  # [HITL1.AC8]
        past = "2026-01-01T00:00:00Z"
        now = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
        self.item(hitl_type="triage_decision", deadline=past, default="yes")
        self.item(hitl_type="acceptance_release", deadline=past, default="yes", recommended="yes")
        self.item(hitl_type="acceptance_release", deadline=past, hard_gate=True)
        self.assertEqual(hitl.due_defaults(self.sr, now), [])


class OutletLoadingTests(Base):
    def test_loaded_by_adapter_dir_from_both_ports(self):  # [HITL1.AC9]
        self.add_outlet("otherone", port="notify")
        self.assertTrue(hasattr(hitl.load_outlet(self.root, "stubchat"), "send"))
        self.assertEqual(hitl.load_outlet(self.root, "otherone").NAME, "otherone")
        with self.assertRaises(hitl.HitlError) as cm:
            hitl.load_outlet(self.root, "nope")
        self.assertEqual(cm.exception.code, "adapter_missing")
        with self.assertRaises(hitl.HitlError):
            hitl.load_outlet(self.root, "../etc")

    def test_real_adapters_load_by_dir_name(self):  # [HITL1.AC9]
        self.assertTrue(callable(hitl.load_outlet(REPO, "dingtalk").parse_card_action))
        self.assertTrue(callable(hitl.load_outlet(REPO, "macos").send))

    def test_core_names_no_outlet_or_channel(self):  # [HITL1.AC9]
        text = (REPO / "core" / "handoff" / "hitl.py").read_text(encoding="utf-8").lower()
        for banned in ("dingtalk", "macos", "osascript", "slack", "telegram", "wechat", "feishu", "dws"):
            self.assertIsNone(re.search(rf"\b{banned}\b", text), banned)


# What `dws dev connect notify` prints on success (`messageId` is what the plain text send reports).
OK_SEND = '{"success": true, "messageId": "m1"}'
# `dws dev connect notify` answers with the dws result envelope.
OK_NOTIFY = '{"ok": true, "outcome": "success", "data": {"success": true, "delivered": "card", "outTrackIds": ["m1"]}}'


class DingTalkOutletTests(Base):
    def setUp(self):
        super().setUp()
        self.mod = _load("adapters/dingtalk/handoff/outlet.py", "dt_outlet")
        self.cmds = []

        def run_cmd(cmd, **_kw):
            self.cmds.append(cmd)
            out = OK_NOTIFY if "notify" in cmd else OK_SEND
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        self.run_cmd = run_cmd

    def test_parse_card_action(self):  # [HITL1.AC10]
        p = {"hitl_id": "H-0a1b2c3d", "choice": "yes"}
        self.assertEqual(self.mod.parse_card_action(p), ("H-0a1b2c3d", "yes"))
        self.assertEqual(self.mod.parse_card_action(json.dumps(p)), ("H-0a1b2c3d", "yes"))
        self.assertEqual(self.mod.parse_card_action({"value": json.dumps(p), "userId": "u"}), ("H-0a1b2c3d", "yes"))
        self.assertEqual(self.mod.parse_card_action({"actionValue": {"params": p}}), ("H-0a1b2c3d", "yes"))
        for bad in ({}, {"hitl_id": "x", "choice": "y"}, {"hitl_id": "H-0a1b2c3d"}, "not json", None):
            with self.assertRaises(ValueError):
                self.mod.parse_card_action(bad)

    def test_sends_and_replies_as_the_bot_never_as_the_owner(self):
        # Regression: HITL messages went out through `--as=user`, i.e. from the owner's own account,
        # so the owner could not answer them to the bot. They must come from the bot.
        it = self.item(title="Push branch?", body="line one\nline two")
        ctx = {"owner_dm": {"adapter": "dingtalk", "target": "staff-1"}, "settings": {"robot_code": "ROBOT1"}}
        rec = self.mod.send(it, ctx, run_cmd=self.run_cmd)
        self.assertTrue(rec["ok"], rec)
        cmd = self.cmds[-1]
        for flag in ("--robot-code=ROBOT1", "--users=staff-1"):
            self.assertIn(flag, cmd)
        self.assertNotIn("--as=user", cmd)
        self.assertEqual(cmd[1:4], ["dev", "connect", "notify"])  # the card path; dws renders the text form
        origin = {"kind": "chat_thread", "outlet": "dingtalk", "thread": {"target_kind": "group", "target": "cid9"}}
        self.assertTrue(self.mod.reply(origin, "done", ctx, run_cmd=self.run_cmd)["ok"])
        self.assertIn("--group=cid9", self.cmds[-1])
        self.assertIn("--as=bot", self.cmds[-1])
        # Without a robot code nothing is sent, and never as the owner.
        sent = len(self.cmds)
        for bare in ({"owner_dm": ctx["owner_dm"]}, {"owner_dm": ctx["owner_dm"], "settings": {}}):
            rec = self.mod.send(it, bare, run_cmd=self.run_cmd)
            self.assertFalse(rec["ok"])
            self.assertIn("robot_code", rec["error"])
            self.assertFalse(self.mod.reply(origin, "done", bare, run_cmd=self.run_cmd)["ok"])
        self.assertEqual(len(self.cmds), sent)

    def test_bot_command_shapes_and_no_user_fallback(self):
        from adapters.dingtalk.handoff import sender
        group = sender.build_command({"target_kind": "group", "target": "cid1", "title": "t"}, "a\nb",
                                     send_mode="bot", robot_code="R")
        self.assertEqual(group, ["dws", "chat", "+messages-send", "--as=bot", "--robot-code=R", "--group=cid1",
                                 "--title=t", "--text=a\n\nb", "--yes"])
        dm = sender.build_command({"target_kind": "dm", "target": "u1"}, "x", send_mode="bot", robot_code="R",
                                  dry_run=True)
        self.assertEqual(dm[-3:], ["--users=u1", "--text=x", "--dry-run"])  # no title when none is given
        for code in (None, ""):
            with self.assertRaises(sender.HandoffError):
                sender.build_command({"target_kind": "dm", "target": "u1"}, "x", send_mode="bot", robot_code=code)

    def test_a_bot_send_reported_as_failed_is_not_delivered(self):
        def failed(cmd, **_kw):
            return SimpleNamespace(returncode=0, stdout='{"failedCount": 1, "success": false}', stderr="")
        ctx = {"owner_dm": {"adapter": "dingtalk", "target": "staff-1"}, "settings": {"robot_code": "R"}}
        self.assertFalse(self.mod.send(self.item(), ctx, run_cmd=failed)["ok"])

    def test_send_and_reply_go_through_sender(self):  # [HITL1.AC10]
        it = self.item(title="Push branch?")
        ctx = {"owner_dm": {"adapter": "dingtalk", "target": "staff-1"}, "settings": {"robot_code": "R"}}
        self.assertEqual(self.mod.target(it, ctx), {"adapter": "dingtalk", "target_kind": "dm", "target": "staff-1"})
        rec = self.mod.send(it, ctx, run_cmd=self.run_cmd)
        self.assertEqual((rec["ok"], rec["delivered"], rec["external_ref"]), (True, "card", "m1"))
        self.assertNotIn("degraded", rec)
        self.assertIn("--users=staff-1", self.cmds[0])
        self.assertFalse(self.mod.send(it, {"owner_dm": None}, run_cmd=self.run_cmd)["ok"])  # no raise
        self.assertIsNone(self.mod.target(it, {"owner_dm": {"adapter": "other", "target": "x"}}))
        origin = {"kind": "chat_thread", "outlet": "dingtalk", "thread": {"target_kind": "group", "target": "cid9"}}
        self.assertEqual(self.mod.reply_target(origin, ctx),
                         {"adapter": "dingtalk", "target_kind": "group", "target": "cid9"})
        self.assertTrue(self.mod.reply(origin, "done", ctx, run_cmd=self.run_cmd)["ok"])
        self.assertIn("--group=cid9", self.cmds[-1])
        self.assertFalse(self.mod.reply({}, "done", ctx, run_cmd=self.run_cmd)["ok"])
        self.assertIsNone(self.mod.reply_target({}, ctx))

    def test_send_failure_is_a_receipt(self):  # [HITL1.AC10]
        def boom(cmd, **_kw):
            return SimpleNamespace(returncode=1, stdout="", stderr="denied")

        ctx = {"owner_dm": {"adapter": "dingtalk", "target": "staff-1"}, "settings": {"robot_code": "R"}}
        rec = self.mod.send(self.item(), ctx, run_cmd=boom)
        self.assertFalse(rec["ok"])
        self.assertIn("denied", rec["error"])

    def test_dws_is_found_outside_path(self):
        from adapters.dingtalk.handoff import sender
        with tempfile.TemporaryDirectory() as home:
            bin_dir = Path(home) / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            dws = bin_dir / "dws"
            dws.write_text("#!/bin/sh\n")
            with mock.patch.object(sender.shutil, "which", return_value=None), \
                    mock.patch.object(sender.Path, "home", return_value=Path(home)):
                self.assertEqual(sender.resolve_dws(), "dws")  # not executable: the bare name
                dws.chmod(0o755)
                self.assertEqual(sender.resolve_dws(), str(dws))
            with mock.patch.object(sender.shutil, "which", return_value="/opt/bin/dws"):
                self.assertEqual(sender.resolve_dws(), "/opt/bin/dws")
            env = {k: v for k, v in os.environ.items() if k != "DWS_BIN"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(sender, "resolve_dws", return_value="/x/dws"):
                ctx = {"owner_dm": {"adapter": "dingtalk", "target": "staff-1"}, "settings": {"robot_code": "R"}}
                self.mod.send(self.item(), ctx, run_cmd=self.run_cmd)
                self.assertEqual(self.cmds[-1][0], "/x/dws")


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

    def test_target_is_the_owner_device(self):  # [HITL1.AC11]
        self.assertEqual(self.mod.target(self.item(), {}), {"owner_device": True})
        # through core: no G2 allowlist and no G3 for an owner-device notice
        self.config(outlets=["macos"])
        fake = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch("subprocess.run", return_value=fake) as run:
            res = hitl.notify(self.sr, self.item(hitl_type="clarification"), loome_root=REPO, handoff_cfg={})
        self.assertEqual(res["errors"], {})
        self.assertEqual(run.call_args.args[0][:2], ["osascript", "-e"])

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
        self.assertTrue(proc.stdout, proc.stderr[-1500:])
        return proc.returncode, json.loads(proc.stdout)

    def test_list_without_file_then_answer_flow(self):  # [HITL1.AC12]
        code, out = self.run_cli("hitl", "list")
        self.assertEqual((code, out["ok"], out["data"]["items"]), (0, True, []))
        self.assertFalse((self.sr / "hitl").exists())
        it = self.item(urgency="normal", deadline="2027-01-01T00:00:00Z")
        hitl.notify(self.sr, it, **self.ctx())  # queued (default outlet is local)
        code, out = self.run_cli("hitl", "list", "--json")
        self.assertEqual(code, 0)
        self.assertNotIn("flushed", out["data"])  # list is read-only; `hitl flush` sends
        self.assertTrue(hitl.get(self.sr, it["id"])["queued"])
        code, out = self.run_cli("hitl", "flush")
        self.assertEqual([r["id"] for r in out["data"]["flushed"]], [it["id"]])
        code, out = self.run_cli("hitl", "list")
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
