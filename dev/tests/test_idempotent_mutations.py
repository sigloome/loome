"""Tests for WI-a2825c1c: idempotent mutation protocol (--retry-request & request-show)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from adapters.orca.orchestration.executor import OrcaOrchestrationExecutor
from core.orchestration.local import LocalOrchestrationExecutor
from core.orchestration.port import (
    IdempotentOrchestrationExecutor,
    OrchestrationError,
    OrchestrationExecutor,
    UnsupportedRequest,
    WorkerHandle,
    WorkerSpec,
    WorkerStatus,
)
from core.workflow.run_store import (
    RunStore,
    default_db_path,
    request_digest,
    validate_request_id,
)

DELIVERY_PY = REPO_ROOT / "core" / "delivery-workflow" / "delivery.py"


def _cli_env(home: Path, state_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["CODEX_HOME"] = str(home / ".codex")
    env["LOOME_STATE_ROOT"] = str(state_root)
    return env


def _run_delivery(
    home: Path, state_root: Path, *args: str
) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, "-B", str(DELIVERY_PY), *args],
        env=_cli_env(home, state_root),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    data = json.loads(proc.stdout)
    return proc.returncode, data


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


class TestRunStoreMutationRequests(unittest.TestCase):
    def test_validate_request_id(self) -> None:
        self.assertEqual(validate_request_id("req-1"), "req-1")
        self.assertEqual(validate_request_id("  req_abc.1:2  "), "req_abc.1:2")
        for bad in ("", "   ", "a b", "a\nb", "a\x00b", "x" * 201):
            with self.assertRaises(ValueError):
                validate_request_id(bad)

    def test_claim_complete_replay_conflict_and_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "runs.db"
            store = RunStore(db)
            d1 = request_digest("run.create", {"a": 1, "b": 2})
            d2 = request_digest("run.create", {"b": 2, "a": 1})
            self.assertEqual(d1, d2)

            st, rec = store.claim_mutation_request("r1", "run.create", d1)
            self.assertEqual(st, "claimed")
            self.assertEqual(rec["state"], "pending")

            # Pending blocks duplicate execution
            st_dup, _ = store.claim_mutation_request("r1", "run.create", d1)
            self.assertEqual(st_dup, "pending")

            # Mismatched payload or op is conflict
            st_c1, _ = store.claim_mutation_request("r1", "run.create", request_digest("run.create", {"a": 9}))
            self.assertEqual(st_c1, "conflict")
            st_c2, _ = store.claim_mutation_request("r1", "run.send", d1)
            self.assertEqual(st_c2, "conflict")

            store.complete_mutation_request("r1", {"run_id": "run-123"})
            st_done, rec_done = store.claim_mutation_request("r1", "run.create", d1)
            self.assertEqual(st_done, "completed")
            self.assertEqual(rec_done["result"], {"run_id": "run-123"})

            ro = RunStore(db, read_only=True)
            fetched = ro.get_mutation_request("r1")
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched["state"], "completed")
            self.assertEqual(fetched["result"], {"run_id": "run-123"})
            self.assertIsNone(ro.get_mutation_request("missing"))

            # Fail and release
            store.claim_mutation_request("r2", "run.stop", d1)
            store.fail_mutation_request("r2", "boom", "failed hard")
            st_fail, rec_fail = store.claim_mutation_request("r2", "run.stop", d1)
            self.assertEqual(st_fail, "failed")
            self.assertEqual(rec_fail["error"], {"code": "boom", "message": "failed hard"})

            store.claim_mutation_request("r3", "run.create", d1)
            store.release_mutation_request("r3")
            self.assertIsNone(store.get_mutation_request("r3"))

    def test_read_only_legacy_db_without_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE dummy (id INTEGER)")
            conn.commit()
            conn.close()
            ro = RunStore(db, read_only=True)
            self.assertIsNone(ro.get_mutation_request("any"))


class TestOrchestrationIdempotency(unittest.TestCase):
    def test_local_executor_replays_mutations_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sr = Path(tmp) / "state"
            launch_calls: list[str] = []

            def launcher(spec: WorkerSpec, dispatch_id: str) -> dict:
                launch_calls.append(dispatch_id)
                return {"session_id": f"sess-{dispatch_id}"}

            ex = LocalOrchestrationExecutor(state_root=sr, launcher=launcher)
            self.assertIsInstance(ex, OrchestrationExecutor)
            self.assertIsInstance(ex, IdempotentOrchestrationExecutor)
            self.assertIsNone(ex.show_request("nope"))
            self.assertFalse((sr / "orchestration" / "runs.db").exists())

            # create_run replay + conflict
            r1 = ex.create_run("ship feature", request_id="orch-run-1")
            r2 = ex.create_run("ship feature", request_id="orch-run-1")
            self.assertEqual(r1["run_id"], r2["run_id"])
            self.assertTrue(r2["replayed"])
            self.assertEqual(ex.show_request("orch-run-1")["state"], "completed")
            with self.assertRaises(OrchestrationError) as ctx:
                ex.create_run("different objective", request_id="orch-run-1")
            self.assertEqual(ctx.exception.code, "request_conflict")

            # create_task replay
            t1 = ex.create_task(r1["run_id"], "do work", title="Task 1", request_id="orch-task-1")
            t2 = ex.create_task(r1["run_id"], "do work", title="Task 1", request_id="orch-task-1")
            self.assertEqual(t1["task_id"], t2["task_id"])
            self.assertTrue(t2["replayed"])

            # start_worker replay invokes launcher only ONCE
            spec = WorkerSpec(prompt="implement it", run_id=r1["run_id"], agent="claude")
            h1 = ex.start_worker(spec, request_id="orch-start-1")
            h2 = ex.start_worker(spec, request_id="orch-start-1")
            self.assertIsInstance(h2, WorkerHandle)
            self.assertEqual(h1.dispatch_id, h2.dispatch_id)
            self.assertEqual(launch_calls, [h1.dispatch_id])
            self.assertTrue(h2.raw.get("replayed"))

            # send_message replay
            m1 = ex.send_message(h1.dispatch_id, "sub", "hello", request_id="orch-send-1")
            m2 = ex.send_message(h1.dispatch_id, "sub", "hello", request_id="orch-send-1")
            self.assertEqual(m1["message_id"], m2["message_id"])
            self.assertTrue(m2["replayed"])

            # stop_worker replay
            s1 = ex.stop_worker(h1.dispatch_id, request_id="orch-stop-1")
            s2 = ex.stop_worker(h1.dispatch_id, request_id="orch-stop-1")
            self.assertIsInstance(s2, WorkerStatus)
            self.assertEqual(s1.dispatch_id, s2.dispatch_id)
            self.assertEqual(s2.state, "stopped")
            self.assertTrue(s2.raw.get("replayed"))

            # abandon_worker replay
            a1 = ex.abandon_worker(h1.dispatch_id, request_id="orch-abandon-1")
            a2 = ex.abandon_worker(h1.dispatch_id, request_id="orch-abandon-1")
            self.assertIsInstance(a2, WorkerStatus)
            self.assertEqual(a1.state, "abandoned")
            self.assertTrue(a2.raw.get("replayed"))

            # release_worker replay
            rel1 = ex.release_worker(h1.dispatch_id, request_id="orch-release-1")
            rel2 = ex.release_worker(h1.dispatch_id, request_id="orch-release-1")
            self.assertIsInstance(rel2, WorkerStatus)
            self.assertEqual(rel1.state, "released")
            self.assertTrue(rel2.raw.get("replayed"))

    def test_orca_executor_protocol_and_unsupported_request_id(self) -> None:
        orca = OrcaOrchestrationExecutor(orca_bin="/nonexistent/orca")
        self.assertIsInstance(orca, OrchestrationExecutor)
        self.assertIsInstance(orca, IdempotentOrchestrationExecutor)
        with self.assertRaises(UnsupportedRequest):
            orca.create_run("obj", request_id="r1")
        with self.assertRaises(UnsupportedRequest):
            orca.create_task("run-1", "spec", request_id="r2")
        with self.assertRaises(UnsupportedRequest):
            orca.start_worker(WorkerSpec(prompt="p", agent="claude"), request_id="r3")
        with self.assertRaises(UnsupportedRequest):
            orca.send_message("d1", "s", "b", request_id="r4")
        with self.assertRaises(UnsupportedRequest):
            orca.stop_worker("d1", request_id="r5")
        with self.assertRaises(UnsupportedRequest):
            orca.abandon_worker("d1", request_id="r6")
        with self.assertRaises(UnsupportedRequest):
            orca.release_worker("d1", request_id="r7")
        with self.assertRaises(UnsupportedRequest):
            orca.show_request("r1")


class TestDeliveryCliIdempotency(unittest.TestCase):
    def test_run_create_replay_conflict_and_request_show(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            sr = root / "state"
            repo = root / "repo"
            home.mkdir()
            sr.mkdir()
            _init_git_repo(repo)
            prompt = root / "prompt.md"
            prompt.write_text("do the task\n", encoding="utf-8")

            # request-show before any DB exists -> exit 1 not_found
            rc, out = _run_delivery(home, sr, "run", "request-show", "req-create-1")
            self.assertEqual(rc, 1)
            self.assertEqual(out["error"]["code"], "not_found")

            # Invalid request_id -> exit 2 usage
            rc, out = _run_delivery(home, sr, "run", "request-show", "bad id")
            self.assertEqual(rc, 2)
            self.assertEqual(out["error"]["code"], "usage")

            # dry-run with --retry-request has zero side effects
            rc, out = _run_delivery(
                home, sr, "run", "start",
                "--task-type", "implement",
                "--cwd", str(repo),
                "--prompt-file", str(prompt),
                "--dry-run",
                "--retry-request", "req-dry-1",
            )
            self.assertEqual(rc, 0)
            rc_show, out_show = _run_delivery(home, sr, "run", "request-show", "req-dry-1")
            self.assertEqual(rc_show, 1)
            self.assertEqual(out_show["error"]["code"], "not_found")

            # run create first time
            rc, out1 = _run_delivery(
                home, sr, "run", "create",
                "--task-type", "implement",
                "--cwd", str(repo),
                "--prompt-file", str(prompt),
                "--adhoc",
                "--retry-request", "req-create-1",
            )
            self.assertEqual(rc, 0, out1)
            self.assertEqual(out1["data"]["request_id"], "req-create-1")
            self.assertFalse(out1["data"]["replayed"])
            run_id = out1["data"]["run"]["run_id"]

            # run create replay returns the SAME run_id
            rc, out2 = _run_delivery(
                home, sr, "run", "create",
                "--task-type", "implement",
                "--cwd", str(repo),
                "--prompt-file", str(prompt),
                "--adhoc",
                "--retry-request", "req-create-1",
            )
            self.assertEqual(rc, 0, out2)
            self.assertTrue(out2["data"]["replayed"])
            self.assertEqual(out2["data"]["run"]["run_id"], run_id)

            # Only one row created in runs.db
            store = RunStore(default_db_path(sr), read_only=True)
            self.assertEqual(len(store.list_runs(limit=20)), 1)

            # Modifying prompt file triggers request_conflict (exit 3)
            prompt.write_text("modified task\n", encoding="utf-8")
            rc, out_c = _run_delivery(
                home, sr, "run", "create",
                "--task-type", "implement",
                "--cwd", str(repo),
                "--prompt-file", str(prompt),
                "--adhoc",
                "--retry-request", "req-create-1",
            )
            self.assertEqual(rc, 3)
            self.assertEqual(out_c["error"]["code"], "request_conflict")

            # request-show returns completed record
            rc, show = _run_delivery(home, sr, "run", "request-show", "req-create-1")
            self.assertEqual(rc, 0, show)
            self.assertTrue(show["data"]["found"])
            self.assertEqual(show["data"]["state"], "completed")
            self.assertEqual(show["data"]["op"], "run.create")
            self.assertEqual(show["data"]["result"]["run"]["run_id"], run_id)

            # run send / stop / abandon / release replay via CLI
            rc, s1 = _run_delivery(home, sr, "run", "send", run_id, "--text", "ping", "--retry-request", "req-send-1")
            self.assertEqual(rc, 0, s1)
            self.assertFalse(s1["data"]["replayed"])
            rc, s2 = _run_delivery(home, sr, "run", "send", run_id, "--text", "ping", "--retry-request", "req-send-1")
            self.assertEqual(rc, 0, s2)
            self.assertTrue(s2["data"]["replayed"])

            rc, st1 = _run_delivery(home, sr, "run", "stop", run_id, "--retry-request", "req-stop-1")
            self.assertEqual(rc, 0, st1)
            rc, st2 = _run_delivery(home, sr, "run", "stop", run_id, "--retry-request", "req-stop-1")
            self.assertEqual(rc, 0, st2)
            self.assertTrue(st2["data"]["replayed"])

            rc, ab1 = _run_delivery(home, sr, "run", "abandon", run_id, "--reason", "test", "--retry-request", "req-ab-1")
            self.assertEqual(rc, 0, ab1)
            rc, ab2 = _run_delivery(home, sr, "run", "abandon", run_id, "--reason", "test", "--retry-request", "req-ab-1")
            self.assertEqual(rc, 0, ab2)
            self.assertTrue(ab2["data"]["replayed"])

            rc, rel1 = _run_delivery(home, sr, "run", "release", run_id, "--retry-request", "req-rel-1")
            self.assertEqual(rc, 0, rel1)
            rc, rel2 = _run_delivery(home, sr, "run", "release", run_id, "--retry-request", "req-rel-1")
            self.assertEqual(rc, 0, rel2)
            self.assertTrue(rel2["data"]["replayed"])

            # Pending request returns exit 3 request_in_progress
            rw = RunStore(default_db_path(sr))
            rw.claim_mutation_request(
                "req-pend-1", "run.stop", request_digest("run.stop", {"run_id": run_id})
            )
            rc, p_out = _run_delivery(home, sr, "run", "stop", run_id, "--retry-request", "req-pend-1")
            self.assertEqual(rc, 3)
            self.assertEqual(p_out["error"]["code"], "request_in_progress")


if __name__ == "__main__":
    unittest.main()
