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
sys.path.insert(0, str(Path(__file__).resolve().parent))

import model as store_model  # noqa: E402
import ops as store_ops  # noqa: E402
import record as decisions_record  # noqa: E402
import loome_decisions  # noqa: E402
import data as data_mod  # noqa: E402
import decision_check  # noqa: E402
import decision_promote  # noqa: E402
import checks as checks_mod  # noqa: E402
import config as config_mod  # noqa: E402
import feedback as feedback_mod  # noqa: E402
import pipeline as pipeline_mod  # noqa: E402
from test_testing import TestsTestCase, write_json  # noqa: E402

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

        # Decision-only query using --scope without --kind decision must also rank and fold.
        scope_env = self.data("q", "--scope", "loome", "--limit", "2", "--brief")
        scope_kept = scope_env["data"]
        self.assertEqual([r["alias"] for r in scope_kept], [r_override["alias"], r_authored["alias"]])
        self.assertTrue(any("folded 1 ai_recommended decision(s)" in w for w in scope_env["warnings"]))
        self.assertNotIn(r_ai["alias"], [r["alias"] for r in scope_kept])

        # Decision-only query using --type <decision_type> without --kind decision must also rank and fold.
        type_env = self.data("q", "--type", "technical", "--limit", "2", "--brief")
        type_kept = type_env["data"]
        self.assertEqual([r["alias"] for r in type_kept], [r_override["alias"], r_authored["alias"]])
        self.assertTrue(any("folded 1 ai_recommended decision(s)" in w for w in type_env["warnings"]))
        self.assertNotIn(r_ai["alias"], [r["alias"] for r in type_kept])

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


class DecisionOriginWorkflowTests(TestsTestCase):
    """[WI-e48ed3e6] Sociable workflow tests backed by a real SQLite store and project config."""

    def setUp(self):
        super().setUp()
        self.state_root = self.tmp / "state-root"
        self.state_root.mkdir()
        self.env["LOOME_STATE_ROOT"] = str(self.state_root)
        self.user_root = self.home / ".loome"
        env_patch = mock.patch.dict(os.environ, self.env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.db = data_mod.Data(db=self.env["LOOME_DATA_DB"], home=self.home)
        self.set_pipeline({
            "preset": "full@1",
            "stages": {
                "checks": {"mode": "suggest", "provider": "default"},
                "review_selection": {"mode": "suggest"},
                "merge_check": {"mode": "off"},
                "decisions": {"mode": "suggest"},
                "regression": {"mode": "off"},
            },
        })
        cfg_path = self.repo / ".loome" / "config" / "project.json"
        self.conf = config_mod.Config(cfg_path, json.loads(cfg_path.read_text(encoding="utf-8")), self.repo)

    def set_pipeline(self, pipe: dict) -> None:
        path = self.repo / ".loome" / "config" / "project.json"
        conf = json.loads(path.read_text(encoding="utf-8"))
        conf["delivery"]["pipeline"] = pipe
        write_json(path, conf)

    def _add_decision(self, title: str, *, origin: str | None = None, stage: str | None = None,
                      scopes: list[str] | None = None, repos: list[str] | None = None) -> dict:
        data: dict = {
            "title": title,
            "status": "decided",
            "type": "technical",
            "scope": "project",
            "decided_by": "human:alice",
            "project": "demo",
        }
        if origin is not None:
            data["decision_origin"] = origin
        if stage is not None:
            data["stage"] = stage
        if scopes is not None:
            data["scopes"] = scopes
        if repos is not None:
            data["repos"] = repos
        return self.db.add("decision", data)["record"]

    def test_promote_and_check_preserve_decision_origin(self):
        """[WI-e48ed3e6] decision_promote.promote() and decision_check.check() preserve and rank decision_origin."""
        wi = self.item("work_item", "Queue rollout")
        d_ai = self._add_decision("AI default", origin="ai_recommended", stage="dev")
        d_override = self._add_decision("User override", origin="user_override", stage="dev")
        self.db.link(d_ai["id"], "decided_in", wi["id"])
        self.db.link(d_override["id"], "decided_in", wi["id"])

        res_check = decision_check.check(self.db, wi["alias"])
        self.assertEqual([d["alias"] for d in res_check["decisions"]], [d_override["alias"], d_ai["alias"]])
        self.assertEqual(res_check["decisions"][0]["decision_origin"], "user_override")
        self.assertEqual(res_check["decisions"][0]["origin_weight"], 3)
        self.assertFalse(res_check["decisions"][0]["foldable"])
        self.assertTrue(res_check["decisions"][1]["foldable"])

        promo, _warnings = decision_promote.promote(
            self.conf, self.db, wi["alias"], confirm=True, repo_roots={},
        )
        self.assertEqual(len(promo["promoted"]), 2)
        by_src = {p["source"]["alias"]: p for p in promo["promoted"]}

        ov_promo = by_src[d_override["alias"]]
        self.assertEqual(ov_promo["source"]["decision_origin"], "user_override")
        self.assertEqual(ov_promo["online"]["decision_origin"], "user_override")
        persisted_ov = self.db.get(ov_promo["online"]["id"])
        self.assertEqual(persisted_ov["data"]["decision_origin"], "user_override")

        ai_promo = by_src[d_ai["alias"]]
        self.assertEqual(ai_promo["source"]["decision_origin"], "ai_recommended")
        self.assertEqual(ai_promo["online"]["decision_origin"], "ai_recommended")
        persisted_ai = self.db.get(ai_promo["online"]["id"])
        self.assertEqual(persisted_ai["data"]["decision_origin"], "ai_recommended")

    def test_checks_select_and_feedback_stalled_prioritize_user_origins(self):
        """[WI-e48ed3e6] checks.select and feedback._stalled_chains prioritize user origins with real Data."""
        d_ai = self._add_decision("AI default", origin="ai_recommended", scopes=["loome:core/**"])
        d_override = self._add_decision("User override", origin="user_override", scopes=["loome:core/**"])
        d_authored = self._add_decision("User authored", origin="user_authored", scopes=["loome:core/**"])

        sel = checks_mod.select(self.conf, self.db, paths=["loome:core/store/model.py"])
        self.assertEqual(
            [d["alias"] for d in sel["decisions"]],
            [d_override["alias"], d_authored["alias"], d_ai["alias"]],
        )
        self.assertTrue(sel["decisions"][2]["foldable"])
        self.assertFalse(sel["decisions"][0]["foldable"])

        pipe = pipeline_mod.status(self.conf, user_root=self.user_root)
        self.assertEqual(pipe["errors"], [])
        stalled = feedback_mod._stalled_chains(self.conf, self.db, pipe, intake_items=[])
        without_checks = stalled["decisions_without_checks"]
        self.assertEqual(
            [d["alias"] for d in without_checks],
            [d_override["alias"], d_authored["alias"], d_ai["alias"]],
        )
        self.assertTrue(without_checks[2]["foldable"])
        self.assertFalse(without_checks[0]["foldable"])

    def test_feedback_reconcile_orders_decisions_without_scopes_by_origin(self):
        """[WI-e48ed3e6] feedback.reconcile sorts decisions_without_scopes by origin weight with real Data."""
        d_ai = self._add_decision("AI default", origin="ai_recommended")
        d_override = self._add_decision("User override", origin="user_override")
        d_authored = self._add_decision("User authored", origin="user_authored")

        res = feedback_mod.reconcile(
            self.conf, self.db, self.state_root,
            user_root=self.user_root, env=self.env,
        )
        actions = {a["action"]: a for a in res["next_actions"]}
        self.assertIn("add_decision_scopes", actions)
        items = actions["add_decision_scopes"]["items"]
        self.assertEqual(
            [d["alias"] for d in items],
            [d_override["alias"], d_authored["alias"], d_ai["alias"]],
        )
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
