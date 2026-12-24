"""Tests for optional `decision_origin` provenance on decisions and ADRs [WI-e48ed3e6].

Covers model validation, `loome_data.py` CLI (`--origin` and `--limit` recall ranking/folding),
`loome_decisions.py record --origin`, `decision_promote`, `decision_check`, `checks.select`,
`feedback._stalled_chains`, and the `review-desk` sibling writer. All CLI subprocesses run
with isolated `HOME`, `CODEX_HOME`, `LOOME_STATE_ROOT`, and git config.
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

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "store"))
sys.path.insert(0, str(REPO / "core" / "decisions"))
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import model as store_model  # noqa: E402
import ops as store_ops  # noqa: E402
import record as decisions_record  # noqa: E402
import loome_decisions  # noqa: E402
import decision_check  # noqa: E402
import decision_promote  # noqa: E402
import checks as checks_mod  # noqa: E402
import feedback as feedback_mod  # noqa: E402

DATA_CLI = REPO / "core" / "store" / "loome_data.py"
DECISIONS_CLI = REPO / "core" / "decisions" / "loome_decisions.py"
REVIEW_DESK_RECORD = REPO / "adapters" / "review-desk" / "tools" / "record_decision.py"


def _isolated_env(root: Path) -> dict[str, str]:
    """Build a minimal isolated env for subprocess CLI tests without touching user config."""
    fake_home = root / "home"
    fake_codex = root / "codex-home"
    fake_state = root / "state"
    fake_home.mkdir(parents=True, exist_ok=True)
    fake_codex.mkdir(parents=True, exist_ok=True)
    fake_state.mkdir(parents=True, exist_ok=True)
    gitconfig = root / "gitconfig"
    gitconfig.write_text(
        "[user]\n\tname = Test User\n\temail = test-user@example.com\n",
        encoding="utf-8",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HOME", "CODEX_HOME", "LOOME_STATE_ROOT", "LOOME_DATA_DB", "GIT_CONFIG_GLOBAL")
    }
    env.update(
        {
            "HOME": str(fake_home),
            "CODEX_HOME": str(fake_codex),
            "LOOME_STATE_ROOT": str(fake_state),
            "GIT_CONFIG_GLOBAL": str(gitconfig),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    return env


class DecisionOriginModelTests(unittest.TestCase):
    """[WI-e48ed3e6] Model validation and origin weighting helpers."""

    def test_validate_accepts_valid_values_omits_legacy_and_clears_null(self):
        """[WI-e48ed3e6] Accept valid origins, keep legacy records valid, clear on null."""
        self.assertEqual(
            store_model.DECISION_ORIGINS,
            ("user_override", "user_authored", "ai_recommended"),
        )
        for origin in store_model.DECISION_ORIGINS:
            out = store_model.validate(
                "decision",
                {"title": f"Origin {origin}", "status": "decided", "decision_origin": origin},
            )
            self.assertEqual(out["decision_origin"], origin)

        legacy = store_model.validate("decision", {"title": "Legacy row", "status": "decided"})
        self.assertNotIn("decision_origin", legacy)

        cleared = store_model.validate(
            "decision",
            {"title": "Cleared row", "status": "decided", "decision_origin": None},
        )
        self.assertNotIn("decision_origin", cleared)

    def test_validate_rejects_invalid_origin(self):
        """[WI-e48ed3e6] Reject unknown decision_origin values."""
        with self.assertRaises(store_model.ModelError) as ctx:
            store_model.validate(
                "decision",
                {"title": "Bad", "status": "decided", "decision_origin": "model_guess"},
            )
        self.assertEqual(ctx.exception.code, "invalid")

    def test_origin_weights_and_context_truncation_folding(self):
        """[WI-e48ed3e6] Weight user_override > user_authored > unlabeled > ai_recommended."""
        self.assertGreater(
            store_model.decision_origin_weight("user_override"),
            store_model.decision_origin_weight("user_authored"),
        )
        self.assertGreater(
            store_model.decision_origin_weight("user_authored"),
            store_model.decision_origin_weight(None),
        )
        self.assertGreater(
            store_model.decision_origin_weight(None),
            store_model.decision_origin_weight("ai_recommended"),
        )

        items = [
            {"id": "d1", "alias": "D-1", "data": {"decision_origin": "ai_recommended"}},
            {"id": "d2", "alias": "D-2", "data": {}},
            {"id": "d3", "alias": "D-3", "data": {"decision_origin": "user_authored"}},
            {"id": "d4", "alias": "D-4", "data": {"decision_origin": "user_override"}},
        ]
        ranked = store_ops.rank_decisions_by_origin(items)
        self.assertEqual([x["alias"] for x in ranked], ["D-4", "D-3", "D-2", "D-1"])

        sel = store_ops.select_decisions_for_context(items, limit=2)
        self.assertEqual([x["alias"] for x in sel["kept"]], ["D-4", "D-3"])
        self.assertEqual([x["alias"] for x in sel["truncated"]], ["D-2"])
        self.assertEqual([x["alias"] for x in sel["folded"]], ["D-1"])


class DecisionOriginCLITests(unittest.TestCase):
    """[WI-e48ed3e6] Isolated CLI tests for loome_data.py and loome_decisions.py."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.env = _isolated_env(self.tmp)
        self.db = self.tmp / "store.db"
        self.state = Path(self.env["LOOME_STATE_ROOT"])
        self.capture = self.state / "capture"
        self.capture.mkdir(parents=True, exist_ok=True)
        self.data("init")

    def tearDown(self):
        self._tmp.cleanup()

    def data(self, *args, expect: int = 0):
        proc = subprocess.run(
            [sys.executable, "-B", str(DATA_CLI), "--db", str(self.db), *map(str, args)],
            capture_output=True, text=True, cwd=self.tmp, env=self.env,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout)

    def decisions(self, *args, expect: int = 0):
        proc = subprocess.run(
            [sys.executable, "-B", str(DECISIONS_CLI), *map(str, args)],
            capture_output=True, text=True, cwd=self.tmp, env=self.env,
        )
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return json.loads(proc.stdout)

    def _write_ledger(self, ledger_id: str, text: str) -> None:
        entry = {
            "id": ledger_id,
            "host": "antigravity",
            "session_id": "sess-1",
            "turn_id": f"turn-{ledger_id}",
            "ts": "2026-12-24T08:00:00Z",
            "role": "user",
            "text": text,
        }
        ledger_file = self.capture / "ledger.jsonl"
        with ledger_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def test_store_cli_add_update_and_query_by_origin(self):
        """[WI-e48ed3e6] Add/update/query decision records by --origin and --origin none."""
        r_override = self.data(
            "add", "decision", "--title", "Override default", "--status", "decided",
            "--type", "technical", "--scope", "loome", "--origin", "user_override",
        )["data"]["record"]
        self.assertEqual(r_override["data"]["decision_origin"], "user_override")

        r_ai = self.data(
            "add", "decision", "--title", "Accept AI default", "--status", "decided",
            "--type", "technical", "--scope", "loome", "--origin", "ai_recommended",
        )["data"]["record"]
        r_legacy = self.data(
            "add", "decision", "--title", "Legacy decision", "--status", "decided",
            "--type", "process", "--scope", "loome",
        )["data"]["record"]
        self.assertNotIn("decision_origin", r_legacy["data"])

        q_override = self.data("q", "--kind", "decision", "--origin", "user_override", "--brief")["data"]
        self.assertEqual(len(q_override), 1)
        self.assertEqual(q_override[0]["decision_origin"], "user_override")

        q_none = self.data("q", "--kind", "decision", "--origin", "none", "--brief")["data"]
        self.assertEqual([r["alias"] for r in q_none], [r_legacy["alias"]])

        upd = self.data("update", r_ai["alias"], "--origin", "user_authored")["data"]["record"]
        self.assertEqual(upd["data"]["decision_origin"], "user_authored")

        bad = self.data(
            "add", "decision", "--title", "Bad", "--set", "decision_origin=unknown", expect=1,
        )
        self.assertEqual(bad["error"]["code"], "invalid")

    def test_store_cli_query_limit_ranks_and_folds_ai_recommended(self):
        """[WI-e48ed3e6] Wire origin ranking and folding into query_records under --limit."""
        r_ai = self.data(
            "add", "decision", "--title", "AI default", "--status", "decided",
            "--type", "technical", "--scope", "loome", "--origin", "ai_recommended",
        )["data"]["record"]
        self.data(
            "add", "decision", "--title", "Legacy row", "--status", "decided",
            "--type", "technical", "--scope", "loome",
        )
        r_authored = self.data(
            "add", "decision", "--title", "User authored", "--status", "decided",
            "--type", "technical", "--scope", "loome", "--origin", "user_authored",
        )["data"]["record"]
        r_override = self.data(
            "add", "decision", "--title", "User override", "--status", "decided",
            "--type", "technical", "--scope", "loome", "--origin", "user_override",
        )["data"]["record"]

        env = self.data("q", "--kind", "decision", "--limit", "2", "--brief")
        kept = env["data"]
        self.assertEqual([r["alias"] for r in kept], [r_override["alias"], r_authored["alias"]])
        self.assertTrue(any("folded 1 ai_recommended decision(s)" in w for w in env["warnings"]))
        self.assertNotIn(r_ai["alias"], [r["alias"] for r in kept])

        # Paging --limit 2 followed by --offset 2 (without --limit) must use the exact same order.
        full_aliases = [r["alias"] for r in self.data("q", "--kind", "decision", "--brief")["data"]]
        page2_aliases = [r["alias"] for r in self.data("q", "--kind", "decision", "--offset", "2", "--brief")["data"]]
        self.assertEqual([r["alias"] for r in kept] + page2_aliases, full_aliases)
        self.assertEqual(len(set(full_aliases)), 4)
        self.assertEqual(page2_aliases[-1], r_ai["alias"])

    def test_decisions_record_cli_origin_flag_and_backwards_compatibility(self):
        """[WI-e48ed3e6] Record decisions with --origin and isolate default decided_by."""
        self._write_ledger("cap-1", "No, use SQLite directly instead of Postgres.")
        self._write_ledger("cap-2", "Sounds good, keep the default.")

        res_override = self.decisions(
            "record", "--state-root", str(self.state), "--db", str(self.db),
            "--ledger-id", "cap-1", "--type", "technical", "--scope", "loome",
            "--title", "Use SQLite directly", "--decision", "Override recommendation to use SQLite.",
            "--origin", "user_override",
        )["data"]
        self.assertEqual(res_override["record"]["data"]["decision_origin"], "user_override")
        self.assertEqual(res_override["record"]["data"]["decided_by"], "human:test-user")

        res_legacy = self.decisions(
            "record", "--state-root", str(self.state), "--db", str(self.db),
            "--ledger-id", "cap-2", "--type", "process", "--scope", "loome",
            "--title", "Accept default", "--decision", "Accepted default.",
        )["data"]
        self.assertNotIn("decision_origin", res_legacy["record"]["data"])

        bad = self.decisions(
            "record", "--state-root", str(self.state), "--db", str(self.db),
            "--ledger-id", "cap-2", "--type", "process", "--scope", "loome",
            "--title", "Invalid origin", "--decision", "Bad.",
            "--origin", "invalid_origin",
            expect=2,
        )
        self.assertEqual(bad["error"]["code"], "usage")

    def test_parser_exposes_origin_choices(self):
        """[WI-e48ed3e6] Parser exposes --origin choices matching store model."""
        parser = loome_decisions.build_parser()
        args = parser.parse_args([
            "record", "--ledger-id", "cap-1", "--type", "technical", "--scope", "loome",
            "--title", "T", "--decision", "D", "--origin", "ai_recommended",
        ])
        self.assertEqual(args.origin, "ai_recommended")
        self.assertEqual(decisions_record.DECISION_ORIGINS, store_model.DECISION_ORIGINS)


class DecisionOriginWorkflowTests(unittest.TestCase):
    """[WI-e48ed3e6] Workflow propagation and prioritization for decision_origin."""

    def test_promote_and_check_preserve_decision_origin(self):
        """[WI-e48ed3e6] decision_promote and decision_check preserve and rank decision_origin."""
        src = {
            "title": "Use local queue",
            "status": "decided",
            "stage": "dev",
            "type": "technical",
            "scope": "project",
            "decided_by": "human:alice",
            "decision_origin": "user_override",
            "repos": ["loome:feat/queue"],
        }
        promoted = decision_promote.build_online_proposal(src, "main")
        self.assertEqual(promoted["decision_origin"], "user_override")

        short = decision_check._short({"alias": "D-1", "data": promoted})
        self.assertEqual(short["decision_origin"], "user_override")
        self.assertEqual(short["origin_weight"], 3)
        self.assertFalse(short["foldable"])

        wi = {"id": "wi-1", "alias": "WI-1", "kind": "work_item", "data": {"title": "Test WI"}}
        d_ai = {
            "id": "dec-ai",
            "alias": "D-1",
            "data": {
                "title": "AI default",
                "status": "decided",
                "decision_origin": "ai_recommended",
            },
        }
        d_override = {
            "id": "dec-ov",
            "alias": "D-9",
            "data": {
                "title": "User override",
                "status": "decided",
                "decision_origin": "user_override",
            },
        }

        class FakeCheckDB:
            def get(self, ref):
                if ref == "wi-1":
                    return wi
                return {"id": ref, "links": {"out": []}}

            def get_many(self, ids):
                return [{"id": i, "links": {"out": []}} for i in ids]

            def run(self, *args):
                return [d_ai, d_override]

        res = decision_check.check(FakeCheckDB(), "wi-1")
        self.assertEqual([d["alias"] for d in res["decisions"]], ["D-9", "D-1"])
        self.assertTrue(res["decisions"][1]["foldable"])
        self.assertFalse(res["decisions"][0]["foldable"])

    def test_checks_select_and_feedback_stalled_prioritize_user_origins(self):
        """[WI-e48ed3e6] checks.select and feedback._stalled_chains prioritize user origins."""
        records = [
            {
                "id": "dec-ai",
                "alias": "D-1",
                "data": {
                    "title": "AI default",
                    "status": "decided",
                    "scope": "project",
                    "scopes": ["loome:core/**"],
                    "decision_origin": "ai_recommended",
                },
            },
            {
                "id": "dec-override",
                "alias": "D-9",
                "data": {
                    "title": "User override",
                    "status": "decided",
                    "scope": "project",
                    "scopes": ["loome:core/**"],
                    "decision_origin": "user_override",
                },
            },
            {
                "id": "dec-authored",
                "alias": "D-5",
                "data": {
                    "title": "User authored",
                    "status": "decided",
                    "scope": "project",
                    "scopes": ["loome:core/**"],
                    "decision_origin": "user_authored",
                },
            },
        ]

        class FakeDB:
            def q(self, kind=None, **_kwargs):
                if kind == "check":
                    return []
                if kind == "decision":
                    return records
                return []

            def get_many(self, ids):
                return []

        pipe = {
            "stages": {
                "checks": {"mode": "suggest", "provider": "loome"},
                "review_selection": {"mode": "suggest"},
                "merge_check": {"mode": "off"},
                "decisions": {"mode": "suggest"},
                "regression": {"mode": "off"},
            }
        }
        with mock.patch.object(checks_mod.pipeline_mod, "status", return_value=pipe):
            sel = checks_mod.select(None, FakeDB(), paths=["loome:core/store/model.py"])
        self.assertEqual([d["alias"] for d in sel["decisions"]], ["D-9", "D-5", "D-1"])
        self.assertTrue(sel["decisions"][2]["foldable"])
        self.assertFalse(sel["decisions"][0]["foldable"])

        stalled = feedback_mod._stalled_chains(None, FakeDB(), pipe, intake_items=[])
        without_checks = stalled["decisions_without_checks"]
        self.assertEqual([d["alias"] for d in without_checks], ["D-9", "D-5", "D-1"])
        self.assertTrue(without_checks[2]["foldable"])
        self.assertFalse(without_checks[0]["foldable"])

    def test_feedback_reconcile_orders_decisions_without_scopes_by_origin(self):
        """[WI-e48ed3e6] feedback.reconcile sorts decisions_without_scopes by origin weight and foldable flag."""
        from types import SimpleNamespace  # noqa: PLC0415

        records = [
            {
                "id": "dec-ai",
                "alias": "D-1",
                "data": {
                    "title": "AI default",
                    "status": "decided",
                    "scope": "project",
                    "decision_origin": "ai_recommended",
                },
            },
            {
                "id": "dec-override",
                "alias": "D-9",
                "data": {
                    "title": "User override",
                    "status": "decided",
                    "scope": "project",
                    "decision_origin": "user_override",
                },
            },
            {
                "id": "dec-authored",
                "alias": "D-5",
                "data": {
                    "title": "User authored",
                    "status": "decided",
                    "scope": "project",
                    "decision_origin": "user_authored",
                },
            },
        ]

        class FakeReconcileDB:
            def q(self, kind=None, **_kwargs):
                if kind == "decision":
                    return records
                return []

            def get_many(self, ids):
                return []

        stages = {
            name: {"mode": "off", "provider": "loome"}
            for name in feedback_mod.pipeline_mod.STAGES
        }
        stages["decisions"] = {"mode": "suggest", "provider": "loome"}
        pipe = {
            "preset": {"id": "minimal@1"},
            "stages": stages,
            "thresholds": {"group_count": 2, "group_sessions": 2, "window_days": 14},
            "sessions": {"effective": False},
            "warnings": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            conf = SimpleNamespace(root=Path(tmp), state_root=state, project="demo", delivery={})
            with mock.patch.object(feedback_mod.pipeline_mod, "status", return_value=pipe):
                res = feedback_mod.reconcile(conf, FakeReconcileDB(), state)
        actions = {a["action"]: a for a in res["next_actions"]}
        self.assertIn("add_decision_scopes", actions)
        items = actions["add_decision_scopes"]["items"]
        self.assertEqual([d["alias"] for d in items], ["D-9", "D-5", "D-1"])
        self.assertEqual([d["origin_weight"] for d in items], [3, 2, 0])
        self.assertEqual([d["foldable"] for d in items], [False, False, True])

    def test_review_desk_sibling_accepts_origin_flag(self):
        """[WI-e48ed3e6] review-desk sibling record_decision.py persists --origin and rejects invalid values."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "store.db"
            env = _isolated_env(root)
            env["LOOME_DATA_PY"] = str(DATA_CLI)
            env["LOOME_DATA_DB"] = str(db_path)

            init_proc = subprocess.run(
                [sys.executable, "-B", str(DATA_CLI), "--db", str(db_path), "init"],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(init_proc.returncode, 0, init_proc.stderr)

            ok_proc = subprocess.run(
                [
                    sys.executable, "-B", str(REVIEW_DESK_RECORD),
                    "--spec", "KC-01", "--title", "Use local cache",
                    "--status", "decided", "--decided-by", "human:test-user",
                    "--project", "demo", "--origin", "user_override",
                ],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(ok_proc.returncode, 0, f"{ok_proc.stdout}\n{ok_proc.stderr}")
            rec_id = json.loads(ok_proc.stdout)["data"]["record"]["id"]

            get_proc = subprocess.run(
                [sys.executable, "-B", str(DATA_CLI), "--db", str(db_path), "get", rec_id],
                capture_output=True, text=True, env=env,
            )
            self.assertEqual(get_proc.returncode, 0, get_proc.stderr)
            persisted = json.loads(get_proc.stdout)["data"]["data"]
            self.assertEqual(persisted["decision_origin"], "user_override")

            bad_proc = subprocess.run(
                [
                    sys.executable, "-B", str(REVIEW_DESK_RECORD),
                    "--spec", "KC-01", "--title", "Bad origin",
                    "--project", "demo", "--origin", "invalid_origin",
                ],
                capture_output=True, text=True, env=env,
            )
            self.assertNotEqual(bad_proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
