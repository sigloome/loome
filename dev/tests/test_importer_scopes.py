"""Tests for automatic feedback chain Step 2:
- iteration-record importer writes `question` and `decision` (R3 §1.5);
- `testing.scope_aliases()` generalised to decisions and used by DV-11 (`decision_check`)
  and `ops._matches_path()` with proper `**` / single-segment `*` / `?` glob semantics (R3 §1.8).

Uses fake HOME and temporary directories only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
STORE_CLI = ROOT / "core" / "store" / "loome_data.py"
DELIVERY_DIR = ROOT / "core" / "delivery-workflow"
DELIVERY_CLI = DELIVERY_DIR / "delivery.py"

sys.path.insert(0, str(DELIVERY_DIR))
import data as data_mod  # noqa: E402
import testing  # noqa: E402


def _clean_env(home: Path, db: Path) -> dict[str, str]:
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("LOOME_", "GIT_"))
        and k not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")
    }
    env.update({
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "LOOME_DATA_DB": str(db),
        "LOOME_DATA_CLI": str(STORE_CLI),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class Step2ImporterAndScopesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.db_path = self.tmp / "loome.db"
        self.env = _clean_env(self.home, self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, cli: Path, *args: str, expect: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(cli), *args],
            cwd=self.tmp,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, expect, f"cmd={args}\nstdout={proc.stdout}\nstderr={proc.stderr}")
        return json.loads(proc.stdout)

    def _store(self, *args: str, expect: int = 0) -> dict:
        return self._run(STORE_CLI, *args, expect=expect)

    def _delivery(self, *args: str, expect: int = 0) -> dict:
        return self._run(DELIVERY_CLI, *args, expect=expect)

    def test_importer_writes_question_and_decision_enabling_conflict_check(self):
        ws = self.tmp / "ws"
        it = ws / "project" / "iterations" / "1.2.0-demo"
        (it / "decisions").mkdir(parents=True)
        (it / "index.md").write_text("# 1.2.0 Demo\n", encoding="utf-8")
        dec_file = it / "decisions" / "decided-D001-D010.md"
        dec_file.write_text(
            "# Decisions\n\n| 编号 | 日期 | 问题 | 决定（原话） | 状态 |\n|---|---|---|---|---|\n"
            "| D-01 | 2026-11-01 | Who sees unassigned leads | Head office only | 已决定 |\n"
            "| D-02 | 2026-11-02 | 同上 | Every campus | 已决定 |\n"
            "| D-03 | 2026-11-03 | 同上：仅移动端 | App only | 已决定 |\n"
            "| D-04 | 2026-11-04 | Blank decision text |  | 待定 |\n",
            encoding="utf-8",
        )

        self._store("init")
        imp = self._store("import", "--from", "iteration-record", "--root", str(ws), "--project", "demo")["data"]
        self.assertEqual(imp["created"], 5)  # 1 iteration + 4 decisions

        # Re-import stays idempotent.
        imp2 = self._store("import", "--from", "iteration-record", "--root", str(ws), "--project", "demo")["data"]
        self.assertEqual((imp2["created"], imp2["updated"]), (0, 0))

        d1 = self._store("get", "1.2.0/D-01")["data"]["data"]
        self.assertEqual(d1["question"], "Who sees unassigned leads")
        self.assertEqual(d1["decision"], "Head office only")

        # 同上 inherits the resolved title into question too.
        d2 = self._store("get", "1.2.0/D-02")["data"]["data"]
        self.assertEqual(d2["question"], "Who sees unassigned leads")
        self.assertEqual(d2["decision"], "Every campus")

        # 同上 with trailing text keeps its own resolved title as question.
        d3 = self._store("get", "1.2.0/D-03")["data"]["data"]
        self.assertEqual(d3["question"], "仅移动端")
        self.assertEqual(d3["decision"], "App only")

        # Blank decision cell omits `decision` rather than writing empty string.
        d4 = self._store("get", "1.2.0/D-04")["data"]["data"]
        self.assertEqual(d4["question"], "Blank decision text")
        self.assertNotIn("decision", d4)

        # DV-11 mechanical check now catches the same-question conflict on imported decisions.
        chk = self._delivery("decisions", "1.2.0")["data"]
        self.assertFalse(chk["clean"])
        same_q = [c for c in chk["conflicts"] if c["kind"] == "same_question"]
        self.assertEqual(len(same_q), 1)
        self.assertEqual(same_q[0]["question"], "Who sees unassigned leads")

        # Re-importing after blanking D-03's decision clears `decision`.
        dec_file.write_text(
            dec_file.read_text(encoding="utf-8").replace("| App only |", "|  |"),
            encoding="utf-8",
        )
        imp3 = self._store("import", "--from", "iteration-record", "--root", str(ws), "--project", "demo")["data"]
        self.assertEqual(imp3["updated"], 1)
        d3_after = self._store("get", "1.2.0/D-03")["data"]["data"]
        self.assertNotIn("decision", d3_after)

    def test_scope_matches_edge_cases(self):
        self.assertTrue(testing.scope_matches(["web:**/*.py"], "web", "a.py"))
        self.assertTrue(testing.scope_matches(["web:**/*.py"], "web", "x/y/a.py"))
        self.assertTrue(testing.scope_matches(["web:src/?.py"], "web", "src/a.py"))
        self.assertFalse(testing.scope_matches(["web:src/?.py"], "web", "src/ab.py"))
        self.assertFalse(testing.scope_matches(["web:src/?.py"], "web", "src//.py"))
        self.assertTrue(testing.scope_matches(["web:"], "web", "any/file.py"))
        self.assertTrue(testing.scope_matches(["web:**"], "web", "any/file.py"))
        # Empty repo/rel or malformed scopes without colon never match.
        self.assertFalse(testing.scope_matches(["web:*"], "web", ""))
        self.assertFalse(testing.scope_matches(["web:**"], "web", ""))
        self.assertFalse(testing.scope_matches([":**"], "", "src/a.py"))
        self.assertFalse(testing.scope_matches(["web"], "web", "src/a.py"))

    def test_scope_aliases_generalised_to_decisions_and_dv11_path_matching(self):
        self._store("init")
        it = self._store("add", "work_item", "--title", "req", "--type", "epic", "--status", "ready",
                         "--set", 'legacy=["REQ-2"]')["data"]["record"]
        d_deep = self._store(
            "add", "decision", "--title", "deep glob", "--status", "decided",
            "--set", 'scopes=["web:src/**/*.py"]',
        )["data"]["record"]
        d_flat = self._store(
            "add", "decision", "--title", "flat glob", "--status", "decided",
            "--set", 'scopes=["web:src/*.py"]',
        )["data"]["record"]
        d_open = self._store(
            "add", "decision", "--title", "proposed scoped", "--status", "proposed",
            "--set", 'scopes=["api:handlers/**"]',
        )["data"]["record"]
        d_rej = self._store(
            "add", "decision", "--title", "rejected scoped", "--status", "rejected",
            "--set", 'scopes=["api:handlers/**"]',
        )["data"]["record"]
        d_rev = self._store(
            "add", "decision", "--title", "revised scoped", "--status", "decided",
            "--set", 'scopes=["api:handlers/**"]',
        )["data"]["record"]
        d_reviser = self._store(
            "add", "decision", "--title", "reviser", "--status", "decided",
        )["data"]["record"]
        self._store("link", d_reviser["id"], "revises", d_rev["id"])
        d_sup_old = self._store(
            "add", "decision", "--title", "old scoped", "--status", "decided",
            "--set", 'scopes=["web:src/**/*.py"]',
        )["data"]["record"]
        d_sup_new = self._store(
            "add", "decision", "--title", "new scoped", "--status", "decided",
            "--set", 'scopes=["web:src/**/*.py"]',
        )["data"]["record"]
        self._store("link", d_sup_new["id"], "supersedes", d_sup_old["id"])

        # Direct scope_aliases() call with fully isolated environment.
        with mock.patch.dict(os.environ, self.env, clear=True):
            db = data_mod.Data(str(self.db_path))
            hits_nested = testing.scope_aliases(
                db, "web", ["src/sub/b.py", "src/sub/b.py"], kinds=("decision",), closed_statuses=()
            )
            self.assertIn(d_deep["alias"].upper(), hits_nested)
            self.assertEqual(hits_nested[d_deep["alias"].upper()][1], ["src/sub/b.py"])
            self.assertIn(d_sup_new["alias"].upper(), hits_nested)
            self.assertNotIn(d_flat["alias"].upper(), hits_nested)
            self.assertNotIn(d_sup_old["alias"].upper(), hits_nested)

            hits_root = testing.scope_aliases(db, "web", ["src/a.py"], kinds=("decision",), closed_statuses=())
            self.assertIn(d_deep["alias"].upper(), hits_root)
            self.assertIn(d_flat["alias"].upper(), hits_root)
            self.assertEqual(testing.scope_aliases(db, "web", [], kinds=("decision",)), {})

        # `loome data q --path` matches the same ** and single-segment * semantics and rejects malformed paths.
        q_nested = [r["id"] for r in self._store("q", "--kind", "decision", "--path", "web:src/sub/b.py")["data"]]
        self.assertIn(d_deep["id"], q_nested)
        self.assertNotIn(d_flat["id"], q_nested)
        q_root = [r["id"] for r in self._store("q", "--kind", "decision", "--path", "web:src/a.py")["data"]]
        self.assertIn(d_deep["id"], q_root)
        self.assertIn(d_flat["id"], q_root)
        self.assertEqual(self._store("q", "--kind", "decision", "--path", "web:")["data"], [])
        self.assertEqual(self._store("q", "--kind", "decision", "--path", ":src/a.py")["data"], [])
        self.assertEqual(self._store("q", "--kind", "decision", "--path", "no-colon")["data"], [])

        # `delivery.py decisions --path` rejects malformed paths with exit 2 (usage).
        for bad in ("no-colon", "web:", ":src/a.py"):
            err = self._delivery("decisions", it["alias"], "--path", bad, expect=2)
            self.assertEqual(err["error"]["code"], "usage")

        # `delivery.py decisions --path` pulls scoped decisions across repos and flags proposed, rejected, revised.
        chk = self._delivery(
            "decisions", it["alias"],
            "--path", "web:src/sub/b.py",
            "--path", "web:src/sub/b.py",
            "--path", "web:src/sub/c.py",
            "--path", "api:handlers/pay.py",
        )["data"]
        via = {d["alias"]: d["via"] for d in chk["decisions"]}
        self.assertEqual(via[d_deep["alias"]], ["path web:src/sub/b.py", "path web:src/sub/c.py"])
        self.assertEqual(via[d_open["alias"]], ["path api:handlers/pay.py"])
        self.assertEqual(via[d_rej["alias"]], ["path api:handlers/pay.py"])
        self.assertEqual(via[d_rev["alias"]], ["path api:handlers/pay.py"])
        self.assertNotIn(d_flat["alias"], via)
        findings = {(f["kind"], f["decision"]) for f in chk["findings"]}
        self.assertIn(("not_decided", d_open["alias"]), findings)
        self.assertIn(("not_decided", d_rej["alias"]), findings)
        self.assertIn(("revised", d_rev["alias"]), findings)


if __name__ == "__main__":
    unittest.main()
