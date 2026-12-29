"""Unified workbench dashboard view-model, HTTP/SSE server, and `adapters/orca/workbench/links.py`.

Uses fake HOME, isolated state root, stub admission reader, and ephemeral localhost ports (`port=0`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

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



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class OrcaLinksTests(WorkbenchCase):
    def test_open_with_returns_worktree_command_only_when_present(self):
        mod = _load_module(ORCA_LINKS, "orca_wb_links")
        self.assertEqual(mod.open_with({"run_id": "r1", "host": "codex"}), [])
        self.assertEqual(mod.open_with({"run_id": "r1", "worktree": ""}), [])
        self.assertEqual(mod.open_with({"run_id": "r1", "worktree": "   "}), [])
        self.assertEqual(mod.open_with({"run_id": "r1", "worktree": 123}), [])
        links = mod.open_with({"run_id": "r2", "host": "claude-code", "worktree": " /tmp/wt dir "})
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["label"], "open worktree in Orca")
        self.assertEqual(links[0]["command"], "orca worktree activate --worktree 'path:/tmp/wt dir'")


class DashboardProjectionTests(WorkbenchCase):
    def test_dashboard_projection_splits_blocking_vs_notices_and_reads_evolve(self):
        item = self.seed()
        # Add a zero-choice informational notice
        _open_legacy_hitl(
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

    def test_dashboard_and_status_expose_pool_circuit_breaker(self):
        import datetime as dt
        import env_health
        import landscape

        self.seed()
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        cfg = {"preflight": {"enabled": True, "backoff_min": [10, 60], "owner_after_min": 60}}
        env_health.report(self.sr, "pool:agy-gemini", "config", "auth_error", "run", now, cfg)

        snap = landscape.snapshot(self.sr, now=now + dt.timedelta(minutes=1))
        cb = snap["quota"]["pools"]["agy-gemini"]["circuit_breaker"]
        self.assertIsInstance(cb, dict)
        self.assertTrue(cb["open"])
        self.assertEqual(cb["cause"], "auth_error")

        dash = dashboard.from_snapshot(snap, self.sr)
        pool_view = dash["fleet"]["pools"]["agy-gemini"]
        self.assertEqual(pool_view["health"], "circuit_open")
        self.assertEqual(pool_view["circuit_breaker"]["cause"], "auth_error")

        # After backoff expiry, circuit_breaker becomes None and health is no longer circuit_open.
        snap_after = landscape.snapshot(self.sr, now=now + dt.timedelta(minutes=11))
        self.assertIsNone(snap_after["quota"]["pools"]["agy-gemini"]["circuit_breaker"])
        dash_after = dashboard.from_snapshot(snap_after, self.sr)
        self.assertNotEqual(dash_after["fleet"]["pools"]["agy-gemini"]["health"], "circuit_open")
        self.assertIsNone(dash_after["fleet"]["pools"]["agy-gemini"]["circuit_breaker"])

    def test_build_issues_resolves_work_item_runs(self):
        work_items_open = [
            {"id": "wi-1", "alias": "feat-one", "number": "WI-101", "status": "in_progress", "title": "Feature One"},
            {"id": "wi-2", "alias": "feat-two", "number": "WI-102", "status": "ready", "title": "Feature Two"},
        ]
        work_items_extra = [
            {"id": "wi-3", "alias": "feat-three", "number": "WI-103", "status": "done", "title": "Feature Three"},
        ]
        all_runs = [
            {"run_id": "r-1", "status": "running", "work_item_ref": "wi-1", "branch": "autopilot/1"},
            {"run_id": "r-2", "status": "ready", "work_item_ref": "WI-102", "branch": "autopilot/2"},
            {"run_id": "r-3", "status": "ready", "work_item_ref": "wi-3", "branch": "autopilot/3"},
        ]
        issues = dashboard._build_issues([], all_runs, work_items_open, [], work_items_extra=work_items_extra)
        by_ref = {i["ref"]: i for i in issues}
        self.assertEqual(set(by_ref), {"feat-one", "feat-two", "feat-three"})
        self.assertEqual([r["run_id"] for r in by_ref["feat-one"]["runs"]], ["r-1"])
        self.assertEqual([r["run_id"] for r in by_ref["feat-two"]["runs"]], ["r-2"])
        self.assertEqual([r["run_id"] for r in by_ref["feat-three"]["runs"]], ["r-3"])

    def test_hitl_gate_preserved_and_user_pause_excluded(self):
        self.seed()
        # Zero-choice normal-urgency HITL item WITH gate="H4" must stay in needs_me, not notices
        h_gate = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Gate H4",
            choices=[],
            urgency="normal",
            gate="H4",
            hard_gate=True,
            origin={"kind": "run", "mode": "question", "run_id": "run-20261208000001-bbbbbb"},
        )
        # Session issue with gate="user_pause" must be excluded from needs_me
        with stops.edit_work(self.sr, "sess-pause", dry_run=False) as issues:
            stops.track(
                issues,
                "IT-202",
                {"id": "rec-202", "alias": "IT-202", "data": {"title": "Paused issue"}},
                None,
                "sess-pause",
                "owner",
                stops.normalize_criteria(["AC1"]),
                project="demo",
            )
            issues["IT-202"]["work"]["gate"] = "user_pause"

        out = self.ok("status", "--view", "dashboard")
        needs_ids = {item["id"] for item in out["needs_me"]}
        self.assertIn(h_gate["id"], needs_ids)
        self.assertNotIn("IT-202", needs_ids)

    def test_read_evolve_merges_lists_preserves_auto_applied_false_and_tsv_fallback(self):
        evolve_dir = self.sr / "evolve"
        evolve_dir.mkdir(parents=True)
        (evolve_dir / "brief.json").write_text(
            json.dumps(
                {
                    "pending": [{"id": "p1", "title": "P1", "risk_tier": "low", "changed_files": ["a.py"]}],
                    "proposals": [{"id": "p2", "title": "P2"}],
                    "recent": [{"id": "r1", "title": "R1", "status": "applied", "auto_applied": False, "rollback_ref": "abc"}],
                    "applied": [{"id": "r2", "title": "R2", "status": "auto_applied", "safety_paths": ["s.py"]}],
                    "history": [{"id": "r3", "title": "R3", "status": "rejected", "evidence_summary": "failed"}],
                }
            ),
            encoding="utf-8",
        )
        out = dashboard.build(self.sr)
        by_id = {u["id"]: u for u in out["upgrades"]}
        self.assertEqual(set(by_id), {"p1", "p2", "r1", "r2", "r3"})
        self.assertFalse(by_id["r1"]["auto_applied"])
        self.assertTrue(by_id["r2"]["auto_applied"])
        self.assertEqual(by_id["p1"]["risk_tier"], "low")
        self.assertEqual(by_id["p1"]["changed_files"], ["a.py"])
        self.assertEqual(by_id["r1"]["rollback_ref"], "abc")
        self.assertEqual(by_id["r2"]["safety_paths"], ["s.py"])
        self.assertEqual(by_id["r3"]["evidence_summary"], "failed")

        # Remove brief.json and test results.tsv fallback
        (evolve_dir / "brief.json").unlink()
        (evolve_dir / "results.tsv").write_text(
            "id\ttitle\tstatus\tauto_applied\tcommit\n"
            "tsv-1\tTuned rubric\tauto_applied\ttrue\tdeadbeef\n",
            encoding="utf-8",
        )
        out_tsv = dashboard.build(self.sr)
        self.assertEqual(len(out_tsv["upgrades"]), 1)
        self.assertEqual(out_tsv["upgrades"][0]["id"], "tsv-1")
        self.assertTrue(out_tsv["upgrades"][0]["auto_applied"])

    def test_wi_74b49af0_needs_me_enriches_run_work_item_metadata(self):
        """[WI-74b49af0] needs_me HITL items linked to runs include work_item_ref, work_item_title, and branch."""
        item = self.seed()
        store = RunStore(default_db_path(self.sr))
        store.create_run(
            "run-20261208000009-dddddd",
            kind="background",
            status="manual",
            work_item_ref=item["id"],
            branch="feat/wi-74b49af0-export",
            host="codex",
            error_code="needs_decision",
            start_args={},
        )
        h6 = _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Run run-20261208000009-dddddd needs a person (needs_decision)",
            choices=["answer and continue", "save and remove", "keep folder"],
            recommended="answer and continue",
            urgency="blocking",
            gate="H6",
            origin={"kind": "run", "mode": "question", "run_id": "run-20261208000009-dddddd"},
            outcome={
                "structured": True,
                "outcome": "needs_decision",
                "summary": "Need format confirmation before continuing.",
                "needs": [
                    {
                        "id": "q1",
                        "question": "Which export format?",
                        "why": "Spec leaves CSV vs XLSX open.",
                        "options": ["CSV", "XLSX"],
                        "recommended": "CSV",
                    }
                ],
            },
        )
        out = self.ok("status", "--view", "dashboard")
        by_id = {n["id"]: n for n in out["needs_me"] if n.get("kind") == "hitl"}
        self.assertIn(h6["id"], by_id)
        entry = by_id[h6["id"]]
        self.assertEqual(entry["work_item_ref"], item["alias"])
        self.assertEqual(entry["work_item_title"], "export fails")
        self.assertEqual(entry["branch"], "feat/wi-74b49af0-export")
        self.assertEqual(entry["outcome"]["summary"], "Need format confirmation before continuing.")
        self.assertEqual(len(entry["outcome"]["needs"]), 1)

    def test_d_e9f65958_fleet_admission_four_states_and_backcompat(self):
        """[D-e9f65958, WI-e7412f3f] fleet.admission projects ok/busy/throttled/paused + top_processes."""
        base_snap = {
            "generated_at": "2026-12-29T12:00:00Z",
            "enabled": True,
            "slots": {"background": {"used": 1, "limit": 2}},
            "runs": {},
            "hitl": [],
            "work_items": {"open": []},
            "quota": {"pools": {}},
        }
        # 1. ok
        d_ok = dashboard.from_snapshot(
            {**base_snap, "admission": {"admit": True, "level": "ok", "reasons": []}},
            self.sr,
        )
        self.assertEqual(d_ok["fleet"]["admission"]["state"], "ok")
        self.assertEqual(d_ok["fleet"]["admission"]["level"], "ok")
        self.assertNotIn("top_processes", d_ok["fleet"]["admission"])

        # 2. busy via budget.busy=True
        d_busy_budget = dashboard.from_snapshot(
            {
                **base_snap,
                "admission": {"admit": True, "level": "ok", "reasons": []},
                "budget": {"busy": True, "used": 4, "limit": 4},
            },
            self.sr,
        )
        self.assertEqual(d_busy_budget["fleet"]["admission"]["state"], "busy")
        self.assertEqual(d_busy_budget["fleet"]["admission"]["budget"], {"busy": True, "used": 4, "limit": 4})

        # 3. busy via active_maintenance + full background slots (backcompat before Phase 2B)
        d_busy_maint = dashboard.from_snapshot(
            {
                **base_snap,
                "slots": {"background": {"used": 2, "limit": 2}},
                "active_maintenance": {"kind": "self-apply", "branch": "feat/x"},
                "admission": {"admit": True, "level": "ok", "reasons": []},
            },
            self.sr,
        )
        self.assertEqual(d_busy_maint["fleet"]["admission"]["state"], "busy")

        # 4. throttled with readings.top_processes compacted to top 3
        d_throt = dashboard.from_snapshot(
            {
                **base_snap,
                "admission": {
                    "admit": True,
                    "level": "throttled",
                    "reasons": [],
                    "throttle_reasons": ["热压力 Heavy"],
                    "max_background_slots": 1,
                    "readings": {
                        "top_processes": [
                            {"pid": 1, "name": "run_tests.py", "cpu_pct": 91.2, "rss_mib": 100, "class": "loome_test"},
                            {"pid": 2, "name": "python3", "cpu_pct": 45.0, "rss_mib": 80, "class": "external"},
                            {"pid": 3, "name": "git", "cpu_pct": 12.4, "rss_mib": 20, "class": "external"},
                            {"pid": 4, "name": "ignored", "cpu_pct": 5.0, "rss_mib": 10, "class": "external"},
                        ]
                    },
                },
            },
            self.sr,
        )
        adm_t = d_throt["fleet"]["admission"]
        self.assertEqual(adm_t["state"], "throttled")
        self.assertEqual(adm_t["level"], "throttled")
        self.assertTrue(adm_t["admit"])
        self.assertEqual(adm_t["throttle_reasons"], ["热压力 Heavy"])
        self.assertEqual(adm_t["max_background_slots"], 1)
        self.assertEqual(len(adm_t["top_processes"]), 3)
        self.assertEqual(adm_t["top_processes"][0], {"name": "run_tests.py", "cpu_pct": 91.2})

        # 5. paused via admit=False + explicit state override preserved
        d_pause = dashboard.from_snapshot(
            {
                **base_snap,
                "admission": {
                    "admit": False,
                    "level": "paused",
                    "reasons": ["swap high"],
                    "readings": {"top_processes": [{"name": "java", "cpu_pct": 120.0}]},
                },
            },
            self.sr,
        )
        self.assertEqual(d_pause["fleet"]["admission"]["state"], "paused")
        self.assertEqual(d_pause["fleet"]["admission"]["top_processes"], [{"name": "java", "cpu_pct": 120.0}])

        d_explicit = dashboard.from_snapshot(
            {**base_snap, "admission": {"admit": True, "state": "busy", "level": "ok", "reasons": []}},
            self.sr,
        )
        self.assertEqual(d_explicit["fleet"]["admission"]["state"], "busy")

        # 6. Negative boundary: active_maintenance with bg used < limit stays ok (not busy)
        d_not_full = dashboard.from_snapshot(
            {
                **base_snap,
                "slots": {"background": {"used": 1, "limit": 2}},
                "active_maintenance": {"kind": "self-apply", "branch": "feat/x"},
                "admission": {"admit": True, "level": "ok", "reasons": []},
            },
            self.sr,
        )
        self.assertEqual(d_not_full["fleet"]["admission"]["state"], "ok")

        # 7. Precedence: paused > throttled > busy; invalid explicit state falls back to derived
        d_prec_pause = dashboard.from_snapshot(
            {
                **base_snap,
                "budget": {"busy": True},
                "admission": {
                    "admit": False,
                    "state": "invalid_state",
                    "level": "paused",
                    "reasons": ["swap high"],
                    "throttle_reasons": ["热压力 Heavy"],
                },
            },
            self.sr,
        )
        self.assertEqual(d_prec_pause["fleet"]["admission"]["state"], "paused")

        d_prec_throt = dashboard.from_snapshot(
            {
                **base_snap,
                "budget": {"busy": True},
                "admission": {
                    "admit": True,
                    "state": "invalid_state",
                    "level": "throttled",
                    "throttle_reasons": ["热压力 Heavy"],
                },
            },
            self.sr,
        )
        self.assertEqual(d_prec_throt["fleet"]["admission"]["state"], "throttled")

        # 8. Non-finite cpu_pct omitted and invalid entries filtered before capping to 3
        d_sanitize = dashboard.from_snapshot(
            {
                **base_snap,
                "admission": {
                    "admit": True,
                    "level": "throttled",
                    "throttle_reasons": ["cpu high"],
                    "top_processes": [
                        {"name": "   ", "cpu_pct": 99.0},
                        None,
                        {"name": "p1", "cpu_pct": float("nan")},
                        {"name": "p2", "cpu_pct": 50.0},
                        {"name": "p3", "cpu_pct": float("inf")},
                        {"name": "p4", "cpu_pct": 10.0},
                    ],
                },
            },
            self.sr,
        )
        self.assertEqual(
            d_sanitize["fleet"]["admission"]["top_processes"],
            [{"name": "p1"}, {"name": "p2", "cpu_pct": 50.0}, {"name": "p3"}],
        )

    def test_d_e9f65958_snapshot_to_dashboard_and_renderer_integration(self):
        """[D-e9f65958, WI-e7412f3f] Integration chain: throttled stub reader -> landscape.snapshot -> dashboard & renderer."""
        import importlib.util
        import landscape

        GIB = 1024 ** 3
        reader_path = self.tmp / "throttled_reader.py"
        reader_path.write_text(
            f'''
def read():
    return {{"disk_free": 500 * {GIB}, "disk_total": 1000 * {GIB}, "compressed": 0, "ram": 32 * {GIB},
            "swap_used": 0, "pressure": "normal", "thermal_pressure": 2, "thermal_pressure_label": "heavy"}}
def boot_time():
    return "boot-1"
def top_processes(limit=5):
    return [{{"pid": 42, "ppid": 1, "cpu_pct": 91.2, "rss_mib": 128.0, "name": "run_tests.py", "class": "loome_test"}}]
''',
            encoding="utf-8",
        )
        self.seed()
        reader_spec = importlib.util.spec_from_file_location("wb_throttled_reader", reader_path)
        reader_mod = importlib.util.module_from_spec(reader_spec)
        reader_spec.loader.exec_module(reader_mod)
        snap = landscape.snapshot(self.sr, reader=reader_mod)
        self.assertTrue(snap["admission"]["admit"])
        self.assertEqual(snap["admission"]["level"], "throttled")
        dash = dashboard.from_snapshot(snap, self.sr)
        adm = dash["fleet"]["admission"]
        self.assertEqual(adm["state"], "throttled")
        self.assertEqual(adm["level"], "throttled")
        self.assertTrue(adm["throttle_reasons"])
        self.assertEqual(adm["top_processes"], [{"name": "run_tests.py", "cpu_pct": 91.2}])

        spec = importlib.util.spec_from_file_location("wb_renderer_int", REPO / "adapters" / "mermaid" / "workbench" / "renderer.py")
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)
        page = renderer.render(snap)
        self.assertIn("admission: THROTTLED ", page)
        self.assertIn("run_tests.py \\(91%\\)", page)
        self.assertNotIn("Autopilot paused", page)


class WorkbenchServerTests(WorkbenchCase):
    _OVERRIDE_ENV_VARS = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")

    def setUp(self):
        super().setUp()
        self.home = self.tmp / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.env["HOME"] = str(self.home)
        for var in self._OVERRIDE_ENV_VARS:
            self.env.pop(var, None)
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in self._OVERRIDE_ENV_VARS:
            if var in os.environ:
                old = os.environ.pop(var)
                self.addCleanup(os.environ.__setitem__, var, old)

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

    def test_action_command_validation_and_equals_form(self):
        for bad in (
            {"action": "hitl_answer", "item_id": "H-1234", "choice": "--help"},
            {"action": "hitl_answer", "item_id": "H-1234", "choice": "accept", "by": "--bad"},
            {"action": "run_retry", "run_id": "-rf"},
            {"action": "evolve_approve", "proposal_id": "--all"},
        ):
            with self.assertRaises(ValueError):
                workbench_server.build_action_command(bad)

        # Non-"answer and continue" drops answers; text uses = form
        cmd_keep = workbench_server.build_action_command(
            {"action": "hitl_answer", "item_id": "H-1234", "choice": "keep folder", "text": "-dash note", "answers": {"q1": "val"}}
        )
        self.assertEqual(cmd_keep, ["hitl", "answer", "H-1234", "keep folder", "--by=workbench-ui", "--text=-dash note"])

        # "answer and continue" forwards only non-empty answers with = form
        cmd_cont = workbench_server.build_action_command(
            {"action": "hitl_answer", "item_id": "H-1234", "choice": "answer and continue", "answers": {"q1": "-opt", "q2": ""}}
        )
        self.assertEqual(cmd_cont, ["hitl", "answer", "H-1234", "answer and continue", "--by=workbench-ui", "--answer=q1=-opt"])

        # evolve actions pass --by=
        self.assertEqual(
            workbench_server.build_action_command({"action": "evolve_approve", "proposal_id": "p-1"}),
            ["evolve", "approve", "p-1", "--by=workbench-ui"],
        )
        self.assertEqual(
            workbench_server.build_action_command({"action": "evolve_reject", "proposal_id": "p-1", "reason": "-no"}),
            ["evolve", "reject", "p-1", "--by=workbench-ui", "--reason=-no"],
        )
        self.assertEqual(
            workbench_server.build_action_command({"action": "evolve_rollback", "proposal_id": "p-1"}),
            ["evolve", "rollback", "p-1", "--by=workbench-ui"],
        )

    def test_content_type_and_wildcard_origin_and_spa_escaping(self):
        self.assertIn('.replace(/"/g, \'&quot;\')', workbench_server.INDEX_HTML)
        self.assertIn(".replace(/'/g, '&#39;')", workbench_server.INDEX_HTML)
        self.assertIn("/^https?:\\/\\//i.test", workbench_server.INDEX_HTML)

        self.seed()
        srv = workbench_server.create_server(
            state_root=self.sr,
            host="0.0.0.0",
            port=0,
            allow_non_loopback=True,
            token="tok-wild",
            adapters_root=REPO / "adapters",
        )
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"

            # Missing/wrong Content-Type -> 415
            bad_ct = urllib.request.Request(
                f"{base}/api/actions",
                data=b'{"action":"run_retry","run_id":"run-1"}',
                headers={"Authorization": "Bearer tok-wild", "Content-Type": "text/plain"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_ct)
            self.assertEqual(ctx.exception.code, 415)

            # Wildcard bind allows Origin matching Host header
            lan_req = urllib.request.Request(
                f"{base}/api/actions",
                data=json.dumps({"action": "run_retry", "run_id": "run-20261208000001-bbbbbb"}).encode("utf-8"),
                headers={
                    "Authorization": "Bearer tok-wild",
                    "Content-Type": "application/json",
                    "Host": f"192.168.1.50:{port}",
                    "Origin": f"http://192.168.1.50:{port}",
                },
                method="POST",
            )
            with urllib.request.urlopen(lan_req) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            self._stop_server(srv, t)

    def test_wi_74b49af0_web_workbench_renders_needs_with_summary_why_radios_and_collects_answers(self):
        """[WI-74b49af0] Web workbench renders outcome.needs with summary, why, radio options, custom input, and collects answers cleanly."""
        import shutil
        import subprocess

        html = workbench_server.INDEX_HTML
        for token in (
            'type="radio"',
            "data-qid-custom=",
            "背景：",
            "待回答 ·",
            "回答并继续",
            "保存后删除目录",
            "保留目录",
            "补充说明（可选）...",
            "q-why",
            "q-opt",
        ):
            self.assertIn(token, html, f"INDEX_HTML missing {token}")
        self.assertNotIn("<select data-qid=", html)
        self.assertNotIn("补充说明（可选，--text）", html)

        node = shutil.which("node")
        if not node:
            return
        script = html.split("<script>\n", 1)[1].rsplit("</script>", 1)[0]
        driver = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = process.env.WB_SCRIPT;
const viewNeeds = { innerHTML: '' };
const listeners = {};
const posted = [];
const sandbox = {
  state: { data: null, metrics: null, tab: 'needs' },
  location: { search: '', href: 'http://127.0.0.1:7742/' },
  history: { replaceState() {} },
  URLSearchParams, URL, Set, Map, Object, Array, String, Number, JSON, Promise,
  localStorage: { getItem: () => null, setItem() {} },
  EventSource: function EventSource() { this.addEventListener = () => {}; },
  fetch: async (url, opts) => {
    if (url === '/api/actions') {
      posted.push(JSON.parse(opts.body));
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    return { ok: true, status: 200, json: async () => ({ needs_me: [], h4_groups: [], fleet: {} }) };
  },
  document: {
    documentElement: { getAttribute: () => null, setAttribute() {} },
    getElementById(id) {
      if (id === 'view-needs') return viewNeeds;
      return { textContent: '', innerHTML: '', style: {}, classList: { add() {}, remove() {} }, addEventListener() {} };
    },
    querySelectorAll() { return []; },
    addEventListener(ev, fn) { (listeners[ev] ||= []).push(fn); },
  },
  setTimeout, clearTimeout,
};
vm.runInNewContext(html, sandbox);

// 1. Render an H6 card with outcome.needs (one radio + custom, one free-text)
sandbox.renderNeeds({
  h4_groups: [],
  needs_me: [{
    kind: 'hitl',
    id: 'H-web-1',
    hitl_type: 'acceptance_release',
    title: 'Run r-1 needs a person',
    work_item_ref: 'WI-EXPORT',
    work_item_title: '优化导出格式',
    branch: 'feat/export',
    urgency: 'blocking',
    choices: ['save and remove', 'answer and continue', 'keep folder'],
    recommended: 'answer and continue',
    outcome: {
      structured: true,
      summary: '已完成调研，确认格式后即可完成开发。',
      needs: [
        { id: 'q1', question: '导出用哪种格式？', why: '需求未明确。', options: ['CSV', 'XLSX'], recommended: 'CSV' },
        { id: 'q2', question: '备注列名规则', why: '需要确认表头语言。' },
      ],
    },
  }],
});

const out = viewNeeds.innerHTML;
assert.ok(out.includes('WI-EXPORT · 优化导出格式'));
assert.ok(out.includes('H-web-1'));
assert.ok(out.includes('feat/export'));
assert.ok(out.includes('待回答 · 2 题'));
assert.ok(out.includes('已完成调研，确认格式后即可完成开发。'));
assert.ok(out.includes('1. 导出用哪种格式？'));
assert.ok(out.includes('需求未明确。'));
assert.ok(out.includes('type="radio"'));
assert.ok(out.includes('name="q-H-web-1-q1"'));
assert.ok(out.includes('data-qid="q1"'));
assert.ok(out.includes('data-qid-custom="q1"'));
assert.ok(out.includes('<span class="badge ok">推荐</span>'));
assert.ok(out.includes('2. 备注列名规则'));
assert.ok(out.includes('data-choice="answer and continue">回答并继续</button>'));
assert.ok(out.includes('data-choice="save and remove">保存后删除目录</button>'));
assert.ok(out.includes('data-choice="keep folder">保留目录</button>'));

// 2. Test click handler collecting radio, custom override, and plain text inputs
(async () => {
  const mkCard = (radios, plains, customs, noteVal) => ({
    querySelectorAll(sel) {
      if (sel === '[data-qid]') return [...radios, ...plains];
      if (sel === '[data-qid-custom]') return customs;
      return [];
    },
    querySelector(sel) {
      return sel === '[data-note]' ? { value: noteVal } : null;
    },
  });

  // Case A: radio checked + plain text
  const cardA = mkCard(
    [
      { type: 'radio', checked: true, value: 'CSV', dataset: { qid: 'q1' } },
      { type: 'radio', checked: false, value: 'XLSX', dataset: { qid: 'q1' } },
    ],
    [{ type: 'text', value: '中文表头', dataset: { qid: 'q2' } }],
    [{ value: '', dataset: { qidCustom: 'q1' } }],
    '加紧处理'
  );
  for (const fn of listeners.click) {
    await fn({ target: { dataset: { hitlId: 'H-web-1', choice: 'answer and continue' }, closest: () => cardA } });
  }
  assert.deepEqual(posted[0], {
    action: 'hitl_answer',
    item_id: 'H-web-1',
    choice: 'answer and continue',
    answers: { q1: 'CSV', q2: '中文表头' },
    text: '加紧处理',
  });

  // Case B: custom input overrides radio for q1
  const cardB = mkCard(
    [{ type: 'radio', checked: true, value: 'CSV', dataset: { qid: 'q1' } }],
    [{ type: 'text', value: '英文表头', dataset: { qid: 'q2' } }],
    [{ value: 'JSONL 自定义', dataset: { qidCustom: 'q1' } }],
    ''
  );
  for (const fn of listeners.click) {
    await fn({ target: { dataset: { hitlId: 'H-web-1', choice: 'answer and continue' }, closest: () => cardB } });
  }
  assert.deepEqual(posted[1], {
    action: 'hitl_answer',
    item_id: 'H-web-1',
    choice: 'answer and continue',
    answers: { q1: 'JSONL 自定义', q2: '英文表头' },
  });

  // Case C: radio change & custom input mutual exclusion listeners
  const rQ1A = { type: 'radio', checked: true, value: 'CSV', dataset: { qid: 'q1' }, matches: s => s === 'input[type="radio"][data-qid]', closest: () => cardC };
  const rQ1B = { type: 'radio', checked: false, value: 'XLSX', dataset: { qid: 'q1' }, matches: s => s === 'input[type="radio"][data-qid]', closest: () => cardC };
  const rOther = { type: 'radio', checked: true, value: 'Keep', dataset: { qid: 'q3' }, matches: s => s === 'input[type="radio"][data-qid]', closest: () => cardC };
  const cQ1 = { value: '', dataset: { qidCustom: 'q1' }, closest: () => cardC };
  const cOther = { value: 'Other custom', dataset: { qidCustom: 'q3' }, closest: () => cardC };
  const cardC = {
    querySelectorAll(sel) {
      if (sel === 'input[type="radio"][data-qid]') return [rQ1A, rQ1B, rOther];
      if (sel === '[data-qid-custom]') return [cQ1, cOther];
      return [];
    },
  };
  // Typing non-empty custom text for q1 unchecks q1 radios without touching q3
  cQ1.value = 'Parquet';
  for (const fn of listeners.input || []) fn({ target: cQ1 });
  assert.equal(rQ1A.checked, false);
  assert.equal(rQ1B.checked, false);
  assert.equal(rOther.checked, true);
  // Picking radio for q1 clears q1 custom input without touching q3 custom input
  rQ1B.checked = true;
  for (const fn of listeners.change || []) fn({ target: rQ1B });
  assert.equal(cQ1.value, '');
  assert.equal(cOther.value, 'Other custom');
  console.log('OK');
})();
"""
        proc = subprocess.run(
            [node, "-e", driver],
            env={**os.environ, "WB_SCRIPT": script},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("OK", proc.stdout)

    def test_dashboard_forwards_hitl_payload_and_body_and_ui_renders_all_kinds(self):  # [WI-70ad9db8]
        self.seed()
        created = _open_legacy_hitl(
            self.sr,
            hitl_type="triage_decision",
            title="Telemetry proposal: permission:bash:loome (2 signal(s))",
            body="Telemetry policy/permission proposal `permission:bash:loome`",
            choices=["accept", "decline"],
            origin={
                "kind": "record",
                "record_kind": "telemetry_cluster",
                "ref": "telemetry-cluster:abc123",
                "cluster_key": "permission:bash:loome",
                "target_repo": "loome",
            },
            payload={
                "kind": "telemetry_proposal",
                "cluster_key": "permission:bash:loome",
                "cluster_ref": "telemetry-cluster:abc123",
                "signal_kind": "permission",
                "component": "bash",
                "target_repo": "loome",
                "repos": ["loome"],
                "signal_count": 2,
                "total_events": 7,
                "hosts": ["codex"],
                "members": [{"id": "wi-1", "label": "WI-1", "ref": "fp:1", "title": "sig 1", "events": 4}],
                "choice_effects": {
                    "accept": {"label": "接受并立项", "effect": "创建 P3 工作项", "reversible": True},
                    "decline": {"label": "拒绝并归档", "effect": "归档信号", "reversible": False},
                },
            },
        )
        vm = dashboard.build(self.sr, adapters_root=REPO / "adapters")
        matched = [n for n in vm["needs_me"] if n["id"] == created["id"]]
        self.assertEqual(len(matched), 1)
        item = matched[0]
        self.assertEqual(item["payload"]["kind"], "telemetry_proposal")
        self.assertEqual(item["payload"]["signal_count"], 2)
        self.assertEqual(item["payload"]["total_events"], 7)
        self.assertIn("Telemetry policy/permission proposal", item["body"])

        # Notice items from snapshot must forward body and payload.
        notice_snap = {
            "notices": [{
                "id": "H-notice-1",
                "hitl_type": "notice",
                "title": "Run summary",
                "body": "Notice full body",
                "payload": {"kind": "notice", "summary": "done"},
                "urgency": "normal",
                "origin": {"kind": "notice"},
                "created_at": "2026-12-29T00:00:00Z",
            }],
            "hitl": [], "runs": [], "work_items": [],
        }
        vm_notice = dashboard.from_snapshot(notice_snap, state_root=self.sr, adapters_root=REPO / "adapters")
        n_match = [n for n in vm_notice["notices"] if n["id"] == "H-notice-1"]
        self.assertEqual(len(n_match), 1)
        self.assertEqual(n_match[0]["body"], "Notice full body")
        self.assertEqual(n_match[0]["payload"]["kind"], "notice")

        # Behavioral VM check for hitlKindMeta precedence (explicit pk before hard_gate flag).
        import shutil, subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for workbench UI VM test")
        html = workbench_server.INDEX_HTML
        fn_start = html.index("function hitlKindMeta(item)")
        fn_end = html.index("function hitlChoiceLabel(", fn_start)
        driver = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const ctx = {};
vm.runInNewContext(process.env.FN, ctx);
const m = ctx.hitlKindMeta;
assert.equal(m({ payload: { kind: 'stop_gate' }, hard_gate: true }).key, 'stop_gate');
assert.equal(m({ payload: { kind: 'evolve_proposal' }, hard_gate: true }).key, 'evolve_proposal');
assert.equal(m({ payload: { kind: 'failure_escalation' }, hard_gate: true }).key, 'failure_escalation');
assert.equal(m({ payload: { kind: 'hard_gate', subtype: 'cleanup_plan' }, hard_gate: true, gate: 'delete' }).key, 'cleanup_plan');
assert.equal(m({ payload: { kind: 'hard_gate', subtype: 'denial_summary' }, hard_gate: false }).key, 'denial_summary');
assert.equal(m({ payload: { kind: 'hard_gate' }, hard_gate: true }).key, 'hard_gate');
console.log('OK');
"""
        proc = subprocess.run([node, "-e", driver], env={**os.environ, "FN": html[fn_start:fn_end]}, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        # Behavioral VM check: renderNeeds hides defer effect row for origin=evolve and wires data-evolve.
        rn_start = html.index("function renderNeeds(")
        rn_end = html.index("function renderOpenLinks(", rn_start)
        rn_driver = """
const assert = require('node:assert/strict');
const vm = require('node:vm');
const el = { innerHTML: '' };
const ctx = {
  document: { getElementById: () => el },
  esc: s => String(s ?? '').replace(/[<>&"]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;'}[c])),
  hitlKindMeta: () => ({ key: 'evolve_proposal', label: '演进提案', cls: 'h4' }),
  hitlChoiceLabel: (ch, p) => (p && p.choice_effects && p.choice_effects[ch] && p.choice_effects[ch].label) || ch,
  renderHitlPayload: () => '<div class="hitl-box"></div>',
  ungroupedNeeds: d => ({ h4Groups: [], items: d.needs_me || [] }),
};
vm.runInNewContext(process.env.RN, ctx);
ctx.renderNeeds({ needs_me: [{
  id: 'H-ev-1',
  hitl_type: 'triage_decision',
  title: 'Evolve EV-1',
  body: 'body',
  urgency: 'normal',
  origin: { kind: 'evolve', ref: 'EV-1' },
  choices: ['approve', 'reject', 'defer'],
  payload: {
    kind: 'evolve_proposal',
    proposal_id: 'EV-1',
    choice_effects: {
      approve: { label: '批准', effect: 'approve it', reversible: true },
      reject: { label: '拒绝', effect: 'reject it', reversible: false },
      defer: { label: '推迟', effect: 'defer it', reversible: true },
    },
  },
}] });
assert.ok(el.innerHTML.includes('data-evolve="evolve_approve"'));
assert.ok(el.innerHTML.includes('data-evolve="evolve_reject"'));
assert.ok(!el.innerHTML.includes('defer it'), 'defer effect row must not render when defer button is hidden');
console.log('OK');
"""
        proc_rn = subprocess.run([node, "-e", rn_driver], env={**os.environ, "RN": html[rn_start:rn_end]}, capture_output=True, text=True, check=False)
        self.assertEqual(proc_rn.returncode, 0, proc_rn.stdout + "\n" + proc_rn.stderr)
        self.assertIn("updated_at", item)
        for marker in (
            "hitlKindMeta",
            "renderHitlPayload",
            "telemetry_proposal",
            "work_item_triage",
            "h4_branch_ready",
            "h6_run_question",
            "hard_gate",
            "stop_gate",
            "evolve_proposal",
            "failure_escalation",
            "repro_notice",
            "hitl-body",
        ):
            self.assertIn(marker, workbench_server.INDEX_HTML)

    def test_d_e9f65958_workbench_server_render_fleet_four_states(self):
        """[D-e9f65958, WI-e7412f3f] workbench_server.py renderFleet renders ok/busy/throttled/paused + top_processes."""
        import shutil
        import subprocess

        html = workbench_server.INDEX_HTML
        self.assertIn("badge info", html)
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for workbench_server renderFleet test")
        script = html.split("<script>\n", 1)[1].rsplit("</script>", 1)[0]
        driver = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
const els = {};
const sandbox = {
  state: { data: null, metrics: null, tab: 'needs' },
  location: { search: '', href: 'http://127.0.0.1:7742/' },
  history: { replaceState() {} },
  URLSearchParams, URL, Set, Map, Object, Array, String, Number, JSON, Promise, Math,
  localStorage: { getItem: () => null, setItem() {} },
  EventSource: function EventSource() { this.addEventListener = () => {}; },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
  document: {
    documentElement: { getAttribute: () => null, setAttribute() {} },
    getElementById(id) {
      return (els[id] ||= { textContent: '', innerHTML: '', style: {}, classList: { add() {}, remove() {} }, addEventListener() {} });
    },
    querySelectorAll() { return []; },
    addEventListener() {},
  },
  setTimeout, clearTimeout,
};
vm.runInNewContext(process.env.WB_SCRIPT, sandbox);
sandbox.renderFleet({ fleet: { admission: { admit: true, state: 'ok' }, counts: {} } });
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge ok">ADMIT</span>'));
sandbox.renderFleet({ fleet: { admission: { admit: true, state: 'busy' }, counts: {} } });
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge info">BUSY</span>'));
sandbox.renderFleet({
  fleet: {
    admission: { admit: true, state: 'throttled', throttle_reasons: ['热压力 Heavy'], top_processes: [{ name: 'run_tests.py', cpu_pct: 91.2 }] },
    counts: {},
  },
});
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge warn">THROTTLED: 热压力 Heavy · top: run_tests.py (91%)</span>'));
sandbox.renderFleet({
  fleet: {
    admission: { admit: false, state: 'paused', reasons: ['swap high'], top_processes: [{ name: 'java', cpu_pct: 88 }] },
    counts: {},
  },
});
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge bad">PAUSED: swap high · top: java (88%)</span>'));

// Fallback derivation when state is omitted/invalid, missing/empty admission fail-closed, readings.top_processes sanitization, HTML escaping
sandbox.renderFleet({ fleet: { counts: {} } });
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge bad">PAUSED</span>'));
sandbox.renderFleet({ fleet: { admission: { admit: true, state: 'bogus', budget: { busy: true } }, counts: {} } });
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge info">BUSY</span>'));
sandbox.renderFleet({
  fleet: {
    admission: {
      admit: true,
      state: 'invalid',
      level: 'throttled',
      budget: { busy: true },
      throttle_reasons: ['热压力 Heavy'],
      readings: {
        top_processes: [
          { name: '   ', cpu_pct: 99 },
          null,
          { name: '<script>x</script>', cpu_pct: 91.4 },
          { name: 'py', cpu_pct: NaN },
          { name: 'git', cpu_pct: 12.1 },
          { name: 'dropped', cpu_pct: 5.0 },
        ],
      },
    },
    counts: {},
  },
});
const fThrot = els['fleet-strip'].innerHTML;
assert.ok(fThrot.includes('<span class="badge warn">THROTTLED: 热压力 Heavy · top: &lt;script&gt;x&lt;/script&gt; (91%), py, git (12%)</span>'), fThrot);
assert.ok(!fThrot.includes('<script>'));
assert.ok(!fThrot.includes('dropped'));
sandbox.renderFleet({ fleet: { admission: { admit: false, level: 'paused', throttle_reasons: ['cpu'], budget: { busy: true } }, counts: {} } });
assert.ok(els['fleet-strip'].innerHTML.includes('<span class="badge bad">PAUSED</span>'));
console.log('OK');
"""
        proc = subprocess.run([node, "-e", driver], env={**os.environ, "WB_SCRIPT": script}, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("OK", proc.stdout)
