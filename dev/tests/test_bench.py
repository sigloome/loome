"""Tests for loome bench: transcript collection, counts and export.

Transcripts are small synthetic fixtures shaped like Claude Code session JSONL
and Codex rollouts, written into a fake CLAUDE_CONFIG_DIR and CODEX_HOME.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from test_install import LoomeTestCase

CLAUDE_SID = "11111111-2222-4333-8444-555555555555"
CODEX_SID = "01a20000-0000-7000-8000-000000000001"


def jsonl(path: Path, records) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")
    return path


def c_user(text, **extra):
    return {"type": "user", "sessionId": CLAUDE_SID, "message": {"role": "user", "content": text},
            "timestamp": "2026-11-28T01:00:00Z", **extra}


def c_assistant(blocks, mid, **extra):
    return {"type": "assistant", "sessionId": CLAUDE_SID, "version": "2.1.332", "cwd": "/w",
            "gitBranch": "main", "entrypoint": "sdk-cli", "timestamp": "2026-11-28T01:00:01Z",
            "message": {"id": mid, "model": "claude-test", "content": blocks,
                        "usage": {"input_tokens": 10, "output_tokens": 5,
                                  "cache_read_input_tokens": 100, "cache_creation_input_tokens": 1}},
            **extra}


def c_result(tool_id, text="ok", is_error=False, decision=None):
    rec = {"type": "user", "sessionId": CLAUDE_SID, "toolUseResult": text,
           "message": {"role": "user", "content": [
               {"type": "tool_result", "tool_use_id": tool_id, "content": text, "is_error": is_error}]}}
    if decision:
        rec["permissionDecision"] = decision
    return rec


def tool(tool_id, name, **inp):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": inp}


def claude_records():
    return [
        c_user("Fix the bug", origin={"kind": "human"}),
        # One question round with two questions; its answer is logged as a user decision.
        c_assistant([tool("t1", "AskUserQuestion", questions=[{}, {}])], "m1"),
        c_result("t1", "answered", decision={"decision": "accept", "source": "user_temporary"}),
        # A prompt the user approved, and one the user rejected.
        c_assistant([tool("t2", "Bash", command="ls")], "m2"),
        c_result("t2", decision={"decision": "accept", "source": "user_temporary"}),
        c_assistant([tool("t3", "Bash", command="rm x")], "m3"),
        c_result("t3", "rejected", is_error=True, decision={"decision": "reject", "source": "user_reject"}),
        # Auto-approved by config: not a prompt.
        c_assistant([tool("t4", "Read", file_path="a")], "m4"),
        c_result("t4", decision={"decision": "accept", "source": "config", "reasonType": "rule"}),
        # Unattended: denied because nobody could answer.
        c_assistant([tool("t5", "Write", file_path="b")], "m5"),
        c_result("t5", "Claude requested permissions to write to b, but you haven't granted it yet.",
                 is_error=True, decision={"decision": "reject", "source": "config"}),
        c_assistant([{"type": "text", "text": "Shall I also update the docs?"}], "m6"),
        c_user("yes", origin={"kind": "human"}),
        c_user("[Request interrupted by user]"),
        {"type": "cost-state", "totalCostUSD": 0.42},
    ]


def codex_records():
    def item(payload):
        return {"type": "response_item", "timestamp": "2026-11-28T02:00:00Z", "payload": payload}

    def event(payload):
        return {"type": "event_msg", "timestamp": "2026-11-28T02:00:01Z", "payload": payload}

    return [
        {"type": "session_meta", "timestamp": "2026-11-28T02:00:00Z",
         "payload": {"id": CODEX_SID, "cli_version": "0.163.0", "originator": "codex_exec",
                     "cwd": "/w", "git": {"branch": "main"}}},
        {"type": "turn_context", "payload": {"model": "gpt-test", "approval_policy": "on-request"}},
        item({"type": "message", "role": "user", "content": [{"text": "# AGENTS.md instructions ..."}]}),
        event({"type": "task_started"}),
        item({"type": "message", "role": "user", "content": [{"text": "Fix the bug"}]}),
        item({"type": "function_call", "name": "request_user_input",
              "arguments": json.dumps({"questions": [{}, {}, {}]})}),
        item({"type": "message", "role": "user",
              "content": [{"text": "<send_user_message_question_reply>a</send_user_message_question_reply>"}]}),
        item({"type": "function_call", "name": "shell", "arguments": "{}"}),
        event({"type": "exec_approval_request"}),
        event({"type": "apply_patch_approval_request"}),
        event({"type": "token_count", "info": {"total_token_usage": {"input_tokens": 50, "output_tokens": 7,
                                                                    "cached_input_tokens": 20}}}),
        item({"type": "message", "role": "assistant", "content": [{"text": "Done. Anything else?"}]}),
        event({"type": "task_started"}),
        item({"type": "message", "role": "user", "content": [{"text": "no"}]}),
        event({"type": "turn_aborted", "reason": "interrupted"}),
    ]


class BenchTestCase(LoomeTestCase):
    def setUp(self):
        super().setUp()
        self.claude_home = self.tmp / "claude-config"
        self.codex_home = self.tmp / "codex-home"
        self.state = self.tmp / "state"
        self.env.update(CLAUDE_CONFIG_DIR=str(self.claude_home), CODEX_HOME=str(self.codex_home))
        proj = self.claude_home / "projects" / "-w"
        self.claude_path = jsonl(proj / f"{CLAUDE_SID}.jsonl", claude_records())
        # A subagent transcript with one prompt the user answered.
        jsonl(proj / CLAUDE_SID / "subagents" / "agent-a1.jsonl", [
            c_assistant([tool("s1", "Bash", command="ls")], "sm1", isSidechain=True),
            c_result("s1", decision={"decision": "accept", "source": "user_temporary"}),
        ])
        self.codex_path = jsonl(
            self.codex_home / "sessions" / "2026" / "11" / "28" / f"rollout-2026-11-28T02-00-00-{CODEX_SID}.jsonl",
            codex_records())

    def bench(self, *args, script=None, state=True):
        env = dict(self.env)
        if state:
            env["LOOME_STATE_ROOT"] = str(self.state)
        script = script or self.source / "core" / "bench" / "loome_bench.py"
        proc = self.loome(*args, script=script, env=env)
        try:
            out = json.loads(proc.stdout) if proc.stdout.strip() else None
        except ValueError:
            out = None
        return proc, out

    def collect(self, session, arm="loome", task="T-1", trial="1", fingerprint="loome@abc+host:123", **kw):
        return self.bench("collect", "--session", session, "--arm", arm, "--task", task,
                          "--trial", trial, "--fingerprint", fingerprint, **kw)


class MetricsTests(BenchTestCase):
    def test_claude_counts(self):
        proc, out = self.bench("metrics", "--session", CLAUDE_SID)
        self.ok(proc)
        self.assertEqual(out["data"]["host"], "claude-code")
        m = out["data"]["metrics"]
        self.assertEqual(m["question_rounds"], 1)
        self.assertEqual(m["questions_total"], 2)
        # Main: 1 approved + 1 rejected + 1 unattended; subagent: 1 approved.
        self.assertEqual((m["permission_approved"], m["permission_denied"], m["permission_unattended"]),
                         (2, 1, 1))
        self.assertEqual(m["permission_prompts"], 4)
        self.assertEqual(m["permission_by_tool"], {"Bash": 3, "Write": 1})
        self.assertEqual(m["interruptions"], 5)
        self.assertEqual(m["user_interrupts"], 1)
        self.assertEqual(m["human_messages"], 2)
        self.assertEqual(m["text_questions"], 1)
        self.assertEqual(m["subagent_files"], 1)
        self.assertEqual(m["cost_usd"], 0.42)
        self.assertEqual(m["tokens"]["input"], 60)
        s = out["data"]["session"]
        self.assertEqual((s["session_id"], s["cli_version"], s["models"]), (CLAUDE_SID, "2.1.332", ["claude-test"]))

    def test_codex_counts(self):
        proc, out = self.bench("metrics", "--transcript", str(self.codex_path))
        self.ok(proc)
        self.assertEqual(out["data"]["host"], "codex")
        m = out["data"]["metrics"]
        self.assertEqual((m["question_rounds"], m["questions_total"]), (1, 3))
        self.assertEqual(m["permission_prompts"], 2)
        self.assertEqual(m["permission_by_tool"], {"exec": 1, "apply_patch": 1})
        self.assertEqual(m["interruptions"], 3)
        self.assertEqual(m["user_interrupts"], 1)
        self.assertEqual(m["human_messages"], 2)
        self.assertEqual(m["text_questions"], 1)
        self.assertEqual(m["tokens"]["input"], 50)
        self.assertEqual(out["data"]["session"]["session_id"], CODEX_SID)

    def test_unknown_session_and_bad_ids(self):
        proc, out = self.bench("metrics", "--session", "nope")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out["error"]["code"], "not_found")
        proc, out = self.bench("metrics", "--session", "../x")
        self.assertEqual(proc.returncode, 2)
        proc, out = self.collect(CLAUDE_SID, arm="bad arm")
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(out["error"]["code"], "usage")
        proc, out = self.collect(CLAUDE_SID, fingerprint=" ")
        self.assertEqual(proc.returncode, 2)


class CollectTests(BenchTestCase):
    def test_collect_tags_copies_and_is_idempotent(self):
        proc, out = self.collect(CLAUDE_SID)
        self.ok(proc)
        run_id = f"claude-code-{CLAUDE_SID}"
        self.assertEqual((out["data"]["run_id"], out["data"]["status"]), (run_id, "collected"))
        run_dir = self.state / "bench" / "runs" / run_id
        rec = json.loads((run_dir / "run.json").read_text())
        self.assertEqual((rec["arm"], rec["task"], rec["trial"], rec["fingerprint"]),
                         ("loome", "T-1", 1, "loome@abc+host:123"))
        self.assertEqual(rec["session"]["cwd"], "/w")
        self.assertEqual(rec["metrics"]["interruptions"], 5)
        self.assertTrue((run_dir / "transcript" / f"{CLAUDE_SID}.jsonl").is_file())
        self.assertTrue((run_dir / "transcript" / CLAUDE_SID / "subagents" / "agent-a1.jsonl").is_file())
        self.assertEqual(len(rec["files"]), 2)

        proc, out = self.collect(CLAUDE_SID)
        self.ok(proc)
        self.assertEqual(out["data"]["status"], "unchanged")

        # The session went on: the copy is refreshed and a warning says so.
        with open(self.claude_path, "a") as fh:
            fh.write(json.dumps(c_user("more", origin={"kind": "human"})) + "\n")
        proc, out = self.collect(CLAUDE_SID)
        self.ok(proc)
        self.assertEqual(out["data"]["status"], "refreshed")
        self.assertTrue(out["warnings"])
        rec = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(rec["metrics"]["human_messages"], 3)
        leftovers = [p.name for p in (self.state / "bench" / "runs").iterdir() if p.name.startswith(".")]
        self.assertEqual(leftovers, [])

    def test_retagging_a_collected_session_is_refused(self):
        self.ok(self.collect(CLAUDE_SID)[0])
        proc, out = self.collect(CLAUDE_SID, arm="workspace")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out["error"]["code"], "conflict")

    def test_collect_into_active_install(self):
        self.ok(self.install_user())
        installed = self.home / ".loome" / "core" / "bench" / "loome_bench.py"
        self.assertTrue(installed.is_file())
        proc, out = self.collect(CODEX_SID, arm="workspace", script=installed, state=False)
        self.ok(proc)
        run_dir = self.home / ".loome" / "local" / "bench" / "runs" / f"codex-{CODEX_SID}"
        self.assertTrue((run_dir / "run.json").is_file())
        self.assertTrue((run_dir / "transcript" / self.codex_path.name).is_file())

    def test_no_install_and_no_state_root(self):
        proc, out = self.collect(CLAUDE_SID, state=False)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out["error"]["code"], "no_install")


class ExportTests(BenchTestCase):
    def setUp(self):
        super().setUp()
        self.ok(self.collect(CLAUDE_SID, arm="loome")[0])
        self.ok(self.collect(CODEX_SID, arm="workspace", task="T-2")[0])

    def test_list_filters(self):
        proc, out = self.bench("list")
        self.ok(proc)
        self.assertEqual(len(out["data"]), 2)
        proc, out = self.bench("list", "--arm", "workspace")
        self.assertEqual([r["host"] for r in out["data"]], ["codex"])
        self.assertEqual(out["data"][0]["interruptions"], 3)

    def test_export_for_graders(self):
        dest = self.tmp / "out" / "runs.tar.gz"
        proc, out = self.bench("export", "--out", str(dest), "--arm", "loome")
        self.ok(proc)
        self.assertEqual(out["data"]["runs"], 1)
        with tarfile.open(dest) as tar:
            names = tar.getnames()
            manifest = [json.loads(l) for l in tar.extractfile("manifest.jsonl").read().decode().splitlines()]
        run_id = f"claude-code-{CLAUDE_SID}"
        self.assertEqual([m["run_id"] for m in manifest], [run_id])
        self.assertIn(f"runs/{run_id}/run.json", names)
        self.assertIn(f"runs/{run_id}/transcript/{CLAUDE_SID}.jsonl", names)
        self.assertIn(f"runs/{run_id}/transcript/{CLAUDE_SID}/subagents/agent-a1.jsonl", names)

        proc, out = self.bench("export", "--out", str(dest))
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out["error"]["code"], "exists")

        proc, out = self.bench("export", "--out", str(dest), "--force", "--metadata-only")
        self.ok(proc)
        with tarfile.open(dest) as tar:
            self.assertFalse([n for n in tar.getnames() if "/transcript/" in n])
            self.assertEqual(len([n for n in tar.getnames() if n.endswith("run.json")]), 2)

    def test_export_with_no_match(self):
        proc, out = self.bench("export", "--out", str(self.tmp / "x.tar.gz"), "--task", "none")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out["error"]["code"], "empty")


class ReviewFixTests(BenchTestCase):
    def test_subagent_unattended_denial_and_companion_files(self):
        folder = self.claude_path.parent / CLAUDE_SID
        jsonl(folder / "subagents" / "agent-a2.jsonl", [
            c_assistant([tool("s2", "Write", file_path="c")], "sm2", isSidechain=True),
            c_result("s2", "Claude requested permissions to write to c", is_error=True,
                     decision={"decision": "reject", "source": "config"}),
        ])
        (folder / "subagents" / "agent-a2.meta.json").write_text("{}")
        (folder / "tool-results").mkdir()
        (folder / "tool-results" / "toolu_1.txt").write_text("big output")
        outside = self.tmp / "secret.txt"
        outside.write_text("not for graders")
        os.symlink(outside, folder / "tool-results" / "link.txt")
        proc, out = self.collect(CLAUDE_SID)
        self.ok(proc)
        self.assertEqual(out["data"]["permission_prompts"], 5)
        rec = json.loads((self.state / "bench" / "runs" / f"claude-code-{CLAUDE_SID}" / "run.json").read_text())
        paths = {f["path"] for f in rec["files"]}
        self.assertIn(f"transcript/{CLAUDE_SID}/tool-results/toolu_1.txt", paths)
        self.assertIn(f"transcript/{CLAUDE_SID}/subagents/agent-a2.meta.json", paths)
        self.assertNotIn(f"transcript/{CLAUDE_SID}/tool-results/link.txt", paths)
        self.assertEqual(rec["metrics"]["permission_unattended"], 2)

    def test_codex_prompts_unmeasured_unless_policy_never(self):
        recs = [r for r in codex_records() if "approval_request" not in json.dumps(r)]
        path = jsonl(self.codex_path, recs)
        proc, out = self.bench("metrics", "--transcript", str(path))
        self.ok(proc)
        self.assertIsNone(out["data"]["metrics"]["permission_prompts"])
        self.assertIsNone(out["data"]["metrics"]["interruptions"])
        never = [{"type": "turn_context", "payload": {"model": "gpt-test", "approval_policy": "never"}}
                 if r.get("type") == "turn_context" else r for r in recs]
        jsonl(path, never)
        proc, out = self.bench("metrics", "--transcript", str(path))
        self.assertEqual(out["data"]["metrics"]["permission_prompts"], 0)
        self.assertEqual(out["data"]["metrics"]["interruptions"], 1)

    def test_export_ignores_tampered_run_json(self):
        self.ok(self.collect(CLAUDE_SID)[0])
        runs = self.state / "bench" / "runs"
        rec_path = runs / f"claude-code-{CLAUDE_SID}" / "run.json"
        rec = json.loads(rec_path.read_text())
        rec["files"].append({"path": "../../../secret.txt", "sha256": "x", "bytes": 1})
        rec_path.write_text(json.dumps(rec))
        bogus = runs / "bogus"
        bogus.mkdir()
        (bogus / "run.json").write_text(json.dumps({"run_id": "../../etc", "files": []}))
        dest = self.tmp / "out.tar.gz"
        proc, out = self.bench("export", "--out", str(dest))
        self.ok(proc)
        self.assertEqual(out["data"]["runs"], 1)
        self.assertTrue(any("unsafe" in w for w in out["warnings"]))
        with tarfile.open(dest) as tar:
            names = tar.getnames()
            self.assertFalse([n for n in names if ".." in n])
            self.assertEqual({m.uname for m in tar.getmembers()}, {""})
            manifest = json.loads(tar.extractfile("manifest.jsonl").read().decode().splitlines()[0])
        self.assertNotIn("source", manifest)

    def test_relative_state_root_resolves_against_install_host(self):
        self.ok(self.install_user())
        env = dict(self.env, LOOME_STATE_ROOT="bench-state")
        installed = self.home / ".loome" / "core" / "bench" / "loome_bench.py"
        proc = self.loome("collect", "--session", CLAUDE_SID, "--arm", "a", "--task", "t",
                          "--fingerprint", "f", script=installed, env=env)
        self.ok(proc)
        self.assertTrue((self.home / "bench-state" / "bench" / "runs" / f"claude-code-{CLAUDE_SID}").is_dir())

    def test_failed_refresh_keeps_previous_copy(self):
        spec = importlib.util.spec_from_file_location("lb", self.source / "core" / "bench" / "loome_bench.py")
        lb = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lb)
        args = ["collect", "--session", CLAUDE_SID, "--arm", "a", "--task", "t", "--fingerprint", "f"]
        with mock.patch.dict(os.environ, {**self.env, "LOOME_STATE_ROOT": str(self.state)}, clear=True):
            with mock.patch("sys.stdout"):
                self.assertEqual(lb.main(args), 0)
            with open(self.claude_path, "a") as fh:
                fh.write(json.dumps(c_user("more", origin={"kind": "human"})) + "\n")
            real = Path.rename
            def flaky(src, dst):
                if Path(src).name.startswith(".claude-code-") and not Path(src).name.startswith(".claude-code-" + CLAUDE_SID + ".old"):
                    raise OSError("disk full")
                return real(src, dst)
            with mock.patch.object(Path, "rename", flaky), mock.patch("sys.stdout"):
                self.assertEqual(lb.main(args), 1)
        run_dir = self.state / "bench" / "runs" / f"claude-code-{CLAUDE_SID}"
        rec = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(rec["metrics"]["human_messages"], 2)


AB_BENCH = Path(__file__).resolve().parents[1] / "bench"
AB_SUITES = sorted(p.relative_to(AB_BENCH).as_posix() for d in ("arms", "probe", "run", "report", "graders", "metrics")
                   for p in (AB_BENCH / d).glob("test_*.py"))


class AbBenchSuites(unittest.TestCase):
    """The A/B bench's own unit tests (dev/bench/*/test_*.py), each in its own process. Their slow
    integration tests need the private task repo and the old workspace, so both are pointed at nothing."""

    def test_suites_found(self):
        # [IT-1d99b6e3.AC1] Discover the offline judge, probe and safety regression suites.
        self.assertIn("graders/test_candidate.py", AB_SUITES)
        self.assertIn("graders/test_judge.py", AB_SUITES)
        self.assertIn("run/test_run_matrix.py", AB_SUITES)
        self.assertIn("graders/test_graders.py", AB_SUITES)

    def test_confinement_can_be_enforced_here(self):
        # A named skip in the check's count: without it run/test_confine.py silently proves less.
        p = subprocess.run([sys.executable, "-B", "-c", "import confine; print(confine.available() or '')"],
                           cwd=AB_BENCH / "run", capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        if p.stdout.strip():
            self.skipTest("bench confinement not exercised: " + p.stdout.strip())


def _ab_suite(rel):
    def test(self):
        with tempfile.TemporaryDirectory(prefix="ab-bench-") as home:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("LOOME_", "BENCH_", "GIT_"))}
            env.update(HOME=home, LOOME_BENCH="/nonexistent", WORKSPACE_SRC="", PYTHONDONTWRITEBYTECODE="1")
            p = subprocess.run([sys.executable, "-B", str(AB_BENCH / rel)], env=env, capture_output=True, text=True, timeout=600)
        self.assertEqual(p.returncode, 0, f"{rel}\n{(p.stdout + p.stderr)[-4000:]}")
        self.assertRegex(p.stdout + p.stderr, r"Ran [1-9]\d* tests?")
    return test


for _rel in AB_SUITES:
    setattr(AbBenchSuites, "test_" + _rel.removesuffix(".py").replace("/", "_"), _ab_suite(_rel))
