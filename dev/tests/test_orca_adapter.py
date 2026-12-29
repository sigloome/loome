"""Tests for the expanded Orca adapter (`adapters/orca/`) per D-4904b03c and D-9e917fe7.

Uses stub executable `orca` scripts in temporary directories; never invokes real Orca or touches real HOME.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ORCA_DIR = REPO / "adapters" / "orca"
sys.path.insert(0, str(REPO))

from core.workflow import plugins  # noqa: E402
from install.loome_install import common as install_common  # noqa: E402

WORKBENCH_PLUGIN_DIR = ORCA_DIR / "workbench-plugin"


def _load(rel: str, name: str):
    path = ORCA_DIR / rel
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_stub_orca(tmp: Path) -> tuple[Path, Path]:
    """Create an executable stub `orca` script that logs argv and emits JSON fixtures."""
    log = tmp / "orca-calls.jsonl"
    bin_path = tmp / "orca"
    script = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

log = Path({str(log)!r})
args = sys.argv[1:]
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\\n")

if os.environ.get("STUB_ORCA_FAIL"):
    sys.stderr.write("stub orca error\\n")
    sys.exit(1)

if args[:2] == ["worktree", "list"]:
    print(json.dumps({{
        "worktrees": [
            {{"id": "repo::/tmp/wt-known", "path": "/tmp/wt-known", "branch": "feat/known"}},
            {{"id": "repo::/tmp/wt-manual", "path": "/tmp/wt-manual", "branch": "feat/manual"}},
        ]
    }}))
elif args[:2] == ["worktree", "set"]:
    print(json.dumps({{"updated": True, "argv": args}}))
elif args[:2] == ["reference", "add"]:
    print(json.dumps({{"attached": True, "argv": args}}))
elif args[:2] == ["tab", "create"]:
    print(json.dumps({{"page": "page-42", "url": args[args.index("--url") + 1]}}))
elif args[:2] == ["tab", "list"]:
    print(json.dumps({{"tabs": [{{"page": "page-42", "url": "http://127.0.0.1:7742"}}]}}))
elif args[:2] == ["tab", "close"]:
    print(json.dumps({{"closed": True}}))
elif args[:1] == ["goto"]:
    print(json.dumps({{"ok": True, "page": "page-42", "url": args[args.index("--url") + 1]}}))
elif args[:1] == ["snapshot"]:
    print(json.dumps({{"snapshot": "document 'loome Workbench' [heading 'Needs Me']"}}))
elif args[:1] == ["eval"]:
    expr = args[args.index("--expression") + 1]
    if expr == "document.title":
        print(json.dumps({{"value": "loome Workbench"}}))
    elif expr == "false":
        print(json.dumps({{"value": False}}))
    elif expr == "1":
        print(json.dumps({{"value": 1}}))
    elif expr == "0":
        print(json.dumps({{"value": 0}}))
    else:
        print(json.dumps({{"value": True}}))
else:
    print(json.dumps({{"argv": args}}))
"""
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_path, log


class OrcaPluginManifestTests(unittest.TestCase):
    def test_plugin_manifest_validates_with_loome_plugin_loader(self):
        plugin = plugins.read_manifest(ORCA_DIR, "adapters")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.id, "orca")
        self.assertEqual(plugin.version, "0.1.0")
        self.assertEqual(plugin.reasons, [])

        raw = json.loads((ORCA_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["extensions"]["loome"]["requires_core"], ">=1,<2")
        for cap in ("workbench_links", "diff_review", "worktree_sync", "browser_verify", "cockpit_ui", "workbench_plugin"):
            self.assertIn(cap, raw["capabilities"])
            self.assertTrue((ORCA_DIR / raw["capabilities"][cap]).is_file())


class OrcaWorkbenchPluginTests(unittest.TestCase):
    def test_workbench_plugin_manifest_and_pages_present(self):
        manifest_path = WORKBENCH_PLUGIN_DIR / "orca-plugin.json"
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifestVersion"], 2)
        self.assertEqual(manifest["id"], "orca-loome-workbench")
        self.assertEqual(manifest["execution"], "trusted-worker")
        self.assertTrue((WORKBENCH_PLUGIN_DIR / manifest["main"]).is_file())

        panels = manifest.get("contributes", {}).get("panels", [])
        self.assertTrue(panels)
        for panel in panels:
            self.assertTrue((WORKBENCH_PLUGIN_DIR / panel["entry"]).is_file())

        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        for page in ("overview.html", "decide.html", "work-items.html", "swarm.html", "graph.html"):
            page_path = wb_dir / page
            self.assertTrue(page_path.is_file(), f"missing {page}")
            self.assertIn("wb-bridge.js", page_path.read_text(encoding="utf-8"))
        for asset in ("index.html", "wb-bridge.js", "linear.css", "nav.js", "questions.js", "vendor/cytoscape.min.js"):
            self.assertTrue((wb_dir / asset).is_file(), f"missing {asset}")

    def test_workbench_plugin_has_no_hardcoded_user_paths(self):
        for path in sorted(ORCA_DIR.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(ORCA_DIR)
            if ".orca" in rel.parts or "node_modules" in rel.parts or "__pycache__" in rel.parts:
                continue
            if path.suffix in {".min.js"} or "vendor" in rel.parts:
                continue
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/Users/", text, f"hardcoded /Users/ path in {rel}")

    def test_install_excludes_orca_and_node_modules(self):
        self.assertIn(".orca", install_common.EXCLUDED_NAMES)
        self.assertIn("node_modules", install_common.EXCLUDED_NAMES)
        self.assertTrue(install_common.is_excluded(Path("adapters/orca/workbench-plugin/.orca/types/tsconfig.json")))
        self.assertTrue(install_common.is_excluded(Path("adapters/orca/workbench-plugin/node_modules/pkg/index.js")))

    def test_overview_html_five_stage_funnel_label_filter_and_legacy_fallback(self):
        """[IT-0195d245] Verify 5-stage funnel, KPI consistency, label filter, and fallbacks."""
        html = (WORKBENCH_PLUGIN_DIR / "src" / "wb" / "overview.html").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", html)
        for token in (
            "repeat(5, minmax(0, 1fr))",
            "1. 待分拣",
            "2. 已接受/待开工",
            "3. AI 执行中",
            "4. 待验收/待收尾",
            "5. 已完成",
            "label-filter-bar",
            "待首次验收",
            "已接受待合码",
            "已卡住",
            "AI 排队",
            "手动开工",
        ):
            self.assertIn(token, html, f"missing {token} in overview.html")
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        # Extract inline script and exercise rendering in a minimal DOM harness.
        script = html.split("<script>\n", 1)[1].rsplit("</script>", 1)[0]
        driver = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
class FakeEl {
  constructor(tag, ns) {
    this.tagName = tag;
    this.ns = ns || null;
    this.className = '';
    this.textContent = '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.attrs = {};
    this.href = '';
    this.type = '';
    this.title = '';
    this.onclick = null;
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener() {}
  get all() {
    const out = [this];
    for (const c of this.children) if (c && c.all) out.push(...c.all);
    return out;
  }
  get text() {
    let s = this.textContent || '';
    for (const c of this.children) if (c && typeof c === 'object') s += c.text;
    return s;
  }
  byTestId(id) { return this.all.find(e => e.dataset && e.dataset.testid === id); }
  byAttr(k, v) { return this.all.filter(e => e.attrs && e.attrs[k] === v); }
}
const root = new FakeEl('main');
const nav = new FakeEl('nav');
let watcher = null;
const ctx = {
  location: { search: '?p=1' },
  document: {
    title: '',
    getElementById(id) { return id === 'ov-root' ? root : (id === 'nav' ? nav : null); },
    createElement(tag) { return new FakeEl(tag); },
    createElementNS(ns, tag) { return new FakeEl(tag, ns); },
  },
  WBData: { watch(fn) { watcher = fn; } },
  Math, Number, Array, Object, Set, Map, String, JSON, URLSearchParams,
};
vm.runInNewContext(process.env.OV_SCRIPT, ctx);
assert.equal(typeof watcher, 'function');

// 1. Unified 5-stage payload
watcher({ overview: {
  captured_at: '2026-12-23 17:00',
  buckets: { todo: 3, executing: 0, review: 3, done: 1, future: 1, excluded: 0, work_total: 8, all_total: 10, telemetry_total: 2, telemetry_new: 1, telemetry_archived: 1 },
  funnel: { triage: 1, accepted: 2, executing: 0, review: 3, done: 1, future: 1, excluded: 0 },
  accepted_split: { queued: 1, manual: 1 },
  review_split: { pending_h4: 1, accepted_unmerged: 1, stalled: 1 },
  labels: [{ name: 'loome', count: 3 }, { name: 'app', count: 2 }],
  runs: { ready: 2, waiting: 1 },
  iterations: { total: 4, in_progress: 2, done: 1 },
  repos: [],
  items: [
    { ref: 'IN-1', pri: 'P1', title: 'Triage <b>xss</b>', stage: 'triage', labels: ['loome'], kind: 'bug' },
    { ref: 'IN-2', pri: 'P2', title: 'Auto queued', stage: 'accepted', auto: true, labels: ['loome', 'ui', 'extra'] },
    { ref: 'IN-3', pri: 'P2', title: 'Manual item', stage: 'accepted', auto: false, repo: 'app' },
    { ref: 'IN-4', pri: 'P1', title: 'Pending H4', stage: 'review', sub_status: 'pending_h4', labels: ['loome'] },
    { ref: 'IN-5', pri: 'P2', title: 'Accepted unmerged', stage: 'review', sub_status: 'accepted_unmerged', labels: ['app'] },
    { ref: 'IN-6', pri: 'P3', title: 'Stalled item', stage: 'review', sub_status: 'stalled', repo: 'loome' },
    { ref: 'IN-7', pri: 'P2', title: 'Done item', stage: 'done', labels: ['app'] },
  ],
  series_14d: { days: ['2026-12-23'], commits: [5], deliveries: [1], done_in: [1], done_it: [0], done_run: [0] },
}});
const stages = root.all.filter(e => e.className && e.className.includes('funnel-stage'));
assert.equal(stages.length, 5);
const kpiDoing = root.all.find(e => e.dataset && e.dataset.kpi === 'doing');
assert.ok(kpiDoing.text.includes('AI 执行中0'));
assert.ok(kpiDoing.text.includes('待验收/待收尾 3 · ready 分支 2'));
// Clicking KPI doing when executing === 0 && review > 0 selects review!
kpiDoing.onclick();
let preview = root.byTestId('funnel-preview');
assert.ok(preview.text.includes('待首次验收'));
assert.ok(preview.text.includes('已接受待合码'));
assert.ok(preview.text.includes('已卡住'));

// Clicking accepted stage shows AI 排队 vs 手动开工 and caps labels at 2 per row
root.all.find(e => e.dataset && e.dataset.stage === 'accepted').onclick();
preview = root.byTestId('funnel-preview');
assert.ok(preview.text.includes('AI 排队'));
assert.ok(preview.text.includes('手动开工'));
assert.ok(!preview.text.includes('extra'));

// Label filter dynamically recomputes funnel counts & preview while keeping top KPI strip global
const appChip = root.byTestId('label-filter-bar').children.find(e => e.dataset && e.dataset.label === 'app');
appChip.onclick();
assert.ok(root.byTestId('funnel-summary').text.includes('标签 app 3'));
assert.ok(root.byTestId('funnel-summary').text.includes('仅筛选漏斗与明细'));
const revStage = root.all.find(e => e.dataset && e.dataset.stage === 'review');
assert.ok(revStage.text.includes('待验收 0 · 待合码 1 · 卡住 0'));
const accStage = root.all.find(e => e.dataset && e.dataset.stage === 'accepted');
assert.ok(accStage.text.includes('AI 排队 0 · 手动 1'));
const kpiTodoFiltered = root.all.find(e => e.dataset && e.dataset.kpi === 'todo');
assert.ok(kpiTodoFiltered.text.includes('应该要做3'));
assert.ok(kpiTodoFiltered.text.includes('待分拣 1 · 待开工 2'));
const kpiDoingFiltered = root.all.find(e => e.dataset && e.dataset.kpi === 'doing');
assert.ok(kpiDoingFiltered.text.includes('AI 执行中0'));
assert.ok(kpiDoingFiltered.text.includes('待验收/待收尾 3 · ready 分支 2'));

// Toggle telemetry while label filter is active: global KPI todo stays consistent (3+1=4, triage 1+1=2 + accepted 2)
root.byTestId('tel-toggle').onclick();
const kpiTodoTel = root.all.find(e => e.dataset && e.dataset.kpi === 'todo');
assert.ok(kpiTodoTel.text.includes('应该要做4'));
assert.ok(kpiTodoTel.text.includes('待分拣 2 · 待开工 2'));

// Explicit item.labels must NOT leak title-inferred item.repo
watcher({ overview: {
  captured_at: '2026-12-23 17:05',
  buckets: { todo: 1, executing: 0, review: 0, done: 0, future: 0, excluded: 0, work_total: 3, all_total: 3 },
  funnel: { triage: 1, accepted: 0, executing: 0, review: 0, done: 2, future: 0, excluded: 0 },
  repos: [],
  items: [
    { ref: 'IN-L1', pri: 'P2', title: 'Explicit app 1', stage: 'done', labels: ['app'], repo: 'loome' },
    { ref: 'IN-L2', pri: 'P2', title: 'Explicit app 2', stage: 'done', labels: ['app'], repo: 'other' },
    { ref: 'IN-L3', pri: 'P2', title: 'Explicit loome with app repo', stage: 'triage', labels: ['loome'], repo: 'app' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
const barExplicit = root.byTestId('label-filter-bar');
const appChipExp = barExplicit.children.find(e => e.dataset && e.dataset.label === 'app');
assert.ok(appChipExp.text.includes('app · 2'));
// state.label is still 'app' from above, so clicking once toggles it off; clicking again selects it
assert.ok(root.byTestId('funnel-summary').text.includes('标签 app 2'));
appChipExp.onclick();
assert.ok(!root.byTestId('funnel-summary').text.includes('标签 app'));
root.byTestId('label-filter-bar').children.find(e => e.dataset && e.dataset.label === 'app').onclick();
assert.ok(root.byTestId('funnel-summary').text.includes('标签 app 2'));

// 2. Legacy snapshot fallback (only `doing`, no `executing`/`review`/`labels`, partial `items` array)
watcher({ overview: {
  captured_at: '2026-12-20 12:00',
  buckets: { todo: 1, doing: 2, done: 1, future: 0, excluded: 0, work_total: 4, all_total: 4 },
  funnel: { triage: 1, accepted: 0, doing: 2, done: 1, future: 0, excluded: 0 },
  repos: [],
  items: [
    { ref: 'IN-L1', pri: 'P2', title: 'Legacy doing', stage: 'doing', repo: 'legacy-repo' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
assert.equal(root.all.filter(e => e.className && e.className.includes('funnel-stage')).length, 5);
const legacyExecStage = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(legacyExecStage.text.includes('3. AI 执行中'));
assert.ok(legacyExecStage.text.includes('2'));

// 3. Fallback to buckets.executing / buckets.review when funnel lacks those keys
watcher({ overview: {
  captured_at: '2026-12-23 18:00',
  buckets: { todo: 1, executing: 4, review: 5, done: 1, future: 2, excluded: 0, work_total: 13, all_total: 13 },
  funnel: { triage: 1, accepted: 0, done: 1, future: 2, excluded: 0 },
  runs: { ready: 3, waiting: 1 },
  repos: [],
  items: [],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
const bktKpiDoing = root.all.find(e => e.dataset && e.dataset.kpi === 'doing');
assert.ok(bktKpiDoing.text.includes('AI 执行中4'));
assert.ok(bktKpiDoing.text.includes('待验收/待收尾 5 · ready 分支 3'));
const bktExecStage = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(bktExecStage.text.includes('4'));
const bktRevStage = root.all.find(e => e.dataset && e.dataset.stage === 'review');
assert.ok(bktRevStage.text.includes('5'));
const bktFutureKpi = root.all.find(e => e.dataset && e.dataset.kpi === 'future');
assert.ok(bktFutureKpi.text.includes('未来/挂起2'));

// 4. WI-ab464b48: Legacy snapshot (only `doing`) WITH `runs` showing running=0, waiting=0, queued=1, ready=29
watcher({ overview: {
  captured_at: '2026-12-25 03:00',
  buckets: { todo: 10, doing: 190, done: 20, future: 5, excluded: 0, work_total: 225, all_total: 225 },
  funnel: { triage: 4, accepted: 6, doing: 190, done: 20, future: 5, excluded: 0 },
  runs: { running: 0, waiting: 0, queued: 1, ready: 29 },
  repos: [],
  items: [
    { ref: 'WI-ORPHAN', pri: 'P2', title: 'Orphan in_progress item', stage: 'doing', repo: 'loome' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
const legRunKpi = root.all.find(e => e.dataset && e.dataset.kpi === 'doing');
assert.ok(legRunKpi.text.includes('AI 执行中0'));
assert.ok(legRunKpi.text.includes('待验收/待收尾 190 · ready 分支 29'));
assert.ok(legRunKpi.text.includes('旧快照未拆段'));
assert.ok(legRunKpi.text.includes('1 queued'));
const legRunExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(legRunExec.text.includes('在跑 0 · 排队 1 · 等额度 0'));
const legRunRev = root.all.find(e => e.dataset && e.dataset.stage === 'review');
assert.ok(legRunRev.text.includes('190'));
assert.ok(legRunRev.text.includes('旧快照未拆段'));
legRunKpi.onclick();
assert.ok(root.byTestId('funnel-preview').text.includes('WI-ORPHAN'));

// 5. WI-ab464b48: Split-stage snapshot with review_split.no_run and per-project isolation
watcher({ overview: {
  captured_at: '2026-12-25 03:05',
  buckets: { todo: 0, executing: 1, review: 4, done: 1, future: 0, excluded: 0, work_total: 6, all_total: 6 },
  funnel: { triage: 0, accepted: 0, executing: 1, review: 4, done: 1, future: 0, excluded: 0 },
  review_split: { pending_h4: 1, accepted_unmerged: 1, stalled: 1, no_run: 1 },
  runs: { running: 1, waiting: 0, queued: 2, ready: 1 },
  projects: [{ project: 'projA' }, { project: 'projB' }],
  repos: [],
  items: [
    { ref: 'WI-RUN1', pri: 'P1', project: 'projA', title: 'Active run', stage: 'executing', sub_status: 'running' },
    { ref: 'WI-NORUN', pri: 'P2', project: 'projA', title: 'Stale no run', stage: 'review', sub_status: 'no_run' },
    { ref: 'WI-H4', pri: 'P2', project: 'projB', title: 'H4 item', stage: 'review', sub_status: 'pending_h4' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
const nrRevStage = root.all.find(e => e.dataset && e.dataset.stage === 'review');
assert.ok(nrRevStage.text.includes('存量无 Run 1'));
nrRevStage.onclick();
assert.ok(root.byTestId('funnel-preview').text.includes('存量无 Run'));
// Switch project filter to projA: must NOT leak global review_split (pending_h4: 1) or global runs into projA execDesc
const projABtn = root.byTestId('project-filter').children.find(e => e.dataset && e.dataset.project === 'projA');
projABtn.onclick();
const projARev = root.all.find(e => e.dataset && e.dataset.stage === 'review');
assert.ok(projARev.text.includes('待验收 0 · 待合码 0 · 卡住 0 · 存量无 Run 1'));
const projAExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(!projAExec.text.includes('在跑 1 · 排队 2'), 'project filter without projEntry.runs must not leak global runs');
assert.ok(projAExec.text.includes('真正在跑 / 等额度'));

// Partial runs shape (running omitted) must not fabricate '在跑 0' or trigger fallbackDoingToReview
root.byTestId('project-filter').children.find(e => e.dataset && e.dataset.project === 'all').onclick();
watcher({ overview: {
  captured_at: '2026-12-25 03:10',
  buckets: { todo: 0, doing: 4, done: 0, future: 0, excluded: 0, work_total: 4, all_total: 4 },
  funnel: { triage: 0, accepted: 0, doing: 4, done: 0, future: 0, excluded: 0 },
  runs: { ready: 3, waiting: 1 },
  repos: [],
  items: [
    { ref: 'WI-PARTIAL', pri: 'P2', project: 'projA', title: 'Partial runs item', stage: 'doing' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
const partialExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(partialExec.text.includes('4'));
assert.ok(!partialExec.text.includes('在跑 0'));
assert.ok(partialExec.text.includes('真正在跑 / 等额度'));

// Label filter with full global runs must not leak global runs into execDesc
watcher({ overview: {
  captured_at: '2026-12-25 03:11',
  buckets: { todo: 0, executing: 2, review: 0, done: 0, future: 0, excluded: 0, work_total: 2, all_total: 2 },
  funnel: { triage: 0, accepted: 0, executing: 2, review: 0, done: 0, future: 0, excluded: 0 },
  runs: { running: 2, waiting: 0, queued: 1, ready: 0 },
  repos: [],
  items: [
    { ref: 'WI-L1', pri: 'P2', title: 'L1', stage: 'executing', labels: ['loome'] },
    { ref: 'WI-L2', pri: 'P2', title: 'L2', stage: 'executing', labels: ['app'] },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
root.byTestId('label-filter-bar').children.find(e => e.dataset && e.dataset.label === 'app').onclick();
const labelExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(!labelExec.text.includes('在跑 2'));
assert.ok(labelExec.text.includes('真正在跑 / 等额度'));
root.byTestId('label-filter-bar').children.find(e => e.dataset && e.dataset.label === '').onclick();

// Legacy project-filtered snapshot with global runActiveCnt > 0 and no projEntry.runs must not misattribute global runs
watcher({ overview: {
  captured_at: '2026-12-25 03:12',
  buckets: { todo: 0, doing: 3, done: 0, future: 0, excluded: 0, work_total: 3, all_total: 3 },
  funnel: { triage: 0, accepted: 0, doing: 3, done: 0, future: 0, excluded: 0 },
  runs: { running: 1, waiting: 0, queued: 2, ready: 1 },
  projects: [
    { project: 'projA', buckets: { todo: 0, doing: 2, done: 0, future: 0, excluded: 0, work_total: 2, all_total: 2 }, funnel: { triage: 0, accepted: 0, doing: 2, done: 0, future: 0, excluded: 0 } },
    { project: 'projB', buckets: { todo: 0, doing: 1, done: 0, future: 0, excluded: 0, work_total: 1, all_total: 1 }, funnel: { triage: 0, accepted: 0, doing: 1, done: 0, future: 0, excluded: 0 } },
  ],
  repos: [],
  items: [
    { ref: 'WI-PA1', pri: 'P2', project: 'projA', title: 'A1', stage: 'doing' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
root.byTestId('project-filter').children.find(e => e.dataset && e.dataset.project === 'projA').onclick();
const legProjAExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.ok(legProjAExec.text.includes('2'));
assert.ok(!legProjAExec.text.includes('在跑 1'));

const stageNum = (id) => root.all.find(e => e.dataset && e.dataset.stage === id).all.find(e => e.className === 'funnel-num').text;

// 6. Partial runs with waiting omitted must also disable hasRunCounts and fallbackDoingToReview; normStage still routes sub_status='no_run' when effectiveSplitStages is false
root.byTestId('project-filter').children.find(e => e.dataset && e.dataset.project === 'all').onclick();
watcher({ overview: {
  captured_at: '2026-12-25 03:14',
  buckets: { todo: 0, doing: 4, done: 0, future: 0, excluded: 0, work_total: 4, all_total: 4 },
  funnel: { triage: 0, accepted: 0, doing: 4, done: 0, future: 0, excluded: 0 },
  runs: { running: 0, ready: 3 },
  repos: [],
  items: [
    { ref: 'WI-NO-WAIT', pri: 'P2', title: 'No waiting key', stage: 'doing' },
    { ref: 'WI-NORUN-UNSPLIT', pri: 'P2', title: 'Unsplit doing no_run', stage: 'doing', sub_status: 'no_run' },
  ],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
const noWaitExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.equal(stageNum('executing'), '4');
assert.equal(stageNum('review'), '0');
assert.ok(!noWaitExec.text.includes('在跑 0'));
assert.ok(noWaitExec.text.includes('真正在跑 / 等额度'));
root.all.find(e => e.dataset && e.dataset.stage === 'review').onclick();
assert.ok(root.byTestId('funnel-preview').text.includes('WI-NORUN-UNSPLIT'));

// 7. Partial legacy split (0 < runActiveCnt < legacyDoingCnt) and saturated legacy (legacyDoingCnt <= runActiveCnt)
watcher({ overview: {
  captured_at: '2026-12-25 03:15',
  buckets: { todo: 0, doing: 10, done: 0, future: 0, excluded: 0, work_total: 10, all_total: 10 },
  funnel: { triage: 0, accepted: 0, doing: 10, done: 0, future: 0, excluded: 0 },
  runs: { running: 2, waiting: 1, queued: 0, ready: 0 },
  repos: [],
  items: [{ ref: 'WI-NORUN-DOING', pri: 'P2', title: 'Legacy doing no_run', stage: 'doing', sub_status: 'no_run' }],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
assert.equal(stageNum('executing'), '3');
assert.equal(stageNum('review'), '7');
const splitRevStage = root.all.find(e => e.dataset && e.dataset.stage === 'review');
splitRevStage.onclick();
assert.ok(root.byTestId('funnel-preview').text.includes('WI-NORUN-DOING'));

watcher({ overview: {
  captured_at: '2026-12-25 03:16',
  buckets: { todo: 0, doing: 2, done: 0, future: 0, excluded: 0, work_total: 2, all_total: 2 },
  funnel: { triage: 0, accepted: 0, doing: 2, done: 0, future: 0, excluded: 0 },
  runs: { running: 2, waiting: 1, queued: 0, ready: 0 },
  repos: [],
  items: [],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
assert.equal(stageNum('executing'), '2');
assert.equal(stageNum('review'), '0');

// 8. Project-filtered legacy snapshot: projA with projEntry.runs/review_split/accepted_split, projB without projEntry.runs when global runActiveCnt === 0
watcher({ overview: {
  captured_at: '2026-12-25 03:18',
  buckets: { todo: 0, doing: 7, done: 0, future: 0, excluded: 0, work_total: 7, all_total: 7 },
  funnel: { triage: 0, accepted: 3, doing: 7, done: 0, future: 0, excluded: 0 },
  runs: { running: 0, waiting: 0, queued: 1, ready: 2 },
  projects: [
    {
      project: 'projA',
      buckets: { todo: 0, doing: 5, done: 0, future: 0, excluded: 0, work_total: 5, all_total: 5 },
      funnel: { triage: 0, accepted: 3, doing: 5, done: 0, future: 0, excluded: 0 },
      runs: { running: 1, waiting: 0, queued: 2, ready: 1 },
      accepted_split: { queued: 2, manual: 1 },
      review_split: { pending_h4: 1, accepted_unmerged: 1, stalled: 0, no_run: 2 },
    },
    {
      project: 'projB',
      buckets: { todo: 0, doing: 2, done: 0, future: 0, excluded: 0, work_total: 2, all_total: 2 },
      funnel: { triage: 0, accepted: 0, doing: 2, done: 0, future: 0, excluded: 0 },
    },
  ],
  repos: [],
  items: [],
  series_14d: { days: [], commits: [], deliveries: [] },
}});
root.byTestId('project-filter').children.find(e => e.dataset && e.dataset.project === 'projA').onclick();
const pAExec = root.all.find(e => e.dataset && e.dataset.stage === 'executing');
assert.equal(stageNum('executing'), '1');
assert.ok(pAExec.text.includes('在跑 1 · 排队 2 · 等额度 0'));
assert.equal(stageNum('review'), '4');
assert.ok(root.all.find(e => e.dataset && e.dataset.stage === 'review').text.includes('存量无 Run 2'));
assert.ok(root.all.find(e => e.dataset && e.dataset.stage === 'accepted').text.includes('AI 排队 2 · 手动 1'));

root.byTestId('project-filter').children.find(e => e.dataset && e.dataset.project === 'projB').onclick();
const pBKpiDoing = root.all.find(e => e.dataset && e.dataset.kpi === 'doing');
assert.ok(pBKpiDoing.text.includes('AI 执行中0'));
assert.ok(pBKpiDoing.text.includes('待验收/待收尾 2'));
assert.ok(pBKpiDoing.text.includes('项目 projB（旧快照未拆段）'));
assert.equal(stageNum('review'), '2');
console.log('OK');
"""
        proc = subprocess.run(
            [node, "-e", driver],
            env={**os.environ, "OV_SCRIPT": script},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)

    def test_it_f975455f_workbench_nav_removes_updated_at(self):
        """IT-f975455f: nav.js removes 更新于 freshness indicator, nav.css hides [hidden], and overview.html uses an in-card refresh button."""
        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        nav_js = (wb_dir / "nav.js").read_text(encoding="utf-8")
        nav_css = (wb_dir / "nav.css").read_text(encoding="utf-8")
        overview_html = (wb_dir / "overview.html").read_text(encoding="utf-8")

        self.assertNotIn("更新于", nav_js)
        self.assertNotRegex(nav_js, r"setInterval\s*\(\s*tick\s*,\s*1000\s*\)")
        self.assertIn("upd.hidden = true;", nav_js)
        self.assertIn("updateErrorState", nav_js)

        self.assertRegex(nav_css, r"\.wbnav\s+\.wbn-upd\[hidden\]\s*\{\s*display:\s*none\b")

        self.assertNotIn("点击右上角刷新", overview_html)
        self.assertIn("WBData.changed(false)", overview_html)

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        script = overview_html.split("<script>\n", 1)[1].rsplit("</script>", 1)[0]
        driver = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
class FakeEl {
  constructor(tag, ns) {
    this.tagName = tag;
    this.ns = ns || null;
    this.className = '';
    this.textContent = '';
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.attrs = {};
    this.listeners = {};
    this.href = '';
    this.type = '';
    this.title = '';
    this.disabled = false;
    this.isConnected = true;
    this.onclick = null;
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = [...nodes]; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(type, fn) {
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }
  click() {
    for (const fn of (this.listeners.click || [])) fn({ target: this });
  }
  get all() {
    const out = [this];
    for (const c of this.children) if (c && c.all) out.push(...c.all);
    return out;
  }
  get text() {
    let s = this.textContent || '';
    for (const c of this.children) if (c && typeof c === 'object') s += c.text;
    return s;
  }
}
(async () => {
  const root = new FakeEl('main');
  const nav = new FakeEl('nav');
  let watcher = null;
  const changedCalls = [];
  let nextChanged = () => Promise.resolve();
  const win = {
    WBData: {
      watch(fn) { watcher = fn; },
      changed(arg) {
        changedCalls.push(arg);
        return nextChanged();
      },
    },
  };
  const ctx = {
    window: win,
    WBData: win.WBData,
    location: { search: '?p=1' },
    document: {
      title: '',
      getElementById(id) { return id === 'ov-root' ? root : (id === 'nav' ? nav : null); },
      createElement(tag) { return new FakeEl(tag); },
      createElementNS(ns, tag) { return new FakeEl(tag, ns); },
      createTextNode(t) { const n = new FakeEl('#text'); n.textContent = String(t); return n; },
    },
    Promise, Math, Number, Array, Object, Set, Map, String, JSON,
  };
  vm.runInNewContext(process.env.OV_SCRIPT, ctx);
  assert.equal(typeof watcher, 'function');

  // 1. Empty snapshot {} renders 暂无大盘快照数据 + 立即刷新 button
  watcher({});
  assert.ok(root.text.includes('暂无大盘快照数据'));
  assert.ok(!root.text.includes('点击右上角刷新'));
  let btn = root.all.find(e => e.tagName === 'button');
  assert.ok(btn, 'expected in-card refresh button');
  assert.equal(btn.textContent, '立即刷新');

  // Click while pending: disables button, shows 刷新中…, ignores re-entrant click
  let resolvePending;
  nextChanged = () => new Promise(r => { resolvePending = r; });
  btn.click();
  assert.deepEqual(changedCalls, [false]);
  assert.equal(btn.disabled, true);
  assert.equal(btn.textContent, '刷新中…');
  btn.click();
  assert.deepEqual(changedCalls, [false], 're-entrant click must be ignored while disabled');
  resolvePending();
  await new Promise(r => setImmediate(r));
  assert.equal(btn.disabled, false);
  assert.equal(btn.textContent, '立即刷新');

  // 2. Error snapshot { errors: { overview: '快照生成失败' } } + rejected refresh restores button cleanly
  watcher({ errors: { overview: '快照生成失败' } });
  assert.ok(root.text.includes('快照生成失败'));
  btn = root.all.find(e => e.tagName === 'button');
  assert.ok(btn);
  let rejectPending;
  nextChanged = () => new Promise((_, rej) => { rejectPending = rej; });
  btn.click();
  assert.equal(btn.disabled, true);
  assert.equal(btn.textContent, '刷新中…');
  rejectPending(new Error('network error'));
  await new Promise(r => setImmediate(r));
  assert.equal(btn.disabled, false);
  assert.equal(btn.textContent, '立即刷新');
  console.log('OK');
})();
"""
        proc = subprocess.run(
            [node, "-e", driver],
            env={**os.environ, "OV_SCRIPT": script},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)

    def test_wi_86cbb216_workbench_fetch_chunks_large_payload(self):
        """WI-86cbb216: Verify chunked wb.fetch protocol contract and wb-bridge.js chunk reassembly."""
        protocol_ts = (WORKBENCH_PLUGIN_DIR / "src" / "protocol.ts").read_text(encoding="utf-8")
        worker_ts = (WORKBENCH_PLUGIN_DIR / "src" / "worker.ts").read_text(encoding="utf-8")
        bridge_js = (WORKBENCH_PLUGIN_DIR / "src" / "wb" / "wb-bridge.js").read_text(encoding="utf-8")

        for token in ("chunkId?: string", "chunkCount?: number", "WbFetchChunkRequest", "WbFetchChunkResponse", "'wb.fetch.chunk'"):
            self.assertIn(token, protocol_ts, f"protocol.ts missing {token}")
        for token in ("splitStringByJsonBytes", "getWbFetchChunk", "clearWbFetchChunks", "IPC_SAFE_LIMIT", "wb.fetch.chunk"):
            self.assertIn(token, worker_ts, f"worker.ts missing {token}")
        self.assertIn("'wb.fetch.chunk'", bridge_js)
        self.assertIn("chunkCount > 1024", bridge_js)

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        driver = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
(async () => {
  const chunks = ['{"items":[', '"a😀中文",', '"b\\"end\\""]}'];
  const calls = [];
  const mockWindow = {
    location: { origin: 'null', href: 'about:srcdoc' },
    fetch: async () => new Response('external', { status: 200 }),
    orca: {
      on: () => ({ dispose() {} }),
      plugin: {
        request: async (name, input) => {
          calls.push({ name, input });
          if (name === 'wb.fetch') {
            return { status: 200, headers: { 'content-type': 'application/json' }, body: chunks[0], chunkId: 'cid-1', chunkCount: 3 };
          }
          if (name === 'wb.fetch.chunk') {
            return { chunk: chunks[input.index] };
          }
          throw new Error('unexpected ' + name);
        },
      },
    },
  };
  const sandbox = {
    window: mockWindow,
    document: { documentElement: { classList: { toggle() {} }, setAttribute() {} }, addEventListener() {} },
    location: mockWindow.location,
    Response, Headers, Set,
    console: { error: () => {} },
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(process.env.BRIDGE_SRC, sandbox);
  const res = await mockWindow.fetch('data.json?t=1');
  assert.equal(res.status, 200);
  const parsed = await res.json();
  assert.deepEqual(parsed, { items: ['a😀中文', 'b"end"'] });
  assert.deepEqual(calls.map(c => c.name), ['wb.fetch', 'wb.fetch.chunk', 'wb.fetch.chunk']);

  // Negative cases: invalid chunkId, invalid chunkCount, malformed chunk response
  const runBad = async (handler) => {
    const win = {
      location: { origin: 'null', href: 'about:srcdoc' },
      fetch: async () => new Response('external', { status: 200 }),
      orca: { on: () => ({ dispose() {} }), plugin: { request: handler } },
    };
    const sb = {
      window: win,
      document: { documentElement: { classList: { toggle() {} }, setAttribute() {} }, addEventListener() {} },
      location: win.location, Response, Headers, Set, console: { error: () => {} },
    };
    sb.globalThis = sb;
    vm.runInNewContext(process.env.BRIDGE_SRC, sb);
    return win.fetch('data.json?t=1');
  };
  await assert.rejects(() => runBad(async () => ({ status: 200, headers: {}, body: 'x', chunkId: '', chunkCount: 2 })), /invalid chunkId/);
  await assert.rejects(() => runBad(async () => ({ status: 200, headers: {}, body: 'x', chunkId: 'c', chunkCount: 1025 })), /invalid chunkCount/);
  await assert.rejects(() => runBad(async (n) => n === 'wb.fetch' ? { status: 200, headers: {}, body: 'x', chunkId: 'c', chunkCount: 2 } : { chunk: null }), /invalid chunk/);
  console.log('OK');
})();
"""
        proc = subprocess.run(
            [node, "-e", driver],
            env={**os.environ, "BRIDGE_SRC": bridge_js},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("OK", proc.stdout)


class OrcaWorkbenchLinksTests(unittest.TestCase):
    def setUp(self):
        self.links = _load("workbench/links.py", "orca_links_test")

    def test_backwards_compatible_worktree_only_link(self):
        self.assertEqual(self.links.open_with({"run_id": "r1", "host": "codex"}), [])
        links = self.links.open_with({"run_id": "r2", "worktree": " /tmp/wt dir "})
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["label"], "open worktree in Orca")
        self.assertEqual(links[0]["command"], "orca worktree activate --worktree 'path:/tmp/wt dir'")

    def test_branch_diff_file_and_cockpit_links(self):
        links = self.links.open_with({
            "run_id": "r3",
            "worktree": "/tmp/my wt",
            "branch": "feat/demo",
            "diff_file": "src/app.py",
            "workbench_url": "http://127.0.0.1:7742/",
        })
        by_label = {item["label"]: item["command"] for item in links}
        self.assertEqual(by_label["open worktree in Orca"], "orca worktree activate --worktree 'path:/tmp/my wt'")
        self.assertEqual(
            by_label["open diff in Orca"],
            "orca file open-changed --mode diff --worktree 'path:/tmp/my wt' --focus",
        )
        self.assertEqual(
            by_label["open file diff in Orca"],
            "orca file diff --path src/app.py --worktree 'path:/tmp/my wt' --focus",
        )
        self.assertEqual(
            by_label["open workbench in Orca"],
            "orca tab create --url http://127.0.0.1:7742/ --worktree 'path:/tmp/my wt' --focus",
        )

    def test_branch_without_worktree_path_uses_branch_selector(self):
        links = self.links.open_with({"run_id": "r4", "branch": "fix/login"})
        by_label = {item["label"]: item["command"] for item in links}
        self.assertEqual(by_label["open worktree in Orca"], "orca worktree activate --worktree branch:fix/login")
        self.assertEqual(
            by_label["open diff in Orca"],
            "orca file open-changed --mode diff --worktree branch:fix/login --focus",
        )


class OrcaWorktreeSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orca-sync-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.sync = _load("worktree/sync.py", "orca_sync_test")

    def test_is_available_and_build_set_command_flags(self):
        self.assertTrue(self.sync.is_available(self.stub))
        self.assertFalse(self.sync.is_available(self.tmp / "nonexistent-orca"))
        non_exec = self.tmp / "orca-nonexec"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        self.assertFalse(self.sync.is_available(non_exec))

        cmd = self.sync.build_set_command(
            "/tmp/wt-a",
            title="Fix billing",
            issue_url="https://gitlab.example/team/app/-/issues/42",
            mr_url="https://gitlab.example/team/app/-/merge_requests/99",
            workspace_status="in-review",
            unread=True,
            orca_bin="orca",
        )
        self.assertEqual(
            cmd,
            [
                "orca", "worktree", "set", "--worktree", "path:/tmp/wt-a",
                "--display-name", "Fix billing",
                "--gitlab-issue", "https://gitlab.example/team/app/-/issues/42",
                "--gitlab-mr", "https://gitlab.example/team/app/-/merge_requests/99",
                "--workspace-status", "in-review",
                "--unread", "--json",
            ],
        )

        gh_cmd = self.sync.build_set_command(
            "branch:feat/gh",
            issue_url="https://github.com/acme/repo/issues/17",
            mr_url="https://github.com/acme/repo/pull/18",
            unread=False,
        )
        self.assertIn("--issue", gh_cmd)
        self.assertIn("17", gh_cmd)
        self.assertIn("--pr", gh_cmd)
        self.assertIn("18", gh_cmd)
        self.assertIn("--read", gh_cmd)

    def test_sync_metadata_attach_references_and_discover_adoptable(self):
        res = self.sync.sync_worktree_metadata(
            "/tmp/wt-a",
            title="Track L2",
            issue_url="https://gitlab.example/org/proj/-/issues/7",
            mr_url="https://gitlab.example/org/proj/-/merge_requests/8",
            orca_bin=self.stub,
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["changed"])
        self.assertEqual(res["worktree"], "path:/tmp/wt-a")

        noop = self.sync.sync_worktree_metadata("/tmp/wt-a", orca_bin=self.stub)
        self.assertTrue(noop["ok"])
        self.assertFalse(noop["changed"])

        ref_res = self.sync.attach_references(
            "/tmp/wt-a",
            ["https://gitlab.example/org/proj/-/issues/7"],
            orca_bin=self.stub,
        )
        self.assertTrue(ref_res["ok"], ref_res)

        listed = self.sync.list_orca_worktrees(repo="name:loome", limit=10, orca_bin=self.stub)
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(len(listed["worktrees"]), 2)

        adopt = self.sync.discover_adoptable_worktrees(["/tmp/wt-known"], orca_bin=self.stub)
        self.assertTrue(adopt["ok"])
        self.assertEqual([w["branch"] for w in adopt["adoptable"]], ["feat/manual"])

        missing = self.sync.sync_worktree_metadata("/tmp/wt-a", title="X", orca_bin=self.tmp / "nope")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "orca_not_found")

    def test_sync_hook_contract_delegates_and_skips_cleanly(self):
        # Missing worktree -> skipped cleanly
        self.assertEqual(self.sync.sync({"title": "No path"})["skipped"], True)
        # No URL/title -> skipped cleanly
        self.assertEqual(self.sync.sync({"path": "/tmp/wt-a", "orca_bin": str(self.stub)})["reason"], "nothing_to_sync")
        # Unavailable orca -> skipped cleanly (not an error)
        unavail = self.sync.sync({"path": "/tmp/wt-a", "issue_ref": "IT-1", "orca_bin": str(self.tmp / "nope")})
        self.assertTrue(unavail["ok"])
        self.assertTrue(unavail["skipped"])
        self.assertEqual(unavail["reason"], "orca_not_found")

        # Delegates with worktree/path, issue_url/issue_ref, mr_url, title
        res = self.sync.sync({
            "path": "/tmp/wt-hook",
            "issue_url": "https://gitlab.example/org/proj/-/issues/12",
            "mr_url": "https://gitlab.example/org/proj/-/merge_requests/34",
            "title": "Hook Sync",
            "orca_bin": str(self.stub),
        })
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["changed"])
        self.assertEqual(res["worktree"], "path:/tmp/wt-hook")
        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[-1][:4], ["worktree", "set", "--worktree", "path:/tmp/wt-hook"])
        self.assertIn("--display-name", calls[-1])
        self.assertIn("Hook Sync", calls[-1])
        self.assertIn("--gitlab-issue", calls[-1])
        self.assertIn("--gitlab-mr", calls[-1])


class OrcaBrowserVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-orca-browser-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.stub, self.log = _make_stub_orca(self.tmp)
        self.browser = _load("verify/browser.py", "orca_browser_test")

    def test_open_snapshot_eval_and_verify_page(self):
        res = self.browser.verify_page(
            "http://127.0.0.1:7742/",
            checks=[
                {"name": "title", "expression": "document.title", "expected": "loome Workbench"},
                "document.body !== null",
            ],
            create_tab=True,
            headless=True,
            worktree="/tmp/wt-a",
            orca_bin=self.stub,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["page"], "page-42")
        self.assertEqual(res["passed"], 2)
        self.assertEqual(res["failed"], 0)
        self.assertIn("loome Workbench", res["snapshot"]["snapshot"])

        tabs = self.browser.list_tabs(worktree="all", orca_bin=self.stub)
        self.assertTrue(tabs["ok"])
        self.assertEqual(len(tabs["tabs"]), 1)

        closed = self.browser.close_tab(page="page-42", worktree="/tmp/wt-a", orca_bin=self.stub)
        self.assertTrue(closed["ok"])

        calls = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0][:4], ["tab", "create", "--url", "http://127.0.0.1:7742/"])
        self.assertIn("--headless", calls[0])
        self.assertEqual(calls[1][0], "snapshot")
        self.assertIn("--page", calls[1])
        self.assertEqual(calls[2][:3], ["eval", "--expression", "document.title"])

    def test_verify_page_reports_failed_assertion_and_validates_flags(self):
        res = self.browser.verify_page(
            "http://127.0.0.1:7742/",
            checks=[
                {"name": "wrong_title", "expression": "document.title", "expected": "Other"},
                "false",
            ],
            snapshot=False,
            orca_bin=self.stub,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["passed"], 0)
        self.assertEqual(res["failed"], 2)
        self.assertIn("expected 'Other'", res["checks"][0]["error"])
        self.assertIn("falsy", res["checks"][1]["error"])

        with self.assertRaises(ValueError):
            self.browser.capture_snapshot(delta=True, full=True, orca_bin=self.stub)

        prev = os.environ.get("STUB_ORCA_FAIL")
        os.environ["STUB_ORCA_FAIL"] = "1"
        try:
            fail_res = self.browser.open_url("http://127.0.0.1:7742/", orca_bin=self.stub)
            self.assertFalse(fail_res["ok"])
            self.assertIn("stub orca error", fail_res["error"])
        finally:
            if prev is None:
                os.environ.pop("STUB_ORCA_FAIL", None)
            else:
                os.environ["STUB_ORCA_FAIL"] = prev

    def test_resolve_orca_bin_requires_executable(self):
        non_exec = self.tmp / "orca-browser-nonexec"
        non_exec.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        non_exec.chmod(0o644)
        self.assertIsNone(self.browser.resolve_orca_bin(non_exec))
        self.assertFalse(self.browser.is_available(non_exec))

    def test_verify_page_handles_empty_expression_and_strict_bool_int_equality(self):
        res = self.browser.verify_page(
            "http://127.0.0.1:7742/",
            checks=[
                {"name": "empty_expr", "expression": ""},
                {"name": "none_expr", "expression": None},
                "   ",
                {"name": "int_vs_true", "expression": "1", "expected": True},
                {"name": "zero_vs_false", "expression": "0", "expected": False},
                {"name": "true_vs_one", "expression": "true", "expected": 1},
                {"name": "int_matches_int", "expression": "1", "expected": 1},
                {"name": "bool_matches_bool", "expression": "true", "expected": True},
            ],
            snapshot=False,
            orca_bin=self.stub,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["passed"], 2)
        self.assertEqual(res["failed"], 6)
        by_name = {c["name"]: c for c in res["checks"]}
        self.assertFalse(by_name["empty_expr"]["ok"])
        self.assertIn("non-empty", by_name["empty_expr"]["error"])
        self.assertFalse(by_name["none_expr"]["ok"])
        self.assertFalse(by_name["check_3"]["ok"])
        self.assertFalse(by_name["int_vs_true"]["ok"])
        self.assertFalse(by_name["zero_vs_false"]["ok"])
        self.assertFalse(by_name["true_vs_one"]["ok"])
        self.assertTrue(by_name["int_matches_int"]["ok"])
        self.assertTrue(by_name["bool_matches_bool"]["ok"])

    def test_workbench_triage_mode_href_and_actions_vm(self):
        """[WI-1d7e71ca] Behavioral node:vm verification for modeHref, ?mode= strip, and WBActions.workItemQuickActions."""
        if not shutil.which("node"):
            self.skipTest("node is required for workbench JS vm test")
        wb_dir = Path(__file__).resolve().parents[2] / "adapters" / "orca" / "workbench-plugin" / "src" / "wb"
        ov_html = (wb_dir / "overview.html").read_text(encoding="utf-8")
        wi_html = (wb_dir / "work-items.html").read_text(encoding="utf-8")
        actions_js = (wb_dir / "actions.js").read_text(encoding="utf-8")
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const ov = process.env.OV_HTML;
const wi = process.env.WI_HTML;
const actions = process.env.ACTIONS_JS;

// modeHref clears mode when empty
const mStart = ov.indexOf('const modeHref = (mode) =>');
const mEnd = ov.indexOf('const qlinks =', mStart);
const mCtx = { qs: '?p=1&mode=decide', URLSearchParams };
vm.runInNewContext(ov.slice(mStart, mEnd).replace('const modeHref', 'var modeHref'), mCtx);
assert.equal(mCtx.modeHref('triage'), 'work-items.html?p=1&mode=triage');
assert.equal(mCtx.modeHref(''), 'work-items.html?p=1');

// work-items.html strips ?mode= and ?layout= via history.replaceState, redirects ?mode=decide -> decide.html
let replaced = '';
let redirected = '';
const uStart = wi.indexOf('const urlParams =');
const uEnd = wi.indexOf('const QHOST =', uStart);
const uCtx = {
  location: { search: '?p=1&mode=triage&layout=card', pathname: '/work-items.html', hash: '', replace(u) { redirected = u; } },
  history: { replaceState(_s, _t, u) { replaced = u; } },
  save() {},
  ui: { mode: 'active', layout: 'list' },
  URLSearchParams,
};
vm.runInNewContext(wi.slice(uStart, uEnd), uCtx);
assert.equal(uCtx.ui.mode, 'triage');
assert.equal(uCtx.ui.layout, 'card');
assert.equal(replaced, '/work-items.html?p=1');

const dCtx = {
  location: { search: '?p=1&mode=decide', pathname: '/work-items.html', hash: '', replace(u) { redirected = u; } },
  history: { replaceState() {} },
  save() {},
  ui: { mode: 'active', layout: 'list' },
  URLSearchParams,
};
vm.runInNewContext(wi.slice(uStart, uEnd), dCtx);
assert.equal(redirected, 'decide.html?p=1');

// actions.js exposes WBActions.workItemQuickActions and isUnreproducedBug
const doc = { activeElement: null, createElement(t) { return { tagName: t.toUpperCase(), className: '', textContent: '', children: [], style: {}, attrs: {}, classList: { add() {}, contains() { return false; } }, append(...ns) { this.children.push(...ns); }, replaceChildren(...ns) { this.children = [...ns]; }, setAttribute(k, v) { this.attrs[k] = v; }, addEventListener() {}, querySelector() { return null; } }; }, createTextNode(t) { return { textContent: t }; } };
const win = {};
vm.runInNewContext(actions, { window: win, document: doc, fetch: async () => ({ ok: true, json: async () => ({}) }), AbortController, setTimeout, clearTimeout, URLSearchParams, Map, Set, Array, Object, String, JSON });
assert.equal(typeof win.WBActions.workItemQuickActions, 'function');
assert.equal(win.WBActions.isUnreproducedBug({ type: 'bug' }), true);
assert.equal(win.WBActions.isUnreproducedBug({ type: 'bug', repro: 'steps' }), false);
assert.equal(win.WBActions.isUnreproducedBug({ type: 'feature' }), false);
"""
        env = dict(os.environ, OV_HTML=ov_html, WI_HTML=wi_html, ACTIONS_JS=actions_js)
        proc = subprocess.run(["node", "-e", script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_wi_5b8b1c2d_tab_merge_behaviors(self):
        """[WI-5b8b1c2d] Verify unified work-items tab fixes: triage isolation, unmatched fallback, nav embed, and QHOST key."""
        if not shutil.which("node"):
            self.skipTest("node is required for workbench JS vm test")
        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        wi_html = (wb_dir / "work-items.html").read_text(encoding="utf-8")
        nav_js = (wb_dir / "nav.js").read_text(encoding="utf-8")
        graph_html = (wb_dir / "graph.html").read_text(encoding="utf-8")
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const wi = process.env.WI_HTML;
const nav = process.env.NAV_JS;
const graph = process.env.GRAPH_HTML;

// 1. attachAgentsToWorkItems + isWorkItemActive + wiMatches + standaloneMatches
const code = [
  wi.slice(wi.indexOf('const ORDER ='), wi.indexOf('const STATE =')),
  wi.slice(wi.indexOf('const WI_STATUS_ZH ='), wi.indexOf('const HITL_RANK =')),
  wi.slice(wi.indexOf('function ts(v)'), wi.indexOf('function rel(t)')),
  wi.slice(wi.indexOf('function wiGatingReasons(wi)'), wi.indexOf('/* ---------- toolbar ---------- */', wi.indexOf('function wiGatingReasons(wi)'))),
  wi.slice(wi.indexOf('function activeN()'), wi.indexOf('/* ---------- header strip ---------- */', wi.indexOf('function activeN()'))),
  wi.slice(wi.indexOf('function wiMatches(wi)'), wi.indexOf('function cleanNavSearch(', wi.indexOf('function wiMatches(wi)'))),
].join('\n');
assert.ok(code.includes('function attachAgentsToWorkItems('), 'attachAgentsToWorkItems missing from vm slice');
const ctx = {
  ORDER: ['needs', 'notice', 'running', 'ready', 'queued', 'idle', 'failed', 'done'],
  ui: { mode: 'active', f: { hosts: [], repo: 'all', done: false, q: '', project: 'all', types: ['bug'], mine: true } },
  SEARCH: { value: '' },
  save() {}, renderBar() {}, renderContent() {},
  window: { WBQuestions: { isAutoHandledWorkItem: () => false } },
  Date, Array, Object, Boolean, Set, Map, JSON, String, Number, Math, RegExp,
};
vm.runInNewContext(code, ctx);
const wis = [
  { id: 'wi-1', alias: 'IN-1', number: '1', status: 'intake' },
  { id: 'wi-2', alias: 'WI-2', number: '22', status: 'ready' },
];
const solo = ctx.attachAgentsToWorkItems(wis, [
  { key: 'h:WORK_ITEM:wi-1', state: 'needs', work_item: { id: 'wi-1' }, hitl: [{ id: 'q1' }], ask: [{ id: 'q1' }] },
  { key: 'run:r-2', state: 'running', run: { run_id: 'r-2' }, work_item: { id: 'stale', alias: 'WI-2' }, hitl: [], ask: [] },
  { key: 'run:r-orphan', state: 'needs', run: { run_id: 'r-orphan' }, work_item: { id: 'missing' }, hitl: [{ id: 'q2' }], ask: [{ id: 'q2' }] },
]);
assert.equal(wis[0].agents.length, 0);
assert.equal(ctx.isWorkItemActive(wis[0]), false);
assert.equal(wis[0].askHitl.length, 1);
assert.equal(wis[1].agents.length, 1);
assert.deepEqual(Array.from(solo, a => a.key), ['run:r-orphan']);
assert.equal(ctx.activeN(), 0);
assert.equal(ctx.wiMatches(wis[1]), true);
// wiEffectiveState: telemetry -> 'idle', auto-handled -> 'queued' (never 'needs')
assert.equal(ctx.wiEffectiveState({ id: 'wi-tel', status: 'intake', bucket: 'telemetry' }), 'idle');
ctx.window.WBQuestions.isAutoHandledWorkItem = (wi) => wi.id === 'wi-auto';
assert.equal(ctx.wiEffectiveState({ id: 'wi-auto', status: 'intake' }), 'queued');
// primaryAgent prioritizes running/failed ahead of notice/idle
const wiMix = [{ id: 'wi-mix', alias: 'WI-MIX', status: 'done' }];
ctx.attachAgentsToWorkItems(wiMix, [
  { key: 'run:r-notice', state: 'notice', t: 500, run: { run_id: 'r-notice' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] },
  { key: 'run:r-idle', state: 'idle', t: 400, run: { run_id: 'r-idle' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] },
  { key: 'run:r-failed', state: 'failed', t: 100, run: { run_id: 'r-failed' }, work_item: { id: 'wi-mix' }, hitl: [], ask: [] },
]);
assert.equal(wiMix[0].primaryAgent.key, 'run:r-failed');
assert.equal(ctx.wiEffectiveState(wiMix[0]), 'failed');
assert.ok(wi.includes('padding: 0 16px 48px;'));
assert.ok(wi.includes('top: 0; margin: 0 -16px 10px;'));

// 2. nav.js ?embed=1 returns early before BroadcastChannel.onmessage / ResizeObserver / keydown
let fetched = 0, ro = 0, kd = 0, bc = null;
class FakeBC { constructor() { bc = this; this.onmessage = null; } postMessage() {} }
class FakeRO { observe() { ro += 1; } }
const win = { addEventListener() {} };
vm.runInNewContext(nav, {
  window: win,
  BroadcastChannel: FakeBC,
  ResizeObserver: FakeRO,
  URLSearchParams,
  location: { pathname: '/graph.html', search: '?embed=1', href: '' },
  document: {
    activeElement: null,
    documentElement: { classList: { add() {}, toggle() {} }, style: { setProperty() {} } },
    body: { prepend() { throw new Error('unexpected prepend'); } },
    createElement: () => ({ setAttribute() {}, append() {}, getBoundingClientRect: () => ({ height: 40 }) }),
    addEventListener() { kd += 1; },
  },
  fetch: () => { fetched += 1; throw new Error('unexpected fetch'); },
  setInterval: () => 0, setTimeout, Date,
});
assert.equal(fetched, 0);
assert.equal(ro, 0);
assert.equal(kd, 0);
assert.equal(bc.onmessage, null);

// 3. graph.html embed guards
assert.ok(graph.includes("if (e.key === '/' && !typing && !isEmbed)"));
assert.ok(graph.includes('if (firstRender && cy && cy.elements().length)'));
"""
        env = dict(os.environ, WI_HTML=wi_html, NAV_JS=nav_js, GRAPH_HTML=graph_html)
        proc = subprocess.run(["node", "-e", script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_wi_032a4910_deferred_render_flush_and_inline_close(self):
        """[WI-032a4910] Behavioral node:vm verification for pointer-safe focusout flush, wb-inline-close, and nav updateCounts."""
        if not shutil.which("node"):
            self.skipTest("node is required for workbench JS vm test")
        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        ov_html = (wb_dir / "overview.html").read_text(encoding="utf-8")
        wi_html = (wb_dir / "work-items.html").read_text(encoding="utf-8")
        graph_html = (wb_dir / "graph.html").read_text(encoding="utf-8")
        actions_js = (wb_dir / "actions.js").read_text(encoding="utf-8")
        nav_js = (wb_dir / "nav.js").read_text(encoding="utf-8")
        script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { OV_HTML, WI_HTML, GRAPH_HTML, ACTIONS_JS, NAV_JS } = process.env;
const vmSetTimeout = (fn, ms, ...args) => {
  const t = setTimeout(fn, ms, ...args);
  if (typeof t.unref === 'function') t.unref();
  return t;
};
(async () => {
  // 1. overview.html: defer while editing, hold during primary pointerdown, ignore button 2, reset on blur, flush on pointerup/wb-inline-close
  let ovRenders = 0, ovWatch = null;
  const ovListeners = {};
  const ovWinListeners = {};
  const ovDoc = {
    hidden: false,
    activeElement: { isConnected: true, classList: { contains: c => c === 'ov-qinput' } },
    addEventListener: (ev, fn) => { (ovListeners[ev] ||= []).push(fn); },
  };
  const ovWin = { addEventListener: (ev, fn) => { (ovWinListeners[ev] ||= []).push(fn); } };
  vm.runInNewContext(OV_HTML.slice(OV_HTML.indexOf('function isEditingQuickInput()'), OV_HTML.indexOf('})();', OV_HTML.indexOf('function isEditingQuickInput()'))), {
    document: ovDoc, window: ovWin, renderPending: false, pointerDown: false, flushAfterPointer: false,
    state: { snapshot: null }, render: () => { ovRenders++; },
    WBData: { watch: fn => { ovWatch = fn; } }, setTimeout: vmSetTimeout,
  });
  ovWatch({ ok: 1 });
  assert.equal(ovRenders, 0);
  for (const fn of ovListeners.pointerdown) fn({ button: 0 });
  ovDoc.activeElement = { isConnected: true, classList: { contains: () => false } };
  for (const fn of ovListeners.focusout) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(ovRenders, 0, 'overview must not flush mid-click');
  for (const fn of ovListeners.pointerup) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(ovRenders, 1, 'overview must flush after pointerup');
  ovDoc.activeElement = { isConnected: true, classList: { contains: c => c === 'ov-qinput' } };
  ovWatch({ ok: 2 });
  for (const fn of ovListeners.pointerdown) fn({ button: 2 });
  ovDoc.activeElement = { isConnected: true, classList: { contains: () => false } };
  for (const fn of ovListeners['wb-inline-close']) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(ovRenders, 2, 'overview must flush on wb-inline-close after right-click');
  ovDoc.activeElement = { isConnected: true, classList: { contains: c => c === 'ov-qinput' } };
  ovWatch({ ok: 3 });
  for (const fn of ovListeners.pointerdown) fn({ button: 0 });
  ovDoc.activeElement = { isConnected: true, classList: { contains: () => false } };
  for (const fn of ovListeners.focusout) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(ovRenders, 2);
  for (const fn of ovWinListeners.blur) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(ovRenders, 3, 'overview must reset stuck pointerDown on window blur');

  // 2. work-items.html: QHOST-only focus renders list immediately, defers detail across pointerdown, resets on contextmenu
  let wiList = 0, wiDetail = 0;
  const wiListeners = {};
  const qChild = { isConnected: true, classList: { contains: () => false } };
  const wiDoc = {
    hidden: false,
    activeElement: qChild,
    addEventListener: (ev, fn) => { (wiListeners[ev] ||= []).push(fn); },
    getElementById: () => ({ textContent: '' }),
  };
  const wiCtx = {
    document: wiDoc, window: { addEventListener() {} },
    listPending: false, detailPending: false, pointerDown: false, flushAfterPointer: false,
    Date, DATA: null, WORK_ITEMS: [], AGENTS: [], STANDALONE: [], lastOk: 0, fetchErr: null,
    QHOST: { contains: el => el === qChild },
    buildWorkItems: () => [], build: () => [], attachAgentsToWorkItems: () => [], WBQuestions: { update() {} },
    renderTop() {}, renderBar() {}, renderContent: () => { wiList++; }, renderDetail: () => { wiDetail++; },
    setTimeout: vmSetTimeout,
  };
  vm.runInNewContext(WI_HTML.slice(WI_HTML.indexOf('function isEditingInline(active)'), WI_HTML.indexOf('setInterval(tickUpdated', WI_HTML.indexOf('function isEditingInline(active)'))), wiCtx);
  wiCtx.poll({ ok: 1 });
  assert.equal(wiList, 1);
  assert.equal(wiDetail, 0);
  for (const fn of wiListeners.pointerdown) fn({ button: 0 });
  wiDoc.activeElement = { isConnected: true, classList: { contains: () => false } };
  for (const fn of wiListeners.focusout) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(wiDetail, 0, 'work-items must not flush detail mid-click');
  for (const fn of wiListeners.contextmenu) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(wiDetail, 1, 'work-items must flush detail after contextmenu reset');

  // 3. graph.html: panelPending deferred while QHOST focused, held during pointerdown, cleared by closePanel()
  let gPanel = 0;
  const gListeners = {};
  const gChild = { isConnected: true };
  const gDoc = {
    hidden: false,
    activeElement: gChild,
    addEventListener: (ev, fn) => { (gListeners[ev] ||= []).push(fn); },
    querySelector: () => ({ classList: { remove() {} } }),
  };
  const gCtx = {
    document: gDoc, window: { addEventListener() {} }, QHOST: { contains: el => el === gChild }, selected: 'wi-1',
    panel: { classList: { remove() {} }, textContent: '' },
    view: () => ({ nodes: [], edges: [], bands: [] }), toEls: () => [],
    cy: { elements: () => ({ length: 0, remove() {} }), batch: fn => fn(), add() {}, resize() {} },
    applyDecorations() {}, updateChips() {}, hideTip() {}, runSearch() {}, buildRail() {}, semanticHeaders() {}, buildOutline() {},
    isCollapsed: () => false, opts: { group: 'none' }, searchState: { q: '', pred: null },
    hovered: null, V: null, lastHdrZ: 0, $: () => ({ style: {}, textContent: '', disabled: false }),
    renderPanel: () => { gPanel++; }, setTimeout: vmSetTimeout,
  };
  const gSlice = GRAPH_HTML.slice(GRAPH_HTML.indexOf('let panelPending = false;'), GRAPH_HTML.indexOf('function applyDecorations()', GRAPH_HTML.indexOf('let panelPending = false;')));
  const gCloseSlice = GRAPH_HTML.slice(GRAPH_HTML.indexOf('function closePanel()'), GRAPH_HTML.indexOf('function bandKeyOfEnt(', GRAPH_HTML.indexOf('function closePanel()')));
  vm.runInNewContext(gSlice + '\n' + gCloseSlice, gCtx);
  gCtx.render(false);
  assert.equal(gPanel, 0);
  for (const fn of gListeners.pointerdown) fn({ button: 0 });
  gDoc.activeElement = { isConnected: true };
  for (const fn of gListeners.focusout) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(gPanel, 0, 'graph must not flush panel mid-click');
  for (const fn of gListeners.pointerup) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(gPanel, 1, 'graph must flush panel after pointerup');
  gDoc.activeElement = gChild;
  gCtx.render(false);
  gCtx.closePanel();
  gCtx.selected = 'wi-2';
  gDoc.activeElement = { isConnected: true };
  for (const fn of gListeners.focusout) fn();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(gPanel, 1, 'closePanel must clear stale panelPending');

  // 4. actions.js behavioral node:vm test: close before WBData.changed(), Escape & failed submit emit wb-inline-close
  class El {
    constructor(tag) {
      this.tagName = tag.toUpperCase(); this.className = ''; this.textContent = '';
      this.children = []; this.style = {}; this.dataset = {}; this.listeners = {};
      this.isConnected = true; this.disabled = false; this.value = ''; this.type = '';
      this.href = ''; this.title = ''; this.placeholder = ''; this.rows = 0; this.maxLength = 0;
      this.classList = {
        add: c => { if (!this.className.split(/\s+/).includes(c)) this.className = (this.className + ' ' + c).trim(); },
        contains: c => this.className.split(/\s+/).includes(c),
      };
    }
    append(...nodes) { for (const n of nodes) if (n != null && n !== '') this.children.push(typeof n === 'string' ? new TextEl(n) : n); }
    replaceChildren(...nodes) {
      for (const c of this.children) for (const d of c.all) d.isConnected = false;
      this.children = []; this.append(...nodes);
    }
    setAttribute() {}
    addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
    click() { const ev = { stopPropagation() {}, preventDefault() {} }; for (const fn of this.listeners.click || []) fn(ev); }
    focus() { aDoc.activeElement = this; }
    querySelector(sel) { const t = sel.toUpperCase(); return this.all.find(e => e !== this && e.tagName === t) || null; }
    get all() { const out = [this]; for (const c of this.children) out.push(...c.all); return out; }
  }
  class TextEl extends El { constructor(t) { super('#text'); this.textContent = t; } }
  const aDocListeners = {};
  const aDoc = {
    activeElement: null,
    createElement: tag => new El(tag),
    createTextNode: t => new TextEl(t),
    addEventListener: (ev, fn) => { (aDocListeners[ev] ||= []).push(fn); },
    dispatchEvent: ev => { for (const fn of aDocListeners[ev.type] || []) fn(ev); },
  };
  let formOpenAtChanged = null, btnOpenAtChanged = null, lastFormHost = null, lastBtnRoot = null, nextFail = false;
  const aWin = {
    WBData: {
      changed() {
        if (lastFormHost) formOpenAtChanged = lastFormHost.querySelector('input') !== null;
        if (lastBtnRoot) btnOpenAtChanged = lastBtnRoot.querySelector('textarea') !== null;
      },
    },
  };
  const aFetch = async url => {
    if (url === '/api/token') return { ok: true, status: 200, clone() { return this; }, json: async () => ({ token: 'tok' }) };
    if (nextFail) return { ok: false, status: 500, clone() { return this; }, json: async () => ({ ok: false, error: 'boom' }) };
    return { ok: true, status: 200, clone() { return this; }, json: async () => ({ ok: true, message: 'ok' }) };
  };
  vm.runInNewContext(ACTIONS_JS, {
    window: aWin, document: aDoc, fetch: aFetch, AbortController,
    setTimeout: vmSetTimeout, clearTimeout, URLSearchParams, Map, Set, Array, Object, String, JSON,
  });
  const WBA = aWin.WBActions;
  const q1 = WBA.workItemQuickActions({ alias: 'WI-100', type: 'feature', status: 'intake' });
  lastFormHost = q1.formHost;
  q1.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟').click();
  const inp1 = q1.formHost.querySelector('input');
  inp1.focus(); inp1.value = 'later';
  for (const fn of inp1.listeners.input || []) fn({});
  for (const fn of inp1.listeners.keydown || []) fn({ key: 'Enter', stopPropagation() {} });
  await new Promise(r => setTimeout(r, 20));
  assert.equal(formOpenAtChanged, false, 'inline form must close before WBData.changed()');

  let closeEvents = 0;
  aDoc.addEventListener('wb-inline-close', () => { closeEvents++; });
  const q2 = WBA.workItemQuickActions({ alias: 'WI-101', type: 'feature', status: 'intake' });
  q2.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟').click();
  const inpEsc = q2.formHost.querySelector('input');
  inpEsc.focus();
  for (const fn of inpEsc.listeners.keydown || []) fn({ key: 'Escape', stopPropagation() {} });
  assert.ok(closeEvents >= 1, 'Escape must emit wb-inline-close');

  const beforeFail = closeEvents;
  nextFail = true;
  q2.wrap.all.find(e => e.tagName === 'BUTTON' && e.textContent === '推迟').click();
  const inpFail = q2.formHost.querySelector('input');
  inpFail.focus(); inpFail.value = 'reason';
  for (const fn of inpFail.listeners.input || []) fn({});
  for (const fn of inpFail.listeners.keydown || []) fn({ key: 'Enter', stopPropagation() {} });
  await new Promise(r => setTimeout(r, 20));
  nextFail = false;
  assert.ok(closeEvents > beforeFail, 'failed submit detaching focused input must emit wb-inline-close');

  lastFormHost = null;
  const btnRoot = WBA.buttons(null, { run: { run_id: 'run-1', status: 'running' } });
  lastBtnRoot = btnRoot;
  btnRoot.all.find(e => e.tagName === 'BUTTON' && e.textContent === '发消息').click();
  const ta = btnRoot.querySelector('textarea');
  ta.focus(); ta.value = 'ping';
  for (const fn of ta.listeners.input || []) fn({});
  btnRoot.all.find(e => e.tagName === 'BUTTON' && e.textContent === '发送').click();
  await new Promise(r => setTimeout(r, 20));
  assert.equal(btnOpenAtChanged, false, 'run_send textarea must close before WBData.changed()');

  // 5. nav.js updateCounts handles missing nums.questions on cached WBData.watch
  let fleet = null;
  const runEl = { textContent: '', title: '' };
  const navCtx = {
    window: {}, countQuestions: () => 2, nums: { running: runEl }, renderFleet: d => { fleet = d; },
    latest: { sessions: [{ status: 'running' }] }, pending: null, revision: 0, consume: null, channel: null,
    err: null, retrying: false, updateErrorState() {}, Date, String, Boolean, fetch: async () => ({ ok: false }),
  };
  vm.runInNewContext(NAV_JS.slice(NAV_JS.indexOf('function updateCounts(d)'), NAV_JS.indexOf('if (channel) channel.onmessage', NAV_JS.indexOf('function updateCounts(d)'))), navCtx);
  navCtx.window.WBData.watch(() => {});
  assert.equal(fleet, navCtx.latest);
  assert.equal(runEl.textContent, '1');
})().catch(e => { console.error(e); process.exit(1); });
"""
        env = dict(os.environ, OV_HTML=ov_html, WI_HTML=wi_html, GRAPH_HTML=graph_html, ACTIONS_JS=actions_js, NAV_JS=nav_js)
        proc = subprocess.run(["node", "-e", script], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_needs_you_p1_redesign_contracts(self):
        """[D-ad2f1c9b] Unified filter bar, safe ref_map rendering, batch recommend sheet, ops badge exclusion."""
        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        q_js = (wb_dir / "questions.js").read_text(encoding="utf-8")
        q_css = (wb_dir / "questions.css").read_text(encoding="utf-8")
        nav_js = (wb_dir / "nav.js").read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", q_js)
        self.assertNotIn("不自动重跑", q_js)
        self.assertIn("wbq-filterbar", q_js)
        self.assertIn("wbq-batchbar", q_js)
        self.assertIn("wbq-batch-sheet", q_js)
        self.assertIn("wbq-fill-rec", q_js)
        self.assertIn("renderRefText", q_js)
        self.assertIn("技术标识与证据", q_js)
        self.assertIn("ops_error", q_js)
        self.assertIn("missing_fields", q_js)
        self.assertIn("git_stats", q_js)
        self.assertIn("lane === 'owner'", nav_js)
        self.assertIn(".wbq-filterbar", q_css)
        self.assertIn(".wbq-batchbar", q_css)
        self.assertIn(".wbq-ref", q_css)

    def test_d_e9f65958_nav_four_state_admission_and_surfaces(self):
        """[D-e9f65958, WI-e7412f3f] nav.js/nav.css/swarm.html/work-items.html render 4 admission states consistently."""
        wb_dir = WORKBENCH_PLUGIN_DIR / "src" / "wb"
        nav_js = (wb_dir / "nav.js").read_text(encoding="utf-8")
        nav_css = (wb_dir / "nav.css").read_text(encoding="utf-8")
        swarm_html = (wb_dir / "swarm.html").read_text(encoding="utf-8")
        wi_html = (wb_dir / "work-items.html").read_text(encoding="utf-8")

        for cls in (".wbn-pill.ok", ".wbn-pill.busy", ".wbn-pill.warn", ".wbn-pill.bad"):
            self.assertIn(cls, nav_css)
        self.assertNotIn("innerHTML", nav_js)
        for html in (swarm_html, wi_html):
            self.assertIn("window.WBAdmission.derive", html)
            self.assertIn(".pill.busy", html)
            self.assertIn(".pill.warn", html)

        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for nav.js VM behavioral test")

        script = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
const navJs = process.env.NAV_JS;
function makeEl(tag) {
  const el = {
    tagName: tag.toUpperCase(), className: '', title: '', hidden: false, style: {}, children: [], _text: '',
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join('') : this._text; },
    set textContent(v) { this.children = []; this._text = v == null ? '' : String(v); },
    classList: {
      add(...cs) { const s = new Set(el.className.split(/\s+/).filter(Boolean)); cs.forEach(c => s.add(c)); el.className = [...s].join(' '); },
      remove(...cs) { const r = new Set(cs); el.className = el.className.split(/\s+/).filter(c => c && !r.has(c)).join(' '); },
      toggle(c, f) { const next = f === undefined ? !el.classList.contains(c) : Boolean(f); next ? el.classList.add(c) : el.classList.remove(c); },
      contains(c) { return el.className.split(/\s+/).includes(c); },
    },
    setAttribute() {}, append(...ns) { this.children.push(...ns); }, replaceChildren(...ns) { this.children = [...ns]; },
    getBoundingClientRect() { return { height: 40 }; },
  };
  return el;
}
function find(root, cls) {
  if (root.classList.contains(cls)) return root;
  for (const c of root.children) { const h = find(c, cls); if (h) return h; }
  return null;
}
let bar = null, payload = {};
const win = { addEventListener() {} };
const sandbox = {
  window: win,
  document: {
    activeElement: null,
    documentElement: { classList: { add() {}, toggle() {} }, style: { setProperty() {} } },
    body: { prepend(n) { bar = n; } },
    createElement: makeEl, addEventListener() {},
  },
  location: { pathname: '/decide.html', search: '', href: '' },
  fetch: async () => ({ ok: true, json: async () => payload }),
  setInterval: () => 1, setTimeout, Date, Set, Array, Object, Number, Boolean, String,
};
sandbox.globalThis = sandbox;
vm.runInNewContext(navJs, sandbox, { filename: 'nav.js' });
const bdot = find(bar, 'wbn-bdot');
const fleet = find(bar, 'wbn-fleet');
(async () => {
  const run = async (loome) => { payload = { questions: [], sessions: [], errors: {}, loome }; await win.WBData.changed(false); return fleet.children[0]; };
  // ok (including negative boundary: active_maintenance present while bg used < limit)
  let p = await run({ enabled: true, admission: { admit: true, level: 'ok' }, active_maintenance: { kind: 'self-apply' }, slots: { background: { used: 1, limit: 2 } } });
  assert.equal(p.classList.contains('ok'), true);
  assert.equal(p.textContent, '准入 ✓');
  assert.equal(bdot.classList.contains('off'), false);
  // busy via active_maintenance + full bg slots
  p = await run({ enabled: true, admission: { admit: true, level: 'ok' }, active_maintenance: { kind: 'self-apply' }, slots: { background: { used: 2, limit: 2 } } });
  assert.equal(p.classList.contains('busy'), true);
  assert.equal(p.textContent, '测试/维护占用');
  assert.equal(bdot.classList.contains('off'), false);
  // throttled beats busy; skips invalid/blank top_processes before capping to 3
  p = await run({
    enabled: true,
    budget: { busy: true },
    admission: {
      admit: true, level: 'throttled', state: 'bogus',
      throttle_reasons: ['热压力 Heavy'],
      top_processes: [
        { name: '   ', cpu_pct: 99 }, null,
        { name: ' run_tests.py ', cpu_pct: 91.4 },
        { name: 'py', cpu_pct: NaN },
        { name: 'git', cpu_pct: 12.1 },
        { name: 'ignored', cpu_pct: 5.0 },
      ],
    },
  });
  assert.equal(p.classList.contains('warn'), true);
  assert.equal(p.textContent, '降档限流');
  assert.equal(p.title, '热压力 Heavy · top: run_tests.py (91%), py, git (12%)');
  assert.equal(bdot.classList.contains('off'), false);
  // paused beats throttled and busy; sets brandDot.off
  p = await run({
    enabled: true,
    budget: { busy: true },
    admission: { admit: false, level: 'paused', reasons: ['disk low'], throttle_reasons: ['热压力 Heavy'], top_processes: [{ name: 'java', cpu_pct: 120 }] },
  });
  assert.equal(p.classList.contains('bad'), true);
  assert.equal(p.textContent, '暂停');
  assert.equal(p.title, 'disk low · top: java (120%)');
  assert.equal(bdot.classList.contains('off'), true);
})().catch(e => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run([node, "-e", script], env={**os.environ, "NAV_JS": nav_js}, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

        # Behavioral VM tests for shared window.WBAdmission across swarm.html, work-items.html, and graph.html
        graph_html = (wb_dir / "graph.html").read_text(encoding="utf-8")
        swarm_start = swarm_html.index("  // system\n")
        swarm_end = swarm_html.index("  const slots = L.slots || {};", swarm_start)
        swarm_block = swarm_html[swarm_start:swarm_end]

        wi_start = wi_html.index("  // admission\n")
        wi_end = wi_html.index("  // slots\n", wi_start)
        wi_block = wi_html[wi_start:wi_end]

        graph_start = graph_html.index("  if (parts.length) {\n")
        graph_end = graph_html.index("  const errs =", graph_start)
        graph_block = graph_html[graph_start:graph_end]

        pages_script = r"""
const vm = require('node:vm');
const assert = require('node:assert/strict');
function makeEl(tag) {
  return {
    tagName: tag.toUpperCase(), className: '', title: '', hidden: false, style: {}, children: [], _text: '',
    get textContent() { return this.children.length ? this.children.map(c => c.textContent).join('') : this._text; },
    set textContent(v) { this.children = []; this._text = v == null ? '' : String(v); },
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    setAttribute() {}, append(...ns) { this.children.push(...ns); }, replaceChildren(...ns) { this.children = [...ns]; },
    getBoundingClientRect() { return { height: 40 }; },
  };
}
const navWin = { addEventListener() {} };
const navSandbox = {
  window: navWin,
  document: {
    activeElement: null,
    documentElement: { classList: { add() {}, toggle() {} }, style: { setProperty() {} } },
    body: { prepend() {} },
    createElement: makeEl, addEventListener() {},
  },
  location: { pathname: '/decide.html', search: '', href: '' },
  fetch: async () => ({ ok: true, json: async () => ({ questions: [], sessions: [], errors: {}, loome: {} }) }),
  setInterval: () => 1, setTimeout, Date, Set, Array, Object, Number, Boolean, String, JSON,
};
navSandbox.globalThis = navSandbox;
vm.runInNewContext(process.env.NAV_JS, navSandbox, { filename: 'nav.js' });
const sharedWin = { WBAdmission: navWin.WBAdmission };
assert.ok(sharedWin.WBAdmission && typeof sharedWin.WBAdmission.derive === 'function');

function evalSwarm(L) {
  function h(tag, attrs, ...kids) {
    const flat = kids.flat();
    return { tag, attrs: attrs || {}, kids: flat, text: flat.map(k => (k && typeof k === 'object') ? (k.text || '') : String(k ?? '')).join('') };
  }
  let top = null;
  const sysEl = { replaceChildren() {}, append(n) { top = n; } };
  vm.runInNewContext('(function(){\n' + process.env.SWARM_BLOCK + '\n})();', {
    L, window: sharedWin, $: () => sysEl, h,
  });
  return top.kids[1];
}
function evalWi(L) {
  const kids = [];
  function h(tag, attrs, ...cs) { return { tag, attrs: attrs || {}, text: cs.flat().join('') }; }
  const clip = (s, n) => String(s || '').slice(0, n);
  vm.runInNewContext('(function(){\n' + process.env.WI_BLOCK + '\n})();', {
    L, window: sharedWin, kids, h, clip,
  });
  return kids[0];
}
function evalGraph(L) {
  const box = { nodes: [], appendChild(n) { this.nodes.push(n); } };
  const el = (tag, cls, text) => ({ tag, attrs: { class: cls }, text, title: '', style: {} });
  vm.runInNewContext('(function(){\n' + process.env.GRAPH_BLOCK + '\n})();', {
    L, window: sharedWin, parts: ['后台 1/2'], box, el, PAL: { red: '#r', amber: '#a', blue: '#b', info: '#i' },
  });
  const c = box.nodes[0];
  return { cls: c.style.color || 'ok', title: c.title };
}

for (const [name, fn, okCls, okText] of [
  ['swarm', evalSwarm, 'pill ok', '准入 ✓'],
  ['work-items', evalWi, 'pill ok', '准入 ✓'],
]) {
  for (const emptyL of [{}, { enabled: true }, { enabled: true, admission: null }, { enabled: true, admission: {} }]) {
    const p = fn(emptyL);
    assert.equal(p.attrs.class, 'pill bad', name + ' must fail closed for ' + JSON.stringify(emptyL));
  }
  let p = fn({ enabled: true, admission: { admit: true, level: 'ok' }, active_maintenance: { kind: 'self-apply' }, slots: { background: { used: 1, limit: 2 } } });
  assert.equal(p.attrs.class, okCls, name + ' ok class');
  assert.equal(p.text, okText, name + ' ok text');
  p = fn({ enabled: true, admission: { admit: true, level: 'ok' }, active_maintenance: { kind: 'self-apply' }, slots: { background: { used: 2, limit: 2 } } });
  assert.equal(p.attrs.class, 'pill busy', name + ' busy class');
  assert.notEqual(p.attrs.title, '准入：正常', name + ' busy title must not say 准入：正常');
  p = fn({
    enabled: true,
    budget: { busy: true },
    admission: { admit: true, state: 'invalid', level: 'throttled', throttle_reasons: ['热压力 Heavy'], top_processes: [{ name: 'run_tests.py', cpu_pct: 91.2 }] },
  });
  assert.equal(p.attrs.class, 'pill warn', name + ' throttled class');
  assert.ok(p.attrs.title.includes('热压力 Heavy') && p.attrs.title.includes('run_tests.py (91%)'), name + ' throttled tooltip: ' + p.attrs.title);
  p = fn({
    enabled: true,
    budget: { busy: true },
    admission: { admit: false, level: 'paused', reasons: ['swap high'], throttle_reasons: ['热压力 Heavy'], top_processes: [{ name: 'java', cpu_pct: 88 }] },
  });
  assert.equal(p.attrs.class, 'pill bad', name + ' paused class');
  assert.ok(p.attrs.title.includes('swap high') && p.attrs.title.includes('java (88%)'), name + ' paused tooltip: ' + p.attrs.title);
}

// graph.html standalone chip matches shared WBAdmission across all 4 states
assert.equal(evalGraph({ enabled: true, admission: { admit: true, level: 'ok' } }).cls, 'ok');
assert.equal(evalGraph({ enabled: true, admission: { admit: true, level: 'ok' }, budget: { busy: true } }).cls, '#b');
const gThrot = evalGraph({ enabled: true, admission: { admit: true, level: 'throttled', throttle_reasons: ['热压力 Heavy'], top_processes: [{ name: 'run_tests.py', cpu_pct: 91 }] } });
assert.equal(gThrot.cls, '#a');
assert.ok(gThrot.title.includes('降档限流') && gThrot.title.includes('热压力 Heavy') && gThrot.title.includes('run_tests.py (91%)'));
const gPause = evalGraph({ enabled: true, admission: {} });
assert.equal(gPause.cls, '#r');
assert.ok(gPause.title.includes('暂停'));
console.log('OK');
"""
        proc2 = subprocess.run(
            [node, "-e", pages_script],
            env={**os.environ, "NAV_JS": nav_js, "SWARM_BLOCK": swarm_block, "WI_BLOCK": wi_block, "GRAPH_BLOCK": graph_block},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stdout + "\n" + proc2.stderr)
        self.assertIn("OK", proc2.stdout)


if __name__ == "__main__":
    unittest.main()
