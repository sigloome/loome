"""Workbench: the read-only `delivery.py status` snapshot and `workbench render` (adapters/mermaid).

Ids [WB.ACn] name the checks. Fake HOME and state root, a stub admission reader, temporary data stores;
nothing real is read or written.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))
sys.path.insert(0, str(REPO))

import data as data_mod  # noqa: E402
import work_item_sync  # noqa: E402
import landscape  # noqa: E402
from core.handoff import hitl  # noqa: E402
from core.workflow.run_store import RunStore, default_db_path  # noqa: E402
from dev.tests.test_delivery import DeliveryTestCase  # noqa: E402

ADAPTERS = REPO / "adapters"
RENDERER = ADAPTERS / "mermaid" / "workbench" / "renderer.py"
LINKS = ADAPTERS / "claude-code" / "workbench" / "links.py"
GIB = 1024 ** 3
STUB_READER = f'''
def read():
    return {{"disk_free": 500 * {GIB}, "disk_total": 1000 * {GIB}, "compressed": 0, "ram": 32 * {GIB},
            "swap_used": 0, "pressure": "normal"}}
def boot_time():
    return "boot-1"
'''


def load(path: Path):
    spec = importlib.util.spec_from_file_location("wb_" + path.parent.parent.name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def tree(*roots: Path) -> dict:
    out = {}
    for root in roots:
        paths = [root] if root.is_file() else sorted(root.rglob("*")) if root.exists() else []
        for p in paths:
            out[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns) if p.is_file() else None
    return out



from _legacy_hitl_helper import open_legacy_hitl as _open_legacy_hitl

class WorkbenchCase(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.sr = self.tmp / "state"
        self.sr.mkdir()
        reader = self.tmp / "reader.py"
        reader.write_text(STUB_READER, encoding="utf-8")
        self.env.update(LOOME_STATE_ROOT=str(self.sr), LOOME_ADMISSION_READER=str(reader),
                        PYTHONDONTWRITEBYTECODE="1")
        (self.sr / "config").mkdir()
        (self.sr / "config" / "autopilot.json").write_text('{"enabled": true}', encoding="utf-8")
        self.lease_dir = self.sr / "runtime" / "leases"

    def seed(self):
        """One work item with a run and a decision, a ready work item, a manual run and an expired lease."""
        item = self.add("m1", "export fails")
        store = RunStore(default_db_path(self.sr))
        store.create_run("run-20261208000000-aaaaaa", kind="background", status="ready", work_item_ref=item["id"],
                         branch="autopilot/WI-1", host="claude-code", session_id="sess-1",
                         worktree=str(self.tmp / "wt dir"), start_args={})
        store.create_run("run-20261208000001-bbbbbb", kind="background", status="manual", error_code="runner",
                         host="codex", start_args={})
        store.create_run("run-20261208000002-cccccc", kind="chat", status="done", start_args={})
        _open_legacy_hitl(self.sr, hitl_type="acceptance_release", title="Branch ready", choices=["accept", "rework"],
                       recommended="accept", urgency="blocking",
                       origin={"kind": "run", "mode": "question", "run_id": "run-20261208000000-aaaaaa"})
        self.lease_dir.mkdir(parents=True)
        (self.lease_dir / "port-web.json").write_text(json.dumps({
            "resource": "port-web", "holder": "someone", "task": "t", "priority": "normal", "reason": "",
            "acquired_at": "2026-01-01T00:00:00+00:00", "renewed_at": "2026-01-01T00:00:00+00:00",
            "ttl_min": 30, "max_hold_min": 60, "restore": ""}), encoding="utf-8")
        self.data_cli("add", "work_item", "--data", "-", "--key", "it-one",
                      stdin=json.dumps({"title": "Iteration one", "type": "epic", "status": "ready", "visibility": "shared", "phase": "selected"}))
        self.data_cli("add", "work_item", "--data", "-", "--key", "it-done",
                      stdin=json.dumps({"title": "Old", "type": "epic", "status": "done", "visibility": "shared"}))
        self.data_cli("add", "work_item", "--data", "-", "--key", "it-rel",
                      stdin=json.dumps({"title": "Shipped", "type": "epic", "status": "released", "visibility": "shared"}))
        self.data_cli("add", "work_item", "--data", "-", "--key", "it-other",
                      stdin=json.dumps({"title": "Other project", "type": "epic", "status": "ready", "visibility": "shared", "project": "elsewhere"}))
        return item


class StatusTests(WorkbenchCase):
    def test_wb_ac1_status_has_the_expected_shape(self):
        """[WB.AC1] one envelope: admission, slots, runs by status, open HITL, intake, iterations, leases, quota."""
        item = self.seed()
        data = self.ok("status")
        self.assertTrue(data["admission"]["admit"])
        self.assertEqual(data["slots"]["background"], {"used": 0, "limit": 1})
        self.assertEqual({k: len(v) for k, v in data["runs"].items()}, {"ready": 1, "manual": 1, "done": 1})
        ready = data["runs"]["ready"][0]
        self.assertEqual({k: ready[k] for k in ("work_item_ref", "host", "branch", "session_id")},
                         {"work_item_ref": item["id"], "host": "claude-code", "branch": "autopilot/WI-1",
                          "session_id": "sess-1"})
        self.assertEqual(ready["worktree"], str(self.tmp / "wt dir"))
        self.assertIn("wait_reason", ready)
        [h] = data["hitl"]
        self.assertEqual({k: h[k] for k in ("hitl_type", "urgency", "recommended")},
                         {"hitl_type": "acceptance_release", "urgency": "blocking", "recommended": "accept"})
        self.assertEqual(h["origin"]["run_id"], "run-20261208000000-aaaaaa")
        self.assertIn("deadline", h)
        self.assertEqual(data["work_items"]["counts"], {"intake": 1, "ready": 1, "done": 1, "released": 1})
        self.assertIn(item["id"], [i["id"] for i in data["work_items"]["open"]])
        self.assertIn("Iteration one", [i["title"] for i in data["work_items"]["open"]])
        self.assertIsNone(data["lease_dir"])
        [lease] = data["leases"]
        self.assertEqual((lease["resource"], lease["holder"], lease["expired"]), ("port-web", "someone", True))
        self.assertTrue(data["quota"]["stale"])
        self.assertEqual(data["warnings"], [])

    def test_wb_ac2_status_writes_nothing(self):
        """[WB.AC2] state root, lease directory and data store are byte-identical after status."""
        self.seed()
        data_files = [p for p in self.tmp.glob("data.db*")]
        before = tree(self.sr, *data_files)
        self.ok("status")
        self.assertEqual(tree(self.sr, *data_files), before)
        self.assertEqual(sorted(p.name for p in self.tmp.glob("data.db*")), sorted(p.name for p in data_files))

    def test_wb_ac3_status_neither_flushes_hitl_nor_syncs_intake(self):
        """[WB.AC3] no exit flush and none of the intake cross-machine sync entry points."""
        self.seed()
        boom = AssertionError("status must not sync or flush")
        with mock.patch.object(work_item_sync, "pull_if_stale", side_effect=boom), \
                mock.patch.object(work_item_sync, "after_write", side_effect=boom), \
                mock.patch.object(work_item_sync, "claim_start", side_effect=boom), \
                mock.patch.object(hitl, "flush", side_effect=boom), \
                mock.patch.dict(os.environ, {k: self.env[k] for k in (
                    "HOME", "LOOME_DATA_CLI", "LOOME_DATA_DB", "LOOME_ADMISSION_READER")}):
            snap = landscape.snapshot(self.sr, db=data_mod.Data(self.env["LOOME_DATA_DB"]), project="demo",
                                      lease_dir=self.lease_dir)
        self.assertEqual(snap["warnings"], [])
        self.assertEqual(snap["work_items"]["counts"]["intake"], 1)

    def test_wb_ac4_an_unreadable_section_is_a_warning_not_a_failure(self):
        """[WB.AC4] a broken run database loses its own section only."""
        self.seed()
        default_db_path(self.sr).write_bytes(b"not a database")
        data = self.ok("status")
        self.assertEqual(data["runs"], {})
        self.assertTrue(any(w.startswith("runs:") for w in data["warnings"]), data["warnings"])
        self.assertEqual(len(data["hitl"]), 1)

    def test_wb_ac5_status_without_a_state_root_is_a_usage_error(self):
        """[WB.AC5] no state root: usage error, nothing created."""
        env = {k: v for k, v in self.env.items() if k != "LOOME_STATE_ROOT"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.env = env
            self.fails("status", code=2, error="usage")

    def test_status_surfaces_open_pre_release_items_and_dashboard_compat(self):
        """[IN-4ad0a35f] `status` surfaces open pre-release counts/items on iterations without breaking dashboard/render."""
        self.seed()
        it = [i for i in self.ok("status")["work_items"]["open"] if i["title"] == "Iteration one"][0]
        hard = self.add("pr-h1", "Run prod migration", "manual", "--priority", "P1", "--blocks-release", it["alias"])
        soft = self.add("pr-s1", "Add CLS dashboard", "manual", "--priority", "P2", "--pre-release", it["alias"])
        closed = self.add("pr-h2", "Done check", "manual", "--type", "chore", "--blocks-release", it["alias"])
        self.ok("work-item", "decide", closed["alias"], "--decision", "accept", "--priority", "P1", "--by", "alice")
        self.ok("work-item", "complete", closed["alias"], "--by", "alice", "--result", "ok")

        snap = self.ok("status")
        it_row = [i for i in snap["work_items"]["open"] if i["title"] == "Iteration one"][0]
        pre = it_row["pre_release"]
        self.assertEqual((pre["hard_open"], pre["soft_open"], pre["unconfirmed"]), (1, 1, 1))
        self.assertEqual([i["alias"] for i in pre["items"]], [hard["alias"], soft["alias"]])
        self.assertEqual([i["mode"] for i in pre["items"]], ["hard", "soft"])
        # Dashboard projection and workbench render stay completely compatible.
        dash = self.ok("status", "--view", "dashboard")
        self.assertEqual(dash["warnings"], [])
        rendered = self.ok("workbench", "render")
        self.assertTrue(Path(rendered["path"]).is_file())

    def test_wi_74b49af0_dashboard_h6_needs_enrichment_is_read_only(self):
        """[WI-74b49af0] `status --view dashboard` enriches run-backed HITL items without mutating state."""
        item = self.seed()
        _open_legacy_hitl(
            self.sr,
            hitl_type="acceptance_release",
            title="Run needs decision",
            choices=["answer and continue", "keep folder"],
            gate="H6",
            origin={"kind": "run", "mode": "question", "run_id": "run-20261208000000-aaaaaa"},
            outcome={
                "structured": True,
                "summary": "Waiting on export format choice.",
                "needs": [{"id": "q1", "question": "Format?", "why": "Ambiguous spec", "options": ["CSV", "XLSX"]}],
            },
        )
        before = tree(self.sr)
        dash = self.ok("status", "--view", "dashboard")
        self.assertEqual(tree(self.sr), before)
        enriched = [n for n in dash["needs_me"] if (n.get("outcome") or {}).get("needs")]
        self.assertEqual(len(enriched), 1)
        self.assertEqual(enriched[0]["work_item_ref"], item["alias"])
        self.assertEqual(enriched[0]["work_item_title"], "export fails")
        self.assertEqual(enriched[0]["branch"], "autopilot/WI-1")


    def test_wb_ac17_the_open_intake_list_is_capped_unless_full(self):
        """[WB.AC17] counts cover every item; 25 per state are listed, plus those a run or decision names."""
        item = self.seed()
        for n in range(27):
            self.add(f"bulk{n}", f"bulk {n}")
        data = self.ok("status")
        self.assertEqual(data["work_items"]["counts"]["intake"], 28)
        self.assertEqual(data["work_items"]["open_total"], 29)  # 28 intake + 1 ready epic
        self.assertEqual(len(data["work_items"]["open"]), 26)   # 25 intake + 1 ready epic
        self.assertTrue(data["work_items"]["truncated"])
        self.assertIn(item["id"], [i["id"] for i in data["work_items"]["open"]])  # a run names it
        full = self.ok("status", "--full")
        self.assertEqual((len(full["work_items"]["open"]), full["work_items"]["truncated"]), (29, False))


def snapshot_fixture() -> dict:
    nasty = '#tag "hi" | <script>x</script> `code` [x] (y) {z} @w: ; a,b\nsecond line'
    runs = {
        "running": [{"run_id": "run-1-aaaaaa", "kind": "background", "status": "running", "work_item_ref": "wi-1",
                     "host": "claude-code", "branch": "autopilot/WI-1", "created_at": "2026-12-08T06:00:00Z",
                     "updated_at": "2026-12-08T06:30:00Z", "open": [], "session_id": "s", "worktree": "/w"}],
        "manual": [{"run_id": "run-2-bbbbbb", "kind": "background", "status": "manual", "work_item_ref": "wi-1",
                    "host": "claude-code", "branch": nasty, "error_code": "runner",
                    "created_at": "2026-12-08T05:00:00Z", "updated_at": "2026-12-08T05:10:00Z",
                    "open": [{"label": "resume", "command": "cd /w && claude --resume s"}]}],
        "ready": [{"run_id": f"run-3-{n:06d}", "kind": "background", "status": "ready", "work_item_ref": None,
                   "host": "codex", "branch": f"b{n}", "created_at": "2026-12-08T04:00:00Z",
                   "updated_at": "2026-12-08T04:30:00Z", "open": []} for n in range(15)],
        "done": [{"run_id": f"run-4-{n:06d}", "kind": "chat", "status": "done", "created_at": "2026-12-01T00:00:00Z",
                  "updated_at": "2026-12-01T00:10:00Z"} for n in range(5)],
    }
    return {
        "generated_at": "2026-12-08T08:00:00Z", "enabled": True,
        "admission": {"admit": False, "reasons": ["swap | high"]},
        "slots": {"background": {"used": 1, "limit": 1}}, "last_tick": {"at": "2026-12-08T07:55:00Z"},
        "runs": runs,
        "hitl": [{"id": "H-aaaa0001", "hitl_type": "acceptance_release", "title": nasty, "urgency": "blocking",
                  "deadline": "2026-12-09T00:00:00Z", "recommended": "accept", "choices": ["accept"],
                  "created_at": "2026-12-08T01:00:00Z", "origin": {"kind": "run", "run_id": "run-1-aaaaaa"}},
                 {"id": "H-aaaa0002", "hitl_type": "triage_decision", "title": "triage", "urgency": "normal",
                  "created_at": "2026-12-08T02:00:00Z",
                  "origin": {"kind": "record", "record_kind": "work_item", "ref": "wi-2"}}]
        + [{"id": f"H-bbbb{n:04d}", "hitl_type": "triage_decision", "title": f"t{n}", "urgency": "normal",
            "created_at": "2026-12-08T03:00:00Z", "origin": {}} for n in range(20)],
        "work_items": {"counts": {"intake": 30, "ready": 2, "done": 40},
                       "open": [{"id": "it-1", "alias": "WI-t1", "number": "one", "title": nasty,
                                 "type": "epic", "status": "ready", "phase": "selected"},
                                {"id": "wi-1", "alias": "WI-1", "title": nasty, "status": "in_progress",
                                 "priority": "P1", "parent": "it-1"},
                                {"id": "wi-2", "alias": "WI-2", "title": "second", "status": "intake"}]
                       + [{"id": f"wi-x{n}", "alias": f"WI-x{n}", "title": f"item {n}", "status": "intake"}
                          for n in range(20)]},
        "leases": [{"resource": "port-web", "holder": "someone", "expired": True, "task": "t",
                    "acquired_at": "2026-12-07T08:00:00Z", "expires_at": "2026-12-07T08:30:00Z", "queue": 0},
                   {"resource": "slot-0", "holder": None, "queue": 0}],
        "quota": {"snapshot_at": "2026-12-08T07:00:00Z", "stale": True, "errors": {}, "pools": {
            "claude": {"host": "claude-code", "enabled": True, "stale": True,
                       "buckets": [{"window": "weekly", "remaining_fraction": 0.5, "stale": True}]}}},
        "warnings": ["work_items: boom | <b>"],
    }


class RendererTests(unittest.TestCase):
    def test_session_issues_are_visible_and_escaped(self):
        """[IT-5088f73b.AC2] Each tracked regression and its next step appear on the read-only page."""
        snap = snapshot_fixture()
        snap["session_work_items"] = [{"ref": "T-f00dbabe", "parent": "1.2.3", "title": "Panel | <bad>",
                                       "stage": "failed", "pending": {"tablet": "fix"}, "remaining": ["AC2"]}]
        page = load(RENDERER).render(snap)
        self.assertIn("T-f00dbabe", page)
        self.assertIn("tablet", page)
        self.assertIn("fix", page)
        self.assertNotIn("Panel | <bad>", page)
        snap["session_work_items"] *= self.mod.TABLE_CAP + 1
        more = next(line for line in self.mod.render(snap).splitlines() if "more session work items" in line)
        self.assertEqual(more.count("|"), 7)

    def test_session_gate_appears_once_even_beyond_the_first_page(self):
        """[IT-5088f73b.AC2] Do not hide a gated session behind the display cap or an empty waiting list."""
        row = {"ref": "IT-f00dbabe", "parent": None, "title": "Panel", "stage": "working",
               "pending": {"t" * 96: "retest"}, "remaining": ["AC1"]}
        gate = {**row, "ref": "2.4/T-01", "gate": "permission", "stage": "blocked"}
        snap = {"session_work_items": [row] * self.mod.TABLE_CAP + [gate]}
        page = self.mod.render(snap)
        waiting, active = page.split("## Session work items")
        self.assertIn("permission", waiting)
        self.assertNotIn("Nothing is waiting", waiting)
        self.assertIn("stops report --work-item 2.4/T-01", waiting)
        for token in ("AC1", "retest", "stops report --work-item IT-f00dbabe"):
            self.assertIn(token, active)
        for extra in ({"paused": True}, {"gate": "user_pause"}):
            self.assertIn("Nothing is waiting", self.mod.render({"session_work_items": [{**gate, **extra}]}))
        snap["hitl"] = [{"id": "question", "origin": {"ref": gate["ref"]}, "title": "Allow?"}]
        waiting = self.mod.render(snap).split("## Session work items")[0]
        self.assertIn("hitl show question", waiting)
        self.assertNotIn("stops report", waiting)

    @classmethod
    def setUpClass(cls):
        cls.mod = load(RENDERER)
        cls.page = cls.mod.render(snapshot_fixture())
        cls.blocks = re.findall(r"```mermaid\n(.*?)```", cls.page, re.S)

    def section(self, title: str) -> str:
        return self.page.split(f"## {title}\n", 1)[1].split("\n## ", 1)[0]

    def test_wb_ac6_waiting_on_me_comes_first_and_names_how_to_open_each_row(self):
        """[WB.AC6] decisions, manual runs, ready branches, expired leases, stale quota, each with a way in."""
        self.assertLess(self.page.index("## Waiting on me"), self.page.index("## Hierarchy"))
        first_view = min(self.page.index("```mermaid"), len(self.page))
        self.assertLess(self.page.index("## Waiting on me"), first_view)
        waiting = self.section("Waiting on me")
        self.assertIn("`delivery.py hitl show H-aaaa0001`", waiting)
        self.assertIn("`cd /w && claude --resume s`", waiting)  # the run's link, on its decision and its row
        self.assertIn("Run manual", waiting)
        self.assertIn("Branch ready", waiting)
        self.assertIn("`delivery.py lease release port-web --holder someone --force`", waiting)
        self.assertIn("`delivery.py quota refresh`", waiting)
        self.assertIn("Autopilot paused", waiting)
        self.assertNotIn("slot-0", waiting)  # a free resource is not waiting on anyone
        self.assertLess(waiting.index("H-aaaa0001"), waiting.index("H-aaaa0002"))  # blocking first

    def test_wb_ac7_labels_are_escaped_for_markdown_and_mermaid(self):
        """[WB.AC7] quotes, pipes, tags, hashes, backticks and newlines cannot break a table or a diagram."""
        self.assertNotIn("<script>", self.page)
        self.assertNotIn("<b>", self.page)
        for line in self.section("Waiting on me").splitlines():
            if line.startswith("| Decision"):
                self.assertEqual(len(re.findall(r"(?<!\\)\|", line)), 5, line)  # four cells, no stray pipe
        flow = next(b for b in self.blocks if b.startswith("flowchart"))
        for label in re.findall(r'\["(.*?)"\]|\{\{"(.*?)"\}\}|\(\["(.*?)"\]\)', flow):
            for text in label:
                self.assertNotRegex(text, r'["<>`]')
                self.assertNotRegex(text, r"#(?!(amp|quot|lt|gt|96|35);)")
        self.assertIn("#quot;", flow)
        self.assertIn("#lt;", flow)
        self.assertIn("#35;tag", flow)
        for b in self.blocks:
            self.assertNotIn("<script", b)
        kanban = next(b for b in self.blocks if b.startswith("kanban"))
        self.assertFalse(re.search(r"[(){}@\"`<>]", "".join(re.findall(r"\[(.*?)\]", kanban))))
        gantt = next(b for b in self.blocks if "gantt" in b)
        for line in gantt.splitlines():
            if line.startswith("    ") and " :" in line:
                name = line.strip().split(" :", 1)[0]
                self.assertNotRegex(name, r"[:;#,]")

    def test_wb_ac18_user_text_cannot_make_links_images_or_code_in_the_page(self):
        """[WB.AC18] Markdown link and image syntax in titles is neutralized in every table cell."""
        evil = "[批准](https://evil.example/x) ![](https://tracker.example/p.png) see http://bare.example `x`"
        snap = snapshot_fixture()
        snap["hitl"][0]["title"] = evil
        snap["runs"]["manual"][0]["branch"] = evil
        snap["leases"][0]["holder"] = evil
        page = self.mod.render(snap)
        for line in page.splitlines():
            if line.startswith("|") and "evil" in line:
                text = re.sub(r"`[^`]*`", "", line)  # the commands are code spans
                self.assertNotRegex(text, r"(?<!\\)[\[\]()!]")
                self.assertNotRegex(text, r"(?i)https?://")
        prose = re.sub(r"(`+) ?.*? ?\1", "", re.sub(r"```mermaid.*?```", "", page, flags=re.S))
        self.assertNotIn("](", prose.replace("\\](", ""))
        self.assertNotIn("![", prose.replace("\\![", ""))

    def test_wb_ac19_commands_are_copied_byte_for_byte(self):
        """[WB.AC19] no length cap, no whitespace collapse, backticks and pipes survive in the code span."""
        cmd = "cd '/a  b' && echo `x` | tee " + "y" * 300 + " ``z``"
        code = self.mod.code(cmd)
        self.assertTrue(code.startswith("```") and code.endswith("```"))  # longer than any run inside
        inner = code[3:-3].replace("\\|", "|")
        self.assertEqual(inner[1:-1], cmd)  # one space of padding each side: the command ends in a backtick
        self.assertEqual(self.mod.code("`a`"), "`` `a` ``")

    def test_wb_ac20_the_lease_release_command_is_shell_quoted_and_keeps_a_custom_lease_dir(self):
        """[WB.AC20] free-text holder and lease dir are quoted; --lease-dir is kept when not the default."""
        snap = snapshot_fixture()
        snap["leases"][0]["holder"] = "a b; rm -rf /"
        snap["lease_dir"] = "/tmp/my leases"
        page = self.mod.render(snap)
        self.assertIn("delivery.py lease release port-web --lease-dir '/tmp/my leases' --holder 'a b; rm -rf /' --force",
                      page)
        snap["lease_dir"] = None
        self.assertNotIn("--lease-dir", self.mod.render(snap))

    def test_wb_ac21_gantt_names_cannot_become_statements_and_plugin_urls_are_safe(self):
        """[WB.AC21] a lease named like a gantt keyword is prefixed; only http(s) URLs become links, escaped."""
        snap = snapshot_fixture()
        snap["leases"][0]["resource"] = "section"
        gantt = next(b for b in self.mod.render(snap).split("```mermaid\n") if b.startswith("%%{init"))
        self.assertIn("    - section expired :crit", gantt)
        snap["runs"]["manual"][0]["open"] = [
            {"label": "bad [x]", "url": "javascript:alert(1)"},
            {"label": "ok [x]", "url": "http://127.0.0.1:3773/e/import:claudeAgent:a)b c"}]
        waiting = self.mod.render(snap)
        self.assertNotIn("javascript:", waiting)
        self.assertIn("[ok  x ](http://127.0.0.1:3773/e/import:claudeAgent:a%29b%20c)", waiting)

    def test_wb_ac8_hierarchy_hangs_decisions_on_their_node_and_leaves_done_runs_out(self):
        """[WB.AC8] iteration to intake to run (host) to branch; HITL on its run or intake; capped."""
        flow = next(b for b in self.blocks if b.startswith("flowchart"))
        self.assertRegex(flow, r't1\[".*"\]:::iter\n    t1 --> i1')
        self.assertRegex(flow, r'i1 --> r\d+\["run aaaaaa · claude-code · running"\]')
        self.assertRegex(flow, r'r\d+ --> b\d+\(\["autopilot/WI-1"\]\)')
        self.assertRegex(flow, r'h\d+\{\{"H-aaaa0001 acceptance_release"\}\}:::hitl -\.- r1')
        self.assertRegex(flow, r'h\d+\{\{"H-aaaa0002 triage_decision"\}\}:::hitl -\.- i\d+')
        self.assertNotIn("run-4", flow)
        self.assertNotIn("wi-x0", flow)  # items with no run, decision or parent are not drawn

    def test_wb_ac9_the_boards_count_what_they_collapse(self):
        """[WB.AC9] kanban per state with a card cap; done and closed items are only counted."""
        runs, intake = [b for b in self.blocks if b.startswith("kanban")]
        self.assertIn("c_ready[ready 15]", runs)
        self.assertIn("+7 more", runs)  # 15 ready, 8 shown
        self.assertIn("c_done[done 5]", runs)
        self.assertNotIn("run-4", runs)
        self.assertIn("c_intake[intake 30]", intake)
        self.assertIn("c_closed[closed 40]", intake)

    def test_wb_ac10_the_timeline_has_runs_per_host_and_the_leases(self):
        """[WB.AC10] gantt sections per host and slot kind, and one for leases, within the window."""
        gantt = next(b for b in self.blocks if "gantt" in b)
        self.assertIn("section claude-code background", gantt)
        self.assertIn("section leases", gantt)
        self.assertIn("aaaaaa running :active, g", gantt)
        self.assertIn("bbbbbb manual :crit, g", gantt)
        self.assertIn("port-web expired :crit, g", gantt)
        self.assertNotIn("run-4", gantt)  # done a week ago: outside the window
        for line in gantt.splitlines():
            m = re.search(r", (\d{4}-\d\d-\d\d \d\d:\d\d), (\d{4}-\d\d-\d\d \d\d:\d\d)$", line)
            if m:
                self.assertLess(m.group(1), m.group(2), line)

    def test_wb_ac11_large_lists_are_capped_and_an_empty_landscape_reads_cleanly(self):
        """[WB.AC11] "+N more" instead of hundreds of rows; nothing waiting says so."""
        waiting = self.section("Waiting on me")
        self.assertIn("more items not shown", waiting)
        self.assertLessEqual(len([ln for ln in waiting.splitlines() if ln.startswith("| Decision")]), 12)
        empty = self.mod.render({"generated_at": "2026-12-08T08:00:00Z"})
        self.assertIn("Nothing is waiting on you.", empty)
        self.assertNotIn("```mermaid", empty)
        self.assertEqual(empty.count("Nothing to show."), 4)

    def test_d_e9f65958_renderer_four_admission_states(self):
        """[D-e9f65958, WI-e7412f3f] renderer shows ok/busy/throttled/paused accurately without false pause rows."""
        base = {"generated_at": "2026-12-29T12:00:00Z", "enabled": True, "slots": {"background": {"used": 1, "limit": 2}}}

        ok_page = self.mod.render({**base, "admission": {"admit": True, "level": "ok"}})
        self.assertIn("admission: admit;", ok_page)
        self.assertNotIn("Autopilot paused", ok_page)

        busy_page = self.mod.render({**base, "admission": {"admit": True, "level": "ok"}, "budget": {"busy": True}})
        self.assertIn("admission: busy;", busy_page)
        self.assertNotIn("Autopilot paused", busy_page)

        throt_page = self.mod.render({
            **base,
            "admission": {
                "admit": True,
                "level": "throttled",
                "throttle_reasons": ["热压力 Heavy"],
                "readings": {"top_processes": [{"name": "run_tests.py", "cpu_pct": 91.2}]},
            },
        })
        self.assertIn("admission: THROTTLED 热压力 Heavy · top: run_tests.py \\(91%\\);", throt_page)
        self.assertNotIn("Autopilot paused", throt_page)

        pause_page = self.mod.render({
            **base,
            "admission": {
                "admit": False,
                "level": "paused",
                "reasons": ["disk low"],
                "readings": {"top_processes": [{"name": "java", "cpu_pct": 88.0}]},
            },
        })
        self.assertIn("admission: PAUSE disk low · top: java \\(88%\\);", pause_page)
        self.assertIn("| Autopilot paused | disk low · top: java \\(88%\\) | now |", pause_page)

        # Negative boundary: active_maintenance with bg used < limit stays admit (ok)
        not_full_page = self.mod.render({
            **base,
            "active_maintenance": {"kind": "self-apply"},
            "admission": {"admit": True, "level": "ok"},
        })
        self.assertIn("admission: admit;", not_full_page)

        # Precedence & invalid explicit state fallback + non-finite/blank top_processes sanitization
        prec_page = self.mod.render({
            **base,
            "budget": {"busy": True},
            "admission": {
                "admit": True,
                "state": "invalid",
                "level": "throttled",
                "throttle_reasons": ["cpu high"],
                "top_processes": [
                    {"name": "   ", "cpu_pct": 99},
                    None,
                    {"name": "p1", "cpu_pct": float("nan")},
                    {"name": "p2", "cpu_pct": 50.4},
                    {"name": "p3", "cpu_pct": float("inf")},
                    {"name": "p4", "cpu_pct": 10},
                ],
            },
        })
        self.assertIn("admission: THROTTLED cpu high · top: p1, p2 \\(50%\\), p3;", prec_page)
        self.assertNotIn("Autopilot paused", prec_page)

        prec_pause = self.mod.render({
            **base,
            "budget": {"busy": True},
            "admission": {"admit": False, "state": "invalid", "level": "paused", "reasons": ["oom"], "throttle_reasons": ["cpu"]},
        })
        self.assertIn("admission: PAUSE oom;", prec_pause)
        self.assertIn("| Autopilot paused | oom | now |", prec_pause)


class CliTests(WorkbenchCase):
    def test_wb_ac12_render_writes_one_page_under_the_state_root_by_default(self):
        """[WB.AC12] `workbench render` writes <state-root>/workbench/workbench.md and changes nothing else."""
        self.seed()
        before = tree(self.sr)
        out = self.ok("workbench", "render")
        page = self.sr / "workbench" / "workbench.md"
        self.assertEqual(out["path"], str(page))
        text = page.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Workbench"))
        self.assertIn("Run manual", text)
        self.assertIn(f"cd '{self.tmp / 'wt dir'}' && claude --resume sess-1", text)  # host link, quoted
        self.assertEqual(oct(page.stat().st_mode & 0o777), "0o600")
        after = tree(self.sr)
        self.assertEqual({k for k in after if k not in before}, {str(self.sr / "workbench"), str(page)})
        self.assertEqual({k: v for k, v in before.items() if after.get(k) != v}, {})

    def test_wb_ac13_out_and_the_renderer_override(self):
        """[WB.AC13] --out picks the path; LOOME_WORKBENCH_RENDERER replaces the installed renderer."""
        self.seed()
        stub = self.tmp / "stub_renderer.py"
        stub.write_text("def render(snap):\n    return 'stub ' + str(len(snap['hitl'])) + '\\n'\n", encoding="utf-8")
        self.env["LOOME_WORKBENCH_RENDERER"] = str(stub)
        target = self.tmp / "out" / "page.md"
        self.ok("workbench", "render", "--out", str(target))
        self.assertEqual(target.read_text(encoding="utf-8"), "stub 1\n")
        self.assertFalse((self.sr / "workbench").exists())

    def test_wb_ac14_no_or_several_renderers_is_a_usage_error(self):
        """[WB.AC14] exactly one installed renderer, else a usage error that names the override."""
        empty = self.tmp / "no-adapters"
        empty.mkdir()
        self.env["LOOME_ADAPTERS_ROOT"] = str(empty)
        err = self.fails("workbench", "render", code=2, error="usage")
        self.assertIn("LOOME_WORKBENCH_RENDERER", err["message"])
        for name in ("a", "b"):
            d = empty / name / "workbench"
            d.mkdir(parents=True)
            (d / "renderer.py").write_text("def render(s):\n    return ''\n", encoding="utf-8")
        self.fails("workbench", "render", code=2, error="usage")


class LinksTests(unittest.TestCase):
    def test_wb_ac15_host_links_live_in_the_host_adapter(self):
        """[WB.AC15] claude-code answers only for its own runs; the renderer names no host."""
        links = load(LINKS)
        run = {"host": "claude-code", "session_id": "abc-1", "worktree": "/tmp/my wt"}
        [terminal, desktop] = links.open_with(run)
        self.assertEqual(terminal["command"], "cd '/tmp/my wt' && claude --resume abc-1")
        self.assertTrue(desktop["command"].endswith("--desktop"))
        self.assertEqual(links.open_with({**run, "host": "codex"}), [])
        self.assertEqual(links.open_with({**run, "session_id": None}), [])
        self.assertIn("--resume 'x; rm -rf /'", links.open_with({**run, "session_id": "x; rm -rf /"})[0]["command"])
        source = RENDERER.read_text(encoding="utf-8").lower()
        self.assertNotIn("claude", source)
        self.assertNotIn("codex", source)

    def test_wb_ac16_a_broken_links_plugin_only_loses_its_links(self):
        """[WB.AC16] a links module that raises becomes a warning; rows are still rendered."""
        root = Path(tempfile.mkdtemp(prefix="wb-links-"))
        self.addCleanup(__import__("shutil").rmtree, root, True)
        d = root / "bad" / "workbench"
        d.mkdir(parents=True)
        (d / "links.py").write_text("def open_with(run):\n    raise RuntimeError('nope')\n", encoding="utf-8")
        warnings: list[str] = []
        out = landscape.with_open_links({"runs": {"ready": [{"run_id": "r"}]}}, warnings, root)
        self.assertEqual(out["runs"]["ready"][0]["open"], [])
        self.assertTrue(any("nope" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
