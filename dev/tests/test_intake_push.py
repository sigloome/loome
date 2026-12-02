"""Intake processor, second wave: `--view decide`, `--due-push`, `intake push`, `intake prep-apply`.

The CLI is driven through subprocess in a fake HOME with a temporary repo, data store and state
root. Sending is tested in-process with `delivery.intake_push` and a fake sender, so nothing real
is ever sent.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / "core" / "delivery-workflow"
DELIVERY = WORKFLOW / "delivery.py"
DATA_CLI = os.environ.get("LOOME_TEST_DATA_CLI") or str(REPO / "core" / "store" / "loome_data.py")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(WORKFLOW))

import config as cfg_mod  # noqa: E402
import data as data_mod  # noqa: E402
import delivery as delivery_mod  # noqa: E402
import intake as intake_mod  # noqa: E402
from core.handoff import drafts as handoff_drafts  # noqa: E402

RULES = {"schema_version": 1, "owner": "alice", "default_priority": "P2", "rules": []}
T0 = dt.datetime(2026, 12, 7, 9, 30, tzinfo=dt.timezone.utc)  # a Monday


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class PushBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-push-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("LOOME_", "GIT_"))
                    and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")}
        self.env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", LOOME_DATA_DB=str(self.tmp / "data.db"),
                        LOOME_DATA_CLI=DATA_CLI, LOOME_STATE_ROOT=str(self.state), LOOME_INTAKE_SYNC="0")
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", RULES)
        self.config_path = self.repo / ".loome" / "config" / "project.json"
        self.identities()
        self.configure()

    def identities(self, with_channel=True):
        channels = {"im": {"actor_id": "u-alice", "conversation_id": "dm-alice"}} if with_channel else {}
        write_json(self.state / "identities.json", {"alice": {"display_name": "Alice", "channels": channels}})

    def configure(self, processor=None, hitl=None, allowed_users=("u-alice",)):
        delivery = {
            "project": "demo",
            "entrypoints": {"requirements": {"skill": "requirements-management", "provider": "local"},
                            "development": {"skill": "development-workflow", "method": "plain"}},
            "roles": {"owner": "alice"},
            "hitl": {"default_adapter": "im", **(hitl or {})},
            "handoff": {"allowed_targets": {"adapters": ["im"], "users": list(allowed_users)}},
        }
        if processor is not None:
            delivery["intake_processor"] = processor
        write_json(self.config_path, {
            "paths": {"intake_rules": "project/delivery/intake-rules.json", "requirements": "local/requirements"},
            "delivery": delivery})

    # -- CLI helpers
    def run_cli(self, *args):
        proc = subprocess.run([sys.executable, "-B", str(DELIVERY), *args], cwd=self.repo, env=self.env,
                              capture_output=True, text=True)
        try:
            env = json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            self.fail(f"no envelope from {args}: {proc.stdout!r} {proc.stderr!r}")
        return proc.returncode, env

    def ok(self, *args):
        code, env = self.run_cli(*args)
        self.assertEqual(code, 0, env)
        self.assertTrue(env["ok"], env)
        return env["data"]

    def fails(self, *args, code, error):
        rc, env = self.run_cli(*args)
        self.assertFalse(env["ok"], env)
        self.assertEqual((rc, env["error"]["code"]), (code, error), env)
        return env["error"]

    def add(self, ref, title, *extra, source="chat"):
        return self.ok("intake", "add", "--source", source, "--ref", ref, "--title", title,
                       "--requester", "alice", *extra)

    def record(self, ref, digest=None, summary="a short summary", ptype="feature"):
        path = self.tmp / "prep.json"
        write_json(path, {"type": ptype, "summary": summary, "digest": digest})
        return self.ok("intake", "prep-record", ref, "--data", f"@{path}", "--by", "agent:processor")

    def processed(self, ref, title, digest=None, *extra, **kw):
        item = self.add(ref, title, *extra)
        self.record(item["alias"], digest, **kw)
        return item

    def decide_rows(self, *extra):
        return self.ok("intake", "list", "--view", "decide", *extra)

    # -- in-process helpers (a fake sender, an injected clock)
    def inproc(self):
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        conf = cfg_mod.load(str(self.config_path))
        rules = intake_mod.load_rules(conf.rules_path)
        return conf, intake_mod.Intake(data_mod.Data(None), conf.project, rules)

    def push(self, q, conf, sender=None, now_dt=T0, dry_run=False, limit=4):
        args = SimpleNamespace(by="agent:intake-processor", dry_run=dry_run, limit=limit)
        return delivery_mod.intake_push(conf, q, self.state, args, sender=sender, now_dt=now_dt)

    def pushed_of(self, ref):
        return (self.ok("intake", "show", ref).get("prep") or {}).get("pushed")


SUGGEST = {"decision": "accept", "priority": "P2", "reason": "small and clear"}


class DecideViewTests(PushBase):
    def test_view_selects_owner_related_fresh_new_or_needs_info(self):
        fresh = self.processed("d1", "fresh item", SUGGEST)
        needs = self.processed("d2", "needs info item", SUGGEST)
        self.ok("intake", "decide", needs["alias"], "--decision", "needs_info", "--waiting-on", "bob", "--by", "alice")
        self.add("d3", "never processed")
        stale = self.processed("d4", "stale prep", SUGGEST)
        self.ok("intake", "edit", stale["alias"], "--note", "more detail", "--by", "alice")
        other = self.ok("intake", "add", "--source", "chat", "--ref", "d5", "--title", "someone else",
                        "--requester", "bob")
        self.record(other["alias"], SUGGEST)
        accepted = self.processed("d6", "already accepted", {"decision": None, "priority": None})
        self.ok("intake", "decide", accepted["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        declined = self.processed("d7", "declined", SUGGEST)
        self.ok("intake", "decide", declined["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        rows = self.decide_rows()
        # The needs_info item was decided after its prep, so it is not offered again ...
        self.assertEqual(sorted(r["title"] for r in rows), ["fresh item"])
        row = rows[0]
        self.assertEqual(row["prep"], {"summary": "a short summary", "digest": SUGGEST, "pushed": None})
        self.assertEqual(row["prep_state"], "fresh")
        self.assertEqual(fresh["alias"], row["alias"])
        self.assertEqual(self.ok("intake", "list", "--view", "decide", "--due-push")[0]["alias"], fresh["alias"])
        # ... until its content changes and it is processed again.
        self.ok("intake", "edit", needs["alias"], "--note", "the answer came", "--by", "alice")
        self.assertEqual(sorted(r["title"] for r in self.decide_rows()), ["fresh item"])
        self.record(needs["alias"], SUGGEST)
        self.assertEqual(sorted(r["title"] for r in self.decide_rows()), ["fresh item", "needs info item"])
        self.assertEqual(sorted(r["title"] for r in self.decide_rows("--due-push")), ["fresh item", "needs info item"])

    def test_view_without_digest_and_without_owner(self):
        self.processed("d1", "no digest")
        row = self.decide_rows()[0]
        self.assertEqual(row["prep"]["digest"], {"decision": None, "priority": None, "reason": None})
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {**RULES, "owner": None})
        rc, env = self.run_cli("intake", "list", "--view", "decide")
        self.assertEqual((rc, env["data"]), (0, []))
        self.assertTrue(any("owner" in w for w in env["warnings"]), env)

    def test_due_push_needs_the_decide_view_and_valid_config(self):
        self.fails("intake", "list", "--due-push", code=2, error="usage")
        self.configure(processor={"push": {"times": ["9:30"]}})
        self.fails("intake", "list", "--view", "decide", "--due-push", code=2, error="usage")
        self.decide_rows()  # without --due-push the config is not read


class DuePushTests(PushBase):
    def test_due_push_rules_with_injected_clock(self):
        conf, q = self.inproc()
        a = self.processed("p1", "first", SUGGEST)
        b = self.processed("p2", "second", SUGGEST)
        due = lambda when: sorted(r["title"] for r in q.list(  # noqa: E731
            None, None, view="decide", due_push=True, push_cfg=intake_mod.processor_config(None)["push"],
            now_dt=when))
        self.assertEqual(due(T0), ["first", "second"])
        q.mark_pushed([a["id"]], by="t", channel="im", now_dt=T0)
        self.assertEqual(due(T0 + dt.timedelta(days=2)), ["second"])
        self.assertEqual(due(T0 + dt.timedelta(days=3)), ["second"])  # exactly renotify_days: not yet
        self.assertEqual(due(T0 + dt.timedelta(days=3, seconds=1)), ["first", "second"])
        # The pushed row shows when, and a changed basis or suggestion makes it due again.
        rows = q.list(None, None, view="decide")
        self.assertEqual({r["title"]: r["prep"]["pushed"] for r in rows},
                         {"first": {"at": "2026-12-07T09:30:00Z", "status": "sent", "current": True},
                          "second": None})

        def tweak(key, value):
            def fn(item):
                item["prep"]["pushed"][key] = value
                return {}
            q.mutate(a["id"], fn)
        tweak("basis", "other")
        self.assertEqual(due(T0), ["first", "second"])
        tweak("basis", q.load(a["id"])[0]["prep"]["basis"])
        self.assertEqual(due(T0), ["second"])
        tweak("suggestion", {"decision": "decline", "priority": None})
        self.assertEqual(due(T0), ["first", "second"])
        self.assertIsNotNone(b)

    def test_config_defaults_and_validation(self):
        cfg = intake_mod.processor_config(None)
        self.assertEqual(cfg["push"], {"times": ["09:30", "13:30"], "weekdays_only": True, "renotify_days": 3,
                                       "auto_send_to_owner": False})
        self.assertEqual(list(cfg), ["push"])
        merged = intake_mod.processor_config({"push": {"renotify_days": 1}})
        self.assertEqual((merged["push"]["renotify_days"], merged["push"]["times"][0]), (1, "09:30"))
        for bad in ("x", {"other": 1}, {"push": []}, {"push": {"times": []}}, {"push": {"times": ["25:00"]}},
                    {"push": {"weekdays_only": "yes"}}, {"push": {"auto_send_to_owner": 1}},
                    {"push": {"renotify_days": -1}}, {"push": {"renotify_days": True}},
                    {"push": {"unknown": 1}}, {"reply_channels": ["session"]}):
            with self.assertRaises(intake_mod.IntakeError, msg=bad) as ctx:
                intake_mod.processor_config(bad)
            self.assertEqual(ctx.exception.code, "usage")


class PushTests(PushBase):
    def test_dry_run_builds_a_structural_message_and_writes_nothing(self):
        for i in range(3):
            self.processed(f"m{i}", f"title {i}", {**SUGGEST, "reason": f"reason {i}"},
                           summary="SECRET-REQUESTER-WORDS")
        out = self.ok("intake", "push", "--by", "agent:intake-processor", "--dry-run", "--limit", "2")
        self.assertTrue(out["dry_run"])
        self.assertEqual((out["pushed"], len(out["items"]), out["remaining"], out["plan"]), (0, 2, 1, "draft"))
        lines = out["message"].split("\n")
        self.assertEqual(lines[0], "intake 待决定 2 条（回复'按建议'或逐条回复编号+决定）")
        self.assertRegex(lines[1], r"^IN-\S+ title 0 — 建议 接受 P2：reason 0$")
        self.assertEqual(lines[-1], "另有 1 条待决定")
        for word in ("SECRET-REQUESTER-WORDS", "alice", "short summary"):
            self.assertNotIn(word, out["message"])
        self.assertEqual(out["route"]["primary_surface"], "owner_dm")
        self.assertFalse((self.state / "handoff").exists())
        self.assertTrue(all(r["prep"]["pushed"] is None for r in self.decide_rows()))

    def test_nothing_due_pushes_nothing(self):
        self.add("n1", "not processed")
        out = self.ok("intake", "push", "--by", "agent:intake-processor")
        self.assertEqual((out["pushed"], out["items"], out["draft_id"], out["sent"]), (0, [], None, False))
        self.assertFalse((self.state / "handoff").exists())

    def test_without_auto_send_the_draft_stays_pending_and_items_are_not_due_again(self):
        item = self.processed("a1", "wait for me", SUGGEST)
        out = self.ok("intake", "push", "--by", "agent:intake-processor")
        self.assertEqual((out["pushed"], out["sent"], out["reason"]), (1, False, "pending_owner_confirmation"))
        drafts = self.ok("handoff", "list", "--status", "pending")
        self.assertEqual([d["id"] for d in drafts], [out["draft_id"]])
        self.assertEqual((drafts[0]["adapter"], drafts[0]["target_kind"], drafts[0]["target"], drafts[0]["hitl_type"]),
                         ("im", "dm", "u-alice", "triage_decision"))
        pushed = self.pushed_of(item["alias"])
        self.assertEqual((pushed["status"], pushed["draft_id"], pushed["channel"]), ("pending", out["draft_id"], "im"))
        self.assertEqual(self.decide_rows()[0]["prep"]["pushed"]["current"], False)
        again = self.ok("intake", "push", "--by", "agent:intake-processor")
        self.assertEqual((again["pushed"], again["reason"], again["draft_id"]), (0, "nothing_due", None))
        self.assertEqual(len(self.ok("handoff", "list", "--status", "pending")), 1)
        self.assertEqual(self.decide_rows("--due-push"), [])

    def test_pending_pushes_settle_when_the_draft_is_sent_or_rejected(self):
        conf, q = self.inproc()
        sent_item = self.processed("g1", "to be sent", SUGGEST)
        out = self.push(q, conf)
        self.assertEqual((out["pushed"], out["reason"]), (1, "pending_owner_confirmation"))
        # The owner sends the draft elsewhere (any path that ends in the draft being sent).
        draft = handoff_drafts.get_draft(self.state, out["draft_id"])
        handoff_drafts.send_draft(self.state, draft["id"], confirm=True, sha256=draft["payload_sha256"],
                                  sender=lambda d, dry_run=False: {"ok": True}, handoff_cfg=conf.delivery["handoff"])
        later = T0 + dt.timedelta(minutes=5)
        self.assertEqual(self.push(q, conf, now_dt=later)["reconciled"], 1)
        pushed = self.pushed_of(sent_item["alias"])
        self.assertEqual(pushed["status"], "sent")
        self.assertTrue(self.decide_rows()[0]["prep"]["pushed"]["current"])
        # A rejected draft makes its items due again.
        rejected_item = self.processed("g2", "to be rejected", SUGGEST)
        out = self.push(q, conf, now_dt=later)
        handoff_drafts.reject_draft(self.state, out["draft_id"], reason="not now")
        res = self.push(q, conf, now_dt=later, dry_run=True)
        self.assertEqual(res["reason"], "nothing_due")  # a dry run settles nothing, so the item still waits
        res = self.push(q, conf, now_dt=later)
        self.assertEqual(res["reconciled"], 1)
        self.assertIsNone(self.pushed_of(rejected_item["alias"]))
        self.assertEqual([r["alias"] for r in self.decide_rows("--due-push")], [rejected_item["alias"]])

    def test_an_already_delivered_draft_marks_the_items_sent(self):
        self.configure(processor={"push": {"auto_send_to_owner": True}})
        conf, q = self.inproc()
        item = self.processed("ad1", "delivered before", SUGGEST)
        first = self.push(q, conf, sender=lambda d, dry_run=False: {"ok": True})
        self.assertTrue(first["sent"])
        # Simulate a lost write after the send: the item is due again with the same content.
        def clear(cur):
            del cur["prep"]["pushed"]
            return {}
        q.mutate(item["id"], clear)
        out = self.push(q, conf, sender=lambda d, dry_run=False: self.fail("already delivered"))
        self.assertEqual((out["reason"], out["pushed"], out["sent"]), ("already_sent", 1, False))
        self.assertEqual(self.pushed_of(item["alias"])["status"], "sent")

    def test_auto_send_needs_the_route_owner_to_be_the_rules_owner(self):
        self.configure(processor={"push": {"auto_send_to_owner": True}})
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {**RULES, "owner": "bob"})
        conf, q = self.inproc()
        item = self.processed("om1", "other owner", SUGGEST, "--requester", "bob")
        out = self.push(q, conf, sender=lambda d, dry_run=False: self.fail("must not send"))
        self.assertEqual((out["sent"], out["reason"], out["plan"]), (False, "owner_mismatch", "draft"))
        self.assertEqual(self.pushed_of(item["alias"])["status"], "pending")

    def test_auto_send_to_owner_sends_with_the_drafts_sha_and_records_pushed(self):
        self.configure(processor={"push": {"auto_send_to_owner": True}})
        conf, q = self.inproc()
        items = [self.processed(f"s{i}", f"send {i}", SUGGEST) for i in range(2)]
        calls = []

        def sender(draft, dry_run=False):
            calls.append((draft["target"], draft["body"], dry_run))
            return {"ok": True, "external_ref": "ext-1"}

        out = self.push(q, conf, sender=sender)
        self.assertEqual((out["sent"], out["pushed"], out["plan"]), (True, 2, "send"))
        self.assertEqual(calls, [("u-alice", out["message"], False)])
        pushed = self.pushed_of(items[0]["alias"])
        self.assertEqual((pushed["at"], pushed["channel"], pushed["draft_id"]),
                         ("2026-12-07T09:30:00Z", "im", out["draft_id"]))
        self.assertEqual(pushed["basis"], q.load(items[0]["id"])[0]["prep"]["basis"])
        history = q.load(items[0]["id"])[0]["history"]
        self.assertEqual(history[-1]["event"], "prep_pushed")
        self.assertEqual(handoff_drafts.get_draft(self.state, out["draft_id"])["status"], "sent")
        # Nothing is due afterwards, so a second run sends nothing.
        self.assertEqual(self.push(q, conf, sender=sender)["pushed"], 0)
        self.assertEqual(len(calls), 1)

    def test_a_refused_send_records_nothing(self):
        self.configure(processor={"push": {"auto_send_to_owner": True}}, allowed_users=("someone-else",))
        conf, q = self.inproc()
        item = self.processed("r1", "blocked", SUGGEST)
        calls = []
        out = self.push(q, conf, sender=lambda d, dry_run=False: calls.append(d) or {"ok": True})
        self.assertEqual((out["sent"], out["pushed"], out["reason"]), (False, 0, "send_refused:target_not_allowed"))
        self.assertEqual(calls, [])
        self.assertIsNone(self.pushed_of(item["alias"]))

    def test_local_queue_fallback_records_pushed_without_a_draft(self):
        self.identities(with_channel=False)
        item = self.processed("q1", "queue me", SUGGEST)
        out = self.ok("intake", "push", "--by", "agent:intake-processor")
        self.assertEqual((out["pushed"], out["sent"], out["reason"], out["draft_id"]), (1, False, "local_queue", None))
        pushed = self.pushed_of(item["alias"])
        self.assertEqual((pushed["channel"], pushed["draft_id"], pushed["status"]), ("local_queue", None, "local_queue"))
        row = self.decide_rows()[0]
        self.assertEqual(row["prep"]["pushed"]["status"], "local_queue")
        self.assertTrue(row["prep"]["pushed"]["current"])
        self.assertFalse((self.state / "handoff").exists())

    def test_quiet_hours_defer_without_drafting_or_recording(self):
        self.configure(processor={"push": {"auto_send_to_owner": True}},
                       hitl={"quiet_hours": {"start": "21:00", "end": "09:00", "tz_offset_minutes": 0}})
        conf, q = self.inproc()
        item = self.processed("w1", "late", SUGGEST)
        night = dt.datetime(2026, 12, 7, 22, 0, tzinfo=dt.timezone.utc)
        out = self.push(q, conf, sender=lambda d, dry_run=False: self.fail("must not send"), now_dt=night)
        self.assertEqual((out["pushed"], out["sent"], out["draft_id"], out["reason"]), (0, False, None, "quiet_hours"))
        self.assertIsNone(self.pushed_of(item["alias"]))

    def test_bad_limit_and_bad_config_are_usage_errors(self):
        self.processed("b1", "item", SUGGEST)
        self.fails("intake", "push", "--by", "x", "--limit", "0", code=2, error="usage")
        self.configure(processor={"push": {"renotify_days": "3"}})
        self.fails("intake", "push", "--by", "x", "--dry-run", code=2, error="usage")


class PrepApplyTests(PushBase):
    def apply(self, ref, *extra):
        return self.ok("intake", "prep-apply", ref, "--by", "alice", *extra)

    def test_accept_with_the_suggested_priority(self):
        item = self.processed("x1", "accept me", SUGGEST)
        out = self.apply(item["alias"])
        self.assertEqual((out["id"], out["status"], out["applied"]), (item["id"], "accepted", ["decision accept P2"]))
        shown = self.ok("intake", "show", item["alias"])
        self.assertEqual((shown["priority"], shown["history"][-1]["event"]), ("P2", "prep_applied"))
        self.assertEqual(shown["history"][-1]["applied"], ["decision accept P2"])

    def test_overrides_win_over_the_suggestion(self):
        item = self.processed("x2", "override me", SUGGEST)
        out = self.apply(item["alias"], "--decision", "decline", "--reason", "owner says no")
        self.assertEqual((out["status"], out["applied"]), ("declined", ["decision decline"]))
        item = self.processed("x3", "priority override", SUGGEST)
        out = self.apply(item["alias"], "--priority", "P0")
        self.assertEqual(out["applied"], ["decision accept P0"])

    def test_missing_pieces_are_refused_by_decide(self):
        item = self.processed("x4", "needs priority", {"decision": "accept", "priority": None, "reason": "r"})
        self.fails("intake", "prep-apply", item["alias"], "--by", "alice", code=2, error="usage")
        item = self.processed("x5", "defer without reason", {"decision": "defer", "priority": None, "reason": None})
        self.fails("intake", "prep-apply", item["alias"], "--by", "alice", code=2, error="usage")
        bug = self.processed("x6", "a bug", SUGGEST, "--kind", "bug", ptype="bug")
        self.fails("intake", "prep-apply", bug["alias"], "--by", "alice", code=1, error="gate")
        self.assertEqual(self.ok("intake", "show", bug["alias"])["status"], "new")

    def test_needs_info_waits_on_the_requester(self):
        item = self.processed("x7", "ask", {"decision": "needs_info", "priority": None, "reason": "which repo?"})
        out = self.apply(item["alias"])
        self.assertEqual(out["status"], "needs_info")
        self.assertEqual(self.ok("intake", "show", item["alias"])["waiting_on"], "alice")
        noreason = self.processed("x8", "ask again", {"decision": "needs_info", "priority": None, "reason": None})
        self.fails("intake", "prep-apply", noreason["alias"], "--by", "alice", code=2, error="usage")
        nobody = self.ok("intake", "add", "--source", "manual", "--ref", "x9", "--title", "no requester")
        self.record(nobody["alias"], {"decision": "needs_info", "priority": None, "reason": "why"})
        self.fails("intake", "prep-apply", nobody["alias"], "--by", "alice", code=2, error="usage")

    def test_links_are_applied_once(self):
        other = self.add("l0", "other")
        item = self.processed("l1", "linked", {**SUGGEST, "relates": [other["alias"]],
                                               "depends_on": [other["alias"]]})
        out = self.apply(item["alias"])
        self.assertEqual(out["applied"], [f"link relates {other['alias']}", f"link depends_on {other['alias']}",
                                          "decision accept P2"])
        shown = self.ok("intake", "show", item["alias"])
        self.assertEqual(len(shown["relates"]), 1)
        self.assertEqual(len(shown["depends_on"]), 1)

    def test_attach_to_attaches_the_report_then_marks_a_duplicate(self):
        keep = self.add("k1", "kept", "--kind", "feature")
        dup = self.processed("k2", "same request", {"decision": "duplicate", "priority": None,
                                                    "reason": "same as kept", "attach_to": keep["alias"]})
        out = self.apply(dup["alias"])
        self.assertEqual((out["status"], out["applied"]),
                         ("duplicate", [f"attach-report {keep['alias']}", "decision duplicate"]))
        kept = self.ok("intake", "show", keep["alias"])
        self.assertEqual([(r["source"], r["ref"]) for r in kept["reports"]], [("chat", "k2")])
        shown = self.ok("intake", "show", dup["alias"])
        self.assertEqual(shown["duplicate_of"], keep["id"])

    def test_duplicate_of_marks_a_duplicate_without_attaching(self):
        keep = self.add("e1", "kept")
        dup = self.processed("e2", "dup", {"duplicate_of": keep["alias"], "reason": "same"})
        out = self.apply(dup["alias"])
        self.assertEqual((out["status"], out["applied"]), ("duplicate", ["decision duplicate"]))

    def test_an_override_other_than_duplicate_skips_the_duplicate_target(self):
        keep = self.add("o1", "kept")
        item = self.processed("o2", "maybe dup", {"duplicate_of": keep["alias"], "reason": "same"})
        out = self.apply(item["alias"], "--decision", "accept", "--priority", "P3")
        self.assertEqual((out["status"], out["applied"]), ("accepted", ["decision accept P3"]))

    def test_kind_correction_goes_through_edit(self):
        item = self.processed("c1", "really a chore", {**SUGGEST, "kind": "chore"})
        out = self.apply(item["alias"])
        self.assertEqual(out["applied"], ["decision accept P2", "kind chore"])
        self.assertEqual(self.ok("intake", "show", item["alias"])["kind"], "chore")

    def test_a_kind_correction_to_bug_without_repro_changes_nothing(self):
        other = self.add("n0", "other")
        item = self.processed("n1", "turns out a bug", {**SUGGEST, "kind": "bug", "relates": [other["alias"]]})
        before = self.ok("intake", "show", item["alias"])
        self.fails("intake", "prep-apply", item["alias"], "--by", "alice", code=1, error="gate")
        after = self.ok("intake", "show", item["alias"])
        self.assertEqual((after["status"], after.get("kind"), after["history"], after.get("relates")),
                         (before["status"], before.get("kind"), before["history"], before.get("relates")))

    def test_nothing_is_written_when_any_check_fails(self):
        other = self.add("v0", "other")
        gone = self.add("v1", "kept but closed")
        for n, digest in enumerate(({"decision": "accept", "priority": None, "relates": [other["alias"]]},
                                    {"decision": "decline", "reason": None, "relates": [other["alias"]]},
                                    {"decision": "duplicate", "reason": "same", "attach_to": gone["alias"],
                                     "relates": [other["alias"]]})):
            item = self.processed(f"v-bad-{n}", "will refuse", digest)
            if n == 2:
                self.ok("intake", "decide", gone["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
            code, env = self.run_cli("intake", "prep-apply", item["alias"], "--by", "alice")
            self.assertFalse(env["ok"], env)
            shown = self.ok("intake", "show", item["alias"])
            self.assertEqual((shown["status"], shown.get("relates")), ("new", None), digest)
            self.assertEqual(shown["history"][-1]["event"], "prep_recorded")
        # A decision the state does not allow is refused before any link is written.
        item = self.processed("v-state", "already declined later", {**SUGGEST, "relates": [other["alias"]]})
        self.ok("intake", "decide", item["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        self.fails("intake", "prep-apply", item["alias"], "--by", "alice", "--decision", "accept", "--priority", "P1",
                   code=1, error="state")
        self.assertIsNone(self.ok("intake", "show", item["alias"]).get("relates"))

    def test_require_pushed_refuses_unless_the_push_is_current(self):
        item = self.processed("rp1", "needs a push", SUGGEST)
        err = self.fails("intake", "prep-apply", item["alias"], "--by", "alice", "--require-pushed", code=3,
                         error="stale")
        self.assertEqual(err["prep_state"], "unpushed")
        conf, q = self.inproc()
        q.mark_pushed([item["id"]], by="t", channel="im", draft_id="d1", status="pending")
        self.fails("intake", "prep-apply", item["alias"], "--by", "alice", "--require-pushed", code=3, error="stale")
        def settle(cur):
            cur["prep"]["pushed"]["status"] = "sent"
            return {}
        q.mutate(item["id"], settle)
        out = self.ok("intake", "prep-apply", item["alias"], "--by", "alice", "--require-pushed")
        self.assertEqual(out["status"], "accepted")
        # A changed suggestion since the push is not current either.
        other = self.processed("rp2", "changed since", SUGGEST)
        q.mark_pushed([other["id"]], by="t", channel="im", status="sent")
        def change(cur):
            cur["prep"]["digest"]["priority"] = "P0"
            return {}
        q.mutate(other["id"], change)
        self.fails("intake", "prep-apply", other["alias"], "--by", "alice", "--require-pushed", code=3, error="stale")

    def test_stale_or_missing_prep_is_refused_as_a_conflict(self):
        item = self.processed("t1", "will change", SUGGEST)
        self.ok("intake", "edit", item["alias"], "--note", "new facts", "--by", "alice")
        err = self.fails("intake", "prep-apply", item["alias"], "--by", "alice", code=3, error="stale")
        self.assertEqual(err["prep_state"], "stale")
        self.assertEqual(self.ok("intake", "show", item["alias"])["status"], "new")
        bare = self.add("t2", "never processed")
        self.assertEqual(self.fails("intake", "prep-apply", bare["alias"], "--by", "alice",
                                    code=3, error="stale")["prep_state"], "none")

    def test_an_accepted_item_skips_the_decision_but_keeps_links(self):
        other = self.add("a0", "other")
        item = self.processed("a1", "already in", {"relates": [other["alias"]], "reason": "fyi"})
        self.ok("intake", "decide", item["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        out = self.apply(item["alias"])
        self.assertEqual((out["status"], out["applied"]),
                         ("accepted", [f"link relates {other['alias']}", "decision skipped: already accepted"]))
        self.assertEqual(self.ok("intake", "show", item["alias"])["priority"], "P1")


if __name__ == "__main__":
    unittest.main()
