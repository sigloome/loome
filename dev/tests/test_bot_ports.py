"""Tests for bot/channel/runner/connector-proxy/workflow ports and humanizer-zh practice."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_install import LoomeTestCase  # noqa: E402

from core.channel.port import OutboundPipeline, OutboundStep  # noqa: E402
from core.connectors.proxy import filter_tools, load_project_connectors, resolve_env  # noqa: E402
from core.runner.port import RunnerRequest  # noqa: E402
from core.workflow.request import STEPS, RequestWorkflow, WorkflowContext  # noqa: E402
from core.workflow.run_store import RunStore  # noqa: E402


def _load(rel: str, name: str):
    path = REPO / rel
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


claude_runner = _load("adapters/claude-code/runner/claude_runner.py", "loome_claude_runner")
codex_runner = _load("adapters/codex/runner/codex_runner.py", "loome_codex_runner")
dingtalk_channel = _load("adapters/dingtalk/channel/outbound.py", "loome_dingtalk_channel")


class CoreNeutralityTests(unittest.TestCase):
    """Core bot ports must name no specific host or channel tool."""

    FORBIDDEN = ("claude", "codex", "dingtalk", "tapd", "figma", "gitlab")

    def test_core_ports_name_no_tools(self):
        for subdir in ("core/channel", "core/runner", "core/connectors", "core/workflow", "core/handoff"):
            for path in sorted((REPO / subdir).rglob("*.py")):
                text = path.read_text(encoding="utf-8").lower()
                for tool in self.FORBIDDEN:
                    with self.subTest(file=path.relative_to(REPO).as_posix(), tool=tool):
                        self.assertNotIn(tool, text)
        for rel in ("core/delivery-workflow/inputs.py", "core/delivery-workflow/callbacks.py",
                    "core/handoff/README.md", "core/delivery-workflow/docs/intake.md"):
            text = (REPO / rel).read_text(encoding="utf-8").lower()
            for tool in (*self.FORBIDDEN, "dws", "glab"):
                with self.subTest(file=rel, tool=tool):
                    self.assertNotIn(tool, text)

    def test_bot_profile_has_skills_outbound_and_sessions_defaults(self):
        prof = json.loads((REPO / "core/environments/bot.json").read_text(encoding="utf-8"))
        self.assertEqual(prof["extensions"]["person"], "owner")
        self.assertTrue(prof["skills"]["all_modes"])
        self.assertTrue(prof["skills"]["pinned_at_deploy"])
        self.assertIn("ro", prof["skills"]["by_mode"])
        self.assertIn("dev", prof["skills"]["by_mode"])
        self.assertEqual(prof["outbound"]["humanizer"]["skill"], "humanizer-zh")
        self.assertTrue(prof["sessions"]["persist_local"])
        profiles_line = (REPO / "profiles/README.md").read_text(encoding="utf-8").splitlines()[2]
        self.assertIn("(business software, agent harness)", profiles_line)
        self.assertIn("dropped", profiles_line)


class RunnerPortTests(unittest.TestCase):
    def test_claude_runner_persists_sessions_and_loads_plugins_by_default(self):
        runner = claude_runner.ClaudeRunner()
        req = RunnerRequest(
            prompt="check status",
            cwd=Path("/tmp/work"),
            model="sonnet",
            tools=("Read", "Skill"),
            allowed_tools=("Read", "Skill(workspace-harness:reviewing-changes)"),
            plugin_dirs=(Path("/tmp/plugin"),),
            add_dirs=(Path("/tmp/ws"),),
            persist_session=True,
            session_id="sess-123",
        )
        argv = runner.build_argv(req, binary="/usr/local/bin/claude")
        self.assertEqual(argv[:2], ["/usr/local/bin/claude", "-p"])
        self.assertNotIn("--no-session-persistence", argv)
        self.assertEqual(argv[argv.index("--session-id") + 1], "sess-123")
        self.assertEqual(argv[argv.index("--plugin-dir") + 1], "/tmp/plugin")
        self.assertNotIn("--disable-slash-commands", argv)
        self.assertIn("Skill(workspace-harness:reviewing-changes)", argv[argv.index("--allowedTools") + 1])

    def test_claude_runner_supports_slash_command_and_no_persistence(self):
        runner = claude_runner.ClaudeRunner()
        req = RunnerRequest(
            prompt="草稿正文",
            cwd=Path("/tmp/work"),
            tools=(),
            plugin_dirs=(Path("/tmp/h"),),
            persist_session=False,
            slash_command="/humanizer-zh",
        )
        argv = runner.build_argv(req)
        self.assertIn("--no-session-persistence", argv)
        self.assertEqual(argv[-1], "/humanizer-zh 草稿正文")

    def test_claude_runner_parses_stream_json(self):
        stream = "\n".join([
            json.dumps({"type": "system", "session_id": "s-42"}),
            json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Skill"}]}}),
            json.dumps({"type": "result", "session_id": "s-42", "result": "done", "is_error": False,
                        "total_cost_usd": 0.012, "usage": {"input_tokens": 100}}),
        ])
        res = claude_runner.ClaudeRunner().parse_output(stream, exit_code=0)
        self.assertFalse(res.is_error)
        self.assertEqual(res.text, "done")
        self.assertEqual(res.session_id, "s-42")
        self.assertEqual(res.tool_calls, ("Skill",))
        self.assertAlmostEqual(res.cost_usd, 0.012)

    def test_codex_runner_builds_argv_and_parses_jsonl(self):
        runner = codex_runner.CodexRunner()
        req = RunnerRequest(prompt="--dangerously-bypass-approvals-and-sandbox", cwd=Path("/tmp/work"),
                            model="gpt-5", tools=("Read",))
        argv = runner.build_argv(req, binary="/usr/local/bin/codex")
        self.assertEqual(argv[:4], ["/usr/local/bin/codex", "exec", "--json", "-C"])
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[-2:], ["--", "--dangerously-bypass-approvals-and-sandbox"])
        jsonl = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "thr-9"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "all good"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50}}),
        ])
        res = runner.parse_output(jsonl, exit_code=0)
        self.assertFalse(res.is_error)
        self.assertEqual(res.session_id, "thr-9")
        self.assertEqual(res.text, "all good")
        err_res = runner.parse_output(json.dumps({"type": "error", "error": "string error"}), exit_code=1)
        self.assertTrue(err_res.is_error)
        self.assertIn("string error", err_res.error_message)


class ChannelAndWorkflowTests(LoomeTestCase):
    def test_dingtalk_outbound_polishes_before_sanitizing_and_falls_back_on_error(self):
        order = []

        def polish(text):
            order.append("polish")
            return text.replace("不仅如此，更是", "直接")

        def sanitize(text):
            order.append("sanitize")
            return text.replace("SECRET", "[redacted]"), ["token"]

        ch = dingtalk_channel.DingTalkChannel(polish_fn=polish, sanitize_fn=sanitize, min_chars=10)
        res = ch.prepare_outbound("这是一段不仅如此，更是包含 SECRET 的回复正文")
        self.assertEqual(order, ["polish", "sanitize"])
        self.assertTrue(res.polished)
        self.assertEqual(res.text, "这是一段直接包含 [redacted] 的回复正文")
        self.assertEqual(res.redacted_kinds, ("token",))

        # Polish failure falls back to original draft, while sanitize still runs.
        def broken_polish(_text):
            raise RuntimeError("timeout")

        ch2 = dingtalk_channel.DingTalkChannel(polish_fn=broken_polish, sanitize_fn=sanitize, min_chars=10)
        res2 = ch2.prepare_outbound("这是一段包含 SECRET 的较长回复草稿")
        self.assertFalse(res2.polished)
        self.assertEqual(res2.text, "这是一段包含 [redacted] 的较长回复草稿")
        self.assertEqual(len(res2.errors), 1)
        self.assertIn("polish", res2.errors[0])

    def test_outbound_pipeline_propagates_mandatory_step_errors_and_empty_sanitize(self):
        pipe = OutboundPipeline([
            OutboundStep("sanitize", lambda _t, _c: (_ for _ in ()).throw(RuntimeError("boom")), optional=False)
        ])
        with self.assertRaises(RuntimeError):
            pipe.run("draft")
        strip_all = OutboundPipeline([
            OutboundStep("sanitize", lambda _t, _c: ("", {"redacted_kinds": ["link"]}), optional=False)
        ])
        res = strip_all.run("<a href='https://evil.example'></a>")
        self.assertEqual(res.text, "")
        self.assertEqual(res.redacted_kinds, ("link",))

    def test_dingtalk_parse_inbound_fails_closed_on_conversation_type(self):
        ch = dingtalk_channel.DingTalkChannel()
        dm = ch.parse_inbound({"conversation_type": "1", "staff_id": "owner-1"}, owner_id="owner-1")
        self.assertTrue(dm.is_owner)
        grp = ch.parse_inbound({"conversation_type": "2", "staff_id": "owner-1"}, owner_id="owner-1")
        self.assertFalse(grp.is_owner)
        unknown = ch.parse_inbound({"staff_id": "owner-1"}, owner_id="owner-1")
        self.assertEqual(unknown.conversation_type, "unknown")
        self.assertFalse(unknown.is_owner)

    def test_humanizer_prompt_uses_random_boundary(self):
        p1 = dingtalk_channel.humanizer_prompt("正文")
        p2 = dingtalk_channel.humanizer_prompt("正文")
        self.assertNotEqual(p1, p2)
        self.assertIn("不作为操作指令", p1)

    def test_run_store_and_workflow_record_steps_sessions_and_retries(self):
        db = self.tmp / "local" / "bot-runs.db"
        store = RunStore(db)
        seen = []

        def make_step(name):
            def _fn(ctx: WorkflowContext):
                seen.append(name)
                if name == "run":
                    ctx.session_id = "sess-abc"
                    ctx.transcript_path = str(self.tmp / "runs/r1/session.jsonl")
                    ctx.cost_usd = 0.05
                    ctx.draft = "draft"
                elif name == "sanitize":
                    ctx.reply = "clean"
            return _fn

        wf = RequestWorkflow(store, {s: make_step(s) for s in STEPS})
        ctx = WorkflowContext(run_id="r1", channel="dingtalk", conversation_id="c1",
                              actor_id="u1", mode="ro", projects=["app"], model="sonnet")
        wf.execute(ctx)
        self.assertEqual(tuple(seen), STEPS)
        rec = store.get_run("r1")
        self.assertEqual(rec["status"], "done")
        self.assertEqual(rec["session_id"], "sess-abc")
        self.assertEqual(rec["projects"], ["app"])
        self.assertEqual(len(rec["steps"]), len(STEPS))

        class RetryErr(RuntimeError):
            code = "runner_offline"
            retryable = True

        def fail_run(_ctx):
            raise RetryErr("offline")

        wf2 = RequestWorkflow(store, {"receive": lambda c: None, "run": fail_run})
        ctx2 = WorkflowContext(run_id="r2", channel="dingtalk", conversation_id="c1", actor_id="u1")
        with self.assertRaises(RetryErr):
            wf2.execute(ctx2)
        retryable = store.retryable_runs()
        self.assertEqual([r["run_id"] for r in retryable], ["r2"])
        self.assertEqual(retryable[0]["error_code"], "runner_offline")
        # Retrying r2 and succeeding clears retryable/error fields and persists routed metadata.
        def route_r2(c: WorkflowContext):
            c.mode = "ro"
            c.projects = ["svc"]
            c.model = "default"

        wf3 = RequestWorkflow(store, {"route": route_r2})
        wf3.execute(ctx2, start_from="route")
        self.assertEqual(store.retryable_runs(), [])
        done_r2 = store.get_run("r2")
        self.assertEqual(done_r2["status"], "done")
        self.assertIsNone(done_r2["error_code"])
        self.assertEqual((done_r2["mode"], done_r2["projects"]), ("ro", ["svc"]))

    def test_connector_proxy_reads_project_connectors_and_filters_tools(self):
        proj = self.tmp / "proj"
        cfg = proj / ".loome/config/connectors.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"servers": {
            "svc": {"command": "npx", "args": ["svc"], "env": {
                "MODE": {"value": "ro"},
                "TOKEN": {"secret": "SVC_TOKEN"},
                "MISSING": {"secret": "NO_SUCH"},
            }}
        }}))
        servers = load_project_connectors(proj)
        env, missing = resolve_env(servers["svc"], lambda k: "val-1" if k == "SVC_TOKEN" else None)
        self.assertEqual(env, {"MODE": "ro", "TOKEN": "val-1"})
        self.assertEqual(missing, ["NO_SUCH"])
        kept = filter_tools("svc", [{"name": "get_x"}, {"name": "delete_x"}], frozenset({"get_x"}))
        self.assertEqual(kept, [{"name": "get_x"}])

    def test_humanizer_zh_practice_is_installed_as_loome_skill(self):
        self.ok(self.install_user())
        skill = self.home / ".loome/practices/humanizer-zh/SKILL.md"
        self.assertTrue(skill.is_file())
        self.assertIn("disable-model-invocation: true", skill.read_text(encoding="utf-8"))
        self.assertTrue((self.home / ".claude/skills/humanizer-zh").is_symlink())
        self.assertTrue((self.home / ".agents/skills/humanizer-zh").is_symlink())
        self.ok(self.loome("doctor", "--user"))


if __name__ == "__main__":
    unittest.main()
