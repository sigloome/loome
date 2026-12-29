"""Intake processor, second wave: `--view decide`, `intake push` (HITL items), `hitl answer` on intake items,
`intake prep-apply`.

The CLI is driven through subprocess in a fake HOME with a temporary repo, data store and state
root; the HITL `local` outlet is the default. Delivery through a real outlet is tested in-process
with a stub outlet adapter under a temporary loome root, so nothing real is ever sent.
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
import work_items as work_items_mod  # noqa: E402
from core.handoff import hitl  # noqa: E402

RULES = {"schema_version": 1, "owner": "alice", "default_priority": "P2", "rules": []}
T0 = dt.datetime(2026, 12, 7, 9, 30, tzinfo=dt.timezone.utc)

STUB_OUTLET = '''
import json, os
def _log(kind, payload):
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps({"kind": kind, **payload}) + "\\n")
def send(item, ctx):
    if os.path.exists(os.environ.get("STUB_FAIL", "")):
        return {"ok": False, "error": "open ~/.dws/.data.lock: operation not permitted"}
    _log("send", {"id": item["id"], "title": item["title"], "body": item["body"], "choices": item["choices"]})
    return {"ok": True}
def target(item, ctx):
    return {"adapter": "im", "target_kind": "dm", "target": "u-alice"}
'''


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


SUGGEST = {"decision": "accept", "priority": "P2", "reason": "small and clear"}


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
        self.log = self.tmp / "stub.log"
        self.env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", LOOME_DATA_DB=str(self.tmp / "data.db"),
                        LOOME_DATA_CLI=DATA_CLI, LOOME_STATE_ROOT=str(self.state), LOOME_INTAKE_SYNC="0",
                        STUB_LOG=str(self.log))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, env=self.env, check=True)
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", RULES)
        self.config_path = self.repo / ".loome" / "config" / "project.json"
        write_json(self.state / "identities.json",
                   {"alice": {"display_name": "Alice", "channels": {"im": {"actor_id": "u-alice"}}}})
        self.configure()

    def configure(self, processor=None):
        delivery = {
            "project": "demo",
            "entrypoints": {"requirements": {"skill": "requirements-management", "provider": "local"},
                            "development": {"skill": "development-workflow", "method": "plain"}},
            "roles": {"owner": "alice"},
            "hitl": {"default_adapter": "im"},
            "handoff": {"allowed_targets": {"adapters": ["im"], "users": ["u-alice"]}},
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
        return self.ok("work-item", "add", "--source", source, "--ref", ref, "--title", title,
                       "--requester", "alice", *extra)

    def record(self, ref, digest=None, summary="a short summary", ptype="feature", questions=None):
        path = self.tmp / "prep.json"
        prep = {"type": ptype, "summary": summary, "digest": digest}
        if questions is not None:
            prep["questions"] = questions
        write_json(path, prep)
        return self.ok("work-item", "prep-record", ref, "--data", f"@{path}", "--by", "agent:processor")

    def processed(self, ref, title, digest=None, *extra, **kw):
        item = self.add(ref, title, *extra)
        self.record(item["alias"], digest, **kw)
        return item

    def decide_rows(self):
        return self.ok("work-item", "list", "--view", "decide")

    def push(self, *extra):
        return self.ok("work-item", "push", "--by", "agent:intake-processor", *extra)

    def hitl_open(self):
        return [hitl.get(self.state, i["id"]) for i in hitl.list_items(self.state, status="open")]

    def hitl_all(self):
        return hitl.list_items(self.state, status=None)

    # -- in-process helpers (a stub outlet, an injected clock)
    def stub_root(self, outlets=("stubchat",)):
        root = self.tmp / "loome"
        d = root / "adapters" / "stubchat" / "handoff"
        d.mkdir(parents=True, exist_ok=True)
        (d / "outlet.py").write_text(STUB_OUTLET, encoding="utf-8")
        write_json(self.state / "config" / "autopilot.json", {"outlets": list(outlets)})
        return root

    def inproc(self):
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        conf = cfg_mod.load(str(self.config_path))
        rules = work_items_mod.load_rules(conf.rules_path)
        return conf, work_items_mod.WorkItems(data_mod.Data(None), conf.project, rules)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text().splitlines() if x]


class OwnerQuestionsFirstTests(PushBase):
    """An accepted auto-start item whose prep asks the owner something is not started first (D-45bb8c5c)."""

    AUTO = {**RULES, "rules": [{"id": "owner-any", "when": {"requester": ["$owner"]},
                                "then": {"priority": "P1", "auto_start": True}}]}
    QUESTIONS = ["Which storage should it use?", "Who may see it?"]

    def setUp(self):
        super().setUp()
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", self.AUTO)

    def ready(self):
        return [r["id"] for r in self.ok("work-item", "list", "--ready", "--auto-start")]

    def test_open_questions_hold_the_start_and_go_to_the_owner(self):
        item = self.add("q1", "pick a storage", "--repo", "repo")
        self.assertEqual(self.ready(), [item["id"]])  # nothing is known to be open yet
        self.record(item["alias"], questions=self.QUESTIONS)
        self.assertEqual(self.ready(), [])
        self.assertFalse(self.ok("work-item", "show", item["alias"])["ready"])
        row = self.decide_rows()[0]
        self.assertEqual((row["id"], row["questions_open"]), (item["id"], 2))
        self.assertEqual(sorted(row["offer"]["choices"]), ["accept", "defer"])
        self.assertEqual(row["offer"]["inputs"]["accept"], ["reason"])  # the priority is already decided
        self.assertEqual(self.push()["pushed"], 1)
        asked = self.hitl_open()[0]
        self.assertIn("Which storage should it use?", asked["body"])
        self.assertIn("开工前", asked["body"])

        refused = self.fails("hitl", "answer", asked["id"], "accept", "--by", "alice", code=2, error="usage")
        self.assertIn("reason", refused["message"])
        self.assertEqual(hitl.get(self.state, asked["id"])["status"], "open")
        self.ok("hitl", "answer", asked["id"], "accept", "--by", "alice", "--text", "SQLite; only the owner")
        self.assertEqual(self.ready(), [item["id"]])
        self.assertEqual(self.decide_rows(), [])
        with mock.patch.dict(os.environ, self.env, clear=False):
            hooks = delivery_mod.autopilot_hooks(SimpleNamespace(config=str(self.config_path), db=None))
            answers = hooks["intake_ready"]()[0]["answers"]
        self.assertIn("Who may see it?", answers)
        self.assertIn("SQLite; only the owner", answers)

    def test_a_rule_accepting_after_the_prep_answers_nothing(self):
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", RULES)
        item = self.processed("q2", "pick a storage", questions=self.QUESTIONS)
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", self.AUTO)
        self.ok("work-item", "apply-rules")
        self.assertEqual(self.ok("work-item", "show", item["alias"])["status"], "ready")
        self.assertEqual(self.ready(), [])
        self.assertEqual([r["id"] for r in self.decide_rows()], [item["id"]])

    def test_an_agent_accepting_again_answers_nothing(self):
        item = self.add("q5", "pick a storage", "--repo", "repo")
        self.record(item["alias"], questions=self.QUESTIONS)
        self.ok("work-item", "decide", item["alias"], "--decision", "accept", "--priority", "P2", "--reason", "x",
                "--by", "agent:triage")
        self.assertEqual(self.ready(), [])

    def test_a_held_item_of_someone_else_is_visible_too(self):
        rules = {**self.AUTO, "rules": [{"id": "chat", "when": {"source": ["chat"]},
                                         "then": {"priority": "P1", "auto_start": True}}]}
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", rules)
        item = self.ok("work-item", "add", "--source", "chat", "--ref", "q4", "--title", "t", "--requester", "bob")
        self.record(item["alias"], questions=self.QUESTIONS)
        self.assertEqual(self.ready(), [])
        self.assertEqual([r["id"] for r in self.decide_rows()], [item["id"]])

    def test_no_questions_start_as_before_and_new_ones_hold_again(self):
        item = self.add("q3", "small thing", "--repo", "repo")
        self.record(item["alias"])
        self.assertEqual(self.ready(), [item["id"]])
        self.assertEqual(self.decide_rows(), [])
        self.ok("work-item", "decide", item["alias"], "--decision", "accept", "--priority", "P2", "--by", "alice")
        self.assertEqual(self.ready(), [item["id"]])
        self.record(item["alias"], questions=self.QUESTIONS[:1])  # processed again: a new question
        self.assertEqual(self.ready(), [])


class DecideViewTests(PushBase):
    def test_view_selects_owner_related_fresh_new_or_needs_info(self):
        fresh = self.processed("d1", "fresh item", SUGGEST)
        needs = self.processed("d2", "needs info item", SUGGEST)
        self.ok("work-item", "decide", needs["alias"], "--decision", "needs_info", "--waiting-on", "bob", "--by", "alice")
        self.add("d3", "never processed")
        stale = self.processed("d4", "stale prep", SUGGEST)
        self.ok("work-item", "edit", stale["alias"], "--note", "more detail", "--by", "alice")
        other = self.ok("work-item", "add", "--source", "chat", "--ref", "d5", "--title", "someone else",
                        "--requester", "bob")
        self.record(other["alias"], SUGGEST)
        accepted = self.processed("d6", "already ready", {"decision": None, "priority": None})
        self.ok("work-item", "decide", accepted["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        declined = self.processed("d7", "declined", SUGGEST)
        self.ok("work-item", "decide", declined["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        rows = self.decide_rows()
        # The needs_info item was decided after its prep, so it is not offered again ...
        self.assertEqual(sorted(r["title"] for r in rows), ["fresh item"])
        row = rows[0]
        self.assertEqual(row["prep"], {"summary": "a short summary", "digest": SUGGEST, "questions": [], "detail": None, "pushed": None})
        self.assertEqual((row["prep_state"], row["alias"]), ("fresh", fresh["alias"]))
        # ... until its content changes and it is processed again.
        self.ok("work-item", "edit", needs["alias"], "--note", "the answer came", "--by", "alice")
        self.assertEqual(sorted(r["title"] for r in self.decide_rows()), ["fresh item"])
        self.record(needs["alias"], SUGGEST)
        self.assertEqual(sorted(r["title"] for r in self.decide_rows()), ["fresh item", "needs info item"])

    def test_view_without_digest_and_without_owner(self):
        self.processed("d1", "no digest")
        row = self.decide_rows()[0]
        self.assertEqual(row["prep"]["digest"], {"decision": None, "priority": None, "reason": None})
        write_json(self.repo / "project" / "delivery" / "intake-rules.json", {**RULES, "owner": None})
        rc, env = self.run_cli("work-item", "list", "--view", "decide")
        self.assertEqual((rc, env["data"]), (0, []))
        self.assertTrue(any("owner" in w for w in env["warnings"]), env)

    def test_pushed_row_is_current_only_while_its_hitl_item_is_open_with_the_same_basis(self):
        item = self.processed("c1", "pushed", SUGGEST)
        out = self.push()
        pushed = self.decide_rows()[0]["prep"]["pushed"]
        self.assertEqual(set(pushed), {"at", "hitl_id", "current"})
        self.assertEqual((pushed["hitl_id"], pushed["current"]), (out["opened"][0], True))
        hitl.close_item(self.state, pushed["hitl_id"], reason="dropped", by="me")
        self.assertEqual(self.decide_rows()[0]["prep"]["pushed"]["current"], False)
        # Processing again replaces the prep, so there is no push on record until the next one.
        self.ok("work-item", "edit", item["alias"], "--note", "new facts", "--by", "alice")
        self.record(item["alias"], SUGGEST)
        self.assertIsNone(self.decide_rows()[0]["prep"]["pushed"])

    def test_detail_is_the_prep_file_on_this_host_or_null(self):
        item = self.processed("p1", "with details", SUGGEST)
        self.assertIsNone(self.decide_rows()[0]["prep"]["detail"])
        detail = self.state / "research" / "work-items" / item["alias"] / "prep.md"
        detail.parent.mkdir(parents=True)
        detail.write_text("# details\n", encoding="utf-8")
        path = self.tmp / "prep.json"
        write_json(path, {"type": "feature", "summary": "s", "digest": SUGGEST,
                          "path": f"research/work-items/{item['alias']}/prep.md"})
        self.ok("work-item", "prep-record", item["alias"], "--data", f"@{path}", "--by", "agent:processor")
        self.assertEqual(self.decide_rows()[0]["prep"]["detail"], str(detail.resolve()))
        # A path recorded on another host (file absent here) shows as null.
        detail.unlink()
        self.assertIsNone(self.decide_rows()[0]["prep"]["detail"])

    def test_config_defaults_and_validation(self):
        cfg = work_items_mod.processor_config(None)
        self.assertEqual(cfg, {"push": {"times": ["09:30", "13:30"], "weekdays_only": True}})
        merged = work_items_mod.processor_config({"push": {"weekdays_only": False}})
        self.assertEqual((merged["push"]["weekdays_only"], merged["push"]["times"][0]), (False, "09:30"))
        for bad in ("x", {"other": 1}, {"push": []}, {"push": {"times": []}}, {"push": {"times": ["25:00"]}},
                    {"push": {"weekdays_only": "yes"}}, {"push": {"renotify_days": 3}},
                    {"push": {"auto_send_to_owner": True}}, {"reply_channels": ["session"]}):
            with self.assertRaises(work_items_mod.WorkItemError, msg=bad) as ctx:
                work_items_mod.processor_config(bad)
            self.assertEqual(ctx.exception.code, "usage")


class PushTests(PushBase):
    def test_open_keep_and_supersede(self):
        a = self.processed("o1", "first item", SUGGEST, summary="why it matters")
        b = self.processed("o2", "second item", {"decision": "defer", "priority": None, "reason": "later"})
        first = self.push()
        self.assertEqual((first["pending"], first["pushed"], len(first["opened"]), first["kept"], first["superseded"]),
                         (2, 2, 2, [], []))
        self.assertIsNotNone(first["overview"])
        open_items = self.hitl_open()
        self.assertEqual(len(open_items), 2)  # the overview is closed again
        by_ref = {h["origin"]["ref"]: h for h in open_items}
        ha = by_ref[a["id"]]
        self.assertEqual((ha["hitl_type"], ha["choices"], ha["recommended"]),
                         ("triage_decision", ["accept", "decline", "defer", "needs_info"], "accept"))
        prep_a = self.ok("work-item", "show", a["alias"])["prep"]
        self.assertEqual(ha["origin"], {"kind": "record", "record_kind": "work_item", "ref": a["id"],
                                        "basis": prep_a["basis"], "prep_hash": work_items_mod.prep_hash(prep_a),
                                        "blocked": {"duplicate": "no_duplicate_target"},
                                        "inputs": {"decline": ["reason"], "defer": ["reason"], "needs_info": ["reason"]}})
        self.assertRegex(ha["title"], r"^WI-\S+ first item$")
        for text in ("建议 接受 P2", "理由：small and clear", "摘要：why it matters"):
            self.assertIn(text, ha["body"])
        self.assertEqual(by_ref[b["id"]]["recommended"], "defer")
        overview = hitl.get(self.state, first["overview"])
        self.assertEqual((overview["status"], overview["close_reason"], overview["choices"]), ("closed", "notice", []))
        self.assertEqual(overview["title"], "待决定工作项：2 条")
        # Both pending items are in the overview, and each carries the push record.
        self.assertEqual(len(overview["body"].split("\n")), 2)
        self.assertRegex(overview["body"], r"WI-\S+ first item — 建议 接受 P2")
        pushed = {r["title"]: r["prep"]["pushed"] for r in self.decide_rows()}
        self.assertEqual(pushed["first item"]["hitl_id"], ha["id"])
        self.assertTrue(all(p["current"] for p in pushed.values()))
        history = self.ok("work-item", "show", a["alias"])["history"]
        self.assertEqual(history[-1]["event"], "prep_pushed")
        # The same basis keeps its HITL item; the overview still lists everything.
        second = self.push()
        self.assertEqual((second["opened"], sorted(second["kept"]), second["superseded"]),
                         ([], sorted(h["id"] for h in open_items), []))
        self.assertNotEqual(second["overview"], first["overview"])
        again = hitl.get(self.state, second["overview"])
        self.assertEqual(again["body"], overview["body"])
        self.assertEqual(len(self.hitl_open()), 2)
        # New facts and a new prep: the old item is superseded and a new one opened.
        self.ok("work-item", "edit", a["alias"], "--note", "the facts changed", "--by", "alice")
        self.record(a["alias"], {**SUGGEST, "priority": "P1"})
        third = self.push()
        self.assertEqual((len(third["opened"]), third["superseded"], len(third["kept"])), (1, [ha["id"]], 1))
        old = hitl.get(self.state, ha["id"])
        self.assertEqual((old["status"], old["close_reason"]), ("closed", "superseded"))
        self.assertEqual(len(self.hitl_open()), 2)

    def test_questions_are_shown_in_the_hitl_item_and_a_new_prep_is_pushed_again(self):
        item = self.processed("q1", "with questions", SUGGEST, questions=["Who reviews it?", "Inside or outside?"])
        first = self.push()
        h = hitl.get(self.state, first["opened"][0])
        self.assertIn("待你回答：\n1. Who reviews it?\n2. Inside or outside?", h["body"])
        self.assertEqual(self.decide_rows()[0]["prep"]["questions"], ["Who reviews it?", "Inside or outside?"])
        # Same item content, re-recorded prep (new questions): the HITL item is replaced, not kept.
        self.record(item["alias"], SUGGEST, questions=["Only this one?"])
        self.assertFalse(self.decide_rows()[0]["prep"].get("pushed"))
        second = self.push()
        self.assertEqual((len(second["opened"]), second["superseded"], second["kept"]), (1, [h["id"]], []))
        self.assertIn("1. Only this one?", hitl.get(self.state, second["opened"][0])["body"])
        self.assertTrue(self.decide_rows()[0]["prep"]["pushed"]["current"])
        # The same content recorded again keeps the HITL item.
        self.record(item["alias"], SUGGEST, questions=["Only this one?"])
        self.assertEqual(self.push()["kept"], second["opened"])
        # Without questions the body has no question block.
        self.processed("q2", "no questions", SUGGEST)
        third = self.push()
        self.assertNotIn("待你回答", hitl.get(self.state, third["opened"][0])["body"])

    def test_an_answer_to_an_older_prep_is_stale_until_pushed_again(self):
        item = self.processed("q4", "re-recorded", SUGGEST, questions=["First?"])
        hid = self.push()["opened"][0]
        self.record(item["alias"], SUGGEST, questions=["Second?"])  # same basis, new prep content
        self.fails("hitl", "answer", hid, "accept", "--by", "me", code=3, error="stale")
        self.assertEqual(hitl.get(self.state, hid)["status"], "open")
        new = self.push()["opened"][0]
        self.assertEqual(self.ok("hitl", "answer", new, "accept", "--by", "me", "--text", "yes")["work_item"]["status"],
                         "ready")

    def test_items_and_overview_carry_quick_replies(self):
        a = self.processed("r1", "suggested", SUGGEST, questions=["Who reviews it?"])
        self.processed("r2", "no suggestion", {"reason": "needs a call"})
        out = self.push()
        by_ref = {h["origin"]["ref"]: h for h in self.hitl_open()}
        ha = by_ref[a["id"]]
        ref = self.ok("work-item", "show", a["alias"])
        name = ref.get("number") or ref["alias"]
        labels = [q["label"] for q in ha["quick_replies"]]
        self.assertEqual(labels, ["接受 P2（建议）", "拒绝", "推迟", "待补充", "💬 展开说说"])
        self.assertEqual(ha["quick_replies"][0]["text"], f"{name} 接受")
        self.assertEqual(ha["quick_replies"][-1]["text"], f"{name} 展开说说")
        self.assertIn(f"回答问题：直接回复「{name} 1. …」", ha["body"])
        overview = hitl.get(self.state, out["overview"])
        self.assertEqual(overview["quick_replies"], [{"label": "✅ 全部按建议（1 条）", "text": f"全部按建议：{name}"}])

    def test_the_all_suggested_reply_is_left_out_when_it_cannot_name_every_item(self):
        rows = [{"alias": f"WI-{i:08x}", "offer": {"recommended": "accept"}} for i in range(60)]
        self.assertEqual(work_items_mod.overview_quick_replies(rows), [])
        self.assertEqual(len(work_items_mod.overview_quick_replies(rows[:3])), 1)

    def test_questions_are_validated(self):
        item = self.add("q3", "bad questions")
        for bad in ("one", [""], [1], ["q"] * 6, ["x" * 201]):
            path = self.tmp / "bad.json"
            write_json(path, {"type": "feature", "summary": "s", "questions": bad})
            rc, env = self.run_cli("work-item", "prep-record", item["alias"], "--data", f"@{path}", "--by", "agent:p")
            self.assertEqual((rc, env["ok"], env["error"]["code"]), (2, False, "usage"), bad)
        self.record(item["alias"], SUGGEST, questions=[])
        self.assertNotIn("questions", self.ok("work-item", "show", item["alias"])["prep"])

    def test_duplicate_is_offered_only_with_a_kept_item(self):
        keep = self.add("k0", "kept")
        item = self.processed("k1", "dup", {"decision": "duplicate", "reason": "same", "duplicate_of": keep["alias"]})
        self.push()
        choices = {h["origin"]["ref"]: h["choices"] for h in self.hitl_open()}
        self.assertEqual(choices[item["id"]], ["accept", "decline", "defer", "duplicate", "needs_info"])

    def test_an_unchanged_push_records_nothing_new_and_overviews_are_closed(self):
        item = self.processed("u1", "steady", SUGGEST)
        stale_overview = hitl.open_item(self.state, hitl_type="triage_decision", title="old overview", body="x",
                                        admission_class="notice",
                                        origin={"kind": "notice", "record_kind": "work_item"})
        first = self.push()
        self.assertEqual(first["pushed"], 1)
        second = self.push()
        self.assertEqual((second["pushed"], len(second["kept"])), (0, 1))
        events = [e for e in self.ok("work-item", "show", item["alias"])["history"] if e.get("event") == "prep_pushed"]
        self.assertEqual(len(events), 1)
        self.assertEqual(hitl.get(self.state, stale_overview["id"])["status"], "closed")
        overviews = [h for h in self.hitl_all() if (h.get("origin") or {}).get("kind") == "notice"]
        self.assertEqual(len(overviews), 3)
        self.assertTrue(all(h["status"] == "closed" and h["origin"]["record_kind"] == "work_item" for h in overviews))

    def test_dry_run_writes_nothing(self):
        a = self.processed("r1", "kept later", SUGGEST)
        self.processed("r2", "plain", SUGGEST)
        self.push()
        self.ok("work-item", "edit", a["alias"], "--note", "new facts", "--by", "alice")
        self.record(a["alias"], SUGGEST)
        self.processed("r3", "brand new", SUGGEST)
        before = (self.state / "hitl" / "items.jsonl").read_text()
        out = self.push("--dry-run")
        self.assertEqual({i["title"]: i["action"] for i in out["items"]},
                         {"kept later": "supersede", "plain": "keep", "brand new": "open"})
        self.assertEqual((out["pending"], out["opened"], out["overview"], out["flushed"], out["dry_run"]),
                         (3, [], None, [], True))
        self.assertEqual((self.state / "hitl" / "items.jsonl").read_text(), before)

    def test_nothing_pending_does_nothing(self):
        self.add("n1", "not processed")
        out = self.push()
        self.assertEqual((out["pushed"], out["pending"], out["reason"], out["overview"], out["flushed"]),
                         (0, 0, "nothing_due", None, []))
        self.assertFalse((self.state / "hitl").exists())

    def test_items_no_longer_pending_are_closed(self):
        item = self.processed("z1", "decided elsewhere", SUGGEST)
        self.push()
        self.ok("work-item", "decide", item["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        out = self.push()
        self.assertEqual((out["pending"], out["reason"], len(out["closed"])), (0, "nothing_due", 1))
        self.assertEqual(self.hitl_open(), [])

    def test_everything_goes_out_in_one_flush_through_the_configured_outlet(self):
        root = self.stub_root()
        conf, q = self.inproc()
        a = self.processed("s1", "send one", SUGGEST, summary="reach me at bob@example.com")
        self.processed("s2", "send two", SUGGEST)
        args = SimpleNamespace(by="agent:intake-processor", dry_run=False)
        out = delivery_mod.intake_push(conf, q, self.state, args, now_dt=T0, loome_root=root)
        sent = {c["title"]: c for c in self.calls() if c["kind"] == "send"}
        self.assertEqual(len(sent), 3)  # two items and the overview, together
        self.assertEqual(sorted(f["id"] for f in out["flushed"]), sorted(c["id"] for c in sent.values()))
        self.assertIn("待决定工作项：2 条", sent)
        self.assertNotIn("bob@example.com", sent[next(t for t in sent if "send one" in t)]["body"])
        self.assertIn("<email>", sent[next(t for t in sent if "send one" in t)]["body"])
        # A second run re-sends only the overview: each item goes once per outlet (G4).
        delivery_mod.intake_push(conf, q, self.state, args, now_dt=T0, loome_root=root)
        titles = [c["title"] for c in self.calls() if c["kind"] == "send"]
        self.assertEqual(titles.count("待决定工作项：2 条"), 2)
        self.assertEqual(len(titles), 4)
        self.assertIsNotNone(a)

    def test_failed_overview_stays_open_for_later_flush_and_closes_once_delivered(self):
        """[IN-a3bdcc86] When a non-local outlet fails (e.g. sandbox), overview stays queued and closes on retry."""
        root = self.stub_root(outlets=("local", "stubchat"))
        fail_flag = self.tmp / "stub.fail"
        fail_flag.write_text("1", encoding="utf-8")
        self.env["STUB_FAIL"] = str(fail_flag)
        conf, q = self.inproc()
        self.processed("f1", "sandboxed item", SUGGEST)
        args = SimpleNamespace(by="agent:intake-processor", dry_run=False)
        out = delivery_mod.intake_push(conf, q, self.state, args, now_dt=T0, loome_root=root)
        self.assertEqual(self.calls(), [])
        ov = hitl.get(self.state, out["overview"])
        self.assertEqual((ov["status"], ov["queued"], sorted(ov["sent"])), ("open", True, ["local"]))
        self.assertIn("stubchat", ov["send_errors"])
        # Unsandboxed tick flushes later: both the item and the overview deliver, and only the overview closes.
        fail_flag.unlink()
        ctx = {"loome_root": root, "handoff_cfg": conf.delivery["handoff"], "delivery_cfg": conf.delivery}
        retried = hitl.flush(self.state, **ctx)
        self.assertEqual(len(retried), 2)
        titles = [c["title"] for c in self.calls() if c["kind"] == "send"]
        self.assertIn("待决定工作项：1 条", titles)
        ov_after = hitl.get(self.state, out["overview"])
        self.assertEqual((ov_after["status"], ov_after["close_reason"], ov_after["queued"]),
                         ("closed", "notice", False))
        self.assertEqual(sorted(ov_after["sent"]), ["local", "stubchat"])
        item_after = hitl.get(self.state, out["opened"][0])
        self.assertEqual((item_after["status"], item_after["queued"]), ("open", False))

    def test_next_push_supersedes_an_undelivered_overview(self):
        """[IN-a3bdcc86] A subsequent push closes a still-undelivered overview before sending the fresh one."""
        root = self.stub_root(outlets=("local", "stubchat"))
        fail_flag = self.tmp / "stub.fail"
        fail_flag.write_text("1", encoding="utf-8")
        self.env["STUB_FAIL"] = str(fail_flag)
        conf, q = self.inproc()
        self.processed("u1", "first item", SUGGEST)
        args = SimpleNamespace(by="agent:intake-processor", dry_run=False)
        first = delivery_mod.intake_push(conf, q, self.state, args, now_dt=T0, loome_root=root)
        self.assertEqual(hitl.get(self.state, first["overview"])["status"], "open")
        fail_flag.unlink()
        self.processed("u2", "second item", SUGGEST)
        second = delivery_mod.intake_push(conf, q, self.state, args, now_dt=T0, loome_root=root)
        self.assertEqual(hitl.get(self.state, first["overview"])["status"], "closed")
        self.assertEqual(hitl.get(self.state, second["overview"])["status"], "closed")
        sent_overviews = [c["title"] for c in self.calls() if "待决定工作项" in c["title"]]
        self.assertEqual(sent_overviews, ["待决定工作项：2 条"])

    def test_an_overview_the_policy_holds_or_drops_closes_at_once(self):
        """[IN-a3bdcc86] only an overview waiting for an outlet stays open; no flush ever sends a held one."""
        root = self.stub_root()
        conf, q = self.inproc()
        self.processed("h1", "an item", SUGGEST)
        for verdict in ("hold", "drop"):
            write_json(self.state / "config" / "autopilot.json",
                       {"outlets": ["stubchat"], "notify_policy": ["echo", verdict]})
            out = delivery_mod.intake_push(conf, q, self.state, SimpleNamespace(by="a", dry_run=False),
                                           now_dt=T0, loome_root=root)
            ov = hitl.get(self.state, out["overview"])
            self.assertEqual((ov["status"], ov["close_reason"]), ("closed", "notice"), verdict)

    def test_bad_config_is_a_usage_error(self):
        self.processed("b1", "item", SUGGEST)
        self.configure(processor={"push": {"auto_send_to_owner": True}})
        self.fails("work-item", "push", "--by", "x", "--dry-run", code=2, error="usage")


class HitlAnswerTests(PushBase):
    def pushed_hitl(self, item):
        self.push()
        return next(h for h in self.hitl_open() if h["origin"]["ref"] == item["id"])

    def answer(self, h, choice, *extra):
        return self.ok("hitl", "answer", h["id"], choice, "--by", "alice", *extra)

    def test_accept_uses_the_digest_priority_and_closes_the_hitl_item(self):
        item = self.processed("a1", "accept me", SUGGEST)
        h = self.pushed_hitl(item)
        out = self.answer(h, "accept")
        self.assertEqual((out["item"]["status"], out["item"]["answer"]), ("closed", "accept"))
        self.assertEqual(out["dispatch"]["kind"], "record")
        self.assertEqual((out["work_item"]["status"], out["work_item"]["applied"]), ("ready", ["decision accept P2"]))
        shown = self.ok("work-item", "show", item["alias"])
        self.assertEqual((shown["status"], shown["priority"]), ("ready", "P2"))
        self.assertEqual(self.decide_rows(), [])
        # The same answer again applies nothing twice.
        again = self.answer(h, "accept")
        self.assertIsNone(again["work_item"])

    def test_priority_override_decline_reason_and_text_fallback(self):
        item = self.processed("a2", "override", SUGGEST)
        out = self.answer(self.pushed_hitl(item), "accept", "--priority", "P0")
        self.assertEqual(out["work_item"]["applied"], ["decision accept P0"])
        other = self.processed("a3", "decline me", SUGGEST)
        out = self.answer(self.pushed_hitl(other), "decline", "--reason", "not now")
        self.assertEqual(out["work_item"]["status"], "declined")
        self.assertEqual(self.ok("work-item", "show", other["alias"])["history"][-2]["reason"], "not now")
        third = self.processed("a4", "by text", SUGGEST)
        out = self.answer(self.pushed_hitl(third), "defer", "--text", "after the release")
        self.assertEqual(out["work_item"]["status"], "deferred")
        self.assertEqual(self.ok("work-item", "show", third["alias"])["history"][-2]["reason"], "after the release")

    def test_the_suggestion_reason_goes_only_with_the_suggested_decision(self):
        item = self.processed("a5", "no reason for a decline", SUGGEST)
        h = self.pushed_hitl(item)
        err = self.fails("hitl", "answer", h["id"], "decline", "--by", "alice", code=2, error="usage")
        self.assertIn("reason", err["message"])
        self.assertEqual(hitl.get(self.state, h["id"])["status"], "open")

    def test_a_changed_prep_is_stale_and_the_hitl_item_stays_open(self):
        item = self.processed("t1", "will change", SUGGEST)
        h = self.pushed_hitl(item)
        self.ok("work-item", "edit", item["alias"], "--note", "new facts", "--by", "alice")
        self.record(item["alias"], {**SUGGEST, "priority": "P3"})  # processed again: a new basis
        err = self.fails("hitl", "answer", h["id"], "accept", "--by", "alice", code=3, error="stale")
        self.assertEqual(err["prep_state"], "changed")
        self.assertEqual(hitl.get(self.state, h["id"])["status"], "open")
        self.assertEqual(self.ok("work-item", "show", item["alias"])["status"], "intake")

    def test_a_failed_validation_leaves_the_hitl_item_open(self):
        item = self.processed("f1", "no priority", {"decision": "accept", "priority": None, "reason": "r"})
        h = self.pushed_hitl(item)
        self.fails("hitl", "answer", h["id"], "accept", "--by", "alice", code=2, error="usage")
        self.assertEqual(hitl.get(self.state, h["id"])["status"], "open")
        self.assertEqual(self.ok("work-item", "show", item["alias"])["status"], "intake")
        out = self.answer(h, "accept", "--priority", "P2")  # the owner supplies it and it goes through
        self.assertEqual(out["work_item"]["status"], "ready")
        bug = self.processed("f2", "a bug", SUGGEST, "--type", "bug", ptype="bug")
        hb = self.pushed_hitl(bug)
        self.fails("hitl", "answer", hb["id"], "accept", "--by", "alice", code=1, error="gate")
        self.assertEqual(hitl.get(self.state, hb["id"])["status"], "open")

    def test_the_decision_fires_the_same_callbacks_as_prep_apply(self):
        item = self.processed("c1", "with a callback", SUGGEST)
        self.ok("work-item", "callback-add", item["alias"], "--by", "alice",
                "--callback", json.dumps({"kind": "unblock", "on": "work_item.ready"}))
        out = self.answer(self.pushed_hitl(item), "accept")
        self.assertEqual([c["event"] for c in out["work_item"]["callbacks"]], ["work_item.ready"])

    def test_the_effective_priority_and_reason_are_recorded_with_the_answer(self):
        item = self.processed("m1", "recorded", SUGGEST)
        h = self.pushed_hitl(item)
        out = self.answer(h, "accept", "--priority", "P0")
        self.assertEqual(out["dispatch"]["meta"], {"priority": "P0", "reason": SUGGEST["reason"]})
        self.assertEqual(hitl.get(self.state, h["id"])["answer_meta"], out["dispatch"]["meta"])
        self.answer(h, "accept", "--priority", "P0")  # the same again is fine
        err = self.fails("hitl", "answer", h["id"], "accept", "--by", "alice", "--priority", "P1",
                         code=2, error="usage")
        self.assertIn("already answered", err["message"])

    def test_a_re_answer_applies_a_decision_lost_after_the_item_was_closed(self):
        item = self.processed("r1", "crash window", SUGGEST)
        h = self.pushed_hitl(item)
        # The item was closed (with the recorded effective values) but the decision never landed.
        hitl.answer(self.state, h["id"], "accept", by="alice", meta={"priority": "P0", "reason": "r"})
        self.assertEqual(self.ok("work-item", "show", item["alias"])["status"], "intake")
        out = self.answer(h, "accept")
        self.assertEqual(out["work_item"]["applied"], ["decision accept P0"])
        self.assertEqual(self.ok("work-item", "show", item["alias"])["priority"], "P0")
        self.assertIsNone(self.answer(h, "accept")["work_item"])  # now it is applied: nothing twice

    def test_non_intake_answers_are_unchanged(self):
        it = hitl.open_item(self.state, hitl_type="permission_admin", title="Allow?", choices=["yes", "no"],
                            admission_class="human_reply", work_item_id="WI-r1", questions=[{"question": "Allow?"}],
                            origin={"kind": "run", "mode": "question", "run_id": "r1"})
        out = self.ok("hitl", "answer", it["id"], "yes", "--by", "alice")
        self.assertEqual((out["item"]["status"], out["dispatch"]["kind"]), ("closed", "run"))
        self.assertNotIn("work_item", out)


class ReproFirstTests(PushBase):
    """A bug reaches the owner only after its repro attempt, with the decisions that work then (D-52037868)."""

    def autopilot_on(self):
        write_json(self.state / "config" / "autopilot.json", {"enabled": True})
        self.ticked(0)
        (self.tmp / "svc").mkdir(exist_ok=True)

    def ticked(self, hours_ago):
        at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours_ago)
        write_json(self.state / "autopilot" / "last_tick.json", {"at": at.isoformat(timespec="seconds")})

    def bug(self, ref, digest=SUGGEST, *extra, requester=None):
        item = self.ok("work-item", "add", "--source", "manual", "--ref", ref, "--title", f"bug {ref}", "--type", "bug",
                       "--repo", "svc", *(("--requester", requester) if requester else ()), *extra)
        self.record(item["alias"], digest, ptype="bug")
        return item

    def basis(self, item):
        _conf, q = self.inproc()
        return work_items_mod.repro_basis(q.load(item["id"])[0])

    def result(self, item, outcome, run_id="run-1", **fields):
        _conf, q = self.inproc()
        fields.setdefault("basis", work_items_mod.repro_basis(q.load(item["id"])[0]))
        return q.repro_result(item["id"], {"outcome": outcome, "run_id": run_id, **fields}, by="autopilot")

    def question(self, item):
        return next((h for h in self.hitl_open() if (h["origin"] or {}).get("ref") == item["id"]), None)

    def show(self, item):
        return self.ok("work-item", "show", item["alias"])

    def test_a_bug_without_a_reproduction_is_held_then_asked_with_the_evidence(self):
        """The IN-9057c83c case: manual bug, no requester, no rule, suggestion "accept", an old open question."""
        self.autopilot_on()
        item = self.bug("b1")
        prep = self.show(item)["prep"]
        old = hitl.open_item(self.state, hitl_type="triage_decision", title="t", recommended="accept",
                             admission_class="human_reply", work_item_id=item["id"], questions=[{"question": "t?"}],
                             choices=["accept", "decline", "defer", "needs_info"],
                             origin={"kind": "record", "record_kind": "work_item", "ref": item["id"],
                                     "basis": prep["basis"], "prep_hash": work_items_mod.prep_hash(prep)})
        out = self.push()
        self.assertEqual((out["pending"], out["opened"], out["superseded"], [h["id"] for h in out["held"]]),
                         (0, [], [old["id"]], [item["id"]]))
        self.assertEqual(self.hitl_open(), [])
        rc, env = self.run_cli("work-item", "list", "--view", "decide")
        self.assertEqual((rc, env["data"]), (0, []))
        self.assertTrue(any(item["alias"] in w for w in env["warnings"]), env)

        self.result(item, "reproduced", evidence="tests/test_stats.py fails with a timeout", commit="abc123")
        shown = self.show(item)
        self.assertEqual((shown["status"], shown["prep_state"], shown["repro"]["run_id"]), ("intake", "fresh", "run-1"))
        self.assertEqual(self.push()["pending"], 1)
        asked = self.question(item)
        self.assertEqual((asked["choices"], asked["recommended"]), (["accept", "decline", "defer"], "accept"))
        self.assertEqual(asked["origin"]["blocked"],
                         {"duplicate": "no_duplicate_target", "needs_info": "no_one_to_ask"})
        self.assertIn("tests/test_stats.py fails with a timeout", asked["body"])
        self.assertIn("待补充（没有可以询问的人）", asked["body"])
        self.assertEqual(self.push()["kept"], [asked["id"]])
        done = self.ok("hitl", "answer", asked["id"], "accept", "--by", "alice")
        self.assertEqual(done["work_item"]["status"], "ready")

    def test_without_an_autopilot_the_question_comes_without_accept(self):
        item = self.bug("b2", requester="alice")
        out = self.push()
        asked = self.question(item)
        self.assertEqual((asked["choices"], asked["recommended"]), (["decline", "defer", "needs_info"], None))
        self.assertEqual(asked["origin"]["blocked"]["accept"], "needs_repro")
        self.assertIn("自动流程未开启", asked["body"])
        self.assertNotIn("接受", "".join(q["label"] for q in asked["quick_replies"]))
        overview = hitl.get(self.state, out["overview"])
        self.assertEqual(overview["quick_replies"], [])
        row = self.decide_rows()[0]
        self.assertEqual((row["repro"], row["prep"]["pushed"]["current"]),
                         ({"state": "not_attempted", "code": "autopilot_off"}, True))
        self.fails("hitl", "answer", asked["id"], "accept", "--by", "alice", code=1, error="gate")
        err = self.fails("work-item", "prep-apply", item["alias"], "--by", "alice", code=1, error="gate")
        self.assertEqual(err["blocked"], "needs_repro")
        # A reproduction recorded by hand makes the old choices wrong: the question is asked again.
        self.ok("work-item", "repro", item["alias"], "--evidence", "failing test", "--by", "alice")
        out = self.push()
        self.assertEqual(out["superseded"], [asked["id"]])
        self.assertEqual(self.question(item)["recommended"], "accept")

    def test_a_bug_the_autopilot_cannot_take_is_asked_about(self):
        self.autopilot_on()
        # 0-repo and 2-repo resolvable bugs are eligible for autopilot repro (held in decide view).
        item0 = self.ok("work-item", "add", "--source", "manual", "--ref", "b3", "--title", "no repo", "--type", "bug")
        self.record(item0["alias"], SUGGEST, ptype="bug")
        multi_ok = self.bug("b3m")
        (self.tmp / "other").mkdir(exist_ok=True)
        self.ok("work-item", "edit", multi_ok["alias"], "--repo", "svc", "--repo", "other", "--by", "alice")
        self.record(multi_ok["alias"], SUGGEST, ptype="bug")
        # 1-repo unresolvable and 2-repo with one unresolvable fail with repo_not_resolvable.
        gone = self.bug("b4")
        self.ok("work-item", "edit", gone["alias"], "--repo", "nowhere", "--by", "alice")
        self.record(gone["alias"], SUGGEST, ptype="bug")
        gone_multi = self.bug("b5")
        self.ok("work-item", "edit", gone_multi["alias"], "--repo", "svc", "--repo", "nowhere", "--by", "alice")
        self.record(gone_multi["alias"], SUGGEST, ptype="bug")
        codes = {r["id"]: r["repro"]["code"] for r in self.decide_rows()}
        self.assertEqual(codes, {gone["id"]: "repo_not_resolvable", gone_multi["id"]: "repo_not_resolvable"})
        conf, q = self.inproc()
        import delivery
        q.list(None, None, view="decide", repro_cannot=delivery.repro_cannot(conf, self.state))
        held_ids = {h["id"] for h in q.held}
        self.assertEqual(held_ids, {item0["id"], multi_ok["id"]})

    def test_push_prep_apply_and_decide_agree_on_what_works(self):
        kept, closed = self.add("k1", "kept"), self.add("k2", "closed")
        self.ok("work-item", "decide", closed["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        plain = {"decision": None, "priority": None, "reason": None}
        cases = [self.processed("m1", "feature", SUGGEST), self.bug("m2"), self.bug("m3", requester="alice"),
                 self.processed("m4", "turns out a bug", {**SUGGEST, "type": "bug"}),
                 self.processed("m5", "dup", {**plain, "duplicate_of": kept["alias"]}),
                 self.processed("m6", "closed dup", {**plain, "attach_to": closed["alias"]})]
        fixed = self.bug("m7")
        self.ok("work-item", "repro", fixed["alias"], "--evidence", "x", "--by", "a")
        cases.append(fixed)
        waiting = self.processed("m8", "asked", SUGGEST)
        self.ok("work-item", "decide", waiting["alias"], "--decision", "needs_info", "--waiting-on", "bob", "--by", "alice")
        self.record(waiting["alias"], SUGGEST)
        cases.append(waiting)
        self.push()
        _conf, q = self.inproc()
        rows = {r["id"]: r for r in q.list(None, None, view="decide")}
        seen = set()
        for item in cases:
            offer = rows[item["id"]]["offer"]
            self.assertEqual(self.question(item)["choices"], offer["choices"])
            for decision in work_items_mod.DECISIONS:
                args = SimpleNamespace(id=item["id"], by="alice", decision=decision, priority="P1", reason="r", dry_run=True)
                code = offer["blocked"].get(decision)
                seen.add(code)
                with self.subTest(item=item["alias"], decision=decision):
                    if code is None:
                        self.assertEqual(q.prep_apply(args)["effective"]["decision"], decision)
                        continue
                    self.assertNotIn(decision, offer["choices"])
                    with self.assertRaises(work_items_mod.WorkItemError) as caught:
                        q.prep_apply(args)
                    self.assertEqual(caught.exception.extra["blocked"], code)
                    # A kind correction is `prep-apply`'s own; `decide` sees the bug once the kind is changed.
                    if decision == "accept" and rows[item["id"]].get("type") == "bug":
                        with self.assertRaises(work_items_mod.WorkItemError) as caught:
                            q.decide(SimpleNamespace(
                                id=item["id"], decision=decision, by="alice", priority="P1", reason="r", duplicate_of=None,
                                auto_start=False, due=None, revisit_at=None, waiting_on=None, repro=None))
                        self.assertEqual(caught.exception.extra["blocked"], code)
        self.assertEqual(seen, {None, "needs_repro", "no_one_to_ask", "no_duplicate_target", "duplicate_target_closed"})

    def test_inputs_name_what_an_answer_must_bring(self):
        self.processed("i1", "no suggestion")
        offer = self.decide_rows()[0]["offer"]
        self.assertEqual(offer["inputs"], {"accept": ["priority"], "decline": ["reason"], "defer": ["reason"],
                                           "needs_info": ["reason"]})

    def test_a_blocked_or_failed_run_never_declines_and_says_what_is_missing(self):
        self.autopilot_on()
        blocked, failed = self.bug("r1"), self.bug("r2", requester="alice")
        res = self.result(blocked, "blocked", needs="a DEV database", evidence="no stub shows it")
        self.assertEqual((res["status"], res["recorded"], res["asks_owner"]), ("intake", True, True))
        self.result(failed, "failed", run_id="run-2", code="timeout")
        self.push()
        asked = self.question(blocked)
        self.assertEqual((asked["choices"], asked["recommended"]), (["decline", "defer"], None))
        self.assertIn("缺少：a DEV database", asked["body"])
        self.assertIn("--review --note", asked["body"])
        self.assertIn("执行超时", self.question(failed)["body"])
        self.assertEqual({self.show(i)["status"] for i in (blocked, failed)}, {"intake"})
        self.assertEqual(self.ok("work-item", "list", "--reason-code", "cannot_reproduce"), [])

    def test_not_reproduced_declines_is_listed_and_announced_once(self):
        self.autopilot_on()
        item = self.bug("n1", SUGGEST, "--callback", json.dumps(
            {"id": "cb1", "kind": "notify", "on": ["work_item.declined"], "target": "reporter"}), requester="alice")
        self.ok("work-item", "attach-report", item["alias"], "--source", "chat", "--ref", "rep-1", "--requester", "bob")
        self.record(item["alias"], SUGGEST, ptype="bug")
        res = self.result(item, "not_reproduced", evidence="ran the steps, page loads", environment="node 20",
                          commit="abc123")
        self.assertEqual(res["status"], "declined")
        shown = self.show(item)
        last = shown["history"][-1]
        self.assertEqual((last["state"], last["by"], last["reason_code"]), ("declined", "autopilot", "cannot_reproduce"))
        attempt = shown["repro_attempt"]
        self.assertEqual({k: attempt[k] for k in ("outcome", "run_id", "commit", "environment", "evidence", "by")},
                         {"outcome": "not_reproduced", "run_id": "run-1", "commit": "abc123", "environment": "node 20",
                          "evidence": "ran the steps, page loads", "by": "autopilot"})
        self.assertEqual(attempt["reporters_not_told"], ["bob"])
        self.assertFalse((self.state / "callbacks" / "outbox.jsonl").exists())

        row, = self.ok("work-item", "list", "--reason-code", "cannot_reproduce")
        self.assertEqual((row["alias"], row["title"], row["reason_code"], row["repro_attempt"]["run_id"]),
                         (item["alias"], "bug n1", "cannot_reproduce", "run-1"))
        self.assertTrue(row["repro_attempt"]["at"])
        self.assertIn(f"work-item edit {item['alias']} --review --note", row["reopen"])

        import landscape
        _conf, q = self.inproc()
        snap = landscape._work_items(q.data, q.project, False, set())
        self.assertEqual([i["repro_attempt"]["run_id"] for i in snap["auto_declined"]], ["run-1"])

        out = self.push()  # nothing to decide, but the owner still hears of it, once
        self.assertEqual((out["pending"], [i["id"] for i in out["auto_declined"]]), (0, [item["id"]]))
        overview = hitl.get(self.state, out["overview"])
        self.assertEqual((overview["status"], overview["choices"]), ("closed", []))
        self.assertIn("无法复现", overview["title"])
        self.assertIn(item["alias"], overview["body"])
        self.assertIn("--reason-code cannot_reproduce", overview["body"])
        self.assertEqual(self.push()["reason"], "nothing_due")
        self.assertEqual(len(self.ok("work-item", "list", "--reason-code", "cannot_reproduce")), 1)

    def test_an_undelivered_overview_names_the_declined_bug_again(self):
        item = self.bug("n2")
        self.result(item, "not_reproduced", evidence="passes")
        write_json(self.state / "config" / "autopilot.json", {"outlets": ["local", "missing"]})
        for _ in range(2):
            self.assertEqual([i["id"] for i in self.push()["auto_declined"]], [item["id"]])

    def test_new_information_reopens_it_for_exactly_one_more_attempt(self):
        self.autopilot_on()
        item = self.bug("o1")
        self.result(item, "not_reproduced", evidence="passes")
        err = self.fails("work-item", "edit", item["alias"], "--review", "--title", "x", "--by", "alice",
                         code=1, error="state")
        self.assertIn("--review --note", err["message"])
        self.fails("work-item", "edit", item["alias"], "--note", "x", "--by", "alice", code=1, error="state")
        out = self.ok("work-item", "edit", item["alias"], "--review", "--note", "only with 300 classes", "--by", "alice")
        self.assertEqual((out["status"], out["repro_retry"]), ("intake", True))
        shown = self.show(item)
        self.assertEqual((shown.get("repro_attempt"), shown.get("reason_code"), shown["repro_released"]),
                         (None, None, ["run-1"]))
        self.assertEqual(shown["history"][-1]["repro_attempt"]["evidence"], "passes")
        self.assertFalse(self.result(item, "not_reproduced", evidence="passes")["recorded"])  # the old run again
        self.assertEqual(self.result(item, "not_reproduced", run_id="run-2", evidence="again")["status"], "declined")
        # A person's own decline is not reopened this way.
        other = self.bug("o2")
        self.ok("work-item", "decide", other["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        self.fails("work-item", "edit", other["alias"], "--review", "--note", "x", "--by", "alice", code=1, error="state")

    def test_a_run_never_declines_an_item_that_changed_since_it_started(self):
        """A person's `needs_info` on a rule-matched bug without a prep, new information, or no basis at all."""
        self.autopilot_on()
        asked = self.ok("work-item", "add", "--source", "manual", "--ref", "c1", "--title", "t", "--type", "bug",
                        "--repo", "svc")
        noted, unknown = self.bug("c2"), self.bug("c3")
        asked_basis, noted_basis = self.basis(asked), self.basis(noted)
        self.ok("work-item", "decide", asked["alias"], "--decision", "needs_info", "--waiting-on", "bob", "--by", "alice")
        edited = self.ok("work-item", "edit", noted["alias"], "--review", "--note", "only with 300 classes", "--by", "alice")
        self.assertNotIn("repro_retry", edited)
        for item, basis, status in ((asked, asked_basis, "needs_info"), (noted, noted_basis, "intake"), (unknown, None, "intake")):
            res = self.result(item, "not_reproduced", evidence="passes", basis=basis)
            self.assertEqual((res["status"], res["recorded"]), (status, True))
            self.assertEqual(self.show(item)["repro_attempt"]["outcome"], "not_reproduced")
        theirs = self.bug("c4", requester="bob")  # its question does not go to the owner: the tick opens a notice
        res = self.result(theirs, "not_reproduced", evidence="passes", basis="old")
        self.assertEqual((res["status"], res["asks_owner"]), ("intake", False))
        self.record(noted["alias"], SUGGEST, ptype="bug")
        self.push()
        self.assertIn("没有自动拒绝", self.question(noted)["body"])

    def test_an_autopilot_that_does_not_run_holds_nothing_back(self):
        self.autopilot_on()
        item = self.bug("s1")
        self.ticked(25)
        self.assertEqual(self.push()["held"], [])
        self.assertIn("超过一天没有运行", self.question(item)["body"])
        self.ticked(1)
        self.assertEqual(len(self.push()["held"]), 1)
        write_json(self.state / "config" / "autopilot.json", {"enabled": True, "slots": {"background": 0}})
        self.assertEqual(self.decide_rows()[0]["repro"]["code"], "autopilot_off")

    def test_text_of_a_run_makes_no_link_in_the_question(self):
        item = self.bug("x1")
        self.result(item, "blocked", needs="[click](https://evil.example) `x`", evidence="![i](https://evil.example/i.png)")
        self.push()
        body = self.question(item)["body"]
        self.assertNotIn("](http", body)
        self.assertNotIn("`x`", body)

    def test_a_result_never_overrides_a_person_or_a_reproduction(self):
        later, fixed = self.bug("p1"), self.bug("p2")
        self.ok("work-item", "decide", later["alias"], "--decision", "defer", "--reason", "later", "--by", "alice")
        self.assertEqual(self.result(later, "not_reproduced", evidence="passes")["status"], "deferred")
        self.ok("work-item", "repro", fixed["alias"], "--evidence", "fails", "--by", "alice")
        self.assertFalse(self.result(fixed, "not_reproduced", evidence="passes")["recorded"])
        self.assertEqual(self.show(fixed)["status"], "intake")


class PrepApplyTests(PushBase):
    def apply(self, ref, *extra):
        return self.ok("work-item", "prep-apply", ref, "--by", "alice", *extra)

    def test_accept_with_the_suggested_priority(self):
        item = self.processed("x1", "accept me", SUGGEST)
        out = self.apply(item["alias"])
        self.assertEqual((out["id"], out["status"], out["applied"]), (item["id"], "ready", ["decision accept P2"]))
        shown = self.ok("work-item", "show", item["alias"])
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
        self.fails("work-item", "prep-apply", item["alias"], "--by", "alice", code=2, error="usage")
        item = self.processed("x5", "defer without reason", {"decision": "defer", "priority": None, "reason": None})
        self.fails("work-item", "prep-apply", item["alias"], "--by", "alice", code=2, error="usage")
        bug = self.processed("x6", "a bug", SUGGEST, "--type", "bug", ptype="bug")
        self.fails("work-item", "prep-apply", bug["alias"], "--by", "alice", code=1, error="gate")
        self.assertEqual(self.ok("work-item", "show", bug["alias"])["status"], "intake")

    def test_needs_info_waits_on_the_requester(self):
        item = self.processed("x7", "ask", {"decision": "needs_info", "priority": None, "reason": "which repo?"})
        out = self.apply(item["alias"])
        self.assertEqual(out["status"], "needs_info")
        self.assertEqual(self.ok("work-item", "show", item["alias"])["waiting_on"], "alice")
        noreason = self.processed("x8", "ask again", {"decision": "needs_info", "priority": None, "reason": None})
        self.fails("work-item", "prep-apply", noreason["alias"], "--by", "alice", code=2, error="usage")
        nobody = self.ok("work-item", "add", "--source", "manual", "--ref", "x9", "--title", "no requester")
        self.record(nobody["alias"], {"decision": "needs_info", "priority": None, "reason": "why"})
        self.fails("work-item", "prep-apply", nobody["alias"], "--by", "alice", code=2, error="usage")

    def test_links_are_applied_once(self):
        other = self.add("l0", "other")
        item = self.processed("l1", "linked", {**SUGGEST, "relates": [other["alias"]],
                                               "depends_on": [other["alias"]]})
        out = self.apply(item["alias"])
        self.assertEqual(out["applied"], [f"link relates {other['alias']}", f"link depends_on {other['alias']}",
                                          "decision accept P2"])
        shown = self.ok("work-item", "show", item["alias"])
        self.assertEqual(len(shown["relates"]), 1)
        self.assertEqual(len(shown["depends_on"]), 1)

    def test_attach_to_attaches_the_report_then_marks_a_duplicate(self):
        keep = self.add("k1", "kept", "--type", "feature")
        dup = self.processed("k2", "same request", {"decision": "duplicate", "priority": None,
                                                    "reason": "same as kept", "attach_to": keep["alias"]})
        out = self.apply(dup["alias"])
        self.assertEqual((out["status"], out["applied"]),
                         ("duplicate", [f"attach-report {keep['alias']}", "decision duplicate"]))
        kept = self.ok("work-item", "show", keep["alias"])
        self.assertEqual([(r["source"], r["ref"]) for r in kept["reports"]], [("chat", "k2")])
        shown = self.ok("work-item", "show", dup["alias"])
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
        self.assertEqual((out["status"], out["applied"]), ("ready", ["decision accept P3"]))

    def test_kind_correction_goes_through_edit(self):
        item = self.processed("c1", "really a chore", {**SUGGEST, "type": "chore"})
        out = self.apply(item["alias"])
        self.assertEqual(out["applied"], ["decision accept P2", "type chore"])
        self.assertEqual(self.ok("work-item", "show", item["alias"])["type"], "chore")

    def test_a_kind_correction_to_bug_without_repro_changes_nothing(self):
        other = self.add("n0", "other")
        item = self.processed("n1", "turns out a bug", {**SUGGEST, "type": "bug", "relates": [other["alias"]]})
        before = self.ok("work-item", "show", item["alias"])
        self.fails("work-item", "prep-apply", item["alias"], "--by", "alice", code=1, error="gate")
        after = self.ok("work-item", "show", item["alias"])
        self.assertEqual((after["status"], after.get("type"), after["history"], after.get("relates")),
                         (before["status"], before.get("type"), before["history"], before.get("relates")))

    def test_dry_run_returns_the_plan_and_writes_nothing(self):
        other = self.add("dr0", "other")
        item = self.processed("dr1", "plan only", {**SUGGEST, "relates": [other["alias"]]})
        conf, q = self.inproc()
        before = self.ok("work-item", "show", item["alias"])
        plan = q.prep_apply(SimpleNamespace(id=item["id"], by="alice", decision=None, priority=None, reason=None,
                                            dry_run=True))
        self.assertEqual((plan["dry_run"], plan["applied"]), (True, [f"link relates {other['alias']}",
                                                                      "decision accept P2"]))
        self.assertEqual(self.ok("work-item", "show", item["alias"])["history"], before["history"])

    def test_nothing_is_written_when_any_check_fails(self):
        other = self.add("v0", "other")
        gone = self.add("v1", "kept but closed")
        for n, digest in enumerate(({"decision": "accept", "priority": None, "relates": [other["alias"]]},
                                    {"decision": "decline", "reason": None, "relates": [other["alias"]]},
                                    {"decision": "duplicate", "reason": "same", "attach_to": gone["alias"],
                                     "relates": [other["alias"]]})):
            item = self.processed(f"v-bad-{n}", "will refuse", digest)
            if n == 2:
                self.ok("work-item", "decide", gone["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
            code, env = self.run_cli("work-item", "prep-apply", item["alias"], "--by", "alice")
            self.assertFalse(env["ok"], env)
            shown = self.ok("work-item", "show", item["alias"])
            self.assertEqual((shown["status"], shown.get("relates")), ("intake", None), digest)
            self.assertEqual(shown["history"][-1]["event"], "prep_recorded")
        # A decision the state does not allow is refused before any link is written.
        item = self.processed("v-state", "already declined later", {**SUGGEST, "relates": [other["alias"]]})
        self.ok("work-item", "decide", item["alias"], "--decision", "decline", "--reason", "no", "--by", "alice")
        self.fails("work-item", "prep-apply", item["alias"], "--by", "alice", "--decision", "accept", "--priority", "P1",
                   code=1, error="state")
        self.assertIsNone(self.ok("work-item", "show", item["alias"]).get("relates"))

    def test_stale_or_missing_prep_is_refused_as_a_conflict(self):
        item = self.processed("t1", "will change", SUGGEST)
        self.ok("work-item", "edit", item["alias"], "--note", "new facts", "--by", "alice")
        err = self.fails("work-item", "prep-apply", item["alias"], "--by", "alice", code=3, error="stale")
        self.assertEqual(err["prep_state"], "stale")
        self.assertEqual(self.ok("work-item", "show", item["alias"])["status"], "intake")
        bare = self.add("t2", "never processed")
        self.assertEqual(self.fails("work-item", "prep-apply", bare["alias"], "--by", "alice",
                                    code=3, error="stale")["prep_state"], "none")

    def test_an_accepted_item_skips_the_decision_but_keeps_links(self):
        other = self.add("a0", "other")
        item = self.processed("a1", "already in", {"relates": [other["alias"]], "reason": "fyi"})
        self.ok("work-item", "decide", item["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        out = self.apply(item["alias"])
        self.assertEqual((out["status"], out["applied"]),
                         ("ready", [f"link relates {other['alias']}", "decision skipped: already ready"]))
        self.assertEqual(self.ok("work-item", "show", item["alias"])["priority"], "P1")

    def inproc(self):
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        conf = cfg_mod.load(str(self.config_path))
        return conf, work_items_mod.WorkItems(data_mod.Data(None), conf.project, work_items_mod.load_rules(conf.rules_path))


if __name__ == "__main__":
    unittest.main()
