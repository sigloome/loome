"""[IN-408af911.AC1] Real manifest discovery, activation and existing run ownership."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from adapters.dingtalk.meeting import plugin as meeting
from core.workflow import plugins
from core.workflow.request import RequestWorkflow, WorkflowContext
from core.workflow.run_store import RunStore


class MeetingPluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, HOME=tmp.name, CODEX_HOME=str(self.root / ".codex")))
        self.ctx = WorkflowContext("run", "dingtalk", "room", "actor", mode="ro", extra={
            "message": {"conversation_type": "2", "bot_mentioned": True, "user_text": True},
            "selected": "bot-meeting",
            "options": {"meeting":"audio", "query":"", "notify":False},
        })

    def load(self, **section):
        layer = plugins.Layer(plugins.PROJECT, "policy", {"enabled":["bot-meeting"], **section})
        return plugins.load([("adapters", ROOT/"adapters")], [layer])

    def test_activation_and_disable(self):
        result = self.load()
        self.assertEqual(result.problems, [])
        self.assertTrue(result.plugins["bot-meeting"].loaded)
        for point in ("authorize","route_options","prepare","after_run"):
            self.assertIn("bot-meeting", result.registry.implementations(point))
        options = result.registry.call("route_options",ctx=self.ctx).value
        self.assertIn("meeting",options[0][1]["fields"])
        disabled = self.load(disabled=["bot-meeting"])
        self.assertFalse(disabled.plugins["bot-meeting"].loaded)
        self.assertEqual(disabled.registry.call("route_options",ctx=self.ctx).value, [])

    def test_missing_mention_or_write_mode_denied(self):
        registry = self.load().registry
        self.assertTrue(registry.call("authorize",ctx=self.ctx).value)
        self.ctx.mode = "dev"
        self.assertFalse(registry.call("authorize",ctx=self.ctx).value)
        self.ctx.mode = "ro"
        self.ctx.extra["message"]["bot_mentioned"] = False
        self.assertFalse(registry.call("authorize",ctx=self.ctx).value)

    def test_unrelated_route_is_not_a_meeting(self):
        registry = self.load().registry
        self.ctx.extra.update(selected="other", options={"other":"selected"})
        self.assertTrue(registry.call("authorize",ctx=self.ctx).value)
        self.assertFalse(registry.call("prepare",ctx=self.ctx).value)
        self.ctx.extra["message"]["audio_files"] = []
        self.assertFalse(registry.call("authorize",ctx=self.ctx).value)

    def test_existing_admission_owns_run_lifetime(self):
        store = RunStore(self.root / "db")
        store.open_run("run","dingtalk","room","actor")
        seen = []
        flow = RequestWorkflow(store, {s:lambda c,s=s:seen.append(s) for s in ("run","prepare","sanitize")})
        with patch.object(store,"open_run",side_effect=AssertionError("duplicate admission")), \
                patch.object(store,"finish_run",side_effect=AssertionError("premature release")):
            flow.execute_steps(self.ctx, start_from="prepare")
        self.assertEqual(seen, ["prepare","run","sanitize"])
        self.assertEqual([r["step"] for r in store.get_run("run")["steps"]], seen)
        self.assertEqual(store.get_run("run")["status"], "running")

    def test_caller_keeps_admission_on_handler_failure(self):
        store = RunStore(self.root / "db")
        store.open_run("run", "dingtalk", "room", "actor")

        def fail(ctx):
            raise ValueError("synthetic error")

        flow = RequestWorkflow(store, {"run": fail})
        with self.assertRaises(ValueError):
            flow.execute_steps(self.ctx, start_from="run")
        row = store.get_run("run")
        self.assertEqual(row["steps"][-1]["status"], "failed")
        self.assertEqual(row["status"], "running")
        with self.assertRaises(ValueError):
            flow.execute(self.ctx, start_from="run")
        self.assertEqual(store.get_run("run")["status"], "failed")

    def test_exact_unique_and_present(self):
        pairs = [("123", {"甲", "甲老师"}), ("234", {"李"}), ("235", {"李"}), ("456", {"其他"})]
        tasks = [("甲","排课"),("甲老师","开课"),("李","复核"),("乙","核对"),("其他","改")]
        ids, missed = meeting.resolve(tasks, pairs, "甲老师 乙 李")
        self.assertEqual(ids, ["123"])
        self.assertEqual(missed, ["李", "乙", "其他"])

    def test_bounded_mentions(self):
        pairs = [(str(i), {f"老师{i}"}) for i in range(21)]
        tasks = [(f"老师{i}", "工作") for i in range(21)]
        ids, missed = meeting.resolve(tasks, pairs, " ".join(t[0] for t in tasks))
        self.assertEqual(len(ids), 20)
        self.assertEqual(missed, ["老师20"])

    def test_group_invocation_required_and_private_never_mentions(self):
        self.message = {"conversation_type":"2", "bot_mentioned":True}
        with self.assertRaises(ValueError):
            meeting.may_notify(dict(self.message, bot_mentioned=False), True)
        self.assertFalse(meeting.may_notify(dict(self.message, conversation_type="1"), True))
        self.assertFalse(meeting.may_notify(self.message, False))
        self.assertTrue(meeting.may_notify(self.message, True))

    def test_direct_audio_must_belong_to_router(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "voice.m4a"
            path.write_bytes(b"mock")
            path.chmod(0o600)
            with patch.dict("os.environ", DWS_HANDOFF_AUDIO_DIR=folder):
                self.assertEqual(meeting.direct_files([{"path":str(path)}]), [path])
                for bad in ({"error":"download_failed"}, {"path":"/etc/hosts"}):
                    with self.assertRaises(ValueError):
                        meeting.direct_files([bad])
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    meeting.direct_files([{"path":str(path)}])

    def test_forged_summary_recipients_refused(self):
        with self.assertRaises(ValueError):
            meeting.validate({"summary":"ok", "tasks":[{"name":"甲","action":"复查","id":"123"}]})
