"""Unified workbench dashboard view-model, HTTP/SSE server, and `adapters/orca/workbench/links.py`.

Uses fake HOME, isolated state root, stub admission reader, and ephemeral localhost ports (`port=0`).
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import dashboard  # noqa: E402
import workbench_server  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow import stops  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from dev.tests.test_workbench import WorkbenchCase  # noqa: E402

ORCA_LINKS = REPO / "adapters" / "orca" / "workbench" / "links.py"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OrcaLinksTests(WorkbenchCase):
    def test_open_with_returns_worktree_command_only_when_present(self):
        mod = _load_module(ORCA_LINKS, "orca_wb_links")
        self.assertEqual(mod.open_with({"run_id": "r1", "host": "codex"}), [])
        links = mod.open_with({"run_id": "r2", "host": "claude-code", "worktree": "/tmp/wt dir"})
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["label"], "open worktree in Orca")
        self.assertEqual(links[0]["command"], "orca worktree activate --worktree 'path:/tmp/wt dir'")


class DashboardProjectionTests(WorkbenchCase):
    def test_dashboard_projection_splits_blocking_vs_notices_and_reads_evolve(self):
        item = self.seed()
        # Add a zero-choice informational notice
        hitl.open_item(
            self.sr,
            hitl_type="acceptance_release",
            title="loome daily digest",
            choices=[],
            urgency="normal",
            origin={"kind": "notice", "mode": "digest"},
        )
        # Add a blocked session issue with a gate
        with stops.edit_work(self.sr, "sess-stop-1", dry_run=False) as issues:
            stops.track(
                issues,
                "IT-101",
                {"id": "rec-101", "alias": "IT-101", "data": {"title": "Fix export"}},
                None,
                "sess-stop-1",
                "owner",
                stops.normalize_criteria(["AC1", "AC2"]),
                project="demo",
            )
            issues["IT-101"]["work"]["gate"] = "H4"
            issues["IT-101"]["work"]["pending"] = {"case-1": "verify"}

        # Add evolve brief.json
        evolve_dir = self.sr / "evolve"
        evolve_dir.mkdir(parents=True)
        (evolve_dir / "brief.json").write_text(
            json.dumps(
                {
                    "pending": [{"id": "prop-1", "title": "Improve prompt", "bench": {"pass": 12}}],
                    "recent": [{"id": "prop-0", "title": "Fix typo", "status": "applied", "auto_applied": True}],
                }
            ),
            encoding="utf-8",
        )

        # Verify CLI `status --view dashboard`
        out = self.ok("status", "--view", "dashboard")
        self.assertIn("generated_at", out)
        self.assertTrue(out["fleet"]["admission"]["admit"])
        self.assertEqual(out["fleet"]["counts"]["blocking_hitl"], 2)  # 1 HITL choice + 1 issue_gate
        self.assertEqual(out["fleet"]["counts"]["notices"], 1)
        self.assertEqual(out["fleet"]["counts"]["ready_branches"], 1)
        self.assertEqual(out["fleet"]["counts"]["pending_upgrades"], 1)

        # Blocking vs notices strictly separated
        self.assertEqual(len(out["needs_me"]), 2)
        self.assertEqual(out["needs_me"][0]["kind"], "hitl")
        self.assertEqual(out["needs_me"][1]["kind"], "issue_gate")
        self.assertEqual(out["needs_me"][1]["ref"], "IT-101")
        self.assertEqual([n["title"] for n in out["notices"]], ["loome daily digest"])

        # Issues include session_issues + active runs with Orca open links
        by_ref = {i["ref"]: i for i in out["issues"]}
        self.assertIn("IT-101", by_ref)
        self.assertEqual(by_ref["IT-101"]["remaining_ac"], ["AC1", "AC2"])
        self.assertIn(item["alias"], by_ref)
        run_links = by_ref[item["alias"]]["runs"][0]["open"]
        self.assertTrue(any("orca worktree activate" in l.get("command", "") for l in run_links))

        # Upgrades loaded from evolve/brief.json
        self.assertEqual([u["id"] for u in out["upgrades"]], ["prop-1", "prop-0"])

    def test_dashboard_without_evolve_returns_empty_upgrades(self):
        self.seed()
        out = dashboard.build(self.sr)
        self.assertEqual(out["upgrades"], [])
        self.assertEqual(out["fleet"]["counts"]["pending_upgrades"], 0)


class WorkbenchServerTests(WorkbenchCase):
    def _start_server(self, *, token: str | None = None):
        srv = workbench_server.create_server(
            state_root=self.sr,
            host="127.0.0.1",
            port=0,
            token=token,
            adapters_root=REPO / "adapters",
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t

    def _stop_server(self, srv, t):
        srv.stop_event.set()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)

    def test_loopback_security_guard(self):
        with self.assertRaises(workbench_server.WorkbenchServerError):
            workbench_server.validate_bind("0.0.0.0", allow_non_loopback=False, token=None)
        with self.assertRaises(workbench_server.WorkbenchServerError):
            workbench_server.validate_bind("0.0.0.0", allow_non_loopback=True, token=None)
        # Valid when both allow_non_loopback and token are provided
        workbench_server.validate_bind("0.0.0.0", allow_non_loopback=True, token="secret-tok")

    def test_http_endpoints_sse_and_actions(self):
        self.seed()
        srv, t = self._start_server()
        try:
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"

            # GET /
            with urllib.request.urlopen(f"{base}/") as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("loome Workbench", html)
                self.assertIn("Needs Me", html)
                self.assertNotIn("cdn.", html)

            # GET /api/dashboard
            with urllib.request.urlopen(f"{base}/api/dashboard") as resp:
                self.assertEqual(resp.status, 200)
                dash = json.loads(resp.read().decode("utf-8"))
                self.assertIn("fleet", dash)
                self.assertEqual(len(dash["needs_me"]), 1)
                hitl_id = dash["needs_me"][0]["id"]

            # GET /api/events (SSE initial event)
            with urllib.request.urlopen(f"{base}/api/events", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                lines = []
                for _ in range(4):
                    line = resp.readline().decode("utf-8")
                    lines.append(line)
                    if line == "\n":
                        break
                joined = "".join(lines)
                self.assertIn("event: dashboard", joined)
                self.assertIn("data: ", joined)

            # POST /api/actions - reject foreign Origin
            bad_req = urllib.request.Request(
                f"{base}/api/actions",
                data=json.dumps({"action": "run_retry", "run_id": "run-1"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req)
            self.assertEqual(ctx.exception.code, 403)

            # POST /api/actions - hitl_answer delegates to delivery.py
            ok_req = urllib.request.Request(
                f"{base}/api/actions",
                data=json.dumps({"action": "hitl_answer", "item_id": hitl_id, "choice": "accept"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": base},
                method="POST",
            )
            with urllib.request.urlopen(ok_req) as resp:
                self.assertEqual(resp.status, 200)
                res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(res["ok"])

            # Verify HITL item is now closed in /api/dashboard
            with urllib.request.urlopen(f"{base}/api/dashboard") as resp:
                dash_after = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(dash_after["needs_me"], [])

            # POST /api/actions - run_retry on manual run
            retry_req = urllib.request.Request(
                f"{base}/api/actions",
                data=json.dumps({"action": "run_retry", "run_id": "run-20261208000001-bbbbbb"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(retry_req) as resp:
                self.assertEqual(resp.status, 200)
            row = RunStore(default_db_path(self.sr), read_only=True).get_run("run-20261208000001-bbbbbb")
            self.assertEqual(row["status"], "queued")
        finally:
            self._stop_server(srv, t)

    def test_bearer_token_enforced_when_configured(self):
        self.seed()
        srv, t = self._start_server(token="tok-123")
        try:
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/api/dashboard")
            self.assertEqual(ctx.exception.code, 401)
            req = urllib.request.Request(f"{base}/api/dashboard", headers={"Authorization": "Bearer tok-123"})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            self._stop_server(srv, t)
